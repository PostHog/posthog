"""`hogli watch`: one background process for dev-environment housekeeping.

Flox activation and the pytest harness start it. A lock file keeps one copy per machine. It runs
the daily worktree cleanup, the devbox cache caps and the main checkout refresh, and it stops
the local ClickHouse after a stretch with no use. It exits when no job has anything left to
watch, so it is not a permanent daemon.
"""

from __future__ import annotations

import os
import sys
import time
import fcntl
import shutil
import tomllib
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import click
import requests
from hogli.manifest import REPO_ROOT

from .doctor import _STOP_GRACE_SECONDS, _compose_project_name, _get_dir_size, _uv_cache_dir
from .main_checkout import MainCheckoutRefresh, refresh_enabled
from .telemetry_props import _detect_environment
from .worktrees import _UNATTENDED_LOCK

DEVBOX_CACHE_CAPS_STAMP = Path.home() / ".config" / "posthog" / "devbox-cache-caps.stamp"
DEVBOX_DOCKER_BUILD_CACHE_CAP = "5gb"
DEVBOX_DOCKER_IMAGE_MAX_AGE = "72h"
DEVBOX_UV_CACHE_CAP_BYTES = 5 * 1024**3
DEVBOX_LOW_DISK_FREE_FRACTION = 0.15
LOCK_PATH = Path.home() / ".config" / "posthog" / "watch.lock"
LOG_PATH = Path.home() / ".cache" / "posthog" / "watch.log"
TICK_SECONDS = 60
CLICKHOUSE_HTTP_URL = "http://localhost:8123"
DEFAULT_CLICKHOUSE_IDLE_MINUTES = 30
CLICKHOUSE_READY_TIMEOUT_SECONDS = 60
# Compose would start these with ClickHouse, because clickhouse depends_on them.
CLICKHOUSE_SERVICES = ("zookeeper", "kafka", "clickhouse")


def _log(message: str) -> None:
    # UTC, because the pytest harness starts watchers from a process that Django switched to UTC.
    click.echo(f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())} {message}")


def _run(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def docker_is_local() -> bool:
    """True when the docker CLI talks to a daemon on this machine, so localhost is its ClickHouse."""
    result = _run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], timeout=10)
    if result is None or result.returncode != 0:
        return False
    return result.stdout.strip().startswith(("unix://", "npipe://"))


def watch_enabled() -> bool:
    return os.environ.get("POSTHOG_WATCH", "1") != "0" and not os.environ.get("CI")


def clickhouse_idle_minutes() -> int:
    """Minutes without use before the watcher stops ClickHouse. 0 turns the stop off."""
    raw = os.environ.get("POSTHOG_CLICKHOUSE_IDLE_STOP_MINUTES", str(DEFAULT_CLICKHOUSE_IDLE_MINUTES))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLICKHOUSE_IDLE_MINUTES


@dataclass(frozen=True, kw_only=True, slots=True)
class Container:
    id: str
    state: str


class ComposeService:
    """One service of the shared dev compose project, found by its compose labels."""

    def __init__(self, service: str) -> None:
        self.service = service
        self.project = _compose_project_name()

    def _container(self) -> Container | None:
        result = _run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={self.project}",
                "--filter",
                f"label=com.docker.compose.service={self.service}",
                "--format",
                "{{.ID}} {{.State}}",
            ],
            timeout=10,
        )
        if result is None or result.returncode != 0 or not result.stdout.strip():
            return None
        container_id, state = result.stdout.strip().splitlines()[0].split(" ", 1)
        return Container(id=container_id, state=state)

    def exists(self) -> bool:
        return self._container() is not None

    def is_running(self) -> bool:
        container = self._container()
        return container is not None and container.state == "running"

    def start(self) -> bool:
        container = self._container()
        if container is None:
            return False
        if container.state == "running":
            return True
        result = _run(["docker", "start", container.id], timeout=60)
        return result is not None and result.returncode == 0

    def stop(self) -> bool:
        container = self._container()
        if container is None or container.state != "running":
            return True
        result = _run(
            ["docker", "stop", "-t", str(_STOP_GRACE_SECONDS), container.id], timeout=_STOP_GRACE_SECONDS + 30
        )
        return result is not None and result.returncode == 0


@dataclass(frozen=True, kw_only=True, slots=True)
class ClickHouseUsage:
    """What one tick saw. `query_count` is ClickHouse's running total, which resets on restart."""

    query_count: int
    client_connections: int
    stack_running: bool


def _clickhouse_query(sql: str) -> str | None:
    try:
        response = requests.post(CLICKHOUSE_HTTP_URL, data=sql, timeout=5)
    except requests.RequestException:
        return None
    if not response.ok:
        return None
    return response.text.strip()


# The process runners of `hogli start` (also detached), and the web server and Celery when run by hand.
STACK_PROCESS_PATTERNS = (["-x", "phrocs"], ["-x", "mprocs"], ["-f", "granian"], ["-f", "run_autoreload_celery"])


def _stack_running() -> bool:
    """True while the dev app or its workers run. They need ClickHouse even when nobody uses them."""
    for pattern in STACK_PROCESS_PATTERNS:
        result = _run(["pgrep", *pattern], timeout=5)
        if result is not None and result.returncode == 0:
            return True
    return False


def read_clickhouse_usage() -> ClickHouseUsage | None:
    # This HTTP request is itself one query and one HTTP connection, so the idle check subtracts it.
    raw = _clickhouse_query(
        "SELECT (SELECT value FROM system.events WHERE event = 'Query'),"
        " (SELECT sum(value) FROM system.metrics WHERE metric IN ('TCPConnection', 'HTTPConnection'))"
        " FORMAT TSV"
    )
    if raw is None:
        return None
    try:
        query_count, connections = (int(value) for value in raw.split("\t"))
    except ValueError:
        return None
    return ClickHouseUsage(
        query_count=query_count, client_connections=max(0, connections - 1), stack_running=_stack_running()
    )


class ClickHouseIdleStop:
    """Stops the local ClickHouse after `idle_minutes` with no queries, no clients and no dev stack."""

    def __init__(self, idle_minutes: int, now: float) -> None:
        self.idle_seconds = idle_minutes * 60
        self.last_active = now
        self.last_query_count: int | None = None

    def observe(self, usage: ClickHouseUsage, now: float) -> bool:
        """Record one tick and return True when ClickHouse has been idle for the whole window."""
        new_queries = self.last_query_count is None or usage.query_count - self.last_query_count != 1
        self.last_query_count = usage.query_count
        if usage.stack_running or usage.client_connections > 0 or new_queries:
            self.last_active = now
            return False
        return now - self.last_active >= self.idle_seconds


class WorktreeCleanup:
    """Runs `worktrees:clean --unattended` once a day. That command keeps its own lock and log."""

    def __init__(self) -> None:
        self.last_attempt: float | None = None

    def is_due(self) -> bool:
        if os.environ.get("POSTHOG_WORKTREES_AUTOCLEAN", "1") == "0":
            return False
        # A run that fails before it writes its lock would otherwise look due on every tick.
        if self.last_attempt is not None and time.time() - self.last_attempt < 24 * 60 * 60:
            return False
        try:
            last_run = _UNATTENDED_LOCK.stat()
        except FileNotFoundError:
            return True
        return last_run.st_size == 0 or time.time() - last_run.st_mtime >= 24 * 60 * 60

    def run(self) -> None:
        self.last_attempt = time.time()
        _log("running worktrees:clean --unattended")
        # Its output goes to the watcher's stdout, which is the watch log.
        try:
            subprocess.run(
                [sys.executable, "-P", "-m", "hogli", "worktrees:clean", "--unattended"], timeout=60 * 60, check=False
            )
        except (OSError, subprocess.SubprocessError) as error:
            _log(f"worktrees:clean failed: {error}")


def uv_cache_needs_clean(cache_bytes: float, link_mode: str) -> bool:
    """True when the uv cache is over its devbox cap and dropping it leaves every venv working.

    With the default hardlink or copy link mode a venv owns its files, so `uv cache clean` only
    costs downloads. With UV_LINK_MODE=symlink the venvs point into the cache, and a clean breaks them.
    """
    return cache_bytes > DEVBOX_UV_CACHE_CAP_BYTES and link_mode.strip().lower() != "symlink"


def uv_link_mode() -> str:
    """The link mode uv installs with, from UV_LINK_MODE or the user and system uv.toml, as uv resolves it."""
    if os.environ.get("UV_LINK_MODE"):
        return os.environ["UV_LINK_MODE"]
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    for config in (config_home / "uv" / "uv.toml", Path("/etc/uv/uv.toml")):
        try:
            link_mode = tomllib.loads(config.read_text()).get("link-mode")
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if isinstance(link_mode, str):
            return link_mode
    return ""


def disk_free_fraction(path: Path) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / usage.total


class DevboxCacheCaps:
    """Holds the caches on a devbox to fixed caps, once a day or once an hour while the disk is low.

    A devbox runs next to every registry it pulls from, so a dropped cache refills quickly, while
    its disk size is fixed when the box is created and unattended agent work fills it. That is why
    the caps here are much smaller than what a laptop keeps. Every step skips what is in use: Docker
    keeps the images of existing containers, and uv gives up on a cache lock that a running job holds.
    """

    def is_due(self) -> bool:
        if os.environ.get("POSTHOG_DEVBOX_CACHE_CAPS", "1") == "0":
            return False
        if _detect_environment() != "devbox":
            return False
        try:
            age = time.time() - DEVBOX_CACHE_CAPS_STAMP.stat().st_mtime
        except FileNotFoundError:
            return True
        if age >= 24 * 60 * 60:
            return True
        return age >= 60 * 60 and disk_free_fraction(Path.home()) < DEVBOX_LOW_DISK_FREE_FRACTION

    def run(self) -> None:
        # Written first, so a step that hangs until its timeout does not make every tick retry the run.
        DEVBOX_CACHE_CAPS_STAMP.parent.mkdir(parents=True, exist_ok=True)
        DEVBOX_CACHE_CAPS_STAMP.touch()
        _log("capping devbox caches")
        if docker_is_local():
            self._step(["docker", "builder", "prune", "-f", "--max-used-space", DEVBOX_DOCKER_BUILD_CACHE_CAP])
            self._step(["docker", "image", "prune", "-a", "-f", "--filter", f"until={DEVBOX_DOCKER_IMAGE_MAX_AGE}"])
        else:
            _log("docker points at a remote daemon, so its caches are left alone")
        self._cap_uv_cache()
        self._step(
            [
                sys.executable,
                "-P",
                "-m",
                "hogli",
                "doctor:disk",
                "--yes",
                "--area",
                "pnpm-store",
                "--area",
                "nix-store",
                "--area",
                "cargo-units",
            ]
        )
        _log(f"devbox caches capped, {disk_free_fraction(Path.home()):.0%} of the disk is free")

    def _cap_uv_cache(self) -> None:
        # A job that runs `uv run` for hours holds the cache lock, so give up fast and retry on the next run.
        env = {**os.environ, "UV_LOCK_TIMEOUT": "30"}
        if not self._step(["uv", "cache", "prune"], env=env):
            return
        cache_dir = _uv_cache_dir()
        if cache_dir is None:
            return
        cache_bytes, _ = _get_dir_size(cache_dir, cap=DEVBOX_UV_CACHE_CAP_BYTES + 1)
        if uv_cache_needs_clean(cache_bytes, uv_link_mode()):
            self._step(["uv", "cache", "clean"], env=env)

    def _step(self, cmd: list[str], env: dict[str, str] | None = None) -> bool:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30 * 60, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            _log(f"{' '.join(cmd[:3])} failed: {error}")
            return False
        if result.returncode != 0:
            last_line = (result.stderr or result.stdout).strip().splitlines()[-1:] or [""]
            _log(f"{' '.join(cmd[:3])} failed: {last_line[0]}")
            return False
        return True


def _take_lock() -> IO[str] | None:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = LOCK_PATH.open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    lock.seek(0)
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()
    return lock


def _watcher_pid() -> int | None:
    """The pid of the running watcher, or None when no watcher holds the lock."""
    if not LOCK_PATH.exists():
        return None
    with LOCK_PATH.open("r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            content = lock.read().strip()
            return int(content) if content.isdigit() else -1
        fcntl.flock(lock, fcntl.LOCK_UN)
    return None


def spawn_watcher() -> None:
    """Start a detached watcher. It exits at once when another one already holds the lock."""
    if not watch_enabled():
        return
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a") as log:
        subprocess.Popen(
            [sys.executable, "-P", "-m", "hogli", "watch"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def run_watcher() -> None:
    lock = _take_lock()
    if lock is None:
        return
    cleanup = WorktreeCleanup()
    cache_caps = DevboxCacheCaps()
    main_refresh = MainCheckoutRefresh(REPO_ROOT)
    clickhouse = ComposeService("clickhouse")
    idle_minutes = clickhouse_idle_minutes()
    if not docker_is_local():
        # The usage check reads localhost, so it cannot judge a container on a remote daemon.
        _log("docker points at a remote daemon, so the ClickHouse idle stop is off")
        idle_minutes = 0
    idle_stop = ClickHouseIdleStop(idle_minutes, now=time.monotonic())
    _log(f"watcher started (pid {os.getpid()}, ClickHouse idle stop after {idle_minutes} min)")
    try:
        while True:
            if cleanup.is_due():
                cleanup.run()
            if cache_caps.is_due():
                cache_caps.run()
            if main_refresh.is_due():
                main_refresh.run(_log)
            if idle_minutes == 0:
                _log("nothing left to watch, exiting")
                return
            if not clickhouse.is_running():
                # `hogli start` arms the watcher before its compose step starts ClickHouse.
                if not _stack_running():
                    _log("nothing left to watch, exiting")
                    return
                time.sleep(TICK_SECONDS)
                continue
            usage = read_clickhouse_usage()
            if usage is not None and idle_stop.observe(usage, now=time.monotonic()):
                _log(f"ClickHouse unused for {idle_minutes} min, stopping it")
                if clickhouse.stop():
                    _log("nothing left to watch, exiting")
                    return
                _log("docker stop failed, trying again on the next tick")
            time.sleep(TICK_SECONDS)
    finally:
        lock.truncate(0)
        lock.close()


def ensure_clickhouse() -> bool:
    """Start the local ClickHouse if it is stopped, wait until it answers, and arm the watcher."""
    if not docker_is_local():
        click.echo("docker points at a remote daemon, so the local ClickHouse cannot start on demand.", err=True)
        return False
    services = [ComposeService(name) for name in CLICKHOUSE_SERVICES]
    if not services[-1].exists():
        click.echo("No local ClickHouse container exists. Run `hogli start` once to create the dev stack.", err=True)
        return False
    if not services[-1].is_running():
        click.echo("Starting the local ClickHouse container...", err=True)
        for service in services:
            service.start()
    deadline = time.monotonic() + CLICKHOUSE_READY_TIMEOUT_SECONDS
    while _clickhouse_query("SELECT 1") != "1":
        if time.monotonic() > deadline:
            click.echo(
                "ClickHouse did not answer within 60 s. Check `docker compose -f docker-compose.dev.yml logs clickhouse`.",
                err=True,
            )
            return False
        time.sleep(0.5)
    spawn_watcher()
    return True


def _print_status() -> None:
    pid = _watcher_pid()
    click.echo(f"Watcher: {'running (pid ' + str(pid) + ')' if pid else 'not running'}")
    clickhouse = ComposeService("clickhouse")
    state = "running" if clickhouse.is_running() else ("stopped" if clickhouse.exists() else "no container")
    click.echo(f"ClickHouse: {state}")
    minutes = clickhouse_idle_minutes()
    click.echo(f"ClickHouse idle stop: {f'after {minutes} min' if minutes else 'off'}")
    cleanup = WorktreeCleanup()
    click.echo(f"Worktree cleanup: {'due' if cleanup.is_due() else 'ran in the last 24 h or turned off'}")
    caps_state = "due" if DevboxCacheCaps().is_due() else "not due, off, or not on a devbox"
    click.echo(f"Devbox cache caps: {caps_state}")
    main_refresh = MainCheckoutRefresh(REPO_ROOT)
    refresh_state = (
        "turned off" if not refresh_enabled() else ("due" if main_refresh.is_due() else "ran in the last 20 min")
    )
    click.echo(f"Main checkout refresh: {refresh_state}")
    if not watch_enabled():
        click.echo("POSTHOG_WATCH=0 or CI is set, so nothing starts the watcher.")
    click.echo(f"Log: {LOG_PATH}")


@click.command(name="watch")
@click.option(
    "--ensure",
    type=click.Choice(["clickhouse"]),
    help="Start the service if it is stopped, wait until it answers, and arm the watcher.",
)
@click.option("--status", is_flag=True, help="Show the watcher, its jobs and the ClickHouse state.")
def watch(ensure: str | None, status: bool) -> None:
    """Run dev-environment housekeeping: daily worktree cleanup, devbox cache caps and the ClickHouse idle stop."""
    if status:
        _print_status()
        return
    if ensure == "clickhouse":
        raise SystemExit(0 if ensure_clickhouse() else 1)
    run_watcher()
