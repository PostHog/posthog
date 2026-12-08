"""Redis-backed token bucket for rate limiting.

A bucket holds up to ``burst`` tokens and refills continuously at
``per_hour / 3600`` tokens per second. Continuous refill is what a fixed
window cannot give: no 2x burst across a window boundary, no lockout until
the top of the hour, and ``retry_after`` is the real per-caller wait for the
next token rather than the time to the window edge.

Custom Lua rather than the vendored ``limits`` library because ``limits``
offers only window strategies (fixed/moving/sliding) with no token bucket and
no way to refund a charge, and stock Redis has no native rate-limit command.
The check-refill-and-charge sequence must be atomic across concurrent web
workers, which is exactly what a server-side script provides; ``limits``
ships its own Lua for the same reason.

Callers decide what happens when Redis can't answer: every operation returns
``BucketUnavailable`` instead of raising, so an endpoint can fail open (most
should) or fall through to a durable check without this module choosing for
them. Deliberately metric-free; counters belong with the consumer that knows
the endpoint and tier being limited.
"""

from __future__ import annotations

import math
import time
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING

import structlog
from redis.commands.core import Script
from redis.exceptions import RedisError

from posthog.dataclasses import frozen
from posthog.redis import get_client

if TYPE_CHECKING:
    from redis import Redis

logger = structlog.get_logger(__name__)


@frozen
class Budget:
    # Capacity: the most tokens the bucket can hold, so the biggest burst a caller gets.
    burst: int
    # Refill rate, as tokens per hour.
    per_hour: int

    def __post_init__(self) -> None:
        if self.burst < 1:
            raise ValueError(f"burst must be >= 1, got {self.burst}")
        if self.per_hour < 1:
            raise ValueError(f"per_hour must be >= 1, got {self.per_hour}")

    @property
    def refill_per_second(self) -> float:
        return self.per_hour / 3600.0


@frozen
class BucketDecision:
    allowed: bool
    # Whole tokens currently available. ``limit`` is the capacity (``burst``),
    # matching RateLimit-Limit/Remaining header semantics for token buckets.
    remaining: int
    limit: int
    # Seconds until the next token exists (0 when allowed). Whole seconds,
    # rounded up, so a Retry-After header never tells a caller to retry early.
    retry_after: int
    # Seconds until the bucket is full again.
    reset: int


@frozen
class BucketUnavailable:
    """Redis could not answer. The caller chooses fail-open or a durable fallback."""

    error: str


# KEYS[1] bucket hash. ARGV: capacity, refill_per_sec, cost, now_ms.
# Returns {allowed, remaining_floor, retry_after_ms, reset_ms}.
_CONSUME_LUA = """
local capacity = tonumber(ARGV[1])
local refill_per_sec = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
    tokens = capacity
    ts = now_ms
end

-- Clamp a backwards clock (web workers supply now_ms and may disagree by a
-- little) so a skewed worker can neither mint free tokens nor wipe accrual.
if now_ms < ts then
    now_ms = ts
end
tokens = math.min(capacity, tokens + ((now_ms - ts) / 1000.0) * refill_per_sec)

local allowed = 0
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
end

redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now_ms)
-- Self-expire once the bucket would be full anyway, so idle keys don't accumulate.
redis.call('PEXPIRE', KEYS[1], math.ceil((capacity / refill_per_sec) * 1000) + 60000)

local retry_after_ms = 0
if allowed == 0 then
    retry_after_ms = math.ceil(((cost - tokens) / refill_per_sec) * 1000)
end
local reset_ms = math.ceil(((capacity - tokens) / refill_per_sec) * 1000)
return {allowed, math.floor(tokens), retry_after_ms, reset_ms}
"""

# KEYS[1] bucket hash. ARGV: capacity, cost.
# A missing key means the bucket is already full, so there is nothing to give back.
_REFUND_LUA = """
local capacity = tonumber(ARGV[1])
local cost = tonumber(ARGV[2])
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens'))
if tokens == nil then
    return capacity
end
tokens = math.min(capacity, tokens + cost)
redis.call('HSET', KEYS[1], 'tokens', tokens)
return math.floor(tokens)
"""


@frozen
class _Scripts:
    consume: Script
    refund: Script


_registered_scripts: _Scripts | None = None


def _scripts() -> _Scripts:
    global _registered_scripts
    if _registered_scripts is None:
        client = get_client()
        _registered_scripts = _Scripts(
            consume=client.register_script(_CONSUME_LUA),
            refund=client.register_script(_REFUND_LUA),
        )
    return _registered_scripts


def consume(
    key: str, budget: Budget, cost: int = 1, *, client: Redis | None = None
) -> BucketDecision | BucketUnavailable:
    """Atomically refill the bucket and take ``cost`` tokens if available."""
    if cost < 1 or cost > budget.burst:
        raise ValueError(f"cost must be between 1 and burst ({budget.burst}), got {cost}")
    consume_script = client.register_script(_CONSUME_LUA) if client is not None else _scripts().consume
    try:
        allowed, remaining, retry_after_ms, reset_ms = consume_script(
            keys=[key],
            args=[budget.burst, budget.refill_per_second, cost, int(time.time() * 1000)],
        )
    except RedisError as e:
        logger.warning("token_bucket_unavailable", key=key, operation="consume", error=str(e))
        return BucketUnavailable(error=str(e))
    return BucketDecision(
        allowed=bool(allowed),
        remaining=int(remaining),
        limit=budget.burst,
        retry_after=math.ceil(retry_after_ms / 1000),
        reset=math.ceil(reset_ms / 1000),
    )


def refund(key: str, budget: Budget, cost: int = 1) -> int | BucketUnavailable:
    """Give ``cost`` tokens back, capped at capacity. Returns the new whole-token count."""
    if cost < 1:
        raise ValueError(f"cost must be >= 1, got {cost}")
    refund_script = _scripts().refund
    try:
        return int(refund_script(keys=[key], args=[budget.burst, cost]))
    except RedisError as e:
        logger.warning("token_bucket_unavailable", key=key, operation="refund", error=str(e))
        return BucketUnavailable(error=str(e))


def peek(key: str, budget: Budget) -> BucketDecision | BucketUnavailable:
    """Read the bucket without charging it.

    A plain read plus local refill math instead of a third script: peek backs
    introspection and response headers, where losing a sub-second race to a
    concurrent charge changes nothing a caller may rely on.
    """
    try:
        tokens_raw, ts_raw = get_client().hmget(key, "tokens", "ts")
    except RedisError as e:
        logger.warning("token_bucket_unavailable", key=key, operation="peek", error=str(e))
        return BucketUnavailable(error=str(e))

    if tokens_raw is None or ts_raw is None:
        tokens = float(budget.burst)
    else:
        elapsed = max(0.0, time.time() - float(ts_raw) / 1000)
        tokens = min(float(budget.burst), float(tokens_raw) + elapsed * budget.refill_per_second)

    return BucketDecision(
        allowed=tokens >= 1,
        remaining=math.floor(tokens),
        limit=budget.burst,
        retry_after=0 if tokens >= 1 else math.ceil((1 - tokens) / budget.refill_per_second),
        reset=math.ceil((budget.burst - tokens) / budget.refill_per_second),
    )


class LocalBuckets:
    """Token buckets held in this process, for when Redis can't answer.

    Each worker counts on its own, so the fleet allows workers times the budget. Use a much smaller budget than the
    Redis one: it bounds an outage instead of reproducing the shared limit.
    """

    def __init__(self, max_keys: int = 10_000) -> None:
        self._max_keys = max_keys
        self._lock = threading.Lock()
        # key -> (tokens, updated_at, full_at), least recently used first
        self._buckets: OrderedDict[str, tuple[float, float, float]] = OrderedDict()
        # No bucket is full before this, so a full store skips the scan until then.
        self._next_full_at = 0.0

    def consume(self, key: str, budget: Budget) -> BucketDecision:
        with self._lock:
            # Read inside the lock and never behind the stored time, so no refill is counted twice.
            now = time.time()
            if key not in self._buckets and len(self._buckets) >= self._max_keys:
                self._evict_full(now)
                if len(self._buckets) >= self._max_keys:
                    # Every bucket is still spent. Dropping one would hand its key a fresh burst, so the new key waits.
                    wait = max(1, math.ceil(self._next_full_at - now))
                    return BucketDecision(allowed=False, remaining=0, limit=budget.burst, retry_after=wait, reset=wait)
            tokens, updated_at, _full_at = self._buckets.get(key, (float(budget.burst), now, now))
            now = max(now, updated_at)
            tokens = min(float(budget.burst), tokens + max(0.0, now - updated_at) * budget.refill_per_second)
            allowed = tokens >= 1
            if allowed:
                tokens -= 1
            self._buckets[key] = (tokens, now, now + (budget.burst - tokens) / budget.refill_per_second)
            self._buckets.move_to_end(key)
        return BucketDecision(
            allowed=allowed,
            remaining=math.floor(tokens),
            limit=budget.burst,
            retry_after=0 if allowed else math.ceil((1 - tokens) / budget.refill_per_second),
            reset=math.ceil((budget.burst - tokens) / budget.refill_per_second),
        )

    def _evict_full(self, now: float) -> None:
        if now < self._next_full_at:
            return
        for key, (_tokens, _updated_at, full_at) in list(self._buckets.items()):
            if now >= full_at:
                del self._buckets[key]
        self._next_full_at = min((full_at for _tokens, _updated_at, full_at in self._buckets.values()), default=0.0)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._next_full_at = 0.0


_local_buckets = LocalBuckets()

# consume_within_deadline reads Redis inside requests that a stalled Redis would otherwise hold for the default 20 seconds.
REDIS_DEADLINE_SECONDS = 0.25
# After a failure, requests use the local buckets this long before one request tries Redis again.
REDIS_BREAKER_SECONDS = 10
_breaker_lock = threading.Lock()
_redis_retry_at = 0.0
_fast_consume_script: Script | None = None


def _deadline_consume_script() -> Script:
    global _fast_consume_script
    if _fast_consume_script is None:
        client = get_client(socket_timeout=REDIS_DEADLINE_SECONDS, socket_connect_timeout=REDIS_DEADLINE_SECONDS)
        _fast_consume_script = client.register_script(_CONSUME_LUA)
    return _fast_consume_script


def _may_try_redis(now: float) -> bool:
    global _redis_retry_at
    with _breaker_lock:
        if now < _redis_retry_at:
            return False
        if _redis_retry_at:
            # This request probes, and the others keep to the local buckets until it answers.
            _redis_retry_at = now + REDIS_BREAKER_SECONDS
        return True


def _record_redis(ok: bool, now: float) -> None:
    global _redis_retry_at
    with _breaker_lock:
        _redis_retry_at = 0.0 if ok else now + REDIS_BREAKER_SECONDS


def consume_within_deadline(key: str, budget: Budget) -> BucketDecision | BucketUnavailable:
    """Charge the Redis bucket, or report it unavailable after a short deadline or while a recent failure holds."""
    now = time.time()
    if not _may_try_redis(now):
        return BucketUnavailable(error="Redis failed recently")
    try:
        allowed, remaining, retry_after_ms, reset_ms = _deadline_consume_script()(
            keys=[key], args=[budget.burst, budget.refill_per_second, 1, int(now * 1000)]
        )
    except RedisError as e:
        logger.warning("token_bucket_unavailable", key=key, operation="consume_within_deadline", error=str(e))
        _record_redis(False, now)
        return BucketUnavailable(error=str(e))
    _record_redis(True, now)
    return BucketDecision(
        allowed=bool(allowed),
        remaining=int(remaining),
        limit=budget.burst,
        retry_after=math.ceil(retry_after_ms / 1000),
        reset=math.ceil(reset_ms / 1000),
    )


def consume_or_local(key: str, budget: Budget, *, fallback: Budget) -> BucketDecision:
    """Charge the Redis bucket, or a per-process ``fallback`` bucket when Redis can't answer.

    For limits that should stay open through a Redis outage without becoming unlimited.
    """
    decision = consume_within_deadline(key, budget)
    if isinstance(decision, BucketUnavailable):
        return _local_buckets.consume(key, fallback)
    return decision


def TEST_reset_scripts() -> None:
    """Drop cached script bindings so tests that swap the redis client re-register."""
    global _registered_scripts, _fast_consume_script, _redis_retry_at
    _registered_scripts = None
    _fast_consume_script = None
    _redis_retry_at = 0.0
    _local_buckets.clear()
