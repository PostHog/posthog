"""A Redis pool of tokens, shared fairly between teams, for work that must be bounded across the fleet.

A team is refused a token while another team that is waiting for one holds fewer, so each free
token goes to the waiting team with the fewest. Teams that keep asking settle at an equal share of
the pool, and a team that asks for less keeps all it asks for. A team alone in the pool can take
every token, and no team can keep the others out, whatever its alert count. A held token cannot be
taken back, so the shares settle as tokens free, within the longest hold.
"""

import time
import random
from typing import Final
from uuid import uuid4

import structlog
from redis import Redis

from posthog import redis
from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)

_RETRY_SECONDS: Final = (0.1, 0.3)
# Far below the default, so a stalled Redis costs a token wait or a lane about this long and not the
# whole batch budget.
_REDIS_TIMEOUT_SECONDS: Final = 1.0

# Drops lapsed tokens and their team counts, then admits the request when the pool has room and no
# other waiting team holds fewer tokens. A refused team is recorded as wanting for
# `wanting_seconds`, so a team that frees a token cannot take it back ahead of one that holds fewer.
# Times come from the Redis server clock, in whole milliseconds, so workers whose clocks disagree
# cannot lapse each other's tokens, and a release matches its token's expiry exactly. Returns the
# token's expiry, or 0 when refused.
_TAKE_SCRIPT = """
local inflight, counts, wanting = KEYS[1], KEYS[2], KEYS[3]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local limit = tonumber(ARGV[1])
local expires_at = now + tonumber(ARGV[2])
local member, team = ARGV[3], ARGV[4]
for _, lapsed in ipairs(redis.call('ZRANGEBYSCORE', inflight, '-inf', now)) do
    local owner = string.match(lapsed, '^([^|]+)|')
    if owner and redis.call('HINCRBY', counts, owner, -1) <= 0 then
        redis.call('HDEL', counts, owner)
    end
end
redis.call('ZREMRANGEBYSCORE', inflight, '-inf', now)
redis.call('ZREMRANGEBYSCORE', wanting, '-inf', now)
local function refuse()
    redis.call('ZADD', wanting, now + tonumber(ARGV[5]), team)
    return 0
end
if redis.call('ZCARD', inflight) >= limit then
    return refuse()
end
local held = tonumber(redis.call('HGET', counts, team) or '0')
for _, other in ipairs(redis.call('ZRANGE', wanting, 0, -1)) do
    if other ~= team and tonumber(redis.call('HGET', counts, other) or '0') < held then
        return refuse()
    end
end
redis.call('ZADD', inflight, expires_at, member)
redis.call('HINCRBY', counts, team, 1)
redis.call('ZREM', wanting, team)
return expires_at
"""

# Only the holder whose expiry is still on the member may remove it, because a lapsed token may
# already have been dropped and counted down by a later take.
_RELEASE_SCRIPT = """
local inflight, counts = KEYS[1], KEYS[2]
local current = redis.call('ZSCORE', inflight, ARGV[1])
if current and tonumber(current) == tonumber(ARGV[2]) then
    redis.call('ZREM', inflight, ARGV[1])
    if redis.call('HINCRBY', counts, ARGV[3], -1) <= 0 then
        redis.call('HDEL', counts, ARGV[3])
    end
    return 1
end
return 0
"""


@frozen
class FairSharePool:
    key: str
    limit: int
    # Outlasts the longest hold, so a token lapses before its work ends only when the worker doing it died.
    lease_seconds: float
    # A refused team counts as waiting this long. It must outlast the caller's retry interval, so a
    # team that keeps asking never drops out between its tries.
    wanting_seconds: float = 1.0

    @property
    def inflight_key(self) -> str:
        return f"{self.key}:inflight"

    @property
    def teams_key(self) -> str:
        return f"{self.key}:teams"

    @property
    def wanting_key(self) -> str:
        return f"{self.key}:wanting"


@frozen
class PoolToken:
    team_id: int
    member: str
    # Milliseconds on the Redis server clock. Only the holder whose expiry this is may release it.
    held_until: int


def take_token(pool: FairSharePool, team_id: int) -> PoolToken | None:
    """One attempt at a token. None when the pool is full or a waiting team holds fewer tokens."""
    member = f"{team_id}|{uuid4().hex}"
    held_until = int(
        _client().eval(
            _TAKE_SCRIPT,
            3,
            pool.inflight_key,
            pool.teams_key,
            pool.wanting_key,
            pool.limit,
            int(pool.lease_seconds * 1000),
            member,
            team_id,
            int(pool.wanting_seconds * 1000),
        )
    )
    return PoolToken(team_id=team_id, member=member, held_until=held_until) if held_until else None


def release_token(pool: FairSharePool, token: PoolToken) -> None:
    """Best effort, because the work already ran. A token that is not released lapses with its lease."""
    try:
        _client().eval(
            _RELEASE_SCRIPT, 2, pool.inflight_key, pool.teams_key, token.member, token.held_until, token.team_id
        )
    except Exception:
        logger.exception("alerts_platform.pool_token_release_failed", team_id=token.team_id)


def wait_for_token(pool: FairSharePool, team_id: int, *, until: float) -> PoolToken | None:
    """Retries until a token comes or the `time.monotonic()` instant `until` passes. None when
    Redis fails, because without the pool nothing bounds the work."""
    while True:
        try:
            token = take_token(pool, team_id)
        except Exception:
            logger.exception("alerts_platform.pool_token_take_failed", team_id=team_id)
            return None
        if token is not None:
            if time.monotonic() > until:
                # A reply that came after the wait ended must not start work the caller gave up on.
                release_token(pool, token)
                return None
            return token
        pause = random.uniform(*_RETRY_SECONDS)
        if time.monotonic() + pause > until:
            return None
        time.sleep(pause)


def _client() -> Redis:
    return redis.get_client(socket_timeout=_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=_REDIS_TIMEOUT_SECONDS)
