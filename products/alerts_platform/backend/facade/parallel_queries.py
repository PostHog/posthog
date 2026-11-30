"""Runs a batch's per-check queries side by side, each holding a token from a fair-share pool.

A token is taken just before a query starts and released when it returns, so the tokens held are
the queries in flight across the fleet, and a freed token goes to the next query that asks, from
this batch or another team's.

A batch's queries run on threads inside its activity, not as one activity each, because a query
takes far less time than the Temporal scheduling an activity per check would add.
"""

import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from threading import BoundedSemaphore
from typing import Generic, TypeVar

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.fair_share_pool import (
    FairSharePool,
    PoolToken,
    release_token,
    wait_for_token,
)

T = TypeVar("T")
R = TypeVar("R")


@frozen
class StartedQuery(Generic[T, R]):
    item: T
    result: R | None
    # Set instead of `result` when the query raised, so the caller decides what a failure records.
    error: BaseException | None


@frozen
class ParallelQueries(Generic[T, R]):
    started: tuple[StartedQuery[T, R], ...]
    # Items no query started for, because the budget ended or no token came. They keep their due time.
    unstarted: int


def rotated(items: Sequence[T], cutoff: datetime) -> list[T]:
    """The items starting at a different one each minute. Due checks load in id order, so without
    this the same checks would always be the ones a budget leaves for a later tick."""
    if not items:
        return []
    first = int(cutoff.timestamp() // 60) % len(items)
    return [*items[first:], *items[:first]]


def run_queries(
    items: Sequence[T],
    query: Callable[[T, float], R],
    *,
    pool: FairSharePool,
    team_id: int,
    concurrency: int,
    deadline: float,
    first_token_by: float,
    max_query_seconds: float,
    min_query_seconds: float,
) -> ParallelQueries[T, R]:
    """Runs `query(item, timeout_seconds)` for each item in order, up to `concurrency` at once.

    `deadline` and `first_token_by` are `time.monotonic()` instants. No query starts with less than
    `min_query_seconds` left before `deadline`, and each one gets at most the time left, so the batch
    ends near `deadline` however its queries run. A batch that has no token by `first_token_by`
    stops, so a full pool costs it that wait and not its whole budget. After the first token, the
    batch waits for tokens until the deadline, because the pool frees one each time a query ends.
    """
    lanes = BoundedSemaphore(concurrency)
    started: list[tuple[T, Future[R]]] = []
    has_held_token = False
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="alert-queries") as executor:
        for item in items:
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
            started.append(
                (item, executor.submit(_run_one, query, item, min(max_query_seconds, remaining), pool, token, lanes))
            )
    return ParallelQueries(
        started=tuple(_started(item, future) for item, future in started),
        unstarted=len(items) - len(started),
    )


def _run_one(
    query: Callable[[T, float], R],
    item: T,
    timeout_seconds: float,
    pool: FairSharePool,
    token: PoolToken,
    lanes: BoundedSemaphore,
) -> R:
    try:
        return query(item, timeout_seconds)
    finally:
        release_token(pool, token)
        lanes.release()


def _started(item: T, future: "Future[R]") -> StartedQuery[T, R]:
    error = future.exception()
    return StartedQuery(item=item, result=None if error is not None else future.result(), error=error)
