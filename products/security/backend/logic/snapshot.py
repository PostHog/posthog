"""The region's copy of the hub's rules.

The sync job writes one Redis key with no TTL, so a hub outage never empties it. Each
process keeps the parsed, indexed rules in memory and checks the Redis version at most
every 30 seconds. When Redis is unreachable or empty, the process keeps what it has.
With nothing loaded at all, every decision is allow: nobody is blocked, and the login
email code stays required.
"""

import json
import time
import threading
from dataclasses import replace
from datetime import datetime
from hashlib import sha256

from django.conf import settings

import structlog
from redis.commands.core import Script

from posthog.dataclasses import frozen
from posthog.redis import get_client

from ..facade.enums import Surface
from ..metrics import LAST_SYNC_GAUGE, RULES_GAUGE, SKIPPED_RULES_COUNTER
from .decisions import SCOPE_SURFACES, is_supported_rule
from .matching import EMPTY_INDEX, RuleIndex, build_index
from .rules import SnapshotRule

logger = structlog.get_logger(__name__)

SNAPSHOT_KEY = "security:access_rules:snapshot"
VERSION_KEY = "security:access_rules:version"
DIGEST_KEY = "security:access_rules:digest"
LAST_SYNC_KEY = "security:access_rules:last_sync_at"
GENERATED_AT_KEY = "security:access_rules:generated_at"
CONFIRMED_AT_KEY = "security:access_rules:confirmed_at"
MAX_CONFIRMATION_AGE_SECONDS = 30 * 60
CONFIRMATION_CLOCK_SKEW_SECONDS = 5
MEMO_TTL_SECONDS = 30
READ_TIMEOUT_SECONDS = 1.0

_WRITE_LUA = """
local stored = tonumber(redis.call('GET', KEYS[1]))
local generated_at = tonumber(ARGV[1])
if stored ~= nil and generated_at < stored then
    return 0
end
redis.call('SET', KEYS[2], ARGV[2])
redis.call('SET', KEYS[3], ARGV[3])
redis.call('SET', KEYS[4], ARGV[4])
redis.call('SET', KEYS[1], generated_at)
redis.call('SET', KEYS[5], ARGV[5])
return 1
"""

_READ_METADATA_LUA = """
local metadata = redis.call('MGET', KEYS[1], KEYS[2], KEYS[4])
return {metadata[1], metadata[2], redis.call('TYPE', KEYS[3]).ok == 'string' and 1 or 0, metadata[3]}
"""

_CONFIRM_LUA = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] or redis.call('GET', KEYS[2]) ~= ARGV[2]
    or redis.call('TYPE', KEYS[3]).ok ~= 'string' then
    return 0
end
local raw = redis.call('GET', KEYS[4])
if raw then
    local valid, previous = pcall(cjson.decode, raw)
    if valid and type(previous) == 'table' and previous.version == ARGV[1]
        and previous.digest == ARGV[2] and type(previous.at) == 'number'
        and previous.at > tonumber(ARGV[3]) then
        return 0
    end
end
redis.call('SET', KEYS[4], ARGV[4])
return 1
"""

_write_script: Script | None = None


@frozen
class WriteOutcome:
    applied: bool
    # None for a dropped write: its count was never applied, so it isn't the store's count.
    rule_count: int | None


@frozen
class Snapshot:
    version: str
    index: RuleIndex
    rule_count: int
    verified: bool
    strict_index: RuleIndex = EMPTY_INDEX
    unavailable_surfaces: frozenset[Surface] = frozenset()
    payload_digest: str = ""
    confirmed_at: float = 0.0

    @property
    def complete(self) -> bool:
        return self.verified and not self.unavailable_surfaces


@frozen
class _SnapshotRules:
    rules: tuple[SnapshotRule, ...]
    strict_rules: tuple[SnapshotRule, ...]
    unavailable_surfaces: frozenset[Surface]
    valid_ids: bool


class SnapshotUnavailable(RuntimeError):
    pass


@frozen
class _SnapshotRead:
    snapshot: Snapshot
    available: bool
    refreshed: bool = False


EMPTY_SNAPSHOT = Snapshot(version="", index=EMPTY_INDEX, rule_count=0, verified=False)

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_telemetry_lock = threading.Lock()
_memo: Snapshot = EMPTY_SNAPSHOT
_checked_at: float | None = None
_failed_at: float | None = None
_available = False
_strict_refresh = False
_refresh_generation = 0


def _parse(raw_rules: list[object]) -> _SnapshotRules:
    rules: list[SnapshotRule] = []
    strict_rules: list[SnapshotRule] = []
    unavailable_surfaces: set[Surface] = set()
    ids: set[str] = set()
    valid_ids = True
    for raw in raw_rules:
        rule_id = raw.get("id") if isinstance(raw, dict) else None
        if isinstance(rule_id, str) and rule_id:
            valid_ids &= rule_id not in ids
            ids.add(rule_id)
        else:
            valid_ids = False
        rule = SnapshotRule.from_wire(raw)
        if rule is None:
            SKIPPED_RULES_COUNTER.inc()
        else:
            rules.append(rule)
        supported = rule is not None and is_supported_rule(rule)
        if supported and rule is not None:
            try:
                strict_rule = SnapshotRule.from_wire(raw, idna_matching=True)
            except ValueError:
                strict_rule = None
            supported = strict_rule is not None and is_supported_rule(strict_rule)
            if supported and strict_rule is not None:
                strict_rules.append(strict_rule)
        if not supported:
            scope = raw.get("scope") if isinstance(raw, dict) else None
            affected = SCOPE_SURFACES.get(scope) if isinstance(scope, str) else None
            unavailable_surfaces.update(affected if affected is not None else Surface)
    return _SnapshotRules(
        rules=tuple(rules),
        strict_rules=tuple(strict_rules),
        unavailable_surfaces=frozenset(unavailable_surfaces),
        valid_ids=valid_ids,
    )


def _get_write_script() -> Script:
    global _write_script
    if _write_script is None:
        _write_script = get_client().register_script(_WRITE_LUA)
    return _write_script


def write_snapshot(
    version: str, raw_rules: list[object], generated_at_ms: int | None = None, *, confirmed_at: float | None = None
) -> WriteOutcome:
    if generated_at_ms is None:
        generated_at_ms = int(time.time() * 1000)
    count = len(_parse(raw_rules).rules)
    payload = json.dumps({"version": version, "rules": raw_rules})
    digest = sha256(payload.encode()).hexdigest()
    confirmation = json.dumps(
        {"version": version, "digest": digest, "at": time.time() if confirmed_at is None else confirmed_at}
    )
    applied = bool(
        _get_write_script()(
            keys=[GENERATED_AT_KEY, SNAPSHOT_KEY, VERSION_KEY, DIGEST_KEY, CONFIRMED_AT_KEY],
            args=[
                generated_at_ms,
                payload,
                version,
                digest,
                confirmation,
            ],
        )
    )
    if not applied:
        logger.warning("security_access_rules_write_stale", generated_at_ms=generated_at_ms)
        return WriteOutcome(applied=False, rule_count=None)
    RULES_GAUGE.set(count)
    return WriteOutcome(applied=True, rule_count=count)


def _decode(value: bytes | str | None) -> str | None:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else value


def stored_snapshot() -> Snapshot | None:
    try:
        loaded = _load()
    except (ValueError, TypeError, RecursionError):
        return None
    return (
        loaded
        if loaded is not None
        and loaded.complete
        and 0 < loaded.confirmed_at <= time.time() + CONFIRMATION_CLOCK_SKEW_SECONDS
        else None
    )


def stored_version() -> str | None:
    stored = stored_snapshot()
    return stored.version if stored is not None else None


def confirm_snapshot(snapshot: Snapshot, confirmed_at: float) -> bool:
    return bool(
        get_client().eval(
            _CONFIRM_LUA,
            4,
            VERSION_KEY,
            DIGEST_KEY,
            SNAPSHOT_KEY,
            CONFIRMED_AT_KEY,
            snapshot.version,
            snapshot.payload_digest,
            confirmed_at,
            json.dumps({"version": snapshot.version, "digest": snapshot.payload_digest, "at": confirmed_at}),
        )
    )


def mark_synced(now: datetime) -> None:
    get_client().set(LAST_SYNC_KEY, now.isoformat())


def last_synced_at() -> datetime | None:
    value = _decode(
        get_client(socket_timeout=READ_TIMEOUT_SECONDS, socket_connect_timeout=READ_TIMEOUT_SECONDS).get(LAST_SYNC_KEY)
    )
    return datetime.fromisoformat(value) if value else None


def _confirmation_timestamp(raw: bytes | str | None, version: str, digest: str) -> float:
    try:
        value = json.loads(raw) if raw else None
        if (
            isinstance(value, dict)
            and value.get("version") == version
            and value.get("digest") == digest
            and type(value.get("at")) in (int, float)
        ):
            return float(value["at"])
    except (ValueError, TypeError, RecursionError, OverflowError):
        pass
    return 0.0


def _load(cached: Snapshot | None = None, *, require_available: bool = False) -> Snapshot | None:
    client = (
        get_client(socket_timeout=READ_TIMEOUT_SECONDS, socket_connect_timeout=READ_TIMEOUT_SECONDS)
        if require_available
        else get_client()
    )
    if cached is not None and cached.verified and cached.payload_digest:
        raw_version, raw_digest, is_string, confirmed_at = client.eval(
            _READ_METADATA_LUA, 4, VERSION_KEY, DIGEST_KEY, SNAPSHOT_KEY, CONFIRMED_AT_KEY
        )
        if (
            is_string
            and _decode(raw_version) == cached.version
            and raw_digest in (cached.payload_digest, cached.payload_digest.encode())
        ):
            confirmation = _confirmation_timestamp(confirmed_at, cached.version, cached.payload_digest)
            return cached if confirmation == cached.confirmed_at else replace(cached, confirmed_at=confirmation)
    raw_version, raw_digest, raw_snapshot, confirmed_at = client.mget(
        VERSION_KEY, DIGEST_KEY, SNAPSHOT_KEY, CONFIRMED_AT_KEY
    )
    version, raw = _decode(raw_version), _decode(raw_snapshot)
    if not version or raw is None:
        return None
    digest = sha256(raw.encode()).hexdigest()
    verified = raw_digest in (digest, digest.encode())
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("version") != version or not isinstance(payload.get("rules"), list):
        return None
    parsed = _parse(payload["rules"])
    return Snapshot(
        version=version,
        index=build_index(parsed.rules),
        strict_index=build_index(parsed.strict_rules),
        rule_count=len(parsed.rules),
        verified=verified and parsed.valid_ids,
        unavailable_surfaces=parsed.unavailable_surfaces,
        payload_digest=digest if verified else "",
        confirmed_at=_confirmation_timestamp(confirmed_at, version, digest),
    )


def _cached_snapshot(now: float, require_available: bool) -> _SnapshotRead | None:
    if require_available and _available:
        return None
    checked_at = _failed_at if require_available and not _available else _checked_at
    if checked_at is not None and 0 <= now - checked_at < MEMO_TTL_SECONDS:
        if not require_available and not _available and _strict_refresh:
            return None
        return _SnapshotRead(snapshot=_memo, available=_available)
    return None


def current_snapshot(*, require_available: bool = False, surface: Surface | None = None) -> Snapshot:
    with _lock:
        result = _cached_snapshot(time.time(), require_available)
    if result is None:
        wait_timeout = (
            READ_TIMEOUT_SECONDS
            if require_available
            else settings.REDIS_SOCKET_TIMEOUT_SECONDS + settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS
        )
        if not _refresh_lock.acquire(timeout=wait_timeout):
            if require_available:
                raise SnapshotUnavailable("Access rules are unavailable")
            with _lock:
                return _memo
        try:
            result = _refresh_snapshot(require_available=require_available)
        finally:
            _refresh_lock.release()
    if result.refreshed and _telemetry_lock.acquire(blocking=False):
        try:
            if require_available:
                LAST_SYNC_GAUGE.set(result.snapshot.confirmed_at)
            else:
                synced_at = last_synced_at()
                if synced_at is not None:
                    LAST_SYNC_GAUGE.set(synced_at.timestamp())
        except Exception:
            logger.warning("security_access_rules_sync_metric_failed", exc_info=True)
        finally:
            _telemetry_lock.release()
    if require_available and (
        not result.available
        or not -CONFIRMATION_CLOCK_SKEW_SECONDS
        <= time.time() - result.snapshot.confirmed_at
        <= MAX_CONFIRMATION_AGE_SECONDS
        or (surface is None and not result.snapshot.complete)
        or surface in result.snapshot.unavailable_surfaces
    ):
        raise SnapshotUnavailable("Access rules are unavailable")
    return result.snapshot


def _refresh_snapshot(*, require_available: bool) -> _SnapshotRead:
    global _memo, _checked_at, _failed_at, _available, _strict_refresh, _refresh_generation
    # time.time(), not time.monotonic(): this repo's clock-freezing tool for tests
    # (time_machine) doesn't patch monotonic, so a frozen test clock would never
    # cross the memo window.
    now = time.time()
    with _lock:
        cached = _cached_snapshot(now, require_available)
        if cached is not None:
            return cached
        starting_memo = _memo
        starting_generation = _refresh_generation

    memo = starting_memo
    available = False
    try:
        loaded = _load(starting_memo, require_available=require_available)
        if loaded is not None:
            available = loaded.verified
            if loaded.version == starting_memo.version and starting_memo.complete and not loaded.complete:
                available = False
            if available or loaded.version != starting_memo.version:
                memo = loaded
    except Exception:
        logger.warning("security_access_rules_snapshot_read_failed", exc_info=True)

    with _lock:
        # Only commit if nothing advanced _memo while this refresh ran outside the lock.
        if _memo is starting_memo and _refresh_generation == starting_generation:
            _memo = memo
            _available = available
            _strict_refresh = require_available
            _checked_at = now
            _failed_at = None if available else time.time()
        RULES_GAUGE.set(_memo.rule_count)
        return _SnapshotRead(snapshot=_memo, available=available and _available, refreshed=True)


def reset_memo() -> None:
    global _memo, _checked_at, _failed_at, _available, _strict_refresh, _refresh_generation
    with _lock:
        _memo = EMPTY_SNAPSHOT
        _checked_at = None
        _failed_at = None
        _available = False
        _strict_refresh = False
        _refresh_generation += 1
