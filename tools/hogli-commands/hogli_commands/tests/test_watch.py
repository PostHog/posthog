from __future__ import annotations

import os
import time
from dataclasses import replace

import pytest

from hogli_commands import watch
from hogli_commands.watch import (
    ClickHouseIdleStop,
    ClickHouseUsage,
    DevboxCacheCaps,
    uv_cache_needs_clean,
    uv_link_mode,
)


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


@pytest.mark.parametrize(
    "environment, stamp_age_hours, free_fraction, expect_due",
    [
        ("local", None, 0.01, False),
        ("devbox", None, 0.5, True),
        ("devbox", 2, 0.5, False),
        ("devbox", 25, 0.5, True),
        ("devbox", 2, 0.05, True),
        ("devbox", 0.5, 0.05, False),
    ],
    ids=["never_on_a_laptop", "first_run", "ran_today", "a_day_later", "low_disk_hourly", "low_disk_within_the_hour"],
)
def test_devbox_cache_caps_run_daily_and_hourly_while_the_disk_is_low(
    tmp_path, monkeypatch, environment: str, stamp_age_hours: float | None, free_fraction: float, expect_due: bool
) -> None:
    stamp = tmp_path / "devbox-cache-caps.stamp"
    if stamp_age_hours is not None:
        stamp.touch()
        last_run = time.time() - stamp_age_hours * 60 * 60
        os.utime(stamp, (last_run, last_run))
    monkeypatch.setattr(watch, "DEVBOX_CACHE_CAPS_STAMP", stamp)
    monkeypatch.setattr(watch, "_detect_environment", lambda: environment)
    monkeypatch.setattr(watch, "disk_free_fraction", lambda path: free_fraction)
    monkeypatch.delenv("POSTHOG_DEVBOX_CACHE_CAPS", raising=False)

    assert DevboxCacheCaps().is_due() is expect_due


@pytest.mark.parametrize(
    "cache_bytes, link_mode, expect_clean",
    [
        (watch.DEVBOX_UV_CACHE_CAP_BYTES + 1, "", True),
        (watch.DEVBOX_UV_CACHE_CAP_BYTES + 1, "Symlink", False),
        (watch.DEVBOX_UV_CACHE_CAP_BYTES, "", False),
    ],
    ids=["over_the_cap", "venvs_link_into_the_cache", "at_the_cap"],
)
def test_uv_cache_clean_never_runs_under_symlinked_venvs(
    cache_bytes: float, link_mode: str, expect_clean: bool
) -> None:
    assert uv_cache_needs_clean(cache_bytes, link_mode) is expect_clean


def test_uv_link_mode_reads_the_user_uv_toml_when_the_env_is_unset(tmp_path, monkeypatch) -> None:
    (tmp_path / "uv").mkdir()
    (tmp_path / "uv" / "uv.toml").write_text('link-mode = "symlink"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("UV_LINK_MODE", raising=False)

    assert uv_link_mode() == "symlink"
