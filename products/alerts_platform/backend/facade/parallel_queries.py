"""Runs a batch's per-check queries side by side, each holding a token from a fair-share pool.

A token is taken just before a query starts and released when it returns, so the tokens held are
the queries in flight across the fleet, and a freed token goes to the next query that asks, from
this batch or another team's.

A batch's queries run on threads inside its activity, not as one activity each, because a query
takes far less time than the Temporal scheduling an activity per check would add.

Queries are named by their index in the caller's list. The caller's query function keeps what it
needs from each response, and `on_done` consumes it on the calling thread as each query ends, so a
batch holds about one result per lane rather than every result until it ends.
"""

import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime
from threading import BoundedSemaphore

from django.db import connections

import structlog

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.fair_share_pool import (
    FairSharePool,
    PoolToken,
    release_token,
    wait_for_token,
)

logger = structlog.get_logger(__name__)


@frozen
class StartedQuery:
    index: int
    # Set when the query raised, so the caller decides what the failure records.
    error: BaseException | None


@frozen
class ParallelQueries:
    started: tuple[StartedQuery, ...]
    # Queries that never started, because the budget ended or no token came. Their checks keep their due time.
    unstarted: int


def rotation_start(count: int, cutoff: datetime) -> int:
    """The index to start a batch at, a different one each minute. Due checks load in id order, so
    without this the same checks would always be the ones a budget leaves for a later tick."""
    return int(cutoff.timestamp() // 60) % count if count else 0


def run_queries(
    count: int,
    query: Callable[[int, float], None],
    on_done: Callable[[StartedQuery], None],
    *,
    pool: FairSharePool,
    team_id: int,
    concurrency: int,
    deadline: float,
    first_token_by: float,
    max_query_seconds: float,
    min_query_seconds: float,
) -> ParallelQueries:
    """Runs `query(index, timeout_seconds)` for each index from 0 to `count - 1` in order, up to
    `concurrency` at once, and calls `on_done` on the calling thread as each one ends.

    `deadline` and `first_token_by` are `time.monotonic()` instants. No query starts with less than
    `min_query_seconds` left before `deadline`, and each one gets at most the time left, so the batch
    ends near `deadline` however its queries run. A batch that has no token by `first_token_by`
    stops, so a full pool costs it that wait and not its whole budget. After the first token, the
    batch waits for tokens until the deadline, because the pool frees one each time a query ends.
    """
    lanes = BoundedSemaphore(concurrency)
    running: dict[Future[None], int] = {}
    started: list[StartedQuery] = []

    def finish(done: set[Future[None]]) -> None:
        for future in sorted(done, key=running.__getitem__):
            ended = StartedQuery(index=running.pop(future), error=future.exception())
            started.append(ended)
            on_done(ended)

    has_held_token = False
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="alert-queries") as executor:
        for index in range(count):
            finish(wait(running, timeout=0).done)
            last_start = deadline - min_query_seconds
            if not lanes.acquire(timeout=max(0.0, last_start - time.monotonic())):
                break
            token = wait_for_token(
                pool, team_id, until=last_start if has_held_token else min(first_token_by, last_start)
            )
            remaining = deadline - time.monotonic()
            if token is None or remaining < min_query_seconds:
                if token is not None:
                    release_token(pool, token)
                lanes.release()
                break
            has_held_token = True
            future = executor.submit(_run_one, query, index, min(max_query_seconds, remaining), pool, token, lanes)
            running[future] = index
        while running:
            finish(wait(running, return_when=FIRST_COMPLETED).done)
    return ParallelQueries(
        started=tuple(sorted(started, key=lambda ended: ended.index)),
        unstarted=count - len(started),
    )


def _run_one(
    query: Callable[[int, float], None],
    index: int,
    timeout_seconds: float,
    pool: FairSharePool,
    token: PoolToken,
    lanes: BoundedSemaphore,
) -> None:
    try:
        query(index, timeout_seconds)
    finally:
        # Released before the cleanup, so another query can use the token while this thread closes
        # connections. The lane stays held until the thread is free to run the next query.
        release_token(pool, token)
        try:
            # Each batch starts fresh threads, so a connection a query opened here would never be reused.
            connections.close_all()
        except Exception:
            logger.exception("alerts_platform.query_thread_close_failed")
        finally:
            lanes.release()
