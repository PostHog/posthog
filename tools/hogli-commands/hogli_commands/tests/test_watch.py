from __future__ import annotations

import os
import fcntl
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from hogli_commands.watch import ClickHouseIdleStop, ClickHouseUsage, prune_phrocs_logs


def _idle_usage(tick: int) -> ClickHouseUsage:
    # The watcher's own usage query adds one query per tick, so an idle ClickHouse counts up by one.
    return ClickHouseUsage(query_count=tick, client_connections=0, stack_running=False)


@pytest.mark.parametrize(
    "last_tick, expect_stop",
    [
        (_idle_usage(3), True),
        (replace(_idle_usage(3), stack_running=True), False),
        (replace(_idle_usage(3), client_connections=1), False),
        (replace(_idle_usage(3), query_count=1000), False),
    ],
    ids=["idle", "dev_stack_running", "client_connected", "new_queries"],
)
def test_clickhouse_idle_stop_only_after_a_full_unused_window(last_tick: ClickHouseUsage, expect_stop: bool) -> None:
    idle_stop = ClickHouseIdleStop(idle_minutes=30, now=0)
    assert idle_stop.observe(_idle_usage(1), now=0) is False
    assert idle_stop.observe(_idle_usage(2), now=29 * 60) is False
    # Any sign of use on the last tick of the window resets it, so the stop waits.
    assert idle_stop.observe(last_tick, now=30 * 60) is expect_stop


def test_prune_phrocs_logs_only_expires_old_logs_in_stopped_worktrees(tmp_path: Path, git: Callable[..., str]) -> None:
    root = tmp_path / "main"
    root.mkdir()
    git(root, "init")
    git(root, "commit", "--allow-empty", "-m", "init")
    other = tmp_path / "other"
    git(root, "worktree", "add", "--detach", str(other))
    generated = other / ".posthog" / ".generated"
    logs = generated / "logs"
    logs.mkdir(parents=True)
    now = 1_800_000_000
    cutoff = now - 7 * 86400
    for name in ("backend.log", "frontend.log.1", "phrocs.log", "recent.log", "notes.txt"):
        path = logs / name
        path.touch()
        modified = cutoff if name == "recent.log" else cutoff - 1
        os.utime(path, (modified, modified))
    (logs / "linked.log").symlink_to(logs / "notes.txt")

    (root / ".posthog").symlink_to(other / ".posthog", target_is_directory=True)
    with (generated / "phrocs.pid.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prune_phrocs_logs(root, now)
        assert (logs / "backend.log").exists()

    git(root, "worktree", "lock", str(other))
    prune_phrocs_logs(root, now)
    assert (logs / "backend.log").exists()

    git(root, "worktree", "unlock", str(other))
    prune_phrocs_logs(root, now)
    assert {path.name for path in logs.iterdir()} == {"recent.log", "notes.txt", "linked.log"}
