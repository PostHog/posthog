"""Per-team rollout of the integrations credentials service, with one feature flag for each step.

The `integrations-service-dual-write` feature flag selects the teams, and its payload selects the
integration kinds: `{"kinds": ["slack", "github"]}`, or `{"kinds": ["*"]}` for every kind. A team with
the flag off, no payload, a malformed payload or a failed evaluation has no kinds.

The `integrations-service-shadow-read` feature flag selects the teams and kinds whose reads are also
compared with the service: `{"kinds": ["slack"], "sample_percent": 100}`. A team shadow reads a kind only
when the dual-write flag also holds the kind for the team.

Both flags are evaluated with a `region` person property from `CLOUD_DEPLOYMENT`, because every region
evaluates them against one project and team ids are not unique across regions.

Results are cached per process for `CACHE_TTL_SECONDS`, so a change to a flag, or the deletion of a
team, can take that long to show in `dual_write_kinds` and `dual_write_kinds_for_teams`.
"""

import os
import json
import time
import weakref
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics
from prometheus_client import Counter

from posthog.dataclasses import frozen
from posthog.models.team import Team

logger = structlog.get_logger(__name__)

DUAL_WRITE_FLAG = "integrations-service-dual-write"
SHADOW_READ_FLAG = "integrations-service-shadow-read"
ALL_KINDS = "*"
CACHE_TTL_SECONDS = 60.0
MAX_CACHE_ENTRIES = 10_000
MIN_SAMPLE_PERCENT = 1
MAX_SAMPLE_PERCENT = 100

NO_KINDS: frozenset[str] = frozenset()

FLAG_ERRORS = Counter(
    "integrations_service_rollout_flag_errors_total",
    "Failed evaluations of the integrations service rollout flag",
)


class TeamGone(Exception):
    def __init__(self, team_id: int) -> None:
        super().__init__(f"Team {team_id} does not exist")
        self.team_id = team_id


class RolloutUnavailable(Exception):
    """The flag evaluation failed, so it is not known which kinds the team dual writes."""

    def __init__(self, team_id: int) -> None:
        super().__init__(f"The rollout flag evaluation failed for team {team_id}")
        self.team_id = team_id


@frozen
class ShadowReadSettings:
    """The kinds that a team shadow reads, before the dual-write check, and the share of samples to compare."""

    kinds: frozenset[str]
    sample_percent: int = MAX_SAMPLE_PERCENT

    def __post_init__(self) -> None:
        if not MIN_SAMPLE_PERCENT <= self.sample_percent <= MAX_SAMPLE_PERCENT:
            raise ValueError(f"sample_percent must be {MIN_SAMPLE_PERCENT} to {MAX_SAMPLE_PERCENT}")

    def includes(self, kind: str) -> bool:
        return ALL_KINDS in self.kinds or kind in self.kinds


SHADOW_READ_OFF = ShadowReadSettings(kinds=NO_KINDS)


@dataclass(frozen=True)
class _TeamIdentity:
    id: int
    uuid: UUID
    organization_id: UUID


class _ExpiringCache[T]:
    def __init__(
        self,
        ttl_seconds: float = CACHE_TTL_SECONDS,
        max_entries: int = MAX_CACHE_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._entries: dict[int, tuple[float, T]] = {}
        self._lock = threading.Lock()
        _caches.add(self)

    def get(self, team_id: int) -> T | None:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(team_id)
            if entry is None:
                return None
            if entry[0] <= now:
                del self._entries[team_id]
                return None
            return entry[1]

    def put(self, team_id: int, value: T) -> None:
        expires_at = self._clock() + self._ttl_seconds
        with self._lock:
            self._entries.pop(team_id, None)
            # Entries are in insertion order, so the first entry is the oldest one.
            while self._entries and len(self._entries) >= self._max_entries:
                del self._entries[next(iter(self._entries))]
            self._entries[team_id] = (expires_at, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _replace_lock(self) -> None:
        self._lock = threading.Lock()


_ExpiringKinds = _ExpiringCache[frozenset[str]]

_caches: weakref.WeakSet[_ExpiringCache[Any]] = weakref.WeakSet()


def _reset_cache_locks_after_fork() -> None:
    # A thread of the parent can hold a lock at the fork. That thread does not exist in the child, so the
    # child would wait for the lock for ever. A change that the fork cut off loses at most one entry,
    # which reads as a cache miss.
    for cache in list(_caches):
        cache._replace_lock()


os.register_at_fork(after_in_child=_reset_cache_locks_after_fork)


class _FlagRollout[T]:
    """The evaluation of one rollout flag for a team, its per-process cache and its loaded local definition.

    `parse` turns a payload into a value, or None when the payload is malformed. `off` is the value of a
    team with the flag off. The instance looks up its cache at each call, so that a test can replace the
    module-level cache.
    """

    def __init__(
        self,
        key: str,
        *,
        parse: Callable[[object], T | None],
        off: T,
        kinds_of: Callable[[T], frozenset[str]],
        cache: Callable[[], _ExpiringCache[T]],
    ) -> None:
        self.key = key
        self._parse = parse
        self._off = off
        self._kinds_of = kinds_of
        self._cache = cache

    def cached(self, team_id: int) -> T | None:
        return self._cache().get(team_id)

    def value(self, team_id: int) -> T:
        """The cached value, or a new evaluation. A team that does not exist is off."""
        cached = self.cached(team_id)
        if cached is not None:
            return cached
        team = _load_teams([team_id]).get(team_id)
        if team is None:
            return self._off
        return self.evaluate_and_cache(team)

    def evaluate_and_cache(self, team: _TeamIdentity, *, strict: bool = False) -> T:
        cache = self._cache()
        try:
            # A disabled SDK (tests, opted-out installs, self-capture) never evaluates flags. That is off,
            # not a failure, so it is cached and not counted.
            if posthoganalytics.setup().disabled:
                cache.put(team.id, self._off)
                return self._off
            result = posthoganalytics.get_feature_flag_result(
                self.key,
                str(team.uuid),
                groups={"organization": str(team.organization_id), "project": str(team.id)},
                person_properties=_person_properties(team),
                group_properties={
                    "organization": {"id": str(team.organization_id)},
                    "project": {"id": str(team.id)},
                },
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        except Exception as error:
            return self._evaluation_failed(team, type(error).__name__, strict=strict)
        # The SDK returns None, and does not raise, both when a remote evaluation fails and when the
        # flag does not exist. The loaded local definitions tell the two cases apart.
        if result is None:
            try:
                flag_off_everywhere = self.off_everywhere()
            except Exception as error:
                return self._evaluation_failed(team, type(error).__name__, strict=strict)
            if not flag_off_everywhere:
                return self._evaluation_failed(team, "NoResult", strict=strict)
        # The payload of the flag's `false` result must not enable a team outside the rollout.
        if result is None or not result.enabled:
            cache.put(team.id, self._off)
            return self._off
        payload = result.payload
        value = self._parse(payload)
        if value is None:
            logger.warning(
                "integrations_service_rollout_payload_malformed",
                team_id=team.id,
                flag=self.key,
                payload_type=type(payload).__name__,
            )
            value = self._off
        cache.put(team.id, value)
        return value

    def off_everywhere(self) -> bool:
        """True when the loaded local definitions show the flag as missing, deleted or disabled.

        False when the definitions are not loaded, because then a missing result can also be a failed
        remote evaluation.
        """
        definitions = posthoganalytics.feature_flag_definitions()
        if definitions is None:
            return False
        definition = self._definition(definitions)
        return definition is None or bool(definition.get("deleted")) or not definition.get("active")

    def payload_kinds(self) -> frozenset[str] | None:
        """Every kind that a payload of the flag names, read from the loaded local flag definitions.

        None when the definitions are not loaded. `ALL_KINDS` in the set means a payload names every kind.
        A kind in the set does not prove that a team has it: the flag conditions select the teams.
        """
        try:
            definitions = posthoganalytics.feature_flag_definitions()
        except Exception as error:
            logger.warning(
                "integrations_service_rollout_definitions_failed", flag=self.key, error_type=type(error).__name__
            )
            return None
        if definitions is None:
            return None
        definition = self._definition(definitions)
        if definition is None or definition.get("deleted") or not definition.get("active"):
            return NO_KINDS
        payloads = (definition.get("filters") or {}).get("payloads") or {}
        kinds: set[str] = set()
        for payload in payloads.values():
            value = self._parse(payload)
            if value is not None:
                kinds |= self._kinds_of(value)
        return frozenset(kinds)

    def _definition(self, definitions: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
        return next((flag for flag in definitions if flag.get("key") == self.key), None)

    def _evaluation_failed(self, team: _TeamIdentity, error_type: str, *, strict: bool = False) -> T:
        # Not cached, so that one failure does not turn the flag off for the whole TTL.
        FLAG_ERRORS.inc()
        logger.warning(
            "integrations_service_rollout_flag_failed",
            team_id=team.id,
            flag=self.key,
            error_type=error_type,
        )
        if strict:
            raise RolloutUnavailable(team.id)
        return self._off


def _person_properties(team: _TeamIdentity) -> dict[str, str]:
    properties = {"team_id": str(team.id)}
    # Without a deployment (self-hosted, local dev, tests) there is no region to target.
    if settings.CLOUD_DEPLOYMENT:
        properties["region"] = settings.CLOUD_DEPLOYMENT
    return properties


def _payload_object(payload: object) -> dict[str, Any] | None:
    """The payload as a JSON object, or None when it is not one."""
    if isinstance(payload, str | bytes):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    return payload if isinstance(payload, dict) else None


def _kinds_in(payload: dict[str, Any]) -> frozenset[str] | None:
    kinds = payload.get("kinds")
    if not isinstance(kinds, list) or not all(isinstance(kind, str) and kind for kind in kinds):
        return None
    if ALL_KINDS in kinds:
        return frozenset({ALL_KINDS})
    return frozenset(kinds)


def _parse_kinds(payload: object) -> frozenset[str] | None:
    """The kinds in the payload, or None when the payload is malformed."""
    if payload is None:
        return NO_KINDS
    payload_object = _payload_object(payload)
    if payload_object is None:
        return None
    return _kinds_in(payload_object)


def _parse_shadow_read_settings(payload: object) -> ShadowReadSettings | None:
    """The settings in the payload, or None when the payload is malformed."""
    if payload is None:
        return SHADOW_READ_OFF
    payload_object = _payload_object(payload)
    if payload_object is None:
        return None
    kinds = _kinds_in(payload_object)
    if kinds is None:
        return None
    sample_percent = payload_object.get("sample_percent", MAX_SAMPLE_PERCENT)
    # `type() is int` refuses a bool, which is a subclass of int.
    if type(sample_percent) is not int or not MIN_SAMPLE_PERCENT <= sample_percent <= MAX_SAMPLE_PERCENT:
        return None
    return ShadowReadSettings(kinds=kinds, sample_percent=sample_percent)


_cache = _ExpiringKinds()
_shadow_read_cache = _ExpiringCache[ShadowReadSettings]()

_dual_write = _FlagRollout(
    DUAL_WRITE_FLAG, parse=_parse_kinds, off=NO_KINDS, kinds_of=lambda kinds: kinds, cache=lambda: _cache
)
_shadow_read = _FlagRollout(
    SHADOW_READ_FLAG,
    parse=_parse_shadow_read_settings,
    off=SHADOW_READ_OFF,
    kinds_of=lambda shadow_read_settings: shadow_read_settings.kinds,
    cache=lambda: _shadow_read_cache,
)


def dual_write_kinds(team_id: int) -> frozenset[str]:
    """The integration kinds that the team dual writes. `ALL_KINDS` in the set means every kind.

    A team deleted within the cache TTL can still return its cached kinds. Use `require_team_kinds`
    where that matters.
    """
    cached = _cache.get(team_id)
    if cached is not None:
        return cached
    team = _load_teams([team_id]).get(team_id)
    if team is None:
        return NO_KINDS
    return _evaluate_and_cache(team)


def dual_write_enabled(team_id: int, kind: str) -> bool:
    kinds = dual_write_kinds(team_id)
    return ALL_KINDS in kinds or kind in kinds


def dual_write_kinds_for_teams(team_ids: Iterable[int]) -> dict[int, frozenset[str]]:
    """`dual_write_kinds` for many teams, with one `Team` query for the teams that are not cached.

    A team deleted within the cache TTL can still return its cached kinds, as in `dual_write_kinds`.
    """
    result: dict[int, frozenset[str]] = {}
    missing: list[int] = []
    for team_id in dict.fromkeys(team_ids):
        cached = _cache.get(team_id)
        if cached is None:
            missing.append(team_id)
        else:
            result[team_id] = cached
    if missing:
        teams = _load_teams(missing)
        for team_id in missing:
            team = teams.get(team_id)
            result[team_id] = NO_KINDS if team is None else _evaluate_and_cache(team)
    return result


def require_team_kinds(team_id: int) -> frozenset[str]:
    """Like `dual_write_kinds`, but raises `TeamGone` when the team does not exist.

    The team is always read from the database, also when its kinds are cached, so that a team deleted
    within the cache TTL still raises.
    """
    team = _load_teams([team_id]).get(team_id)
    if team is None:
        raise TeamGone(team_id)
    cached = _cache.get(team_id)
    if cached is not None:
        return cached
    return _evaluate_and_cache(team)


def fresh_dual_write_enabled(team_id: int, kind: str) -> bool:
    """`dual_write_enabled` evaluated now, past the cache. A deleted team is off.

    Raises `RolloutUnavailable` when the evaluation fails, so that a caller can retry instead of reading "off".
    """
    team = _load_teams([team_id]).get(team_id)
    if team is None:
        return False
    kinds = _evaluate_and_cache(team, strict=True)
    return ALL_KINDS in kinds or kind in kinds


def dual_write_kinds_or_unknown_for_teams(team_ids: Iterable[int]) -> dict[int, frozenset[str] | None]:
    """`dual_write_kinds_for_teams`, with None for a team whose flag evaluation failed."""
    result: dict[int, frozenset[str] | None] = {}
    missing: list[int] = []
    for team_id in dict.fromkeys(team_ids):
        cached = _cache.get(team_id)
        if cached is None:
            missing.append(team_id)
        else:
            result[team_id] = cached
    if missing:
        teams = _load_teams(missing)
        for team_id in missing:
            team = teams.get(team_id)
            if team is None:
                result[team_id] = NO_KINDS
                continue
            try:
                result[team_id] = _evaluate_and_cache(team, strict=True)
            except RolloutUnavailable:
                result[team_id] = None
    return result


def confirmed_dual_write_kinds(team_ids: Iterable[int]) -> dict[int, frozenset[str] | None]:
    """`dual_write_kinds_for_teams` for a check that must fail closed, such as the guard of a purge.

    It skips the cache, so a flag change shows at once. A team whose flag could not be evaluated,
    also because the SDK is disabled in this process, maps to None. A team that does not exist maps
    to no kinds.
    """
    ids = list(dict.fromkeys(team_ids))
    teams = _load_teams(ids)
    sdk_disabled = _sdk_disabled()
    result: dict[int, frozenset[str] | None] = {}
    for team_id in ids:
        team = teams.get(team_id)
        if team is None:
            result[team_id] = NO_KINDS
        elif sdk_disabled:
            result[team_id] = None
        else:
            try:
                result[team_id] = _evaluate_and_cache(team, strict=True)
            except RolloutUnavailable:
                result[team_id] = None
    return result


def flag_payload_kinds() -> frozenset[str] | None:
    """Every kind that a payload of the dual-write flag names, read from the loaded local flag definitions.

    None when the definitions are not loaded. `ALL_KINDS` in the set means a payload names every kind.
    A kind in the set does not prove that a team dual writes it: the flag conditions select the teams.
    """
    return _dual_write.payload_kinds()


def shadow_read_settings(team_id: int) -> ShadowReadSettings:
    """The kinds and the sample percent of the shadow-read flag for the team. `ALL_KINDS` means every kind.

    The kinds do not include the dual-write check. Use `shadow_read_enabled` for one kind.
    """
    return _shadow_read.value(team_id)


def shadow_read_enabled(team_id: int, kind: str) -> bool:
    """True when both the shadow-read flag and the dual-write flag hold the kind for the team."""
    return shadow_read_settings(team_id).includes(kind) and dual_write_enabled(team_id, kind)


def cached_shadow_read_settings(team_id: int) -> ShadowReadSettings | None:
    """`shadow_read_settings` from the cache only, or None on a miss. It makes no SDK call and no query."""
    return _shadow_read.cached(team_id)


def fresh_shadow_read_settings(team_id: int) -> ShadowReadSettings:
    """`shadow_read_settings` evaluated now, past the cache. A deleted team is off.

    Raises `RolloutUnavailable` when the evaluation fails, so that a caller can retry instead of reading "off".
    """
    team = _load_teams([team_id]).get(team_id)
    if team is None:
        return SHADOW_READ_OFF
    return _shadow_read.evaluate_and_cache(team, strict=True)


def shadow_read_payload_kinds() -> frozenset[str] | None:
    """Every kind that a payload of the shadow-read flag names, read from the loaded local flag definitions.

    None when the definitions are not loaded or cannot be read. An empty set when the flag is missing, deleted or
    disabled. `ALL_KINDS` in the set means a payload names every kind. It makes no network call and no query.
    """
    return _shadow_read.payload_kinds()


def shadow_read_off_everywhere() -> bool:
    """True when the loaded local definitions show the shadow-read flag as missing, deleted or disabled.

    False when the definitions are not loaded or cannot be read. It makes no network call and no query.
    """
    try:
        return _shadow_read.off_everywhere()
    except Exception as error:
        logger.warning(
            "integrations_service_rollout_definitions_failed", flag=SHADOW_READ_FLAG, error_type=type(error).__name__
        )
        return False


def _sdk_disabled() -> bool:
    try:
        return bool(posthoganalytics.setup().disabled)
    except Exception:
        # Cannot tell, so the caller treats every team as unknown.
        return True


def reset_caches() -> None:
    _cache.clear()
    _shadow_read_cache.clear()


def _load_teams(team_ids: list[int]) -> dict[int, _TeamIdentity]:
    rows = Team.objects.filter(id__in=team_ids).values_list("id", "uuid", "organization_id")
    return {row[0]: _TeamIdentity(id=row[0], uuid=row[1], organization_id=row[2]) for row in rows}


def _evaluate_and_cache(team: _TeamIdentity, *, strict: bool = False) -> frozenset[str]:
    return _dual_write.evaluate_and_cache(team, strict=strict)
