from __future__ import annotations

import sys
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from hogli_commands.watch import ClickHouseIdleStop, ClickHouseUsage, run_watcher


@pytest.mark.parametrize("repair_status, expected_runs", [(0, 2), (1, 1)])
def test_watcher_checks_new_packs_without_clickhouse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repair_status: int, expected_runs: int
) -> None:
    common_dir = tmp_path / ".git"
    pack_dir = common_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    (common_dir / "worktrees" / "linked").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {common_dir / 'worktrees' / 'linked'}\n")
    monkeypatch.delenv("HOGLI_SKIP_GIT_CHECK", raising=False)
    monkeypatch.setattr("hogli_commands.watch.REPO_ROOT", linked)
    monkeypatch.setattr("hogli_commands.watch._is_partial_clone", lambda _: True)
    monkeypatch.setattr("hogli_commands.watch._supports_geometric_repack", lambda: True)
    monkeypatch.setattr("hogli_commands.watch._git_pack_warning_threshold", lambda _: 2)
    monkeypatch.setattr("hogli_commands.watch._take_lock", StringIO)
    monkeypatch.setattr("hogli_commands.watch.docker_is_local", lambda: False)
    monkeypatch.setattr("hogli_commands.watch.WorktreeCleanup.is_due", lambda _: False)
    monkeypatch.setattr("hogli_commands.watch.MainCheckoutRefresh.is_due", lambda _: False)
    commands: list[tuple[list[str], Path]] = []

    def start_repair(cmd: list[str], *, cwd: Path) -> SimpleNamespace:
        commands.append((cmd, cwd))
        return SimpleNamespace(poll=lambda: repair_status)

    monkeypatch.setattr("hogli_commands.watch.subprocess.Popen", start_repair)
    now = 0.0
    monkeypatch.setattr("hogli_commands.watch.time.monotonic", lambda: now)

    def advance(_: float) -> None:
        nonlocal now
        now += 600
        if now == 600:
            (linked / ".git").unlink()
            linked.rmdir()
        elif now == 1200:
            for i in range(3):
                (pack_dir / f"pack-{i}.pack").touch()
        elif now == 1800:
            common_dir.rename(tmp_path / "removed")

    monkeypatch.setattr("hogli_commands.watch.time.sleep", advance)

    run_watcher()

    assert commands == [([sys.executable, "-P", "-m", "hogli", "doctor:git", "--wait"], tmp_path)] * expected_runs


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
