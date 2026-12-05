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
class CheckoutState:
    on_default_branch: bool
    has_local_changes: bool
    git_status_duration_ms: int
    git_status_succeeded: bool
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
    status_started = time.monotonic()
    status = _git_out(root, "status", "--porcelain", "--untracked-files=no")
    return CheckoutState(
        on_default_branch=on_default,
        has_local_changes=bool(status),
        git_status_duration_ms=round((time.monotonic() - status_started) * 1000),
        git_status_succeeded=status is not None,
        unpushed_commits=_count(root, f"{upstream}..HEAD") if on_default else None,
        behind_commits=_count(root, f"HEAD..{upstream}") if on_default else None,
        head_age_days=_days_since(head_time) if on_default else None,
        clone_age_days=_days_since(_clone_epoch(root)),
        linked_worktrees=len(_linked_worktrees(root)),
    )


def _other_process_cwds() -> set[Path] | None:
    """Working directories of this user's processes except this one, or None when they can't be listed."""
    own_pid = os.getpid()
    cwds: set[Path] = set()
    if sys.platform == "linux":
        for proc in Path("/proc").glob("[0-9]*"):
            if proc.name == str(own_pid):
                continue
            try:
                cwds.add((proc / "cwd").readlink())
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
            pid = line[1:]
        elif line.startswith("n/") and pid != str(own_pid):
            cwds.add(Path(line[1:]))
    return cwds or None


def is_in_use(root: Path, cwds: set[Path] | None) -> bool:
    """Whether a process works in the main checkout itself, not in a worktree that lives under it."""
    if cwds is None:
        return True
    worktrees = _linked_worktrees(root)
    for cwd in cwds:
        if cwd.is_relative_to(root) and not any(cwd.is_relative_to(worktree) for worktree in worktrees):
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


def refresh(root: Path, *, cwds: Callable[[], set[Path] | None]) -> tuple[CheckoutState, Outcome]:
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
    if is_in_use(root, cwds()):
        return state, Outcome.IN_USE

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


def track(state: CheckoutState, outcome: Outcome, root: Path) -> None:
    try:
        if not telemetry.is_active():
            return
        from .doctor import (
            _GIT_PACK_METRIC_CAP,
            _git_health,
            _git_pack_warning_threshold,
            _git_version,
            _is_partial_clone,
            _supports_geometric_repack,
        )

        git_health = _git_health(root / ".git", _GIT_PACK_METRIC_CAP)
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
                "git_pack_count": git_health.pack_count,
                "git_pack_count_capped": git_health.packs_capped,
                "git_pack_threshold": _git_pack_warning_threshold(_supports_geometric_repack()),
                "git_version": _git_version(),
                "git_partial_clone": _is_partial_clone(root),
                "git_status_duration_ms": state.git_status_duration_ms,
                "git_status_succeeded": state.git_status_succeeded,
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
        state, outcome = refresh(root, cwds=_other_process_cwds)
        if outcome != Outcome.UP_TO_DATE:
            log(f"main checkout {root}: {outcome}, {state.behind_commits} commit(s) behind before the check")
        if _older_than(EVENT_STAMP_PATH, DAY_SECONDS):
            EVENT_STAMP_PATH.touch()
            track(state, outcome, root)
