# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Records a past Backend CI run on Depot as a replay case.

For each run it reads what turbo-discover.js printed (`Result: {...}`), the selector artifact, the sharding snapshot,
the jobs the run started, and the PR's labels at the time. It then checks out the run's merge commit and runs
turbo-discover.js from that revision on the recorded inputs. When the output equals the recorded matrix,
django_shards, run_legacy and selection, the case is `original`; otherwise it is `rebuilt` and lists the fields
that differ.

Recording runs the revision's code as the operator, so it records only reviewed revisions: those on the first-parent
line of PostHog/posthog's master, which the recorder fetches from the canonical URL into refs/postmono-record/master
before each check. A remote named origin can be a fork, so its master proves no review. A commit that reached master
only through a merge's second parent does not count. A run of any other revision, such as a PR's merge commit, is
refused before the recorder checks it out. Read that revision's diff against its merge-base with master, then pass
--trust-revision with its full SHA to record it.

The revision's code runs with only the variables in PASSED_VARIABLES of the operator's environment. That keeps tokens
held in environment variables, such as GITHUB_TOKEN, away from it, and nothing more. The code still runs as the
operator with HOME set, so it can read the operator's files: gh's stored token, git credentials, ssh keys, and the
socket of a running ssh agent. Trusting a revision trusts its code with the operator's account.

The old side of the case is what the run started, job guards included: the product matrix when its jobs ran, and
each Django variant that had a job. The new side's evidence comes from the same revision: Hoglint's answer as
turbo-discover.js reads it, the selector artifact in PostMono's selector format, and the schema reach.

Needs the `depot` and `gh` CLIs, node, uv, and a turbo binary. The checkout is a detached worktree in --workdir.
Recorded cases are kept outside the repo; replay.py reads them with a second --cases.

    uv run --no-project tools/postmono-replay/record.py --workdir ~/.cache/postmono-record \\
        --out <recorded runs> [--trust-revision <sha> ...] <depot-run-id> [...]
"""

import os
import re
import sys
import json
import stat
import shutil
import zipfile
import argparse
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from case_paths import is_plain_name, replace_file

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "PostHog/posthog"
# Reviewed revisions are the first parents of this repository's master, whatever the checkout's remotes point at.
UPSTREAM_URL = f"https://github.com/{REPO}.git"
WORKFLOW = "ci-backend.yml"
DISCOVER = "turbo-discover.js"
SELF_CHECK_FIELDS = ("matrix", "run_legacy", "run_legacy_reason", "django_shards", "selection")
DURATION_FILES = (".test_durations", ".test_durations.core", ".test_durations.temporal", "events-schema-prune.json")
# The files the recorder reads from each artifact. An archive with any other member is refused.
ARTIFACT_MEMBERS = {"select-tests-output": ("selection.json",), "test-durations-plan": DURATION_FILES}
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024
FULL_SHA = re.compile(r"[0-9a-f]{40}")
# A ref that only this tool writes. A short name such as origin/master can resolve to a tag or a local branch of the
# same name, which any fetch from a fork remote can bring in.
MASTER_REF = "refs/postmono-record/master"
# The repo sets core.hooksPath to the relative .husky, which git reads from the worktree it runs in. With hooks on, a
# git command in the checkout would run the revision's hooks. A replace ref could make a reviewed SHA stand for other
# content, so git reads no replace refs.
GIT = ("git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null")
# A file in the private git directory of each worktree the tools add. Only a worktree that carries it is reset or
# cleaned, so a linked worktree that someone else added at the same path keeps its changes.
SCRATCH_MARK = "postmono-scratch"
# The only variables of the operator's environment that code from the checkout gets, so that it cannot read tokens
# held in environment variables. It still runs as the operator, so files under HOME stay readable to it. LC_*
# variables pass too.
PASSED_VARIABLES = ("PATH", "HOME", "LANG", "TMPDIR")
SCHEMA_TRIGGERS = ("frontend/src/queries/schema.json", "posthog/schema.py", "posthog/schema_enums.py")
LINKS_READER = REPO_ROOT / ".github" / "scripts" / "postmono_links.py"
# The directories whose tracked symlinks turbo-discover.js follows (linksToChangedFiles).
LINKED_DIRECTORIES = ("products/",)
PRODUCT_PACKAGE_PREFIX = "@posthog/products-"
DJANGO_VARIANT_FILES = {
    "core": "core_files",
    "temporal": "temporal_files",
    "poe": "poe_files",
    "compat": "compat_files",
}

# Runs the real uv, then keeps hoglint's --out answer, and the --map answer of a revision that still asks for one,
# which turbo-discover.js deletes with its temp dir.
UV_SHIM = """#!/bin/bash
"{uv}" "$@"
status=$?
prev=""
for arg in "$@"; do
  [[ "$prev" == "--out" ]] && cp "$arg" "$RECORD_CAPTURE_DIR/watched.json"
  [[ "$prev" == "--map" ]] && cp "$arg" "$RECORD_CAPTURE_DIR/map.json"
  prev="$arg"
done
exit $status
"""

# Pins "now" to the run's start, so date-bound rules such as quarantine expiry read as they did in CI.
FIXED_DATE = """
const fixed = Date.parse(process.env.RECORD_NOW)
const RealDate = Date
global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [fixed])) }
    static now() { return fixed }
}
"""

# Reads Hoglint's watched sets and product graph with the revision's own turbo-discover.js code. A revision that reads
# format 2 takes both from the answer. An older one closes the watched sets and builds the graph from the import map.
# A graph the revision cannot read widens its cascade, so the evidence is incomplete then.
GRAPH_SCRIPT = """
const fs = require('fs')
const path = require('path')
const discover = require(path.resolve('.github/scripts/turbo-discover.js'))
const [watchedFile, mapFile] = process.argv.slice(1)
const text = fs.readFileSync(watchedFile, 'utf-8')
let graph
let watched
if (discover.closeWatchedSets) {
    const fileMap = JSON.parse(fs.readFileSync(mapFile, 'utf-8'))
    watched = discover.closeWatchedSets(discover.parseWatchedAnswer(text), fileMap)
    graph = discover.productGraphFromImportMap(fileMap)
} else {
    ({ graph, watched } = discover.parseWatchedAnswer(text))
}
process.stdout.write(JSON.stringify({
    status: graph === null ? 'unavailable' : watched.status,
    isolated: [...watched.isolated],
    watched: Object.fromEntries([...watched.watched].map(([unit, files]) => [unit, [...files]])),
    imports: graph === null ? {} : Object.fromEntries(graph),
}))
"""

SCHEMA_SCRIPT = """
const path = require('path')
const { analyzeSchemaImpact } = require(path.resolve('.github/scripts/schema-impact.js'))
process.stdout.write(JSON.stringify(analyzeSchemaImpact({ scmBase: process.argv[1] })))
"""


def run(command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:4])} failed: {result.stderr.strip()[:500]}")
    return result.stdout


def run_z(command: list[str], cwd: Path) -> list[str]:
    """The NUL-separated fields a `-z` command prints. Text mode would turn a carriage return in a path into a line
    feed, so the output is read as bytes."""
    result = subprocess.run(command, cwd=cwd, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:4])} failed: {result.stderr.decode(errors='replace').strip()[:500]}")
    return [field for field in result.stdout.decode().split("\0") if field]


class RecordError(Exception):
    pass


def parse_json(text: str, source: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise RecordError(f"{source} is not JSON: {error}") from error


def checkout_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key in PASSED_VARIABLES or key.startswith("LC_")}


def pull_request_number(telemetry: dict[str, Any]) -> int | None:
    """The PR number the discover log names. The log is output of the revision's own code, so its value is checked."""
    number = telemetry.get("pr_number")
    if number is None:
        return None
    if type(number) is not int:
        raise RecordError(f"the discover log names {number!r} as the PR number, which is not a number")
    return number


def _unpack_checked_artifact(archive: Path, target: Path, allowed: tuple[str, ...]) -> None:
    """Checks every member before it writes any, so a refused archive writes nothing.

    The allowed names are plain file names, so no member can write outside the target.
    """
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        names = [member.filename for member in members]
        unexpected = sorted(set(names) - set(allowed))
        if unexpected:
            raise RecordError(f"{archive.name} holds {', '.join(unexpected)}, which the recorder does not read")
        if len(set(names)) != len(names):
            raise RecordError(f"{archive.name} holds a member twice")
        for member in members:
            # Zips from tools that record no file mode carry 0 here.
            if stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
                raise RecordError(f"the member {member.filename} of {archive.name} is not a regular file")
            if member.file_size > MAX_MEMBER_BYTES:
                raise RecordError(f"the member {member.filename} of {archive.name} is over {MAX_MEMBER_BYTES} bytes")
        if sum(member.file_size for member in members) > MAX_ARTIFACT_BYTES:
            raise RecordError(f"{archive.name} unpacks to more than {MAX_ARTIFACT_BYTES} bytes")
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        for member in members:
            # zipfile reads no more than the member's declared size and then checks its CRC, so a member cannot
            # write past the caps checked above.
            with bundle.open(member) as source, (target / member.filename).open("xb") as written:
                shutil.copyfileobj(source, written)


def unpack_artifact(archive: Path, target: Path, allowed: tuple[str, ...]) -> None:
    try:
        _unpack_checked_artifact(archive, target, allowed)
    except zipfile.BadZipFile as error:
        # A member that fails its CRC check raises after the members before it are written.
        shutil.rmtree(target, ignore_errors=True)
        raise RecordError(f"{archive.name} is not a readable zip archive: {error}") from error


@dataclass(frozen=True)
class Job:
    job_id: str
    key: str
    name: str
    status: str

    def started(self) -> bool:
        return self.status not in ("skipped", "queued")


class DepotRun:
    """One Depot CI run of the backend workflow: its jobs, the discover job's log and its artifacts."""

    def __init__(self, run_id: str, created_at: str, sha: str, jobs: list[Job]) -> None:
        self.run_id = run_id
        self.created_at = created_at
        self.sha = sha
        self.jobs = jobs

    @classmethod
    def fetch(cls, run_id: str) -> "DepotRun":
        status = parse_json(run(["depot", "ci", "status", run_id, "-o", "json"]), f"Depot's status of run {run_id}")
        for workflow in status.get("workflows", []):
            if workflow.get("workflow_path") != WORKFLOW:
                continue
            jobs = [
                Job(job["job_id"], job["job_key"], job.get("job_display_name", ""), job["status"])
                for job in workflow["jobs"]
            ]
            shown = parse_json(
                run(["depot", "ci", "run", "show", run_id, "-o", "json"]), f"Depot's record of run {run_id}"
            )
            # For a pull request run, `sha` is the merge commit the run tested and `head_sha` is the PR's head.
            sha = shown.get("sha")
            # The SHA goes into git commands as an argument, so a value such as `--upload-pack=...` must not pass.
            if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
                raise RecordError(f"Depot's record of run {run_id} names {sha!r}, which is not a full commit SHA")
            return cls(run_id, shown.get("created_at", ""), sha, jobs)
        raise RecordError(f"run {run_id} has no {WORKFLOW} workflow")

    def job(self, key: str) -> Job:
        for job in self.jobs:
            if job.key == f"{WORKFLOW}:{key}":
                return job
        raise RecordError(f"run {self.run_id} has no {key} job")

    def jobs_named(self, prefix: str) -> list[Job]:
        return [job for job in self.jobs if job.key.startswith(f"{WORKFLOW}:{prefix}")]

    def log(self, key: str) -> str:
        return run(["depot", "ci", "logs", self.job(key).job_id])

    def download(self, name: str, directory: Path) -> Path | None:
        listing = parse_json(
            run(["depot", "ci", "artifacts", "list", self.run_id, "-o", "json"]),
            f"Depot's artifacts of run {self.run_id}",
        )
        found = [item for item in listing.get("artifacts", []) if item["name"] == name]
        if not found:
            return None
        newest = max(found, key=lambda item: item["attempt"])
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / f"{name}.zip"
        archive.unlink(missing_ok=True)
        run(["depot", "ci", "artifacts", "download", newest["artifact_id"], "--output-file", str(archive)])
        unpack_artifact(archive, directory / name, ARTIFACT_MEMBERS[name])
        return directory / name


class DiscoverLog:
    """What the discover job printed: the result JSON on stdout and its decisions on stderr."""

    def __init__(self, text: str) -> None:
        self.text = text
        results = [line[len("Result: ") :] for line in text.splitlines() if line.startswith("Result: ")]
        if not results:
            raise RecordError("the discover log has no Result line")
        result = parse_json(results[-1], "the discover log's Result line")
        # The log is output of the revision's own code, so its shape is checked before any field is read.
        if not isinstance(result, dict):
            raise RecordError("the discover log's Result line is not a JSON object")
        for key, kind in (("telemetry", dict), ("matrix", list), ("selection", dict)):
            if not isinstance(result.get(key), kind):
                raise RecordError(f"the discover log's Result line has no {key} {kind.__name__}")
        for key in ("sha", "event_type"):
            if not isinstance(result["telemetry"].get(key), str):
                raise RecordError(f"the discover log's telemetry has no {key} string")
        self.result: dict[str, Any] = result
        self.telemetry: dict[str, Any] = result["telemetry"]

    def dropped(self, label: str) -> list[str]:
        """The names a `<label>: a,b — dropped N product(s)` line lists."""
        match = re.search(rf"^{re.escape(label)}: (\S+) — dropped", self.text, re.MULTILINE)
        return match.group(1).split(",") if match else []


class ChangesLog:
    """The paths filters of the `changes` job, which set LEGACY_CHANGED and SCHEMA_CHANGED for turbo-discover.js."""

    def __init__(self, text: str) -> None:
        self.filters = dict(re.findall(r"Filter (\w+) = (true|false)", text))

    def flag(self, name: str) -> bool:
        if name not in self.filters:
            raise RecordError(f"the changes log does not show the {name} filter")
        return self.filters[name] == "true"


class PullRequestLabels:
    def at(self, number: int, when: str) -> list[str]:
        """The labels the PR carried at `when`, replayed from its timeline."""
        pages = run(["gh", "api", "--paginate", "--slurp", f"repos/{REPO}/issues/{number}/timeline"])
        labels: set[str] = set()
        for page in parse_json(pages, f"the timeline of PR #{number}"):
            for event in page:
                if event.get("created_at", "") > when or event.get("event") not in ("labeled", "unlabeled"):
                    continue
                name = event["label"]["name"]
                if event["event"] == "labeled":
                    labels.add(name)
                else:
                    labels.discard(name)
        return sorted(labels)


class Checkout:
    """A detached worktree of this repo at the run's merge commit, reused across runs."""

    def __init__(self, workdir: Path, repo_root: Path = REPO_ROOT, upstream_url: str = UPSTREAM_URL) -> None:
        self.path = workdir / "wt"
        self.repo_root = repo_root
        self.upstream_url = upstream_url

    def is_on_master(self, sha: str) -> bool:
        """Whether the revision is on master's first-parent line, the commits that landed on master one by one."""
        run([*GIT, "fetch", "--no-tags", self.upstream_url, f"+refs/heads/master:{MASTER_REF}"], cwd=self.repo_root)
        first_parents = run([*GIT, "rev-list", "--first-parent", MASTER_REF, "--"], cwd=self.repo_root)
        return sha in first_parents.split()

    def _git_dirs(self, directory: Path) -> list[Path] | None:
        """The top level, git directory and common git directory of `directory`, or None outside a repo."""
        command = [*GIT, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"]
        shown = subprocess.run(command, cwd=directory, capture_output=True, text=True)
        if shown.returncode != 0:
            return None
        return [Path(line).resolve() for line in shown.stdout.splitlines()]

    def _add_worktree(self, sha: str) -> None:
        run([*GIT, "worktree", "add", "--detach", str(self.path), sha], cwd=self.repo_root)
        git_dir = run([*GIT, "rev-parse", "--path-format=absolute", "--git-dir"], cwd=self.path).strip()
        (Path(git_dir) / SCRATCH_MARK).write_text("added by tools/postmono-replay\n")

    def _refuse_foreign_worktree(self) -> None:
        """Refuses a path that is not a linked worktree that the tools added to repo_root, with its top level at this
        path.

        The forced checkout and clean that follow would otherwise run on another checkout: an enclosing repo, a
        separate clone placed at this path, the main worktree of repo_root, a linked worktree that someone else added,
        or a symlink to any of them.
        """
        shown = self._git_dirs(self.path)
        source = self._git_dirs(self.repo_root)
        ours = (
            not self.path.is_symlink()
            and shown is not None
            and source is not None
            and shown[0] == self.path.resolve()
            and shown[2] == source[2]
            and shown[1] != shown[2]
            and (shown[1] / SCRATCH_MARK).is_file()
        )
        if not ours:
            raise RecordError(
                f"{self.path} is not a worktree this tool added to {self.repo_root}, so it is not reused. "
                "Remove it with `git worktree remove`, or pick another --workdir"
            )

    def _remove_node_modules(self) -> None:
        """Removes a node_modules that the revision commits, as a directory or as a symlink.

        turbo-discover.js runs ./node_modules/.bin/turbo when the tree holds one. CI runs the turbo on PATH, as the
        reproduction does without this directory. Any failure stops the run, so a turbo the revision brings never runs.
        """
        node_modules = self.path / "node_modules"
        if node_modules.is_symlink():
            node_modules.unlink()
        elif node_modules.exists():
            shutil.rmtree(node_modules)

    def at(self, sha: str) -> None:
        # Fetching by SHA without --depth: a depth would mark the shared object store shallow for every worktree.
        run([*GIT, "fetch", "--no-tags", "origin", sha], cwd=self.repo_root)
        if not self.path.exists():
            self._add_worktree(sha)
        else:
            self._refuse_foreign_worktree()
            run([*GIT, "checkout", "--force", "--detach", sha], cwd=self.path)
        # An earlier run leaves untracked and ignored files behind, such as a .venv that uv runs or a node_modules.
        run([*GIT, "clean", "-ffdx"], cwd=self.path)
        self._remove_node_modules()
        for name in DURATION_FILES:
            path = self.path / name
            if path.is_dir() and not path.is_symlink():
                raise RecordError(f"the revision commits {name} as a directory, where the recorder writes a file")
            path.unlink(missing_ok=True)

    def diff(self, base: str, head: str) -> list[str]:
        fields = run_z([*GIT, "diff", "--name-status", "--no-renames", "-z", base, head], cwd=self.path)
        return [f"{status}\t{file}" for status, file in zip(fields[0::2], fields[1::2])]

    def units(self) -> list[str]:
        output = run([*GIT, "ls-tree", "-d", "--name-only", "HEAD", "products/"], cwd=self.path)
        return sorted(Path(line).name for line in output.splitlines())

    def package_dirs(self) -> dict[str, str]:
        """Turbo's dashed product names, mapped to their directory under products/."""
        names: dict[str, str] = {}
        for manifest in sorted((self.path / "products").glob("*/package.json")):
            name = parse_json(manifest.read_text(), str(manifest.relative_to(self.path))).get("name", "")
            if name.startswith(PRODUCT_PACKAGE_PREFIX):
                names[name[len(PRODUCT_PACKAGE_PREFIX) :]] = manifest.parent.name
        return names


class RunFacts:
    """The run's inputs to turbo-discover.js and to the stage, as the run's records show them."""

    def __init__(self, depot: DepotRun, discover: DiscoverLog, changes: ChangesLog, labels: list[str]) -> None:
        telemetry = discover.telemetry
        # The log is the output of the PR's own turbo-discover.js, so only Depot's record names the commit to check out.
        if telemetry["sha"] != depot.sha:
            raise RecordError(f"the discover log names commit {telemetry['sha']}, but Depot's run tested {depot.sha}")
        self.event = telemetry["event_type"]
        self.sha = depot.sha
        self.branch = telemetry.get("branch") or ""
        self.pr = pull_request_number(telemetry)
        self.draft = bool(telemetry.get("pr_draft"))
        self.merge_queue = bool(telemetry.get("merge_queue"))
        self.labels = labels
        self.kill_switch = telemetry.get("skip_reason") == "disabled"
        self.full_pass = bool(telemetry.get("full_run_already_passed"))
        self.rearmed = bool(telemetry.get("rearmed_by_queue_kick"))
        self.legacy_changed = self.event != "pull_request" or changes.flag("legacy")
        self.schema_changed = self.event != "pull_request" or changes.flag("schema")
        self.skip_product_tests = discover.dropped("SKIP_PRODUCT_TESTS")
        self.quarantined = discover.dropped("Quarantined products (mode: skip)")
        self.created_at = depot.created_at
        self.run_id = depot.run_id

    def is_pull_request(self) -> bool:
        return self.event == "pull_request"

    def base(self) -> str:
        return f"{self.sha}^1" if self.is_pull_request() else ""

    def selection_applies(self) -> bool:
        return self.is_pull_request() and not self.merge_queue and "run-ci-backend" not in self.labels

    def stage(self) -> str:
        if not self.is_pull_request():
            return "master"
        if self.merge_queue:
            return "queue"
        if "run-ci-backend" in self.labels:
            return "forced"
        if self.draft:
            return "draft"
        if self.kill_switch:
            return "unnarrowed"
        if self.rearmed:
            return "recovery"
        return "ready"

    def stage_source(self) -> str:
        if self.merge_queue:
            return "trunk-merge"
        return self.event


@dataclass(frozen=True, kw_only=True, slots=True)
class HoglintAnswer:
    watched: Path
    imports: Path


class Reproduction:
    """Runs the revision's turbo-discover.js on the run's recorded inputs and keeps Hoglint's answer."""

    def __init__(self, workdir: Path, checkout: Checkout) -> None:
        self.workdir = workdir
        self.checkout = checkout
        self.capture = workdir / "capture"
        self.shims = workdir / "shims"

    def _prepare(self) -> None:
        shutil.rmtree(self.capture, ignore_errors=True)
        self.capture.mkdir(parents=True)
        self.shims.mkdir(parents=True, exist_ok=True)
        uv = shutil.which("uv", path=os.environ["PATH"].replace(f"{self.shims}:", ""))
        if uv is None:
            raise RecordError("uv is not on PATH")
        shim = self.shims / "uv"
        shim.write_text(UV_SHIM.format(uv=uv))
        shim.chmod(0o755)
        (self.workdir / "fixed-date.js").write_text(FIXED_DATE)

    def environment(self, facts: RunFacts, selection: Path | None) -> dict[str, str]:
        self.capture.mkdir(parents=True, exist_ok=True)
        event_file = self.capture / "event.json"
        event_file.write_text(
            json.dumps({"pull_request": {"number": facts.pr, "draft": facts.draft}} if facts.pr else {})
        )
        env = checkout_env()
        env.update(
            {
                "PATH": f"{self.shims}:{env['PATH']}",
                "RECORD_CAPTURE_DIR": str(self.capture),
                "RECORD_NOW": facts.created_at,
                "GITHUB_EVENT_NAME": facts.event,
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_HEAD_REF": facts.branch if facts.is_pull_request() else "",
                "GITHUB_REF_NAME": facts.branch,
                "GITHUB_SHA": facts.sha,
                "GITHUB_RUN_ID": "",
                "SELECTION_APPLIES": str(facts.selection_applies()).lower(),
                "TURBO_SCM_BASE": facts.base(),
                "TURBO_SCM_HEAD": facts.sha if facts.is_pull_request() else "",
                "LEGACY_CHANGED": str(facts.legacy_changed).lower(),
                "SCHEMA_CHANGED": str(facts.schema_changed).lower(),
                "SELECTION_JSON": str(selection) if selection else "",
                "SELECTION_DISABLED": str(facts.kill_switch).lower(),
                "PR_DRAFT": str(facts.draft).lower() if facts.is_pull_request() else "",
                "FULL_RUN_ALREADY_PASSED": str(facts.full_pass).lower(),
                "QUEUE_KICK_REARMED": str(facts.rearmed).lower(),
                "RUN_NEW_EVENTS_SCHEMA": str("test-new-events-schema" in facts.labels).lower(),
                "SKIP_PRODUCT_TESTS": ",".join(facts.skip_product_tests),
            }
        )
        return env

    def run(self, facts: RunFacts, selection: Path | None, durations: Path | None) -> dict[str, Any]:
        self._prepare()
        if durations is not None:
            for name in DURATION_FILES:
                if (durations / name).exists():
                    shutil.copy(durations / name, self.checkout.path / name)
        command = ["nice", "-n", "10", "node", "-r", str(self.workdir / "fixed-date.js"), f".github/scripts/{DISCOVER}"]
        output = run(command, cwd=self.checkout.path, env=self.environment(facts, selection))
        return parse_json(output, f"the output of the revision's {DISCOVER}")

    def hoglint_answer(self) -> HoglintAnswer:
        """Hoglint's answer from the reproduction, or from a run of its own when turbo-discover.js needed none."""
        watched, imports = self.capture / "watched.json", self.capture / "map.json"
        # A revision with hoglint-evidence.js reads format 2, which carries the closure and the product graph, so it
        # asks Hoglint for no import map.
        reads_format_2 = (self.checkout.path / ".github/scripts/hoglint-evidence.js").exists()
        if watched.exists() and (imports.exists() or reads_format_2):
            return HoglintAnswer(watched=watched, imports=imports)
        if not (self.checkout.path / ".github/scripts/hoglint_run.py").exists():
            raise RecordError("the revision predates hoglint_run.py, so it has no Hoglint answer to record")
        command = ["uv", "run", "--no-project", ".github/scripts/hoglint_run.py", "watched", "--level", "isolated"]
        run([*command, "--out", str(watched), "--map", str(imports)], cwd=self.checkout.path, env=checkout_env())
        return HoglintAnswer(watched=watched, imports=imports)


def touches(file: str, target: str) -> bool:
    return file == target or file.startswith(f"{target}/") or target.startswith(f"{file}/")


def trim_links(evidence: dict[str, Any], changed: list[str]) -> dict[str, Any]:
    """Keeps the pairs that can reach a changed path, by the rule PostMono applies to them, so a case stays small."""
    pairs = [pair for pair in evidence["links"] if any(touches(file, pair["target"]) for file in changed)]
    return {**evidence, "links": pairs}


def linked_paths(evidence: dict[str, Any], changed: list[str]) -> set[str]:
    """The paths at the links where PostMono places the changed paths: the link plus the part under its target."""
    paths: set[str] = set()
    for pair in evidence["links"]:
        link, target = pair["link"], pair["target"]
        for file in changed:
            if file.startswith(f"{target}/"):
                paths.add(link + file[len(target) :])
            elif touches(file, target):
                paths.add(link)
    return paths


class EvidenceBuilder:
    """Writes the run's evidence in PostMono's formats, trimmed to what the diff can touch."""

    def __init__(self, checkout: Checkout, package_dirs: dict[str, str]) -> None:
        self.checkout = checkout
        self.package_dirs = package_dirs

    def unit_name(self, product: str) -> str:
        return self.package_dirs.get(product, product.replace("-", "_"))

    def graph(self, watched_file: Path, map_file: Path, changed: list[str], links: dict[str, Any]) -> dict[str, Any]:
        """The graph evidence, with each watched list trimmed to the changed paths and the paths at links they reach.

        A watched path at a link makes a change to the link's target a contract change, so the trim keeps it.
        """
        kept = set(changed) | linked_paths(links, changed)
        command = ["node", "-e", GRAPH_SCRIPT, str(watched_file), str(map_file)]
        output = run(command, cwd=self.checkout.path, env=checkout_env())
        answer = parse_json(output, "the revision's graph of Hoglint's answer")
        isolated = set(answer["isolated"])
        units = {
            unit: {"isolated": unit in isolated, "watched": sorted(set(files) & kept)}
            for unit, files in sorted(answer["watched"].items())
        }
        return {
            "format": 1,
            "complete": answer["status"] == "ok",
            "covers": ["**/*.py"],
            "units": units,
            "imports": {unit: deps for unit, deps in sorted(answer["imports"].items()) if deps},
        }

    def selector(
        self, selection: dict[str, Any] | None, changed: list[str], kill_switch: bool = False
    ) -> dict[str, Any] | None:
        """The selector artifact as the snob wrapper will write it. None when the selector did not run."""
        if kill_switch:
            return {"format": 1, "status": "disabled", "reason": "kill switch"}
        if selection is None:
            return None
        # turbo-discover.js runs the selector on a diff with no Python file too, and reads its answer there as it does
        # anywhere else. PostMono reads not_run as a trusted empty answer that sees every cascade, so the wrapper writes
        # it only when the selector gave exactly that. Missing durations keep any diff full even after a full pass, so
        # they write failed first. On a diff with no Python file, a failed Snob run writes failed too, since it keeps a
        # product cascade full after a full pass. A full-run request is an answer that turbo-discover.js waives after a
        # full pass, so it stays an ok artifact with its full_run reasons. The selector can name tests without a
        # Python file in the diff, such as the sibling test of a changed snapshot, and that answer stays ok too.
        if not float(selection.get("durations", {}).get("total_seconds") or 0) > 0:
            return {"format": 1, "status": "failed", "reason": "no test durations"}
        sees_cascades = selection.get("snob", {}).get("status") == "ok"
        full_run = sorted(selection.get("ast", {}).get("full_run_reasons", []))
        combined = selection.get("combined", {})
        segments = combined.get("segments", {})
        names_tests = any(segments.values()) or bool(combined.get("products"))
        if not any(file.endswith(".py") for file in changed):
            if not sees_cascades:
                return {"format": 1, "status": "failed", "reason": "Snob failed"}
            if not full_run and not names_tests:
                return {"format": 1, "status": "not_run", "reason": "no Python file in the diff"}
        return {
            "format": 1,
            "status": "ok",
            "reason": "",
            "full_run": full_run,
            "sees_cascades": sees_cascades,
            "subset": {variant: sorted(segments[variant]) for variant in DJANGO_VARIANT_FILES if segments.get(variant)},
            "units": sorted(combined.get("products", [])),
        }

    def links(self, changed: list[str]) -> dict[str, Any]:
        """The links evidence of the checkout, trimmed to the pairs whose target a changed path touches."""
        out = self.checkout.path.parent / "links.json"
        command = ["uv", "run", "--no-project", str(LINKS_READER), "--root", str(self.checkout.path), "--out", str(out)]
        arguments = [*command, *(f"--under={directory}" for directory in LINKED_DIRECTORIES)]
        # The reader is this repo's own script. `uv run` reads .python-version and .venv from its working directory,
        # so it starts here and not in the checkout.
        run(arguments, cwd=REPO_ROOT, env=checkout_env())
        return trim_links(parse_json(out.read_text(), "the links reader's output"), changed)

    def schema_reach(self, base: str) -> dict[str, Any]:
        output = run(["node", "-e", SCHEMA_SCRIPT, base], cwd=self.checkout.path, env=checkout_env())
        impact = parse_json(output, "the revision's schema impact")
        if impact["kind"] == "fallback":
            return {"format": 1, "complete": False, "targets": []}
        products = [*impact.get("affectedProducts", []), *impact.get("wildcardProducts", [])]
        return {"format": 1, "complete": True, "targets": sorted({"django", *map(self.unit_name, products)})}


class OldSide:
    """What the run started: the product matrix when its jobs ran, and each Django variant that had a job."""

    def __init__(self, depot: DepotRun, result: dict[str, Any], package_dirs: dict[str, str]) -> None:
        self.depot = depot
        self.result = result
        self.package_dirs = package_dirs

    def units(self) -> list[str]:
        if not any(job.started() for job in self.depot.jobs_named("turbo-tests:")):
            return []
        products = set()
        for entry in self.result["matrix"]:
            for leg in entry.get("legs", [entry]):
                products.update(
                    re.findall(rf"--filter={re.escape(PRODUCT_PACKAGE_PREFIX)}(\S+)", leg.get("filters", ""))
                )
        return sorted(self.package_dirs.get(product, product.replace("-", "_")) for product in products)

    def variant_of(self, job_name: str) -> str | None:
        """The PostMono variant a Django job runs. The events_json rows belong to the scheduler, not to a variant."""
        if "json-targets" in job_name:
            return None
        if job_name.startswith("Django tests – Temporal"):
            return "temporal"
        if " compat " in job_name:
            return "compat"
        # The job name says "persons-on-events off" for the legacy-mode leg, which is the poe variant.
        if "persons-on-events off" in job_name:
            return "poe"
        return "core"

    def django(self) -> dict[str, Any]:
        selection = self.result["selection"]
        variants: dict[str, Any] = {}
        for job in self.depot.jobs_named("django:"):
            variant = self.variant_of(job.name)
            if variant is None or not job.started():
                continue
            if selection.get("mode") == "selected":
                variants[variant] = sorted(selection.get(DJANGO_VARIANT_FILES[variant], "").split())
            else:
                variants[variant] = "full"
        return variants

    def as_case(self) -> dict[str, Any]:
        old: dict[str, Any] = {"units": self.units()}
        django = self.django()
        if django:
            old["suites"] = {"django": django}
        return old


def refuse_untrusted_revision(checkout: Checkout, sha: str, trusted_revisions: list[str]) -> None:
    if sha in trusted_revisions:
        return
    if checkout.is_on_master(sha):
        return
    raise RecordError(
        f"revision {sha} is not on the first-parent line of {MASTER_REF}, {REPO}'s master as just fetched, and "
        f"the tool runs its code as you. Read its diff with `git fetch origin {sha} && "
        f"git diff $(git merge-base {MASTER_REF} {sha}) {sha}`, then pass --trust-revision {sha} to record it"
    )


class Recorder:
    def __init__(
        self,
        workdir: Path,
        out: Path,
        trusted_revisions: list[str],
        repo_root: Path = REPO_ROOT,
        upstream_url: str = UPSTREAM_URL,
    ) -> None:
        self.workdir = workdir
        self.out = out
        self.trusted_revisions = trusted_revisions
        self.checkout = Checkout(workdir, repo_root, upstream_url)
        self.reproduction = Reproduction(workdir, self.checkout)

    def record(self, run_id: str) -> Path:
        depot = DepotRun.fetch(run_id)
        discover = DiscoverLog(depot.log("turbo-discover"))
        changes = ChangesLog(depot.log("changes"))
        pr = pull_request_number(discover.telemetry)
        refuse_untrusted_revision(self.checkout, depot.sha, self.trusted_revisions)
        self.checkout.at(depot.sha)

        labels = PullRequestLabels().at(pr, depot.created_at) if pr else []
        facts = RunFacts(depot, discover, changes, labels)
        artifacts = self.workdir / "artifacts" / run_id
        selection_dir = depot.download("select-tests-output", artifacts)
        durations = depot.download("test-durations-plan", artifacts)
        selection_file = selection_dir / "selection.json" if selection_dir else None
        if selection_file is not None and not selection_file.is_file():
            raise RecordError(f"the select-tests-output artifact of run {run_id} holds no selection.json")

        reproduced = self.reproduction.run(facts, selection_file, durations)
        differs = [field for field in SELF_CHECK_FIELDS if reproduced.get(field) != discover.result.get(field)]

        package_dirs = self.checkout.package_dirs()
        evidence = EvidenceBuilder(self.checkout, package_dirs)
        diff = self.checkout.diff(facts.base(), facts.sha) if facts.is_pull_request() else []
        changed = [line.split("\t", 1)[1] for line in diff]
        hoglint = self.reproduction.hoglint_answer()
        links = evidence.links(changed)
        files: dict[str, Any] = {
            "hoglint-evidence.json": evidence.graph(hoglint.watched, hoglint.imports, changed, links)
        }
        selection = parse_json(selection_file.read_text(), "selection.json") if selection_file else None
        selector = evidence.selector(selection, changed, kill_switch=facts.kill_switch)
        if selector is not None:
            files["selection.postmono.json"] = selector
        if any(file in SCHEMA_TRIGGERS for file in changed):
            files["schema-impact.json"] = evidence.schema_reach(facts.base())
        files["links.json"] = links

        skips = {evidence.unit_name(name): "SKIP_PRODUCT_TESTS" for name in facts.skip_product_tests}
        skips.update({evidence.unit_name(name): "quarantined" for name in facts.quarantined})
        stage = facts.stage()
        case = {
            "id": f"{stage}_pr{facts.pr}_{run_id}" if facts.pr else f"{stage}_{run_id}",
            "tier": "rebuilt" if differs else "original",
            "description": self._describe(stage, facts, discover.result),
            "source": {
                "depot_run": run_id,
                "created_at": depot.created_at,
                "merge_sha": facts.sha,
                "pull_request": facts.pr,
                "self_check": {"reproduced": not differs, "differs": differs},
            },
            "units": self.checkout.units(),
            "diff": diff,
            "facts": {
                "stage": stage,
                "full_pass": facts.full_pass,
                "skips": skips,
                "stage_source": facts.stage_source(),
                "recorded": {
                    "event": facts.event,
                    "head": facts.branch,
                    "draft": facts.draft,
                    "labels": facts.labels,
                    "kill_switch": facts.kill_switch,
                    "history": "full pass" if facts.full_pass else "no full pass",
                    "rearmed_by_queue_kick": facts.rearmed,
                },
            },
            "evidence": files,
            "old": {stage: OldSide(depot, discover.result, package_dirs).as_case()},
        }
        self.out.mkdir(parents=True, exist_ok=True)
        path = self.out / f"{case['id']}.json"
        replace_file(path, json.dumps(case, indent=4) + "\n")
        shutil.rmtree(artifacts, ignore_errors=True)
        return path

    def _describe(self, stage: str, facts: RunFacts, result: dict[str, Any]) -> str:
        mode = result["selection"].get("mode") or "no selection"
        reason = result.get("run_legacy_reason") or "no Django"
        subject = f"PR #{facts.pr}" if facts.pr else facts.event
        return f"Recorded {stage} run of {subject}: Django {reason}, selection mode {mode}."


def full_sha(value: str) -> str:
    """Refuses a short or upper-case SHA, which would never equal the full SHA that Depot names."""
    if not FULL_SHA.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a full lower-case commit SHA")
    return value


def plain_run_id(value: str) -> str:
    """Refuses a run id that is no plain name: the recorder names its download directory and its case file after it."""
    if not is_plain_name(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a plain run id")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=plain_run_id, help="Depot CI run ids of the backend workflow")
    parser.add_argument("--workdir", type=Path, required=True, help="holds the worktree, shims and downloads")
    parser.add_argument("--out", type=Path, required=True, help="the directory the case files go to")
    parser.add_argument(
        "--trust-revision",
        action="append",
        default=[],
        type=full_sha,
        metavar="SHA",
        help=f"record this revision although it is not on {REPO}'s master; read its diff first. Repeat for more",
    )
    args = parser.parse_args()
    recorder = Recorder(args.workdir.expanduser().resolve(), args.out, args.trust_revision)
    failed = False
    for run_id in args.runs:
        try:
            path = recorder.record(run_id)
        except (RecordError, RuntimeError) as error:
            failed = True
            sys.stderr.write(f"{run_id}: {error}\n")
            continue
        case = json.loads(path.read_text())
        sys.stdout.write(f"{run_id}: {case['tier']} -> {path}\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
