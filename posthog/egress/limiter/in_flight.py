"""A shared cap on requests in flight, for a vendor that limits simultaneous requests.

A rate window counts request starts, so it cannot see a slow call that is still running. This module holds a slot
for the whole request in a Redis sorted set. Each member is a lease, scored by the time it expires, so a slot held by
a worker that died frees itself when its lease runs out.

Lanes work as in the rate budget: a call must leave its lane's reserve free, so ``BATCH`` traffic cannot take the
slots a ``NORMAL`` caller needs.

When Redis cannot answer, the slot is refused. A per-process count cannot see the other workers, and a call that
needs a slot can wait.
"""

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import structlog
from redis.exceptions import RedisError

from posthog.dataclasses import frozen
from posthog.rate_budgets.policies import held_back_units
from posthog.redis import get_client

logger = structlog.get_logger(__name__)

_KEY_PREFIX = "egress_in_flight"

# Drop the expired leases, then add this lease only if the live ones leave room for it. One script, so two workers
# cannot both see the last free slot.
_ACQUIRE = """
local key, now, expires_at, capacity, token, ttl = KEYS[1], tonumber(ARGV[1]), ARGV[2], tonumber(ARGV[3]), ARGV[4], ARGV[5]
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) >= capacity then
    return 0
end
redis.call('ZADD', key, expires_at, token)
redis.call('EXPIRE', key, ttl)
return 1
"""


@frozen
class InFlightLimit:
    """At most ``capacity`` requests in flight under ``key``. ``lease_seconds`` must outlast the longest request,
    or a slow request loses its slot while it still runs."""

    key: str
    capacity: int
    lease_seconds: int

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError(f"capacity must be >= 1, got {self.capacity}")
        if self.lease_seconds < 1:
            raise ValueError(f"lease_seconds must be >= 1, got {self.lease_seconds}")

    def _redis_key(self) -> str:
        return f"{_KEY_PREFIX}:{self.key}"


@contextmanager
def in_flight_slot(limit: InFlightLimit, *, hold_back: float) -> Iterator[bool]:
    """Yield True while this caller holds a slot, or False when no slot is free for its lane or Redis cannot
    answer. The slot is freed on exit."""
    token = uuid.uuid4().hex
    now = time.time()
    capacity = limit.capacity - held_back_units(hold_back, limit.capacity)
    try:
        granted = bool(
            get_client().eval(
                _ACQUIRE,
                1,
                limit._redis_key(),
                now,
                now + limit.lease_seconds,
                capacity,
                token,
                limit.lease_seconds,
            )
        )
    except RedisError:
        logger.warning("egress_in_flight_redis_unavailable", key=limit.key)
        granted = False
    try:
        yield granted
    finally:
        if granted:
            try:
                get_client().zrem(limit._redis_key(), token)
            except RedisError:
                # The lease expires on its own, so the slot comes back after lease_seconds.
                logger.warning("egress_in_flight_release_failed", key=limit.key)
