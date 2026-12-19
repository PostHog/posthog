"""A Redis pool of tokens, shared fairly between teams, for work that must be bounded across the fleet.

A team is refused a token while another team that is waiting for one holds fewer, so each free
token goes to the waiting team with the fewest. Teams that keep asking settle at an equal share of
the pool, and a team that asks for less keeps all it asks for. A team alone in the pool can take
every token, and no team can keep the others out, whatever its alert count. A held token cannot be
taken back, so the shares settle as tokens free, within the longest hold.

A refused caller waits on its team's wake list, and a release pushes to the list of the waiting team
that holds the fewest tokens, which is the team the take admits next. A blocking pop on that list
reaches waiters on every worker, unlike a local condition, and wakes one waiter of the one team that
can win, unlike a pub/sub broadcast that would send every waiter to retry. Each waiter holds one
Redis connection for at most its retry pause, as it would for the take. A woken caller still has to
win the take, and a wake that never comes costs the timed retry it replaces.
"""

import time
import random
import threading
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
_DROP_SLOTS: Final = threading.BoundedSemaphore(4)

# Drops lapsed tokens and their team counts, then admits the request when the pool has room and no
# other waiting team holds fewer tokens. A refused team is recorded as wanting for
# `wanting_seconds`, so a team that frees a token cannot take it back ahead of one that holds fewer.
# Times come from the Redis server clock, in whole milliseconds, so workers whose clocks disagree
# cannot lapse each other's tokens, and a release matches its token's expiry exactly. Returns the
# token's expiry, or 0 when refused. A take whose caller gave up and dropped it before it ran is
# refused without counting its team as waiting.
_TAKE_SCRIPT = """
local inflight, counts, wanting, dropped = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local limit = tonumber(ARGV[1])
local expires_at = now + tonumber(ARGV[2])
local member, team = ARGV[3], ARGV[4]
redis.call('ZREMRANGEBYSCORE', dropped, '-inf', now)
if redis.call('ZREM', dropped, member) == 1 then
    return 0
end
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
# already have been dropped and counted down by a later take. Returns the waiting team that holds
# the fewest tokens, the one the take script admits next, or nil when nothing was released or no
# team waits. Ties go to the team whose want lapses first, the one that has waited longest. A take
# that raised passes no expiry, so its token is dropped and a late reply does not hold it until its
# lease ends. Its member is a fresh uuid, so a member that is present is always that take's. When
# the member is absent, the take may not have reached Redis yet, so the drop records it for a lease
# and the take refuses it on arrival.
_RELEASE_SCRIPT = """
local inflight, counts, wanting, dropped = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local current = redis.call('ZSCORE', inflight, ARGV[1])
if ARGV[2] == '' and not current then
    redis.call('ZADD', dropped, now + tonumber(ARGV[4]), ARGV[1])
    return false
end
if not current or (ARGV[2] ~= '' and tonumber(current) ~= tonumber(ARGV[2])) then
    return false
end
redis.call('ZREM', inflight, ARGV[1])
if redis.call('HINCRBY', counts, ARGV[3], -1) <= 0 then
    redis.call('HDEL', counts, ARGV[3])
end
local next_team, fewest = false, nil
for _, team in ipairs(redis.call('ZRANGEBYSCORE', wanting, '(' .. now, '+inf')) do
    local held = tonumber(redis.call('HGET', counts, team) or '0')
    if fewest == nil or held < fewest then
        next_team, fewest = team, held
    end
end
return next_team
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

    @property
    def dropped_key(self) -> str:
        return f"{self.key}:dropped"

    def wake_key(self, team_id: int) -> str:
        return f"{self.key}:wake:{team_id}"


@frozen
class PoolToken:
    team_id: int
    member: str
    # Milliseconds on the Redis server clock. Only the holder whose expiry this is may release it.
    held_until: int


def take_token(pool: FairSharePool, team_id: int) -> PoolToken | None:
    """One attempt at a token. None when the pool is full or a waiting team holds fewer tokens."""
    member = f"{team_id}|{uuid4().hex}"
    try:
        held_until = int(
            _client().eval(
                _TAKE_SCRIPT,
                4,
                pool.inflight_key,
                pool.teams_key,
                pool.wanting_key,
                pool.dropped_key,
                pool.limit,
                int(pool.lease_seconds * 1000),
                member,
                team_id,
                int(pool.wanting_seconds * 1000),
            )
        )
    except Exception:
        _drop_later(pool, member, team_id)
        raise
    return PoolToken(team_id=team_id, member=member, held_until=held_until) if held_until else None


def release_token(pool: FairSharePool, token: PoolToken) -> None:
    """Best effort, because the work already ran. A token that is not released lapses with its lease."""
    try:
        next_team = _client().eval(
            _RELEASE_SCRIPT,
            4,
            pool.inflight_key,
            pool.teams_key,
            pool.wanting_key,
            pool.dropped_key,
            token.member,
            token.held_until,
            token.team_id,
            0,
        )
    except Exception:
        logger.exception("alerts_platform.pool_token_release_failed", team_id=token.team_id)
        return
    if next_team is not None:
        _wake(pool, int(next_team))


def _drop_later(pool: FairSharePool, member: str, team_id: int) -> None:
    """Drops on another thread, so a stalled Redis does not cost the caller a second timeout. When
    the drops in flight are at their cap, the token lapses with its lease instead."""
    if not _DROP_SLOTS.acquire(blocking=False):
        logger.warning("alerts_platform.pool_token_drop_skipped", team_id=team_id)
        return

    def drop() -> None:
        try:
            _drop(pool, member, team_id)
        finally:
            _DROP_SLOTS.release()

    threading.Thread(target=drop, name="pool-token-drop", daemon=True).start()


def _drop(pool: FairSharePool, member: str, team_id: int) -> None:
    try:
        next_team = _client().eval(
            _RELEASE_SCRIPT,
            4,
            pool.inflight_key,
            pool.teams_key,
            pool.wanting_key,
            pool.dropped_key,
            member,
            "",
            team_id,
            int(pool.lease_seconds * 1000),
        )
    except Exception:
        logger.exception("alerts_platform.pool_token_drop_failed", team_id=team_id)
        return
    if next_team is not None:
        _wake(pool, int(next_team))


def wait_for_token(pool: FairSharePool, team_id: int, *, until: float) -> PoolToken | None:
    """Retries until a token comes or the `time.monotonic()` instant `until` passes, trying again as
    soon as a release wakes this team, or after a random pause. No attempt starts after `until`, and
    each one is bounded by the Redis timeout. None when Redis fails, because without the pool nothing
    bounds the work."""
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
        _wait_for_wake(pool, team_id, pause)


def _wake(pool: FairSharePool, team_id: int) -> None:
    # The cap bounds the extra takes that stale wakes cost a later wait, and the expiry drops wakes
    # for a team that stopped waiting.
    key = pool.wake_key(team_id)
    try:
        _client().pipeline(transaction=False).lpush(key, 1).ltrim(key, 0, pool.limit - 1).pexpire(
            key, int(pool.wanting_seconds * 1000)
        ).execute()
    except Exception:
        logger.exception("alerts_platform.pool_token_wake_failed", team_id=team_id)


def _wait_for_wake(pool: FairSharePool, team_id: int, seconds: float) -> None:
    """Returns when a release wakes this team, or after `seconds`."""
    started = time.monotonic()
    try:
        _client().blpop([pool.wake_key(team_id)], timeout=seconds)
    except Exception:
        logger.exception("alerts_platform.pool_token_wake_wait_failed", team_id=team_id)
        time.sleep(max(0.0, started + seconds - time.monotonic()))


def _client() -> Redis:
    return redis.get_client(socket_timeout=_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=_REDIS_TIMEOUT_SECONDS)
