import contextvars
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from types import TracebackType
from typing import Self, TypeVar

from django.db import connections

from posthog.settings import TEST

_T = TypeVar("_T")

# One request waits on at most this many reads at once.
MAX_BACKGROUND_READS = 2


class BackgroundReads:
    """Runs reads on worker threads, so a request does its own lookups while they run.

    Each read runs in a copy of the caller's context, so the query tags and the trace of the request reach it. A worker
    closes its Postgres connections when a read ends, because Django opens one for each thread. Leaving the block waits
    for every read it started.

    Under TEST a read runs when it starts, because a worker's own connection cannot see the rows of the test transaction.
    """

    def __init__(self) -> None:
        self._pool = (
            None
            if TEST
            else ThreadPoolExecutor(max_workers=MAX_BACKGROUND_READS, thread_name_prefix="anomaly-search-read")
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)

    def start(self, read: Callable[[], _T]) -> Future[_T]:
        if self._pool is None:
            future: Future[_T] = Future()
            try:
                future.set_result(read())
            except Exception as error:
                future.set_exception(error)
            return future
        return self._pool.submit(contextvars.copy_context().run, _run, read)


def _run(read: Callable[[], _T]) -> _T:
    try:
        return read()
    finally:
        connections.close_all()
