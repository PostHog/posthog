import threading
import contextvars
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from types import TracebackType
from typing import Any, Self, TypeVar

from django.db import connections

from posthog.settings import TEST

_T = TypeVar("_T")

# The most reads that run on worker threads at once in one process, across every request it serves.
MAX_BACKGROUND_READS = 8

_POOL = ThreadPoolExecutor(max_workers=MAX_BACKGROUND_READS, thread_name_prefix="anomaly-search-read")
_SLOTS = threading.BoundedSemaphore(MAX_BACKGROUND_READS)


class BackgroundReads:
    """Runs reads on worker threads, so a request does its own lookups while they run.

    The workers come from one pool for the process. A read that finds every worker busy runs in the caller when it
    starts, so it never waits in a queue and the number of threads stays fixed however many requests arrive.

    Each read runs in a copy of the caller's context, so the query tags and the trace of the request reach it. A worker
    closes its Postgres connections when a read ends, because Django opens one for each thread. Leaving the block waits
    for every read this block started, and for no other.

    Under TEST a read runs in the caller, because a worker's own connection cannot see the rows of the test transaction.
    """

    def __init__(self) -> None:
        self._started: list[Future[Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        wait(self._started)

    def start(self, read: Callable[[], _T]) -> Future[_T]:
        if TEST or not _SLOTS.acquire(blocking=False):
            return _run_here(read)
        context = contextvars.copy_context()

        def run() -> _T:
            return _run(context, read)

        future = _POOL.submit(run)
        self._started.append(future)
        return future


def _run_here(read: Callable[[], _T]) -> Future[_T]:
    future: Future[_T] = Future()
    try:
        future.set_result(read())
    except Exception as error:
        future.set_exception(error)
    return future


def _run(context: contextvars.Context, read: Callable[[], _T]) -> _T:
    # The slot is free again before the future holds the result, so a caller that read the result can start another.
    try:
        return context.run(read)
    finally:
        connections.close_all()
        _SLOTS.release()
