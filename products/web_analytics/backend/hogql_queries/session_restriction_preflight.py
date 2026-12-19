import json
import time
import hashlib
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Optional

import structlog
from redis.exceptions import LockError

from posthog import redis
from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)

# The sessions subquery reads each period with this many extra days in total, before and after it.
SESSION_BUFFER_DAYS_PER_PERIOD = 6

# A stale count can only misjudge the cost of a read, because the restriction never changes a result.
COUNTS_TTL_SECONDS = 60 * 60
SESSIONS_PER_DAY_TTL_SECONDS = 24 * 60 * 60

# One dashboard load starts several reads with the same range and filters at the same moment. The first one
# counts, and the others wait for its result. A waiter that sees no result in time declines the restriction,
# because a second count of the same key would add load while the first one is still running.
COUNT_LOCK_TTL_SECONDS = 30
COUNT_WAIT_SECONDS = 15.0
COUNT_POLL_SECONDS = 0.1

# The cache is optional, so a Redis that stops answering must cost a read much less than the count it saves.
REDIS_TIMEOUT_SECONDS = 0.25

# An estimate describes the team's current volume, so only a range that ends within this time of now teaches one.
ESTIMATE_MAX_RANGE_AGE = timedelta(days=1)


@frozen
class SessionCounts:
    matching: int
    in_range: int


@frozen
class CountsLookup:
    counts: Optional[SessionCounts]
    cached: bool
    # Another read was still counting this key when the wait ended.
    count_in_flight: bool = False


def _client() -> Any:
    return redis.get_client(socket_timeout=REDIS_TIMEOUT_SECONDS, socket_connect_timeout=REDIS_TIMEOUT_SECONDS)


def range_teaches_estimates(date_from: datetime, date_to: datetime, now: datetime) -> bool:
    """Whether a count of this range may set the team's per-day estimates.

    A range from before the team had traffic would store a zero estimate, and every later read would then skip its
    count as too small until the estimate expired.
    """
    return date_from <= date_to and date_to >= now - ESTIMATE_MAX_RANGE_AGE


def estimated_sessions_in_range(sessions_per_day: float, days: int, periods: int) -> float:
    return sessions_per_day * (days + SESSION_BUFFER_DAYS_PER_PERIOD) * periods


def range_too_small_to_restrict(
    sessions_per_day: Optional[float], days: int, periods: int, *, min_sessions_in_range: int
) -> bool:
    if sessions_per_day is None:
        return False
    # Half of the minimum the restriction needs. The margin covers a team whose daily sessions grew since the
    # estimate was stored, so a range near the minimum still gets a real count.
    return estimated_sessions_in_range(sessions_per_day, days, periods) < min_sessions_in_range / 2


def sessions_per_day_from_counts(in_range: int, days: int, periods: int) -> float:
    return in_range / ((days + SESSION_BUFFER_DAYS_PER_PERIOD) * periods)


def hash_filters(filters: list[Any]) -> str:
    serialized = [f.model_dump(mode="json", exclude_none=True) if hasattr(f, "model_dump") else f for f in filters]
    canonical = sorted(json.dumps(f, sort_keys=True, default=str) for f in serialized)
    return hashlib.sha256(json.dumps(canonical).encode()).hexdigest()[:16]


def counts_cache_key(
    *, team_id: int, sessions_table: str, periods: list[tuple[datetime, datetime]], filters_hash: str
) -> str:
    # The count reads the exact bounds, so two ranges inside the same calendar days must not share a count.
    period_part = "|".join(f"{date_from.isoformat()}~{date_to.isoformat()}" for date_from, date_to in periods)
    return f"web_analytics:session_restriction:counts:{team_id}:{sessions_table}:{period_part}:{filters_hash}"


def matching_certainly_over_cap(
    web_sessions_per_day: Optional[float], days: int, periods: int, *, max_matching_sessions: int
) -> bool:
    if web_sessions_per_day is None:
        return False
    # One and a half times the cap. The margin covers a team whose daily web sessions fell since the estimate was
    # stored, so a range near the cap still gets a real count.
    return web_sessions_per_day * days * periods > max_matching_sessions * 1.5


def web_sessions_per_day_from_counts(matching: int, days: int, periods: int) -> float:
    return matching / (days * periods)


def _sessions_per_day_key(team_id: int, sessions_table: str) -> str:
    return f"web_analytics:session_restriction:sessions_per_day:{team_id}:{sessions_table}"


# The events side counts the matching sessions, so this estimate does not depend on the sessions table.
def _web_sessions_per_day_key(team_id: int) -> str:
    return f"web_analytics:session_restriction:web_sessions_per_day:{team_id}"


def _read_estimate(key: str, team_id: int) -> Optional[float]:
    try:
        raw = _client().get(key)
        return float(raw) if raw is not None else None
    except Exception:
        logger.exception("web_analytics_session_restriction_size_estimate_read_failed", team_id=team_id)
        return None


def _write_estimate(key: str, team_id: int, value: float) -> None:
    try:
        _client().set(key, repr(value), ex=SESSIONS_PER_DAY_TTL_SECONDS)
    except Exception:
        logger.exception("web_analytics_session_restriction_size_estimate_write_failed", team_id=team_id)


def cached_sessions_per_day(team_id: int, sessions_table: str) -> Optional[float]:
    return _read_estimate(_sessions_per_day_key(team_id, sessions_table), team_id)


def store_sessions_per_day(team_id: int, sessions_table: str, sessions_per_day: float) -> None:
    _write_estimate(_sessions_per_day_key(team_id, sessions_table), team_id, sessions_per_day)


def cached_web_sessions_per_day(team_id: int) -> Optional[float]:
    return _read_estimate(_web_sessions_per_day_key(team_id), team_id)


def store_web_sessions_per_day(team_id: int, web_sessions_per_day: float) -> None:
    _write_estimate(_web_sessions_per_day_key(team_id), team_id, web_sessions_per_day)


def _decode(raw: Any) -> Optional[SessionCounts]:
    if raw is None:
        return None
    payload = json.loads(raw)
    return SessionCounts(matching=int(payload["matching"]), in_range=int(payload["in_range"]))


def lookup_session_counts(
    key: str,
    count: Callable[[], Optional[SessionCounts]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CountsLookup:
    """Return the session counts for `key`: from the cache, from a concurrent read's count, or from `count`.

    Any Redis failure falls back to `count`, so the cache can only remove a preflight, never block a read.
    """
    lock: Any = None
    is_leader = False
    try:
        client = _client()
        cached = _decode(client.get(key))
        if cached is not None:
            return CountsLookup(counts=cached, cached=True)
        # The lock carries a token, so a read whose lease expired cannot release the lock of the read that took over.
        lock = client.lock(f"{key}:lock", timeout=COUNT_LOCK_TTL_SECONDS)
        is_leader = bool(lock.acquire(blocking=False))
        # A deadline, and not a number of polls, so that slow Redis calls count against the wait as well.
        deadline = clock() + COUNT_WAIT_SECONDS
        while not is_leader:
            if clock() >= deadline:
                return CountsLookup(counts=None, cached=False, count_in_flight=True)
            sleep(COUNT_POLL_SECONDS)
            cached = _decode(client.get(key))
            if cached is not None:
                return CountsLookup(counts=cached, cached=True)
            # A free lock without a result means the leader's count failed. The waiter that takes the lock counts
            # next, and the other waiters keep waiting for it.
            is_leader = bool(lock.acquire(blocking=False))
        # Another read can store its result and release the lock between this read's last look at the cache and
        # its acquisition of the lock.
        cached = _decode(client.get(key))
        if cached is not None:
            _release(lock)
            return CountsLookup(counts=cached, cached=True)
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_cache_read_failed")
        try:
            return CountsLookup(counts=count(), cached=False)
        finally:
            # Redis can fail after this read took the lock. A lock left behind would make later reads wait for
            # a count that nobody stores.
            if is_leader:
                _release(lock)

    try:
        counts = count()
        # The result is stored before the lock is released, so a waiter never sees neither of them.
        if counts is not None:
            _store(key, counts)
    finally:
        if is_leader:
            _release(lock)
    return CountsLookup(counts=counts, cached=False)


def _store(key: str, counts: SessionCounts) -> None:
    try:
        _client().set(
            key, json.dumps({"matching": counts.matching, "in_range": counts.in_range}), ex=COUNTS_TTL_SECONDS
        )
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_cache_write_failed")


def _release(lock: Any) -> None:
    try:
        lock.release()
    except LockError:
        # The lease expired during the count. The lock, if one exists, belongs to another read now.
        pass
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_lock_release_failed")
