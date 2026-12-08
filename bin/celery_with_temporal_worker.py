#!/usr/bin/env python3
"""
Run the Celery worker and the Temporal Django worker in one container, sharing one copy of Django.

The parent imports Django, the Celery tasks and the Temporal worker command before forking. The
workers share memory pages until they write to them. Each worker can start in a fresh interpreter
if its preload fails.

The parent only supervises, and it stays as it was after the imports. When a worker exits, the
parent forks a new one from that clean state, waiting longer after each quick failure, and the other
worker keeps running. So a Temporal server that is not ready yet does not take Celery down with it.

The Temporal worker runs its activities as nobody, as bin/docker-server runs web. The activities
fetch from hosts that users configure and parse what comes back, so they are the likelier way in.
As nobody they cannot signal the Celery processes, which run as root, or change the app files that
Celery imports later. This does not protect secrets: the worker needs the same settings as Celery.

On SIGTERM or SIGINT the parent passes the signal to both workers, sends SIGTERM to the Temporal
worker again until it exits, as bin/temporal-django-worker does, and exits when both have exited.
bin/docker-worker-celery execs this as the container's main process, so it also reaps orphans.
"""

import gc
import os
import pwd
import sys
import time
import signal
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

# Celery binds the default metrics port, 8001, so the Temporal worker needs another one.
DEFAULT_TEMPORAL_METRICS_PORT = 8002
TEMPORAL_SIGTERM_RESEND_SECONDS = float(os.environ.get("TEMPORAL_WORKER_SIGTERM_RESEND_INTERVAL_SECONDS", "30"))
FIRST_RESTART_DELAY_SECONDS = 1.0
MAX_RESTART_DELAY_SECONDS = 60.0
HEALTHY_RUN_SECONDS = 60.0
POLL_SECONDS = 0.1
STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}
UNPRIVILEGED_USER = "nobody"

stop_requests: list[int] = []


def record_stop_signals() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, lambda received, _frame: stop_requests.append(received))


def log(message: str) -> None:
    print(f"[celery_with_temporal_worker] {message}", flush=True)  # noqa: T201


def preload_celery() -> None:
    from posthog.celery import app

    app.loader.import_default_modules()


def preload_temporal() -> None:
    # Keep warehouse source discovery in the child because it can block on the warehouse database tables.
    import_module("posthog.management.commands.start_temporal_worker")


def preload() -> set[str]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
    from django.conf import settings

    # The Kafka TLS client removes its key files at interpreter exit. Forked workers use os._exit().
    if settings.KAFKA_BASE64_KEYS:
        log("KAFKA_BASE64_KEYS is set, so both workers start in fresh interpreters without shared memory")
        return set()

    preloaded = set()
    gc.disable()
    try:
        import django

        django.setup()
        for name, preload_worker in (("celery", preload_celery), ("temporal", preload_temporal)):
            try:
                preload_worker()
            except Exception as e:
                log(f"could not preload {name}; its worker will start in a fresh interpreter: {e!r}")
            else:
                preloaded.add(name)
    finally:
        gc.collect()
        gc.freeze()
        gc.enable()

    # Each child opens its own connections; a socket shared across a fork corrupts both sides.
    from django.db import connections

    connections.close_all()
    return preloaded


@dataclass(frozen=True, kw_only=True, slots=True)
class TemporalRuntimeDirs:
    metrics: Path
    home: Path


def prepare_temporal_dirs(parent: Path) -> TemporalRuntimeDirs:
    dirs = TemporalRuntimeDirs(metrics=parent / "metrics", home=parent / "home")
    user = pwd.getpwnam(UNPRIVILEGED_USER) if os.getuid() == 0 else None
    for directory in (dirs.metrics, dirs.home):
        directory.mkdir(mode=0o700)
        if user is not None:
            os.chown(directory, user.pw_uid, user.pw_gid)
    if user is not None:
        # Temporal can traverse this supervisor-owned directory but cannot replace its entries.
        parent.chmod(0o711)
    return dirs


def drop_privileges() -> None:
    if os.getuid() != 0:
        return
    user = pwd.getpwnam(UNPRIVILEGED_USER)
    os.setgroups([])
    os.setresgid(user.pw_gid, user.pw_gid, user.pw_gid)
    os.setresuid(user.pw_uid, user.pw_uid, user.pw_uid)


def configure_temporal_metrics(metrics_dir: Path) -> int:
    metrics_port = int(os.environ.get("EMBEDDED_TEMPORAL_WORKER_METRICS_PORT", DEFAULT_TEMPORAL_METRICS_PORT))
    if not 0 <= metrics_port <= 65535:
        raise ValueError("Temporal metrics port must be between 0 and 65535")
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        # A Celery restart removes the mmap files in its own metrics directory.
        os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(metrics_dir)
        for path in metrics_dir.glob("*.db"):
            path.unlink()
    os.environ["PROMETHEUS_METRICS_EXPORT_PORT"] = str(metrics_port)
    return metrics_port


def run_temporal_worker(preloaded: bool, dirs: TemporalRuntimeDirs) -> int:
    # nobody's home directory does not exist, so libraries that cache under HOME get a private one.
    drop_privileges()
    os.environ["HOME"] = str(dirs.home)
    metrics_port = configure_temporal_metrics(dirs.metrics)
    if not preloaded:
        os.execv(sys.executable, [sys.executable, "manage.py", "start_temporal_worker"])

    from django.core.management import call_command

    from posthog.clickhouse.query_tagging import Feature, Product, tags_context
    from posthog.ph_client import flush_background_capture

    try:
        with tags_context(product=Product.INTERNAL, feature=Feature.MANAGEMENT_COMMAND):
            # call_command() skips the system checks that manage.py runs.
            call_command("start_temporal_worker", metrics_port=metrics_port, skip_checks=False)
    finally:
        # The fork wrapper uses os._exit(), which skips the capture client's atexit flush.
        flush_background_capture()
    return 0


def run_celery_worker(celery_args: list[str], preloaded: bool) -> int:
    args = ["-A", "posthog", "worker", *celery_args]
    if not preloaded:
        os.execv(sys.executable, [sys.executable, "-m", "celery", *args])

    from celery.bin.celery import celery

    return int(celery.main(args=args, standalone_mode=False) or 0)


def fork(target: Callable[[], int | None]) -> int:
    # The stop signals stay blocked in the child until it drops the parent's handler, so a signal
    # in that gap stops the child instead of setting a flag that nothing in the child reads.
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    pid = os.fork()
    if pid:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS)
        return pid
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS)
    # Isolate descendants so an old scheduler cannot retain the RedBeat lock after a restart.
    os.setpgid(0, 0)
    code = 1
    try:
        code = target() or 0
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except BaseException:
        import traceback

        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)


def signal_child(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def stop_leftovers(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def kill_processes_of_unprivileged_user() -> None:
    """Kill every process that runs as the unprivileged user, whatever its group or session.

    A Temporal worker can start a process in a new session, which its process group signal misses
    and which a separate container's exit used to clear. Only the Temporal worker runs as this user
    here, so a helper running as the same user reaches exactly those processes with kill(-1), which
    on Linux skips the caller and process 1.
    """
    if os.getuid() != 0:
        return
    user = pwd.getpwnam(UNPRIVILEGED_USER)
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setresgid(user.pw_gid, user.pw_gid, user.pw_gid)
            os.setresuid(user.pw_uid, user.pw_uid, user.pw_uid)
            os.kill(-1, signal.SIGKILL)
        finally:
            os._exit(0)
    os.waitpid(pid, 0)


def supervise(
    workers: dict[str, Callable[[], int | None]],
    resend_sigterm_to: str,
    resend_seconds: float,
    first_restart_delay: float = FIRST_RESTART_DELAY_SECONDS,
    max_restart_delay: float = MAX_RESTART_DELAY_SECONDS,
    healthy_run_seconds: float = HEALTHY_RUN_SECONDS,
    after_exit: dict[str, Callable[[], None]] | None = None,
) -> int:
    running: dict[int, tuple[str, float]] = {}
    restart_at = dict.fromkeys(workers, 0.0)
    restart_delay = dict.fromkeys(workers, first_restart_delay)
    stopping_with: int | None = None
    last_sigterm = 0.0
    exit_code = 0
    record_stop_signals()

    while True:
        now = time.monotonic()
        while stop_requests:
            sig = stop_requests.pop(0)
            if stopping_with is None:
                stopping_with = sig
                last_sigterm = now
                restart_at.clear()
            log(f"stopping with {signal.Signals(sig).name}")
            for pid in running:
                signal_child(pid, sig)
        if stopping_with is not None and not running:
            return exit_code

        for name, when in list(restart_at.items()):
            if when <= now:
                del restart_at[name]
                pid = fork(workers[name])
                running[pid] = (name, now)
                log(f"started the {name} worker as pid {pid}")

        resend_pid = next((pid for pid, (name, _) in running.items() if name == resend_sigterm_to), None)
        if stopping_with is not None and resend_pid is not None and now - last_sigterm >= resend_seconds:
            last_sigterm = now
            signal_child(resend_pid, signal.SIGTERM)

        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            pid = 0
        if pid == 0:
            time.sleep(POLL_SECONDS)
            continue
        if pid not in running:
            continue
        name, started = running.pop(pid)
        stop_leftovers(pid)
        if after_exit and name in after_exit:
            after_exit[name]()
        code = os.waitstatus_to_exitcode(status)
        if code < 0:
            code = 128 - code
        log(f"the {name} worker exited with {code}")
        if stopping_with is not None:
            exit_code = exit_code or code
            continue
        if now - started >= healthy_run_seconds:
            restart_delay[name] = first_restart_delay
        log(f"restarting the {name} worker in {restart_delay[name]:.0f}s")
        restart_at[name] = now + restart_delay[name]
        restart_delay[name] = min(restart_delay[name] * 2, max_restart_delay)


def main() -> int:
    celery_args = sys.argv[1:]
    # Without a handler, the container's main process ignores SIGTERM while the imports run.
    record_stop_signals()
    preloaded = preload()
    with TemporaryDirectory(prefix="posthog-temporal-") as runtime_dir:
        dirs = prepare_temporal_dirs(Path(runtime_dir))
        return supervise(
            {
                "temporal": lambda: run_temporal_worker("temporal" in preloaded, dirs),
                "celery": lambda: run_celery_worker(celery_args, "celery" in preloaded),
            },
            resend_sigterm_to="temporal",
            resend_seconds=TEMPORAL_SIGTERM_RESEND_SECONDS,
            after_exit={"temporal": kill_processes_of_unprivileged_user},
        )


if __name__ == "__main__":
    sys.exit(main())
