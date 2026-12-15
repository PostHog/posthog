"""`hogli watch`: one background process for dev-environment housekeeping.

Flox activation and the pytest harness start it. A lock file keeps one copy per machine. It runs
the daily worktree cleanup and the main checkout refresh, and it stops the local ClickHouse
after a stretch with no use. It exits
when no job has anything left to watch, so it is not a permanent daemon.
"""

from __future__ import annotations

import os
import sys
import stat
import time
import fcntl
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import click
import requests
from hogli.manifest import REPO_ROOT

from .doctor import _STOP_GRACE_SECONDS, _compose_project_name
from .main_checkout import MainCheckoutRefresh, refresh_enabled
from .worktrees import _UNATTENDED_LOCK, _registered_worktrees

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


def _expired_log(path: Path, cutoff: float) -> bool:
    if not path.name.endswith((".log", ".log.1")):
        return False
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff


def prune_phrocs_logs(repo_root: Path, now: float) -> None:
    cutoff = now - 7 * 24 * 60 * 60
    for root, entry in (_registered_worktrees(repo_root) or {}).items():
        if entry["locked"]:
            continue
        generated = root / ".posthog" / ".generated"
        logs = generated / "logs"
        lock_path = generated / "phrocs.pid.lock"
        try:
            if logs.resolve() != logs or not lock_path.is_file() or lock_path.is_symlink():
                continue
            candidates = [path for path in logs.iterdir() if _expired_log(path, cutoff)]
            if not candidates:
                continue
            # A quiet service can still have an old log open. Detached phrocs holds
            # this lock exclusively for its lifetime, even when the PID file is stale.
            with lock_path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                for path in candidates:
                    if _expired_log(path, cutoff):
                        path.unlink()
        except (FileNotFoundError, BlockingIOError):
            continue
        except OSError as error:
            _log(f"Could not clean phrocs logs in {root}: {error}")


class WorktreeCleanup:
    """Prunes old phrocs logs and runs `worktrees:clean --unattended` once a day."""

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
        prune_phrocs_logs(REPO_ROOT, self.last_attempt)
        _log("running worktrees:clean --unattended")
        # Its output goes to the watcher's stdout, which is the watch log.
        try:
            subprocess.run(
                [sys.executable, "-P", "-m", "hogli", "worktrees:clean", "--unattended"], timeout=60 * 60, check=False
            )
        except (OSError, subprocess.SubprocessError) as error:
            _log(f"worktrees:clean failed: {error}")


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
    """Run dev-environment housekeeping: daily worktree cleanup and the ClickHouse idle stop."""
    if status:
        _print_status()
        return
    if ensure == "clickhouse":
        raise SystemExit(0 if ensure_clickhouse() else 1)
    run_watcher()
