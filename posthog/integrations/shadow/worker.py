"""Runs shadow read jobs off the user path, on one daemon thread per process.

A job is a `ShadowJob`: the integration `kind`, the `operation` name for logs, and a `run` callable
with no arguments. The caller builds the job on its own thread from a plain-data snapshot of the
primary result. `run` does all the I/O: flag checks, the service call, the compare and the count of
its outcome with `metrics.count`. The worker counts two outcomes itself:

- `dropped_queue_full` when `submit` finds the queue full.
- `error` when `run` raises.

`submit` never raises and never blocks on the queue. The worker starts its thread at the first submit.
A forked child process does not get the parent's thread, so the worker keeps the pid that started the
thread, and a submit from a new pid makes a new queue and a new thread. The single thread also keeps
one shadow request in flight per process.

Tests use `ShadowWorker(autostart=False)` and `drain()`, which runs the queued jobs on the test thread.
"""

import os
import queue
import threading
from collections.abc import Callable

from django.db import connections

import structlog

from posthog.dataclasses import frozen
from posthog.integrations.shadow import metrics
from posthog.integrations.shadow._locks import ForkSafeLock
from posthog.integrations.shadow.outcomes import ShadowOutcome

logger = structlog.get_logger(__name__)

QUEUE_SIZE = 100
THREAD_NAME = "integrations-shadow-worker"


@frozen
class ShadowJob:
    kind: str
    operation: str
    run: Callable[[], None]


_STOP = object()


@frozen(frozen=False)
class _ProcessState:
    pid: int
    jobs: queue.Queue
    thread: threading.Thread | None


class ShadowWorker:
    def __init__(self, *, queue_size: int = QUEUE_SIZE, autostart: bool = True) -> None:
        self._queue_size = queue_size
        self._autostart = autostart
        self._lock = ForkSafeLock()
        self._state: _ProcessState | None = None

    def submit(self, job: ShadowJob) -> None:
        try:
            self._current_state().jobs.put_nowait(job)
        except queue.Full:
            metrics.count(job.kind, ShadowOutcome.DROPPED_QUEUE_FULL)
        except Exception as err:
            logger.warning("integrations_shadow_submit_failed", kind=job.kind, error_type=type(err).__name__)

    def drain(self) -> None:
        state = self._state
        if state is None:
            return
        while True:
            try:
                job = state.jobs.get_nowait()
            except queue.Empty:
                return
            if job is not _STOP:
                self._run(job)

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the thread after the jobs already in the queue. Returns False when the thread did not end in time."""
        with self._lock:
            state = self._state
            self._state = None
        if state is None or state.thread is None or state.pid != os.getpid():
            return True
        try:
            state.jobs.put(_STOP, timeout=timeout)
        except queue.Full:
            return False
        state.thread.join(timeout)
        return not state.thread.is_alive()

    def _current_state(self) -> _ProcessState:
        pid = os.getpid()
        state = self._state
        if state is not None and state.pid == pid:
            return state
        with self._lock:
            state = self._state
            if state is None or state.pid != pid:
                state = _ProcessState(pid=pid, jobs=queue.Queue(maxsize=self._queue_size), thread=None)
                if self._autostart:
                    state.thread = threading.Thread(target=self._loop, args=(state,), name=THREAD_NAME, daemon=True)
                    state.thread.start()
                self._state = state
            return state

    def _loop(self, state: _ProcessState) -> None:
        while self._serve_next(state):
            pass

    def _serve_next(self, state: _ProcessState) -> bool:
        # A job holds a sample with decrypted credentials. This frame ends after each job, so the
        # thread holds no job while it waits for the next one.
        job = state.jobs.get()
        if job is _STOP:
            return False
        self._run(job)
        _close_thread_connections()
        # A thread of an older pid serves a queue that no submit reaches any more.
        return os.getpid() == state.pid

    def _run(self, job: ShadowJob) -> None:
        try:
            job.run()
        except Exception as err:
            # The error message can hold credential values, so the log names the error type only.
            logger.warning(
                "integrations_shadow_job_failed",
                kind=job.kind,
                operation=job.operation,
                error_type=type(err).__name__,
            )
            metrics.count(job.kind, ShadowOutcome.ERROR)


def _close_thread_connections() -> None:
    try:
        connections.close_all()
    except Exception as err:
        logger.warning("integrations_shadow_close_connections_failed", error_type=type(err).__name__)
