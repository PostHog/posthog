import json
import time
import hashlib
from collections.abc import Callable
from typing import Any, Optional

import structlog

from posthog import redis
from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)

# The sessions subquery reads each period with this many extra days in total, before and after it.
SESSION_BUFFER_DAYS_PER_PERIOD = 6

# A stale count can only misjudge the cost of a read, because the restriction never changes a result.
COUNTS_TTL_SECONDS = 60 * 60
SESSIONS_PER_DAY_TTL_SECONDS = 24 * 60 * 60

# One dashboard load starts several reads with the same range and filters at the same moment. The first one
# counts, and the others wait for its result. The lock outlives the slowest count a read can wait for, and a
# waiter that sees no result in time counts for itself.
COUNT_LOCK_TTL_SECONDS = 30
COUNT_WAIT_SECONDS = 15.0
COUNT_POLL_SECONDS = 0.1


@frozen
class SessionCounts:
    matching: int
    in_range: int


@frozen
class CountsLookup:
    counts: Optional[SessionCounts]
    cached: bool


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


def counts_cache_key(*, team_id: int, sessions_table: str, periods: list[tuple[str, str]], filters_hash: str) -> str:
    period_part = "|".join(f"{date_from}:{date_to}" for date_from, date_to in periods)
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
        raw = redis.get_client().get(key)
        return float(raw) if raw is not None else None
    except Exception:
        logger.exception("web_analytics_session_restriction_size_estimate_read_failed", team_id=team_id)
        return None


def _write_estimate(key: str, team_id: int, value: float) -> None:
    try:
        redis.get_client().set(key, repr(value), ex=SESSIONS_PER_DAY_TTL_SECONDS)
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
) -> CountsLookup:
    """Return the session counts for `key`: from the cache, from a concurrent read's count, or from `count`.

    Any Redis failure falls back to `count`, so the cache can only remove a preflight, never block a read.
    """
    lock_key = f"{key}:lock"
    try:
        client = redis.get_client()
        cached = _decode(client.get(key))
        if cached is not None:
            return CountsLookup(counts=cached, cached=True)
        is_leader = bool(client.set(lock_key, "1", nx=True, ex=COUNT_LOCK_TTL_SECONDS))
        if not is_leader:
            for _ in range(int(COUNT_WAIT_SECONDS / COUNT_POLL_SECONDS)):
                sleep(COUNT_POLL_SECONDS)
                cached = _decode(client.get(key))
                if cached is not None:
                    return CountsLookup(counts=cached, cached=True)
                # The leader released the lock without a result: its count failed, so waiting longer cannot help.
                if not client.exists(lock_key):
                    break
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_cache_read_failed")
        return CountsLookup(counts=count(), cached=False)

    try:
        counts = count()
        # The result is stored before the lock is released, so a waiter never sees neither of them.
        if counts is not None:
            _store(key, counts)
    finally:
        if is_leader:
            _release(lock_key)
    return CountsLookup(counts=counts, cached=False)


def _store(key: str, counts: SessionCounts) -> None:
    try:
        redis.get_client().set(
            key, json.dumps({"matching": counts.matching, "in_range": counts.in_range}), ex=COUNTS_TTL_SECONDS
        )
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_cache_write_failed")


def _release(lock_key: str) -> None:
    try:
        redis.get_client().delete(lock_key)
    except Exception:
        logger.exception("web_analytics_session_restriction_counts_lock_release_failed")
