"""Keep the main checkout current while it sits on the default branch, for `hogli watch`.

Linked worktrees borrow the main checkout's node_modules and venv while their lockfiles match
(bin/helpers/worktree-borrow.sh). A main checkout that falls behind master stops matching new
worktrees, so each of them installs its own dependencies.

The refresh runs nothing from the fetched commits: no git hooks and no dependency install. It
stops before the first commit that changes a lockfile, so the checkout's code always matches the
dependencies it has installed. Crossing a lockfile change waits for the person's own pull and
`flox activate`.
"""

from __future__ import annotations

import os
import sys
import time
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from hogli import telemetry

from .telemetry_props import invocation_identity_properties

STAMP_PATH = Path.home() / ".config" / "posthog" / "main-checkout-refresh.stamp"
EVENT_STAMP_PATH = Path.home() / ".config" / "posthog" / "main-checkout-event.stamp"
EVENT = "main_checkout_checked"
FALLBACK_DEFAULT_BRANCH = "master"
LOCKFILES = ("pnpm-lock.yaml", "uv.lock")
DAY_SECONDS = 24 * 60 * 60
REFRESH_INTERVAL_SECONDS = 20 * 60
FETCH_TIMEOUT_SECONDS = 5 * 60
TELEMETRY_WAIT_SECONDS = 5.0
SHELLS = frozenset({"sh", "bash", "zsh", "fish"})
AGENTS = frozenset({"claude", "codex"})
# The dev stack's process runners, and the web server and Celery when run by hand, as in watch.py,
# plus Django's own development server.
# `phrocs mcp` is the MCP server an agent starts, not the dev stack.
STACK_RUNNERS = frozenset({"phrocs", "mprocs"})
STACK_COMMAND_PARTS = ("granian", "run_autoreload_celery", "manage.py runserver")


class Outcome(StrEnum):
    REFRESHED = "refreshed"
    REFRESHED_UNTIL_LOCKFILE_CHANGE = "refreshed_until_lockfile_change"
    BLOCKED_BY_LOCKFILE_CHANGE = "blocked_by_lockfile_change"
    LOCAL_FILES_IN_THE_WAY = "local_files_in_the_way"
    UP_TO_DATE = "up_to_date"
    OTHER_BRANCH = "other_branch"
    LOCAL_CHANGES = "local_changes"
    UNPUSHED_COMMITS = "unpushed_commits"
    IN_USE = "in_use"
    FETCH_FAILED = "fetch_failed"
    MERGE_FAILED = "merge_failed"
    TURNED_OFF = "turned_off"


@dataclass(frozen=True, kw_only=True, slots=True)
class Process:
    pid: int
    parent_pid: int
    command: str
    cwd: Path


@dataclass(frozen=True, kw_only=True, slots=True)
class CheckoutState:
    on_default_branch: bool
    has_local_changes: bool
    unpushed_commits: int | None
    behind_commits: int | None
    head_age_days: int | None
    clone_age_days: int | None
    linked_worktrees: int


def refresh_enabled() -> bool:
    return os.environ.get("POSTHOG_MAIN_CHECKOUT_REFRESH", "1") != "0"


def _git(root: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_out(root: Path, *args: str) -> str | None:
    result = _git(root, *args)
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip()


def find_main_checkout(start: Path) -> Path | None:
    """The checkout that owns the shared git directory, or None for a bare or unusual layout."""
    common = _git_out(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return None
    common_dir = Path(common)
    if common_dir.name != ".git":
        return None
    return common_dir.parent


def _default_branch(root: Path) -> str:
    remote_head = _git_out(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if remote_head and remote_head.startswith("origin/"):
        return remote_head.removeprefix("origin/")
    return FALLBACK_DEFAULT_BRANCH


def _count(root: Path, revision_range: str) -> int | None:
    out = _git_out(root, "rev-list", "--count", revision_range)
    return int(out) if out and out.isdigit() else None


def _days_since(epoch: float | None) -> int | None:
    if epoch is None:
        return None
    return max(0, int((time.time() - epoch) // DAY_SECONDS))


def _clone_epoch(root: Path) -> float | None:
    # The first HEAD reflog entry is the clone, so its timestamp tells a fresh clone from an old one.
    try:
        with (root / ".git" / "logs" / "HEAD").open() as reflog:
            first = reflog.readline()
    except OSError:
        return None
    identity = first.split("\t", 1)[0].split()
    return float(identity[-2]) if len(identity) >= 2 and identity[-2].isdigit() else None


def _linked_worktrees(root: Path) -> list[Path]:
    out = _git_out(root, "worktree", "list", "--porcelain") or ""
    paths = [Path(line.removeprefix("worktree ")) for line in out.splitlines() if line.startswith("worktree ")]
    return [path for path in paths if path != root]


def _float_or_none(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def read_state(root: Path, default_branch: str) -> CheckoutState:
    on_default = _git_out(root, "symbolic-ref", "--short", "-q", "HEAD") == default_branch
    upstream = f"origin/{default_branch}"
    head_time = _float_or_none(_git_out(root, "log", "-1", "--no-show-signature", "--format=%ct"))
    return CheckoutState(
        on_default_branch=on_default,
        has_local_changes=bool(_git_out(root, "status", "--porcelain", "--untracked-files=no")),
        unpushed_commits=_count(root, f"{upstream}..HEAD") if on_default else None,
        behind_commits=_count(root, f"HEAD..{upstream}") if on_default else None,
        head_age_days=_days_since(head_time) if on_default else None,
        clone_age_days=_days_since(_clone_epoch(root)),
        linked_worktrees=len(_linked_worktrees(root)),
    )


def _other_process_cwds() -> dict[int, Path] | None:
    """Working directories of this user's processes except this one, or None when they can't be listed."""
    own_pid = os.getpid()
    cwds: dict[int, Path] = {}
    if sys.platform == "linux":
        for proc in Path("/proc").glob("[0-9]*"):
            if proc.name == str(own_pid):
                continue
            try:
                cwds[int(proc.name)] = (proc / "cwd").readlink()
            except OSError:
                continue
        return cwds or None
    try:
        result = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-F", "pn"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    pid = None
    for line in result.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n/") and pid is not None and pid != own_pid:
            cwds[pid] = Path(line[1:])
    return cwds or None


def _other_processes() -> list[Process] | None:
    """This user's other processes with their parent and command line, or None when they can't be listed.

    `lsof` and `ps` list themselves with this process's working directory, which is the main
    checkout when flox activation there started `hogli watch`. Children of this process are left
    out, so the refresh never waits for its own tools.
    """
    own_pid = os.getpid()
    cwds = _other_process_cwds()
    if cwds is None:
        return None
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,args="], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    processes = []
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        pid = int(fields[0])
        parent_pid = int(fields[1])
        if pid in cwds and parent_pid != own_pid:
            command = fields[2] if len(fields) == 3 else ""
            processes.append(Process(pid=pid, parent_pid=parent_pid, command=command, cwd=cwds[pid]))
    return processes or None


def _program(process: Process) -> str:
    """The program name from the command line. A login shell starts with "-", as in `-zsh`."""
    first = process.command.split(" ", 1)[0]
    return Path(first).name.removeprefix("-")


def _is_dev_stack(process: Process) -> bool:
    if _program(process) in STACK_RUNNERS:
        return process.command.split()[1:2] != ["mcp"]
    return any(part in process.command for part in STACK_COMMAND_PARTS)


def _runs_a_script(shell: Process) -> bool:
    """Whether the shell reads a script file, which a fast-forward can change while it runs.

    An interactive shell has no argument besides its options. A shell with `-c`, also inside
    combined options such as `-lic`, runs a command line, and its child processes do the work.
    """
    for arg in shell.command.split()[1:]:
        if arg.startswith("-") and not arg.startswith("--"):
            if "c" in arg:
                return False
            continue
        if not arg.startswith("-"):
            return True
    return False


def _started_by_an_agent(chain: list[Process]) -> bool:
    """Whether an agent started the process without a shell in between.

    An agent starts its MCP servers directly. A command that an agent runs, such as a test run or
    `manage.py runserver`, goes through a shell, so it counts as work in the checkout.
    """
    for member in chain:
        if _program(member) in AGENTS:
            return True
        if _program(member) in SHELLS:
            return False
    return False


def _with_ancestors(process: Process, by_pid: dict[int, Process]) -> list[Process]:
    """The process and its parents, as far as the process list reaches."""
    chain = [process]
    seen = {process.pid}
    parent = by_pid.get(process.parent_pid)
    while parent is not None and parent.pid not in seen:
        chain.append(parent)
        seen.add(parent.pid)
        parent = by_pid.get(parent.parent_pid)
    return chain


def blocks_refresh(process: Process, by_pid: dict[int, Process]) -> bool:
    """Whether the refresh must wait for this process.

    A fast-forward changes files under an agent session, its MCP servers or an idle shell, the
    same as a `git pull` there. The dev stack reloads on changed code without running new
    migrations, so it always blocks, also when an agent started it. Any other process blocks,
    because nothing says what it does with the files.
    """
    chain = _with_ancestors(process, by_pid)
    if any(_is_dev_stack(member) for member in chain):
        return True
    if _program(process) in SHELLS:
        return _runs_a_script(process)
    return not _started_by_an_agent(chain)


def is_in_use(root: Path, processes: list[Process] | None) -> bool:
    """Whether a process that blocks the refresh works in the main checkout itself.

    A process in a worktree that lives under the main checkout, such as `.claude/worktrees/`, does
    not count. The parents of a process count, also when they work elsewhere, so the process list
    keeps every process with a known working directory.
    """
    if processes is None:
        return True
    worktrees = _linked_worktrees(root)
    by_pid = {process.pid: process for process in processes}
    for process in processes:
        if not process.cwd.is_relative_to(root):
            continue
        if any(process.cwd.is_relative_to(worktree) for worktree in worktrees):
            continue
        if blocks_refresh(process, by_pid):
            return True
    return False


def _lockfile_safe_target(root: Path, upstream: str) -> str | None:
    """The newest upstream commit with HEAD's lockfiles, or None when the next commit changes one."""
    changes = _git_out(root, "rev-list", "--reverse", "--first-parent", f"HEAD..{upstream}", "--", *LOCKFILES)
    if changes is None:
        return None
    if not changes:
        return _git_out(root, "rev-parse", upstream)
    target = _git_out(root, "rev-parse", f"{changes.splitlines()[0]}^")
    return None if target == _git_out(root, "rev-parse", "HEAD") else target


def refresh(root: Path, *, processes: Callable[[], list[Process] | None]) -> tuple[CheckoutState, Outcome]:
    """Fast-forward the main checkout when it is on the default branch and nothing local is pending."""
    default_branch = _default_branch(root)
    if not refresh_enabled():
        return read_state(root, default_branch), Outcome.TURNED_OFF
    fetched = _git(root, "fetch", "--quiet", "origin", default_branch, timeout=FETCH_TIMEOUT_SECONDS)
    state = read_state(root, default_branch)
    if fetched is None or fetched.returncode != 0:
        return state, Outcome.FETCH_FAILED
    if not state.on_default_branch:
        return state, Outcome.OTHER_BRANCH
    if state.has_local_changes:
        return state, Outcome.LOCAL_CHANGES
    if state.unpushed_commits:
        return state, Outcome.UNPUSHED_COMMITS
    if not state.behind_commits:
        return state, Outcome.UP_TO_DATE
    target = _lockfile_safe_target(root, f"origin/{default_branch}")
    if target is None:
        return state, Outcome.BLOCKED_BY_LOCKFILE_CHANGE
    # Sampled after the fetch, which can take minutes, so a process started meanwhile still counts.
    if is_in_use(root, processes()):
        return state, Outcome.IN_USE

    # An idle shell in the checkout does not block, so someone can switch branches after `read_state`.
    if _git_out(root, "symbolic-ref", "--short", "-q", "HEAD") != default_branch:
        return state, Outcome.OTHER_BRANCH

    # Hooks off, because the fetched commits could add or change one and it would run unattended.
    # --no-overwrite-ignore stops git from replacing an ignored local file such as `.env`, which a
    # fast-forward does by default when an incoming commit adds, renames or nests a path there.
    merged = _git(
        root, "-c", "core.hooksPath=/dev/null", "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", target
    )
    if merged is None:
        return state, Outcome.MERGE_FAILED
    if merged.returncode != 0:
        in_the_way = "would be overwritten" in merged.stderr or "would be removed" in merged.stderr
        return state, Outcome.LOCAL_FILES_IN_THE_WAY if in_the_way else Outcome.MERGE_FAILED
    upstream_head = _git_out(root, "rev-parse", f"origin/{default_branch}")
    return state, Outcome.REFRESHED if target == upstream_head else Outcome.REFRESHED_UNTIL_LOCKFILE_CHANGE


def track(state: CheckoutState, outcome: Outcome) -> None:
    try:
        telemetry.track(
            EVENT,
            {
                **invocation_identity_properties(),
                "main_checkout_on_default_branch": state.on_default_branch,
                "main_checkout_has_local_changes": state.has_local_changes,
                "main_checkout_unpushed_commits": state.unpushed_commits,
                "main_checkout_behind_commits": state.behind_commits,
                "main_checkout_head_age_days": state.head_age_days,
                "main_checkout_clone_age_days": state.clone_age_days,
                "main_checkout_linked_worktrees": state.linked_worktrees,
                "main_checkout_refresh_outcome": str(outcome),
            },
        )
        telemetry.flush(timeout=TELEMETRY_WAIT_SECONDS)
    except Exception:
        pass


def _older_than(stamp: Path, seconds: float) -> bool:
    try:
        return time.time() - stamp.stat().st_mtime >= seconds
    except FileNotFoundError:
        return True


class MainCheckoutRefresh:
    """Runs `refresh` every 20 minutes and reports the checkout's state once a day."""

    def __init__(self, start: Path) -> None:
        self.start = start
        self.last_attempt: float | None = None

    def is_due(self) -> bool:
        if self.last_attempt is not None and time.time() - self.last_attempt < REFRESH_INTERVAL_SECONDS:
            return False
        return _older_than(STAMP_PATH, REFRESH_INTERVAL_SECONDS)

    def run(self, log: Callable[[str], None]) -> None:
        self.last_attempt = time.time()
        root = find_main_checkout(self.start)
        if root is None:
            return
        STAMP_PATH.parent.mkdir(parents=True, exist_ok=True)
        STAMP_PATH.touch()
        state, outcome = refresh(root, processes=_other_processes)
        if outcome != Outcome.UP_TO_DATE:
            log(f"main checkout {root}: {outcome}, {state.behind_commits} commit(s) behind before the check")
        if _older_than(EVENT_STAMP_PATH, DAY_SECONDS):
            EVENT_STAMP_PATH.touch()
            track(state, outcome)
