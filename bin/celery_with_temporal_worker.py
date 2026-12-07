#!/usr/bin/env python3
"""
Run the Celery worker and the Temporal Django worker in one container, sharing one copy of Django.

The parent imports Django, the Celery tasks, the Temporal worker command and the data import
sources once, freezes the garbage collector, then forks one child for each worker. The children
share the parent's memory pages until they write to them, so the second worker costs a fraction of
a separate container.

The parent only supervises, and it stays as it was after the imports. When a worker exits, the
parent forks a new one from that clean state, waiting longer after each quick failure, and the other
worker keeps running. So a Temporal server that is not ready yet does not take Celery down with it.

On SIGTERM or SIGINT the parent passes the signal to both workers, sends SIGTERM to the Temporal
worker again until it exits, as bin/temporal-django-worker does, and exits when both have exited.
bin/docker-worker-celery execs this as the container's main process, so it also reaps orphans.
"""

import gc
import os
import sys
import time
import signal
from collections.abc import Callable

# Celery binds the default metrics port, 8001, so the Temporal worker needs another one.
TEMPORAL_METRICS_PORT = os.environ.get("EMBEDDED_TEMPORAL_WORKER_METRICS_PORT", "8002")
TEMPORAL_SIGTERM_RESEND_SECONDS = float(os.environ.get("TEMPORAL_WORKER_SIGTERM_RESEND_INTERVAL_SECONDS", "30"))
FIRST_RESTART_DELAY_SECONDS = 1.0
MAX_RESTART_DELAY_SECONDS = 60.0
# A worker that ran this long before it exited starts the backoff again from the first delay.
HEALTHY_RUN_SECONDS = 60.0
POLL_SECONDS = 0.1
STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}

# The handler only records the signal. The supervisor loop acts on it, because logging or signalling
# from inside a handler can interrupt the same work in the loop.
stop_requests: list[int] = []


def record_stop_signals() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, lambda received, _frame: stop_requests.append(received))


def log(message: str) -> None:
    print(f"[celery_with_temporal_worker] {message}", flush=True)  # noqa: T201


def preload() -> None:
    # Python puts this script's folder on the path, not the working directory that holds the app.
    sys.path.insert(0, os.getcwd())
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
    gc.disable()
    try:
        import django

        django.setup()

        from django.conf import settings

        from posthog.celery import app

        app.loader.import_default_modules()

        from posthog.management.commands.start_temporal_worker import (
            WORKFLOWS_DICT,
            preload_data_import_sources,
            workflows_include_data_import_syncs,
        )

        # The Temporal command imports these again in the child, which then costs nothing. If the
        # import fails here, Celery still starts and the Temporal child tries again on its own.
        if workflows_include_data_import_syncs(list(WORKFLOWS_DICT.get(settings.TEMPORAL_TASK_QUEUE, []))):
            try:
                preload_data_import_sources()
            except Exception as e:
                log(f"could not preload the data import sources, so the Temporal worker will: {e!r}")
    finally:
        gc.collect()
        gc.freeze()
        gc.enable()

    # Each child opens its own connections; a socket shared across a fork corrupts both sides.
    from django.db import connections

    connections.close_all()


def run_temporal_worker() -> int:
    from django.core.management import call_command

    from posthog.clickhouse.query_tagging import Feature, Product, tags_context

    with tags_context(product=Product.INTERNAL, feature=Feature.MANAGEMENT_COMMAND):
        call_command("start_temporal_worker", "--metrics-port", TEMPORAL_METRICS_PORT)
    return 0


def run_celery_worker(celery_args: list[str]) -> int:
    from posthog.celery import app

    app.worker_main(argv=["worker", *celery_args])
    return 0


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
    # Its own process group lets the parent stop whatever the worker leaves behind, such as the
    # embedded Celery scheduler after the Celery main process is killed.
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


def supervise(
    workers: dict[str, Callable[[], int | None]],
    resend_sigterm_to: str,
    resend_seconds: float,
    first_restart_delay: float = FIRST_RESTART_DELAY_SECONDS,
    max_restart_delay: float = MAX_RESTART_DELAY_SECONDS,
    healthy_run_seconds: float = HEALTHY_RUN_SECONDS,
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
            # A repeated signal goes to the workers too. Celery shuts down at once on a second one.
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
            # Both workers are waiting to restart, so there is no child to wait for.
            pid = 0
        if pid == 0:
            time.sleep(POLL_SECONDS)
            continue
        # As the container's main process this also reaps orphaned grandchildren, which it ignores.
        if pid not in running:
            continue
        name, started = running.pop(pid)
        stop_leftovers(pid)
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
    preload()
    return supervise(
        {"temporal": run_temporal_worker, "celery": lambda: run_celery_worker(celery_args)},
        resend_sigterm_to="temporal",
        resend_seconds=TEMPORAL_SIGTERM_RESEND_SECONDS,
    )


if __name__ == "__main__":
    sys.exit(main())
