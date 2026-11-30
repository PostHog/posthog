"""A Redis pool of tokens, shared fairly between teams, for work that must be bounded across the fleet.

When the pool is full, a team below its share gets the next free token before a team at or above
it. The share is the pool limit divided by the teams that hold a token or asked for one within the
pool's `wanting_seconds`. A team alone in the pool can take every token, and no team can keep the
others out, whatever its alert count. A held token cannot be taken back, so the shares settle as
tokens free, within the longest hold.
"""

import time
import random
from typing import Final
from uuid import uuid4

import structlog

from posthog import redis
from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)

_RETRY_SECONDS: Final = (0.1, 0.3)

# Drops lapsed tokens and their team counts, then admits the request when the fleet has room and
# the team is below its share, or when no waiting team is below its share. A refused team is
# recorded as wanting, so the next free token goes to it rather than to a team over its share.
_TAKE_SCRIPT = """
local inflight, counts, wanting = KEYS[1], KEYS[2], KEYS[3]
local now = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member, team = ARGV[4], ARGV[5]
for _, lapsed in ipairs(redis.call('ZRANGEBYSCORE', inflight, '-inf', now)) do
    local owner = string.match(lapsed, '^([^|]+)|')
    if owner and redis.call('HINCRBY', counts, owner, -1) <= 0 then
        redis.call('HDEL', counts, owner)
    end
end
redis.call('ZREMRANGEBYSCORE', inflight, '-inf', now)
redis.call('ZREMRANGEBYSCORE', wanting, '-inf', now)
local function refuse()
    redis.call('ZADD', wanting, ARGV[6], team)
    return 0
end
if redis.call('ZCARD', inflight) >= limit then
    return refuse()
end
local waiting = redis.call('ZRANGE', wanting, 0, -1)
local active = {[team] = true}
local teams = 1
for _, other in ipairs(waiting) do
    if not active[other] then active[other] = true; teams = teams + 1 end
end
for _, other in ipairs(redis.call('HKEYS', counts)) do
    if not active[other] then active[other] = true; teams = teams + 1 end
end
local share = math.ceil(limit / teams)
if tonumber(redis.call('HGET', counts, team) or '0') >= share then
    for _, other in ipairs(waiting) do
        if other ~= team and tonumber(redis.call('HGET', counts, other) or '0') < share then
            return refuse()
        end
    end
end
redis.call('ZADD', inflight, ARGV[3], member)
redis.call('HINCRBY', counts, team, 1)
redis.call('ZREM', wanting, team)
return 1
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
    # A refused team counts toward the shares this long. It must outlast the caller's retry
    # interval, so a team that keeps asking never drops out between its tries.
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
    held_until: float


def take_token(pool: FairSharePool, team_id: int) -> PoolToken | None:
    """One attempt at a token. None when the pool is full or the team is at its fair share while another waits."""
    now = time.time()
    held_until = now + pool.lease_seconds
    member = f"{team_id}|{uuid4().hex}"
    taken = redis.get_client().eval(
        _TAKE_SCRIPT,
        3,
        pool.inflight_key,
        pool.teams_key,
        pool.wanting_key,
        now,
        pool.limit,
        held_until,
        member,
        team_id,
        now + pool.wanting_seconds,
    )
    return PoolToken(team_id=team_id, member=member, held_until=held_until) if taken else None


def release_token(pool: FairSharePool, token: PoolToken) -> None:
    """Best effort, because the work already ran. A token that is not released lapses with its lease."""
    try:
        redis.get_client().eval(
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
            return token
        pause = random.uniform(*_RETRY_SECONDS)
        if time.monotonic() + pause > until:
            return None
        time.sleep(pause)
