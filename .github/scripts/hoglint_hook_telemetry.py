#!/usr/bin/env python3
# ruff: noqa: T201 allow print statements
"""Send one `hoglint_run` event for a Hoglint run in a git hook.

The pre-commit hook runs `hoglint check --index --lines --json-out <file>`, and the pre-push hook
runs `hoglint compare --json-out <file>` once for each pushed branch. This script reads that file
and sends the outcome, the rules and owners of what blocks, hashes of the blocking findings, and
what the change adds to the ledger and the exceptions. A finding's hash comes from its rule and its
ledger identity, so the same finding has the same hash in both hooks, and a reader can see which
blocking findings of a push the pre-commit hook let through.

The event holds no path, message or branch name, and its hashes are keyed with a secret that stays
in the clone's git directory, so a reader of the telemetry cannot match them against known paths
or branch names. A detached child process sends the event, so the hook never waits on the network,
and the child sends nothing when hogli's telemetry is not active (`hogli telemetry:status`).
`--telemetry-opt-out` is the developer's own POSTHOG_TELEMETRY_OPT_OUT, because the pre-commit
hook sets its own for the formatters. With HOGLINT_TELEMETRY_DRY_RUN=1 the script prints the event
to stderr and sends nothing.

The script always exits 0: telemetry never changes what a hook decides.

    hoglint_hook_telemetry.py <json file> --hook pre-commit --status <exit> [--started-ns <ns>]
        [--telemetry-opt-out <value>]
    hoglint_hook_telemetry.py <json file> --hook pre-push --status <exit> --base <sha> --head <sha> --ref <ref>
        [--started-ns <ns>] [--telemetry-opt-out <value>]
    hoglint_hook_telemetry.py --hook <hook> --could-not-run <reason> [--pinned <version>] [--found <version>]
        [--ref <ref>] [--telemetry-opt-out <value>]

bin/helpers/hoglint-command.sh starts a background `compare` of the merge base against itself after a
checkout, merge, rebase or commit, so that the pre-push compare reads the merge base's summary from
the store. That warm runs inside the dev sandbox, where hogli cannot read its telemetry settings, so
it sends no event of its own. It leaves an outcome file, and the pre-push event for that merge base
carries it (`--warm-outcome`), with the seconds the push waited for a running warm.

A hook sends `--could-not-run` when it never started hoglint: no hoglint is installed, the installed
one is not the version the commit pins, a push has no merge base with master, or a push's check
took longer than the hook waits.
"""

from __future__ import annotations

import os
import sys
import hmac
import json
import stat
import time
import hashlib
import secrets
import argparse
import platform
import tempfile
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
TELEMETRY_EVENT = "hoglint_run"
SEND_TELEMETRY_FLAG = "--send-telemetry"
DRY_RUN_ENV = "HOGLINT_TELEMETRY_DRY_RUN"
MAX_FINGERPRINTS = 100
# The hook writes the event to the child's stdin before the child reads it. A payload under the
# pipe buffer (64 KiB on Linux and macOS) never makes the hook wait, so a larger one is dropped.
MAX_PAYLOAD_BYTES = 32 * 1024
TELEMETRY_KEY_FILE = "hoglint-telemetry-key"
# The hex text of 32 random bytes.
TELEMETRY_KEY_LENGTH = 64
# The warm's outcome file is written inside the dev sandbox, so it is read as untrusted input: at
# most this many bytes, and only the keys and values WarmOutcome knows.
MAX_WARM_OUTCOME_BYTES = 1024
WARM_TRIGGERS = ("post-checkout", "post-merge", "post-rewrite", "post-commit")
WARM_WORD_STATUSES = ("timeout", "not_installed")
# Bounds on the numbers in the outcome file, past which a value reads as None: a warm stops at its
# 300 s deadline, a push waits at most a minute, and a warm marker lives 14 days.
MAX_WARM_SECONDS = 3600
MAX_WARM_AGE_SECONDS = 30 * 24 * 3600
# compare's JSON says where each summary came from only in words: a stored summary that stood in for
# the scan starts with STORED_SUMMARY, and a base scan that ran ends with BASE_SCAN_RAN.
STORED_SUMMARY = "the stored summary "
BASE_SCAN_RAN = "so the full base scan ran"
# The pushed branch's name rides to the sender with the event and is hashed there, never sent.
PUSHED_BRANCH = "pushed_branch"


def fingerprint(row: dict[str, Any]) -> str:
    """A finding row has an `identity`, an unknown and a growth row have a `key`. Neither holds a
    line number, so the hash stays the same when the finding's line moves. It only goes to the
    local sender, which keys it again with the clone's secret before anything leaves the machine."""
    identity = row.get("identity") or row.get("key") or ""
    parts = identity if isinstance(identity, list) else [identity]
    return hashlib.sha256("\0".join([row["rule"], *map(str, parts)]).encode()).hexdigest()


def unique_by_fingerprint(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique = []
    for row in rows:
        key = fingerprint(row)
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def outcome(status: int, has_findings: bool) -> str:
    if status in (1, 2):
        return "blocked"
    if status != 0:
        return "could_not_run"
    return "passed_with_findings" if has_findings else "clean"


def blocking_properties(blocking: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "blocking_rules": dict(Counter(row["rule"] for row in blocking)),
        "unknown_count": sum(1 for row in blocking if "reason" in row),
        "fingerprints": [fingerprint(row) for row in blocking][:MAX_FINGERPRINTS],
        "owners": sorted({owner for row in blocking for owner in row.get("owners", [])}),
    }


class CheckRun:
    """`check --index --lines`: a row blocks only on a line the commit stages, and Hoglint counts
    the rest for CI."""

    def __init__(self, report: dict[str, Any], status: int) -> None:
        self.report = report
        self.status = status

    def properties(self) -> dict[str, Any]:
        lines = self.report.get("lines") or {}
        staged = lines.get("staged") or {}
        outside = lines.get("outside") or {}
        rows = [*self.report.get("findings", []), *self.report.get("unknowns", [])]
        blocking = unique_by_fingerprint([row for row in rows if row.get("blocking")])
        advisory = [row for row in self.report.get("findings", []) if row["status"] == "advisory" and row.get("staged")]
        problems = [problem["kind"] for problem in self.report.get("problems", []) if problem.get("blocking")]
        has_findings = bool(blocking or advisory or outside.get("findings") or outside.get("problems"))
        return {
            "outcome": outcome(self.status, has_findings),
            "hoglint_status": self.status,
            **blocking_properties(blocking),
            "advisory_rules": dict(Counter(row["rule"] for row in advisory)),
            "blocking_problems": dict(Counter(problems)),
            "outside_findings": outside.get("findings", 0),
            "outside_problems": outside.get("problems", 0),
            "ledger_lines_added": (staged.get("ledger") or {}).get("added", 0),
            "exceptions_added": (staged.get("exceptions") or {}).get("added", 0),
        }


class CompareRun:
    """`compare --base <merge base> --head <sha>`: CI's own check of a pushed branch. What blocks
    are the head check's blocking rows and the rows of every section that fails the change."""

    def __init__(self, report: dict[str, Any], status: int) -> None:
        self.report = report
        self.status = status

    # Whether a stored summary stood in for the scan of a side, which is most of the wait. Words
    # that match neither form give None, so a reworded message reads as unknown, not as a hit.
    @staticmethod
    def base_from_store(source: str) -> bool | None:
        if source.endswith(BASE_SCAN_RAN):
            return False
        if source.startswith(STORED_SUMMARY):
            return True
        return None

    @staticmethod
    def head_from_store(source: str) -> bool | None:
        if not source:
            return False
        if source.startswith(STORED_SUMMARY):
            return True
        return None

    def properties(self) -> dict[str, Any]:
        check = self.report.get("check") or {}
        rows = [row for row in [*check.get("findings", []), *check.get("unknowns", [])] if row.get("blocking")]
        # A growth row's key is coarser than the identity of the finding that grew it, so a rule
        # that already has a blocking finding would count twice.
        judged_rules = {row["rule"] for row in rows}
        for section in (self.report.get("sections") or {}).values():
            if section.get("fails"):
                rows += [item for item in section.get("items", []) if item.get("rule") not in (None, *judged_rules)]
        blocking = unique_by_fingerprint(rows)
        rules = check.get("rules") or {}
        new_findings = ((self.report.get("sections") or {}).get("findings_new") or {}).get("items", [])
        advisory = [row for row in new_findings if (rules.get(row["rule"]) or {}).get("advisory")]
        counts = self.report.get("counts") or {}
        problems = [problem["kind"] for problem in check.get("problems", []) if problem.get("blocking")]
        base_source = (self.report.get("base") or {}).get("source") or ""
        head_source = (self.report.get("head") or {}).get("source") or ""
        return {
            "outcome": outcome(self.status, bool(blocking or new_findings)),
            "hoglint_status": self.status,
            **blocking_properties(blocking),
            "advisory_rules": dict(Counter(row["rule"] for row in advisory)),
            "blocking_problems": dict(Counter(problems)),
            "findings_new": counts.get("findings_new", 0),
            "ledger_lines_added": counts.get("ledger_lines_added", 0),
            # compare does not count exception entries.
            "exceptions_added": None,
            "base_from_store": self.base_from_store(base_source),
            "head_from_store": self.head_from_store(head_source),
        }


class WarmOutcome:
    """How the last background warm of the pushed commit's merge base ended, as its outcome file
    says. Every value that is missing or not of the known form becomes None."""

    def __init__(self, path: str | None, waited_s: str | None) -> None:
        self.path = Path(path) if path else None
        self.waited_s = waited_s

    def read(self) -> dict[str, Any]:
        if self.path is None:
            return {}
        # Sandboxed code can put a pipe or a link at the path: O_NONBLOCK keeps open() from waiting
        # for a writer, O_NOFOLLOW refuses a link, and only a regular file is read.
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    return {}
                raw = file.read(MAX_WARM_OUTCOME_BYTES + 1)
            data = json.loads(raw) if len(raw) <= MAX_WARM_OUTCOME_BYTES else None
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def bounded(value: Any, limit: int) -> int | None:
        if isinstance(value, str):
            value = int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else None
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= limit:
            return value
        return None

    @staticmethod
    def status(value: Any) -> str | None:
        """An exit code 0 to 255 or a word the warm writes."""
        if value in WARM_WORD_STATUSES:
            return value
        if isinstance(value, str) and WarmOutcome.bounded(value, 255) is not None:
            return value
        return None

    def properties(self) -> dict[str, Any]:
        data = self.read()
        trigger = data.get("trigger")
        ended_at = self.bounded(data.get("ended_at"), int(time.time()))
        age = int(time.time()) - ended_at if ended_at is not None else None
        return {
            "warm_trigger": trigger if trigger in WARM_TRIGGERS else None,
            "warm_status": self.status(data.get("status")),
            "warm_seconds": self.bounded(data.get("seconds"), MAX_WARM_SECONDS),
            "warm_age_s": age if age is not None and age <= MAX_WARM_AGE_SECONDS else None,
            "warm_waited_s": self.bounded(self.waited_s, MAX_WARM_SECONDS),
        }


def git_text(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()


def changed_file_count(args: argparse.Namespace) -> int | None:
    if args.hook == "pre-push":
        if not (args.base and args.head):
            return None
        names = git_text("diff", "--name-only", args.base, args.head)
    else:
        names = git_text("diff", "--cached", "--name-only")
    return len(names.splitlines())


def duration_ms(started_ns: str | None) -> int | None:
    """The shell passes an empty value when it could not read the clock."""
    if not started_ns or not started_ns.isdigit():
        return None
    return (time.time_ns() - int(started_ns)) // 1_000_000


def could_not_run_properties(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "outcome": "could_not_run",
        "could_not_run_reason": args.could_not_run,
        "hoglint_status": None,
        "hoglint_pinned": args.pinned or None,
        "hoglint_found": args.found or None,
    }


def run_properties(args: argparse.Namespace) -> dict[str, Any]:
    if args.could_not_run:
        return {"surface": "hook", "duration_ms": None, **could_not_run_properties(args), "staged_file_count": None}
    report = None
    if args.report is not None:
        try:
            report = json.loads(args.report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    if not isinstance(report, dict):
        properties: dict[str, Any] = {"outcome": "report_unreadable", "hoglint_status": args.status}
    elif args.hook == "pre-push":
        properties = {
            **CompareRun(report, args.status).properties(),
            **WarmOutcome(args.warm_outcome, args.warm_waited_s).properties(),
        }
    else:
        properties = CheckRun(report, args.status).properties()
    return {
        "surface": "hook",
        "duration_ms": duration_ms(args.started_ns),
        **properties,
        "staged_file_count": changed_file_count(args),
    }


def sender_env(hook: str, telemetry_opt_out: str) -> dict[str, str]:
    """The pre-commit hook sets POSTHOG_TELEMETRY_OPT_OUT=1 for every formatter it starts, which
    would also stop this event. The sender gets the developer's own value back instead.
    HOGLI_GIT_HOOK becomes the event's `git_hook`, which tells the two hooks apart."""
    env = dict(os.environ)
    env["HOGLI_GIT_HOOK"] = hook
    env.pop("POSTHOG_TELEMETRY_OPT_OUT", None)
    if telemetry_opt_out:
        env["POSTHOG_TELEMETRY_OPT_OUT"] = telemetry_opt_out
    # The child has no terminal, so it reads the human verdict from HOGLI_ACTOR, as a nested
    # hogli command does.
    if any(os.isatty(fd) for fd in (0, 1, 2)):
        env["HOGLI_ACTOR"] = "human"
    return env


def start_sender(properties: dict[str, Any], hook: str, telemetry_opt_out: str) -> None:
    """The child pays for importing hogli and for the network, so the hook returns as soon as the
    child has its input. The child's output goes to /dev/null, because a harness that reads the
    hook's output waits for every process that holds the pipe open."""
    payload = json.dumps(properties).encode()
    if len(payload) > MAX_PAYLOAD_BYTES:
        return
    stderr = None if os.environ.get("HOGLI_DEBUG") == "1" else subprocess.DEVNULL
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), SEND_TELEMETRY_FLAG],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=stderr,
        env=sender_env(hook, telemetry_opt_out),
        cwd=REPO_ROOT,
        start_new_session=True,
    )
    assert child.stdin is not None
    child.stdin.write(payload)
    child.stdin.close()


def write_key_file(path: Path, replace: bool) -> None:
    """Writes the key to a temporary file first and then links or moves it into place, so the key
    file never exists without its full content, even when the sender is killed half way or another
    worktree's sender writes at the same time. mkstemp creates a new file under a random name, so
    a link planted at a guessable name cannot make the write land on another file."""
    descriptor, name = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    temporary = Path(name)
    with os.fdopen(descriptor, "wb") as file:
        file.write(secrets.token_hex(32).encode())
    try:
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        pass
    finally:
        temporary.unlink(missing_ok=True)


def telemetry_key() -> bytes:
    """A random secret in the clone's common git directory, shared by its worktrees and never
    sent. Without it, a reader of the telemetry could hash a guessed path or branch name and
    match the result against the event. A damaged key file is replaced, because a short key makes
    the hashes guessable again."""
    path = Path(git_text("rev-parse", "--path-format=absolute", "--git-common-dir")) / TELEMETRY_KEY_FILE
    if not path.exists():
        write_key_file(path, replace=False)
    key = path.read_bytes()
    if len(key) == TELEMETRY_KEY_LENGTH:
        return key
    write_key_file(path, replace=True)
    return path.read_bytes()


def keyed(key: bytes, text: str, length: int) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:length]


def worktree_branch_key(key: bytes, branch: str | None) -> str:
    """Groups the runs of one worktree and branch, because one person can run several agents in
    parallel under one anonymous id. A push names its branch, which need not be the checked-out one."""
    if branch is None:
        branch = git_text("branch", "--show-current")
    return keyed(key, f"{git_text('rev-parse', '--show-toplevel')}\0{branch}", 16)


def pushed_branch(ref: str) -> str:
    """The local branch a pushed ref line names. A source that is no branch, such as a commit or a
    reflog entry, groups with the runs on a detached HEAD, where `git branch --show-current` is
    empty too."""
    if ref == "HEAD":
        return git_text("branch", "--show-current")
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/")
    return ""


def installed_version(package: str) -> str | None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(package)
    except PackageNotFoundError:
        return None


def event_properties(properties: dict[str, Any]) -> dict[str, Any]:
    sys.path.insert(0, str(REPO_ROOT / "tools" / "hogli-commands"))
    from hogli_commands.telemetry_props import invocation_identity_properties

    key = telemetry_key()
    properties = dict(properties)
    branch = properties.pop(PUSHED_BRANCH, None)
    return {
        **properties,
        "fingerprints": [keyed(key, value, 12) for value in properties.get("fingerprints", [])],
        "hoglint_version": installed_version("hoglint"),
        "worktree_branch_key": worktree_branch_key(key, branch),
        "os": platform.system(),
        **invocation_identity_properties(),
    }


def send_telemetry() -> int:
    """The detached child: send the event from stdin through hogli's telemetry client, under the
    same rules as every hogli event. A hook's last-resort `python3` may not have hogli, and then
    nothing is sent."""
    try:
        properties = json.load(sys.stdin)
        sys.path.insert(0, str(REPO_ROOT / "tools" / "hogli-commands"))
        from hogli import telemetry

        if not telemetry.is_active():
            return 0
        telemetry.track(TELEMETRY_EVENT, event_properties(properties))
        telemetry.flush(timeout=10)
    except Exception as error:
        if os.environ.get("HOGLI_DEBUG") == "1":
            print(f"hoglint_run telemetry failed: {error}", file=sys.stderr)
    return 0


def print_event(properties: dict[str, Any], hook: str) -> None:
    os.environ["HOGLI_GIT_HOOK"] = hook
    try:
        event = event_properties(properties)
    except Exception as error:
        print(
            f"hoglint_run dry run: hogli is not importable ({error}), so the sender's properties are missing",
            file=sys.stderr,
        )
        event = properties
    print(f"hoglint_run dry run, not sent: {json.dumps(event, sort_keys=True)}", file=sys.stderr)


def report_run(args: argparse.Namespace) -> None:
    properties = run_properties(args)
    if args.ref is not None:
        properties[PUSHED_BRANCH] = pushed_branch(args.ref)
    if os.environ.get(DRY_RUN_ENV) == "1":
        print_event(properties, args.hook)
        return
    start_sender(properties, args.hook, args.telemetry_opt_out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, nargs="?", help="the file hoglint's --json-out wrote")
    parser.add_argument("--hook", choices=["pre-commit", "pre-push"], default="pre-commit")
    parser.add_argument("--status", type=int, default=0, help="hoglint's exit code")
    parser.add_argument("--base", help="pre-push: the merge base hoglint compared against")
    parser.add_argument("--head", help="pre-push: the pushed commit")
    parser.add_argument("--ref", help="pre-push: the local ref or source the push names")
    parser.add_argument("--started-ns", help="the time the hook started hoglint, from time.time_ns()")
    parser.add_argument("--warm-outcome", help="pre-push: the outcome file of the merge base's background warm")
    parser.add_argument("--warm-waited-s", help="pre-push: the seconds the push waited for a running warm")
    parser.add_argument(
        "--could-not-run",
        choices=["not_installed", "version_mismatch", "no_pin", "no_merge_base", "timeout"],
        help="why the hook never started hoglint",
    )
    parser.add_argument("--pinned", help="the hoglint version the commit pins in uv.lock")
    parser.add_argument("--found", help="the version of the installed hoglint that is not the pinned one")
    parser.add_argument(
        "--telemetry-opt-out",
        default="",
        help="the developer's POSTHOG_TELEMETRY_OPT_OUT, before the hook sets its own",
    )
    parser.add_argument(SEND_TELEMETRY_FLAG, action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.send_telemetry:
        return send_telemetry()
    try:
        report_run(args)
    except Exception as error:
        if os.environ.get("HOGLI_DEBUG") == "1":
            print(f"hoglint_run telemetry failed: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
