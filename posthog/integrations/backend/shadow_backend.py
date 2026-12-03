"""Shadow reads: compare a sample of the team-scoped reads of the primary backend with the credentials service.

`ShadowReadBackend` wraps the primary backend. The caller always gets the primary result or the
primary error. See "Shadow reads" in `posthog/integrations/README.md`.

On the caller thread the wrapper does in-memory work only: no I/O, no query, no flag evaluation.
It checks the loaded flag definitions, the cached flag value of the team, the row limiter and the
token bucket, copies the primary result into plain data, and gives a job to the process worker.
The job does the I/O on the worker thread: the flag evaluations, the service read, the compare
and the count of the outcome.
"""

import copy
import json
import time
import random
import builtins
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import field
from datetime import datetime
from functools import partial
from typing import Any, cast

import requests
import structlog

from posthog.credentials_service.callers import CredentialsCaller
from posthog.dataclasses import frozen
from posthog.integrations import rollout
from posthog.integrations.backend.protocol import (
    KindScope,
    NewIntegration,
    RowFilter,
    RowScope,
    SourceRows,
    StorageBackend,
    TokenRefresh,
)
from posthog.integrations.backend.service_backend import ServiceBackend, ServiceIntegrationRecord, UnreturnedSecrets
from posthog.integrations.backend.service_transport import (
    IntegrationKindForbidden,
    IntegrationServiceError,
    IntegrationServiceUnavailable,
)
from posthog.integrations.contracts import (
    CrossTeamFilter,
    IntegrationNotFound,
    IntegrationPatch,
    IntegrationRecord,
    RepositoryCache,
    UpdatedRows,
)
from posthog.integrations.mirror.snapshot import split_unreadable
from posthog.integrations.shadow import metrics
from posthog.integrations.shadow._locks import ForkSafeLock
from posthog.integrations.shadow.compare import (
    NOT_FOUND,
    Expected,
    NotFound,
    Observed,
    compare_record,
    compare_rows,
    compare_value,
    has_lossy_number,
)
from posthog.integrations.shadow.outcomes import ShadowOutcome
from posthog.integrations.shadow.sampler import (
    GET_INTERVAL_SECONDS,
    GET_JITTER_FRACTION,
    QUERY_INTERVAL_SECONDS,
    RowLimiter,
    TokenBucket,
)
from posthog.integrations.shadow.worker import ShadowJob, ShadowWorker

logger = structlog.get_logger(__name__)

MAX_TEAM_ROWS = 50
OFF_EVERYWHERE_REFRESH_SECONDS = 10.0
SHADOW_TIMEOUT_SECONDS = 2.0
SHADOW_ATTEMPTS = 1

# The result of one read as plain data: one row or not found (get, find), rows (get_many, list), or a value (exists, count).
ExpectedResult = Expected | NotFound | tuple[Expected, ...] | bool | int
ObservedResult = Observed | NotFound | tuple[Observed, ...] | bool | int
# Runs the read again on the shadow backend, with the scope narrowed to the enrolled kinds and, for
# `get_many`, the ids of the enrolled rows that the primary returned.
Repeat = Callable[[StorageBackend, RowScope, tuple[int, ...]], object]

# Secret keys that `resolve` never returns, so the snapshot does not keep them. Keep in sync with
# `exposedCredentials` in services/credentials-service/src/integrations/record.ts.
WITHHELD_SECRET_KEYS = frozenset({"refresh_token"})
WITHHELD_OAUTH_SECRET_KEYS = WITHHELD_SECRET_KEYS | {"client_secret"}


@frozen
class _Sample:
    """One admitted primary read, copied into plain data for the job."""

    operation: str
    team_id: int
    scope: RowScope
    # The kinds that the flags must hold. Empty means the read cannot be attributed to a kind.
    kinds: frozenset[str]
    # True when the result cannot be split by kind (one row, not found, or a value), so every kind must be enrolled.
    every_kind_required: bool
    expected: ExpectedResult = field(repr=False)
    # False for `get_many`, whose dict has no order.
    ordered: bool
    repeat: Repeat = field(repr=False)
    # True when the result had too many rows to copy. The job only counts `skipped_large` after the flag gate.
    too_large: bool = False


def shadow_service_backend(*, session: requests.Session | None = None) -> ServiceBackend:
    """The service backend of the shadow reads.

    A short timeout, no retry and no cache of decrypted secrets. Each resolve token names the enrolled
    kinds, so the service decrypts no row of another kind, and a list of more rows than a sample holds
    stops before it resolves any secret.
    """
    return ServiceBackend(
        session=session,
        caller=CredentialsCaller.INTEGRATIONS_SHADOW,
        timeout_seconds=SHADOW_TIMEOUT_SECONDS,
        attempts=SHADOW_ATTEMPTS,
        cache_resolved=False,
        claim_scope_kinds=True,
        max_rows=MAX_TEAM_ROWS,
    )


_worker: ShadowWorker | None = None
_worker_lock = ForkSafeLock()


def shared_worker() -> ShadowWorker:
    """The one shadow worker of the process."""
    global _worker
    if _worker is None:
        with _worker_lock:
            if _worker is None:
                _worker = ShadowWorker()
    return _worker


class ShadowReadBackend:
    """A `StorageBackend` that sends every operation to `primary`, and compares a sample of team reads with a shadow.

    Shadowed: `get`, `get_many`, and `find`, `list`, `exists` and `count` with a `team_id`. Every other
    operation goes to the primary only.
    """

    def __init__(
        self,
        primary: StorageBackend,
        shadow_factory: Callable[[], StorageBackend],
        *,
        worker: ShadowWorker | None = None,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.primary = primary
        self._shadow_factory = shadow_factory
        self._shadow_backend: StorageBackend | None = None
        self._worker = worker
        self._clock = clock
        self._rand = rand
        self._get_limiter = RowLimiter(
            interval_seconds=GET_INTERVAL_SECONDS, jitter_fraction=GET_JITTER_FRACTION, clock=clock, rand=rand
        )
        self._query_limiter = RowLimiter(interval_seconds=QUERY_INTERVAL_SECONDS, clock=clock, rand=rand)
        self._bucket = TokenBucket(clock=clock)
        self._off_everywhere = False
        self._off_everywhere_checked_at: float | None = None

    # Shadowed reads

    def get(self, scope: RowScope, *, team_id: int, id: int) -> IntegrationRecord:
        def repeat(backend: StorageBackend, shadow_scope: RowScope, _ids: tuple[int, ...]) -> object:
            return backend.get(shadow_scope, team_id=team_id, id=id)

        def admit() -> bool:
            # The primary accepts `"12"` for 12, so both spellings share one limiter entry.
            row_id = _canonical_id(id)
            return row_id is not None and self._get_limiter.admit(("get", team_id, row_id))

        try:
            record = self.primary.get(scope, team_id=team_id, id=id)
        except IntegrationNotFound:
            # Not found is a result too. The caller still gets the error.
            self._offer("get", team_id, scope, admit, NOT_FOUND, repeat)
            raise
        self._offer("get", team_id, scope, admit, record, repeat)
        return record

    def get_many(self, scope: RowScope, *, team_id: int, ids: Sequence[int]) -> dict[int, IntegrationRecord]:
        records = self.primary.get_many(scope, team_id=team_id, ids=ids)

        def admit() -> bool:
            # Keyed on the rows the primary returned, not on the requested ids, which have no bound. A
            # result above the row limit is refused later, so the limiter needs one more key than that.
            found = builtins.list(records)[: MAX_TEAM_ROWS + 1]
            # Every row starts its interval, also after one row is admitted.
            admitted = [self._get_limiter.admit(("get_many", team_id, row_id)) for row_id in found]
            return any(admitted)

        def repeat(backend: StorageBackend, shadow_scope: RowScope, row_ids: tuple[int, ...]) -> object:
            # Only the enrolled rows that the primary returned, so the shadow resolves no other row.
            return backend.get_many(shadow_scope, team_id=team_id, ids=row_ids)

        self._offer("get_many", team_id, scope, admit, records, repeat)
        return records

    def find(self, scope: RowScope, row_filter: RowFilter) -> IntegrationRecord | None:
        record = self.primary.find(scope, row_filter)
        self._offer_query(
            "find",
            scope,
            row_filter,
            NOT_FOUND if record is None else record,
            lambda backend, shadow_scope, _ids: backend.find(shadow_scope, row_filter),
        )
        return record

    def list(
        self, scope: RowScope, row_filter: RowFilter, *, newest_first: bool = False
    ) -> builtins.list[IntegrationRecord]:
        records = self.primary.list(scope, row_filter, newest_first=newest_first)
        self._offer_query(
            "list",
            scope,
            row_filter,
            records,
            lambda backend, shadow_scope, _ids: backend.list(shadow_scope, row_filter, newest_first=newest_first),
            newest_first=newest_first,
        )
        return records

    def exists(self, scope: RowScope, row_filter: RowFilter) -> bool:
        found = self.primary.exists(scope, row_filter)
        self._offer_query(
            "exists",
            scope,
            row_filter,
            found,
            lambda backend, shadow_scope, _ids: backend.exists(shadow_scope, row_filter),
        )
        return found

    def count(self, scope: RowScope, row_filter: RowFilter) -> int:
        counted = self.primary.count(scope, row_filter)
        self._offer_query(
            "count",
            scope,
            row_filter,
            counted,
            lambda backend, shadow_scope, _ids: backend.count(shadow_scope, row_filter),
        )
        return counted

    # Primary only

    def count_by_external_ids(self, scope: RowScope, *, external_ids: Sequence[str]) -> dict[str, int]:
        return self.primary.count_by_external_ids(scope, external_ids=external_ids)

    def get_by_external_id(self, scope: RowScope, *, external_id: str, id: int) -> IntegrationRecord:
        return self.primary.get_by_external_id(scope, external_id=external_id, id=id)

    def list_across_teams(
        self, scope: RowScope, cross_team_filter: CrossTeamFilter
    ) -> builtins.list[IntegrationRecord]:
        return self.primary.list_across_teams(scope, cross_team_filter)

    def create(self, new: NewIntegration) -> IntegrationRecord:
        return self.primary.create(new)

    def upsert(self, scope: RowScope, new: NewIntegration) -> tuple[IntegrationRecord, bool]:
        return self.primary.upsert(scope, new)

    def update(self, scope: RowScope, *, team_id: int, id: int, patch: IntegrationPatch) -> IntegrationRecord:
        return self.primary.update(scope, team_id=team_id, id=id, patch=patch)

    def delete(self, scope: RowScope, *, team_id: int, id: int) -> None:
        self.primary.delete(scope, team_id=team_id, id=id)

    def change_external_id(self, scope: RowScope, *, team_id: int, id: int, external_id: str) -> IntegrationRecord:
        return self.primary.change_external_id(scope, team_id=team_id, id=id, external_id=external_id)

    def update_by_external_id(self, scope: RowScope, *, external_id: str, patch: IntegrationPatch) -> int:
        return self.primary.update_by_external_id(scope, external_id=external_id, patch=patch)

    def delete_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        return self.primary.delete_by_external_id(scope, external_id=external_id)

    def refresh_access_token(
        self, scope: RowScope, *, team_id: int, id: int, stale_access_token: str | None
    ) -> TokenRefresh:
        return self.primary.refresh_access_token(scope, team_id=team_id, id=id, stale_access_token=stale_access_token)

    def update_where(self, scope: RowScope, row_filter: RowFilter, patch: IntegrationPatch) -> UpdatedRows:
        return self.primary.update_where(scope, row_filter, patch)

    def get_repository_cache(self, scope: RowScope, *, team_id: int, id: int) -> RepositoryCache:
        return self.primary.get_repository_cache(scope, team_id=team_id, id=id)

    def set_repository_cache(
        self,
        scope: RowScope,
        *,
        team_id: int,
        id: int,
        repositories: builtins.list[dict[str, object]] | None,
        updated_at: datetime,
    ) -> None:
        self.primary.set_repository_cache(
            scope, team_id=team_id, id=id, repositories=repositories, updated_at=updated_at
        )

    def expire_repository_cache_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        return self.primary.expire_repository_cache_by_external_id(scope, external_id=external_id)

    # Caller thread

    def _offer_query(
        self,
        operation: str,
        scope: RowScope,
        row_filter: RowFilter,
        result: object,
        repeat: Repeat,
        *,
        newest_first: bool = False,
    ) -> None:
        team_id = row_filter.team_id
        # A read of many teams or of every team is a cross-team read, which this wrapper does not shadow.
        if team_id is None:
            return
        # The service lists source rows mixed with other rows only for a token that names no kind, and
        # every shadow token names the enrolled kinds. Such a read would always end as `forbidden`.
        if scope.source_rows == SourceRows.INCLUDE:
            return

        def admit() -> bool:
            where = json.dumps(dict(row_filter.where), sort_keys=True, default=str)
            # A hash, so the limiter keeps a fixed size per entry for filter values of any length.
            key: Hashable = (operation, team_id, hash((scope, row_filter.external_id, where, newest_first)))
            return self._query_limiter.admit(key)

        self._offer(operation, team_id, scope, admit, result, repeat)

    def _offer(
        self,
        operation: str,
        team_id: int,
        scope: RowScope,
        admit: Callable[[], bool],
        result: object,
        repeat: Repeat,
    ) -> None:
        """Steps 1 to 6 of "Shadow reads" in the README. Each step catches its own errors, so none reaches the caller."""
        if _failed_or_false("off_everywhere", lambda: not self._flag_off_everywhere()):
            return
        candidate = _guarded("kinds", lambda: _candidate_kinds(scope, result))
        if candidate is None or not candidate[0]:
            return
        kinds, every_kind_required = candidate
        cached = _guarded("cached_flag", lambda: rollout.cached_shadow_read_settings(team_id), default=_FAILED)
        if cached is _FAILED or (cached is not None and not _admitted_by(cached, kinds, every_kind_required)):
            return
        if _failed_or_false("row_limiter", admit):
            return
        if _failed_or_false("token_bucket", self._bucket.take):
            return
        expected = _guarded("snapshot", lambda: _snapshot(result), default=_FAILED)
        if expected is _FAILED:
            return
        # A result too large to copy still goes to the worker, so `skipped_large` takes the same flag
        # gate and sample as a compare.
        too_large = expected is _TOO_LARGE
        sample = _Sample(
            operation=operation,
            team_id=team_id,
            scope=scope,
            kinds=kinds,
            every_kind_required=every_kind_required,
            expected=() if too_large else expected,
            ordered=operation != "get_many",
            repeat=repeat,
            too_large=too_large,
        )
        _guarded(
            "submit",
            lambda: self._current_worker().submit(
                ShadowJob(kind=min(kinds), operation=operation, run=partial(self._run, sample))
            ),
        )

    def _flag_off_everywhere(self) -> bool:
        now = self._clock()
        checked_at = self._off_everywhere_checked_at
        if checked_at is None or now - checked_at >= OFF_EVERYWHERE_REFRESH_SECONDS:
            self._off_everywhere = rollout.shadow_read_off_everywhere()
            self._off_everywhere_checked_at = now
        return self._off_everywhere

    def _current_worker(self) -> ShadowWorker:
        return self._worker if self._worker is not None else shared_worker()

    # Worker thread

    def _shadow(self) -> StorageBackend:
        # Built on the worker thread at the first job, so a process that never samples a read builds nothing.
        if self._shadow_backend is None:
            self._shadow_backend = self._shadow_factory()
        return self._shadow_backend

    def _run(self, sample: _Sample) -> None:
        enrolled = self._enrolled_kinds(sample)
        if not enrolled:
            return
        if sample.too_large:
            _count_each(enrolled, ShadowOutcome.SKIPPED_LARGE)
            return
        lossy = _lossy_kinds(sample.expected, enrolled)
        if lossy:
            _count_each(lossy, ShadowOutcome.EXCLUDED_LOSSY_NUMBER)
            return
        observed = self._read_shadow(sample, enrolled)
        if observed is not None:
            self._compare(sample, enrolled, observed)

    def _enrolled_kinds(self, sample: _Sample) -> frozenset[str]:
        """The kinds of the sample that both flags hold, after `sample_percent`. Empty stops the job."""
        settings = rollout.shadow_read_settings(sample.team_id)
        flagged = frozenset(kind for kind in sample.kinds if settings.includes(kind))
        if not flagged or (sample.every_kind_required and flagged != sample.kinds):
            return frozenset()
        dual_write_off = frozenset(kind for kind in flagged if not rollout.dual_write_enabled(sample.team_id, kind))
        _count_each(dual_write_off, ShadowOutcome.DUAL_WRITE_OFF)
        enrolled = flagged - dual_write_off
        if not enrolled or (sample.every_kind_required and dual_write_off):
            return frozenset()
        if self._rand() * 100 >= settings.sample_percent:
            return frozenset()
        return enrolled

    def _read_shadow(self, sample: _Sample, enrolled: frozenset[str]) -> ObservedResult | None:
        """The same read on the shadow backend, or None after a failure that it counted."""
        try:
            with metrics.measure_duration():
                answer = sample.repeat(
                    self._shadow(), _narrowed_scope(sample.scope, enrolled), _row_ids(sample, enrolled)
                )
        except Exception as error:
            # A refused kind can mean a row of another kind or a missing policy entry. The two look the
            # same, so it always counts as `forbidden`, never as agreement with the primary.
            if isinstance(error, IntegrationNotFound) and not isinstance(error, IntegrationKindForbidden):
                return NOT_FOUND
            _count_read_failure(sample, enrolled, error)
            return None
        return _observed_result(answer)

    @classmethod
    def _compare(cls, sample: _Sample, enrolled: frozenset[str], observed: ObservedResult) -> None:
        if isinstance(sample.expected, tuple):
            cls._compare_rows(sample, enrolled, sample.expected, observed)
            return
        if isinstance(sample.expected, Expected | NotFound):
            if not isinstance(observed, Observed | NotFound):
                raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")
            comparison = compare_record(sample.expected, observed)
            legacy_ids = [row.id for row in (sample.expected, observed) if not isinstance(row, NotFound)]
        else:
            if not isinstance(observed, bool | int):
                raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")
            comparison = compare_value(sample.expected, observed)
            legacy_ids = []
        for kind in sorted(enrolled):
            _report(sample, kind, comparison.outcome, comparison.reason, comparison.fields, legacy_ids)

    @staticmethod
    def _compare_rows(
        sample: _Sample, enrolled: frozenset[str], expected: tuple[Expected, ...], observed: ObservedResult
    ) -> None:
        if not isinstance(observed, tuple):
            raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")
        expected_rows: Sequence[Expected] = expected
        observed_rows: Sequence[Observed] = observed
        if not sample.ordered:
            expected_rows = sorted(expected_rows, key=lambda row: row.id)
            observed_rows = sorted(observed_rows, key=lambda row: row.id)
        # One compare for each kind, so the outcome of one kind does not hide the outcome of another.
        for kind in sorted(enrolled):
            comparison = compare_rows(expected_rows, observed_rows, enrolled_kinds={kind})
            legacy_ids = [record.id for record in comparison.records if record.outcome != ShadowOutcome.MATCH]
            _report(sample, kind, comparison.outcome, comparison.reason, comparison.fields, legacy_ids)


_FAILED: Any = object()
_TOO_LARGE: Any = object()


def _guarded(step: str, run: Callable[[], Any], *, default: Any = None) -> Any:
    try:
        return run()
    except Exception as error:
        logger.warning("integrations_shadow_offer_failed", step=step, error_type=type(error).__name__)
        return default


def _failed_or_false(step: str, run: Callable[[], bool]) -> bool:
    return _guarded(step, run, default=False) is not True


def _candidate_kinds(scope: RowScope, result: object) -> tuple[frozenset[str], bool]:
    """The kinds that the flags must hold for the read, and True when every one of them must be enrolled."""
    named = None if scope.kinds is None else frozenset(kind.kind for kind in scope.kinds)
    if isinstance(result, dict | builtins.list):
        rows = result.values() if isinstance(result, dict) else result
        return (named if named is not None else frozenset(row.kind for row in rows)), False
    if result is NOT_FOUND or isinstance(result, bool | int):
        # A not-found answer or a value cannot be split by kind, so the read must name its kinds.
        return (named or frozenset()), True
    return frozenset({cast(IntegrationRecord, result).kind}), True


def _admitted_by(settings: rollout.ShadowReadSettings, kinds: frozenset[str], every_kind_required: bool) -> bool:
    included = [settings.includes(kind) for kind in kinds]
    return all(included) if every_kind_required else any(included)


def _count_each(kinds: frozenset[str], outcome: ShadowOutcome) -> None:
    for kind in sorted(kinds):
        metrics.count(kind, outcome)


def _snapshot(result: object) -> ExpectedResult:
    if result is NOT_FOUND or isinstance(result, bool | int):
        return result
    if isinstance(result, dict | builtins.list):
        rows = builtins.list(result.values() if isinstance(result, dict) else result)
        if len(rows) > MAX_TEAM_ROWS:
            return _TOO_LARGE
        return tuple(_expected(row) for row in rows)
    return _expected(cast(IntegrationRecord, result))


def _canonical_id(id: int | str) -> int | None:
    # The primary converts an id with `int()` and finds no row when that fails.
    try:
        return int(id)
    except (TypeError, ValueError):
        return None


def _narrowed_scope(scope: RowScope, enrolled: frozenset[str]) -> RowScope:
    """The scope of the read, with only the enrolled kinds, so the shadow reads no row of another kind."""
    if scope.kinds is None:
        kinds = tuple(KindScope(kind=kind) for kind in sorted(enrolled))
    else:
        kinds = tuple(kind for kind in scope.kinds if kind.kind in enrolled)
    return RowScope(kinds=kinds, source_rows=scope.source_rows)


def _row_ids(sample: _Sample, enrolled: frozenset[str]) -> tuple[int, ...]:
    if not isinstance(sample.expected, tuple):
        return ()
    return tuple(row.id for row in sample.expected if row.kind in enrolled)


def _loaded_row_version(record: IntegrationRecord) -> int | None:
    # A deferred model field loads with a query on read. Only a value that the row already holds is used.
    loaded = getattr(record, "__dict__", None)
    value = loaded.get("row_version") if loaded is not None else getattr(record, "row_version", None)
    return value if type(value) is int else None


def _expected(record: IntegrationRecord) -> Expected:
    config = record.config if isinstance(record.config, Mapping) else {}
    # Every key counts for `unreadable`, because the service refuses the whole row when one key is
    # unreadable. Only the keys that `resolve` returns are copied.
    readable, unreadable_keys = split_unreadable(record.sensitive_config)
    withheld = WITHHELD_OAUTH_SECRET_KEYS if record.auth_type == "oauth" else WITHHELD_SECRET_KEYS
    secrets = {key: copy.deepcopy(value) for key, value in readable.items() if key not in withheld}
    return Expected(
        id=record.id,
        team_id=record.team_id,
        kind=record.kind,
        external_id=record.integration_id,
        errors=record.errors or "",
        created_by_id=record.created_by_id,
        created_at=record.created_at,
        auth_type=record.auth_type,
        display_name=record.display_name,
        config=copy.deepcopy(dict(config)),
        secrets=secrets,
        row_version=_loaded_row_version(record),
        unreadable=bool(unreadable_keys),
    )


def _observed(record: IntegrationRecord) -> Observed:
    unreturned = ServiceBackend.unreturned_secrets(record)
    if unreturned == UnreturnedSecrets.WITHHELD:
        raise ValueError("The shadow read returned a row without secrets")
    return Observed(
        id=record.id,
        team_id=record.team_id,
        kind=record.kind,
        external_id=record.integration_id,
        errors=record.errors or "",
        created_by_id=record.created_by_id,
        created_at=record.created_at,
        auth_type=record.auth_type,
        display_name=record.display_name,
        config=dict(record.config),
        secrets={} if unreturned is not None else dict(record.sensitive_config),
        source_version=record.source_version if isinstance(record, ServiceIntegrationRecord) else None,
        unreadable=unreturned == UnreturnedSecrets.UNREADABLE,
    )


def _observed_result(answer: object) -> ObservedResult:
    if answer is None or answer is NOT_FOUND:
        return NOT_FOUND
    if isinstance(answer, bool | int):
        return answer
    if isinstance(answer, dict):
        return tuple(_observed(record) for record in answer.values())
    if isinstance(answer, builtins.list):
        return tuple(_observed(record) for record in answer)
    return _observed(cast(IntegrationRecord, answer))


def _lossy_kinds(expected: ExpectedResult, enrolled: frozenset[str]) -> frozenset[str]:
    if isinstance(expected, Expected):
        rows: tuple[Expected, ...] = (expected,)
    elif isinstance(expected, tuple):
        rows = expected
    else:
        return frozenset()
    return frozenset(row.kind for row in rows if row.kind in enrolled and has_lossy_number(row))


def _service_error_outcome(error: Exception) -> ShadowOutcome:
    if isinstance(error, IntegrationKindForbidden):
        return ShadowOutcome.FORBIDDEN
    if isinstance(error, IntegrationServiceUnavailable | requests.Timeout | requests.ConnectionError):
        return ShadowOutcome.UNAVAILABLE
    if isinstance(error, IntegrationServiceError):
        if error.code == "too_many_rows":
            return ShadowOutcome.SKIPPED_LARGE
        if error.status == 403:
            return ShadowOutcome.FORBIDDEN
        if error.status == 429:
            return ShadowOutcome.UNAVAILABLE
    return ShadowOutcome.ERROR


def _report(
    sample: _Sample,
    kind: str,
    outcome: ShadowOutcome,
    reason: str,
    fields: tuple[str, ...],
    legacy_ids: builtins.list[int],
) -> None:
    metrics.count(kind, outcome)
    if outcome == ShadowOutcome.MATCH:
        return
    # Names only. A value or a digest of a value never goes to a log.
    logger.warning(
        "integrations_shadow_read_differs",
        team_id=sample.team_id,
        legacy_ids=legacy_ids,
        kind=kind,
        operation=sample.operation,
        outcome=outcome.value,
        reason=str(reason),
        fields=builtins.list(fields),
    )


def compare_one_row(
    record: IntegrationRecord, shadow: StorageBackend, scope: RowScope, *, operation: str
) -> ShadowOutcome:
    """Compares one Django row with a `get` of its id on `shadow`, counts the outcome with the kind of the row, and returns it.

    It skips the flag gate, the sample, the row limiter and the token bucket, so the caller must check the flags.
    The read uses `scope` narrowed to the kind of the row. A row with a lossy number counts `excluded_lossy_number`
    and calls no service. An outcome other than `match` is logged with names only. A failure to snapshot either
    side raises and counts nothing, so the caller counts it.
    """
    kinds = frozenset({record.kind})
    expected = _expected(record)
    sample = _Sample(
        operation=operation,
        team_id=record.team_id,
        scope=scope,
        kinds=kinds,
        every_kind_required=True,
        expected=expected,
        ordered=True,
        repeat=lambda backend, shadow_scope, _ids: backend.get(shadow_scope, team_id=record.team_id, id=record.id),
    )
    if _lossy_kinds(expected, kinds):
        _count_each(kinds, ShadowOutcome.EXCLUDED_LOSSY_NUMBER)
        return ShadowOutcome.EXCLUDED_LOSSY_NUMBER
    try:
        with metrics.measure_duration():
            answer = sample.repeat(shadow, _narrowed_scope(scope, kinds), ())
    except Exception as error:
        if isinstance(error, IntegrationNotFound) and not isinstance(error, IntegrationKindForbidden):
            answer = NOT_FOUND
        else:
            return _count_read_failure(sample, kinds, error)
    observed = _observed_result(answer)
    if not isinstance(observed, Observed | NotFound):
        raise TypeError(f"get on the shadow answered {type(answer).__name__}")
    comparison = compare_record(expected, observed)
    _report(sample, record.kind, comparison.outcome, comparison.reason, comparison.fields, [record.id])
    return comparison.outcome


def _count_read_failure(sample: _Sample, kinds: frozenset[str], error: Exception) -> ShadowOutcome:
    outcome = _service_error_outcome(error)
    _count_each(kinds, outcome)
    logger.warning(
        "integrations_shadow_read_failed",
        team_id=sample.team_id,
        kinds=sorted(kinds),
        operation=sample.operation,
        outcome=outcome.value,
        error_type=type(error).__name__,
    )
    return outcome
