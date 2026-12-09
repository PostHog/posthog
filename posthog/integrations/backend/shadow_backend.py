"""Shadow reads: compare a sample of the reads of the primary backend with the credentials service.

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
import dataclasses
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
from posthog.integrations.backend.service_backend import (
    RowBudget,
    ServiceBackend,
    ServiceIntegrationRecord,
    ServiceScopeMismatch,
    UnreturnedSecrets,
)
from posthog.integrations.backend.service_transport import (
    IntegrationKindForbidden,
    IntegrationServiceError,
    IntegrationServiceUnavailable,
    ReplayBudget,
    ServiceReplayBudgetExceeded,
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
    Comparison,
    Expected,
    NotFound,
    Observed,
    RowsComparison,
    compare_record,
    compare_rows,
    compare_value,
    has_lossy_number,
)
from posthog.integrations.shadow.outcomes import ShadowOutcome
from posthog.integrations.shadow.sampler import (
    CROSS_TEAM_INTERVAL_SECONDS,
    GET_INTERVAL_SECONDS,
    GET_JITTER_FRACTION,
    QUERY_INTERVAL_SECONDS,
    RowLimiter,
    TokenBucket,
)
from posthog.integrations.shadow.worker import ShadowJob, ShadowWorker

logger = structlog.get_logger(__name__)

MAX_TEAM_ROWS = 50
MAX_CROSS_TEAM_ROWS = 200
MAX_CROSS_TEAM_TEAMS = 20
MAX_CROSS_TEAM_ATTEMPTS = MAX_CROSS_TEAM_TEAMS
OFF_EVERYWHERE_REFRESH_SECONDS = 10.0
SHADOW_TIMEOUT_SECONDS = 2.0
SHADOW_ATTEMPTS = 1

ExpectedResult = Expected | NotFound | tuple[Expected, ...] | bool | int
ObservedResult = Observed | NotFound | tuple[Observed, ...] | bool | int
# Runs the read again on the shadow backend, with the scope narrowed to the enrolled kinds and, for
# `get_many`, the ids of the enrolled rows that the primary returned. A read across teams gets the
# enrolled teams of those kinds instead of row ids.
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
    kinds: frozenset[str]
    # True when the result cannot be split by kind (one row, not found, or a value), so every kind must be enrolled.
    every_kind_required: bool
    expected: ExpectedResult = field(repr=False)
    ordered: bool
    repeat: Repeat = field(repr=False)
    too_large: bool = False


@frozen
class _TeamKind:
    team_id: int
    kind: str


@frozen
class _CrossTeamPairs:
    """The (team, kind) pairs that the flags must hold for a read across teams."""

    pairs: frozenset[_TeamKind]
    # True when the result cannot be split by row (one row, or a value), so every pair must be enrolled.
    every_pair_required: bool
    # True when the read covers more rows or pairs than one job compares. `pairs` then holds the first pairs only.
    too_large: bool = False


_NO_PAIRS = _CrossTeamPairs(pairs=frozenset(), every_pair_required=True)


@frozen
class _CrossTeamSample:
    """One admitted primary read of the rows of many teams, copied into plain data for the job. It holds no secret."""

    operation: str
    # The service op of the read, for the log of a refused read. A missing policy entry names this op.
    service_op: str
    pairs: frozenset[_TeamKind]
    every_pair_required: bool
    expected: ExpectedResult = field(repr=False)
    scope: RowScope
    repeat: Repeat = field(repr=False)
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
    """A `StorageBackend` that sends every operation to `primary`, and compares a sample of reads with a shadow.

    Shadowed: `get`, `get_many`, and `find`, `list`, `exists` and `count` with a `team_id`. Across
    teams: `list`, `exists` and `count` without a `team_id`, `get_by_external_id`, and
    `list_across_teams` without `after_id` and `limit`. Every other operation goes to the primary only.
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
        self._cross_team_limiter = RowLimiter(interval_seconds=CROSS_TEAM_INTERVAL_SECONDS, clock=clock, rand=rand)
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

    def get_by_external_id(self, scope: RowScope, *, external_id: str, id: int) -> IntegrationRecord:
        # A not-found answer is not shadowed: it names no team, so the flags cannot gate it.
        record = self.primary.get_by_external_id(scope, external_id=external_id, id=id)

        self._offer_cross_team(
            "get_by_external_id",
            "read_by_external_id",
            scope,
            lambda: ("get_by_external_id", scope, external_id, id),
            record,
            lambda backend, shadow_scope, _ids: backend.get_by_external_id(
                shadow_scope, external_id=external_id, id=id
            ),
        )
        return record

    def list_across_teams(
        self, scope: RowScope, cross_team_filter: CrossTeamFilter
    ) -> builtins.list[IntegrationRecord]:
        records = self.primary.list_across_teams(scope, cross_team_filter)
        # A paged read sees part of the rows, and the next page depends on the last id of this page.
        if cross_team_filter.after_id is not None or cross_team_filter.limit is not None:
            return records

        def limiter_key() -> Hashable:
            return ("list_across_teams", hash((scope, _canonical_filter(cross_team_filter))))

        self._offer_cross_team(
            "list_across_teams",
            "list_across_teams",
            scope,
            limiter_key,
            records,
            lambda backend, shadow_scope, team_ids: backend.list_across_teams(
                shadow_scope, dataclasses.replace(cross_team_filter, team_ids=team_ids)
            ),
            named_team_ids=_named_teams(cross_team_filter),
        )
        return records

    # Primary only

    def count_by_external_ids(self, scope: RowScope, *, external_ids: Sequence[str]) -> dict[str, int]:
        return self.primary.count_by_external_ids(scope, external_ids=external_ids)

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
        if team_id is None:
            if operation != "find":
                self._offer_cross_team_query(operation, scope, row_filter, result, repeat, newest_first=newest_first)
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

    def _offer_cross_team_query(
        self,
        operation: str,
        scope: RowScope,
        row_filter: RowFilter,
        result: object,
        repeat: Repeat,
        *,
        newest_first: bool,
    ) -> None:
        def limiter_key() -> Hashable:
            where = json.dumps(dict(row_filter.where), sort_keys=True, default=str)
            teams = _id_set(row_filter.team_ids)
            return (operation, hash((scope, teams, row_filter.external_id, where, newest_first)))

        team_ids = row_filter.team_ids
        if team_ids is not None:
            repeat = partial(_with_enrolled_teams, operation, row_filter, newest_first)
        self._offer_cross_team(
            operation,
            _service_op_of_query(row_filter),
            scope,
            limiter_key,
            result,
            repeat,
            named_team_ids=team_ids,
        )

    def _offer_cross_team(
        self,
        operation: str,
        service_op: str,
        scope: RowScope,
        limiter_key: Callable[[], Hashable],
        result: object,
        repeat: Repeat,
        *,
        named_team_ids: tuple[int, ...] | None = None,
    ) -> None:
        """`_offer` for a read of the rows of many teams. The flags gate each (team, kind) pair of the result.

        The caller thread reads at most `MAX_CROSS_TEAM_ROWS + 1` rows of the result. A larger read always
        goes to the job, which runs both flag gates before it counts `skipped_large`.
        """
        if _failed_or_false("off_everywhere", lambda: not self._flag_off_everywhere()):
            return
        candidate = _guarded("pairs", lambda: _cross_team_pairs(scope, result, named_team_ids))
        if not isinstance(candidate, _CrossTeamPairs) or not candidate.pairs:
            return
        found: _CrossTeamPairs = candidate
        cached = _guarded("cached_flag", lambda: _cached_settings(found.pairs), default=_FAILED)
        if cached is _FAILED or _failed_or_false(
            "cached_flag", lambda: _possibly_enrolled(cached, found.pairs, found.every_pair_required)
        ):
            return
        key = _guarded("row_limiter", limiter_key, default=_FAILED)
        if key is _FAILED or _failed_or_false(
            "row_limiter",
            lambda: self._cross_team_limiter.admit(
                key, gate=lambda: not _failed_or_false("token_bucket", self._bucket.take)
            ),
        ):
            return
        expected: ExpectedResult = ()
        if not found.too_large:
            expected = _guarded("snapshot", lambda: _cross_team_snapshot(result), default=_FAILED)
            if expected is _FAILED:
                return
        sample = _CrossTeamSample(
            operation=operation,
            service_op=service_op,
            scope=scope,
            pairs=found.pairs,
            every_pair_required=found.every_pair_required,
            expected=expected,
            repeat=repeat,
            too_large=found.too_large,
        )
        pairs = found.pairs
        _guarded(
            "submit",
            lambda: self._current_worker().submit(
                ShadowJob(
                    kind=min(pair.kind for pair in pairs),
                    operation=operation,
                    run=partial(self._run_cross_team, sample),
                )
            ),
        )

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

    def _replay_groups(self, sample: _CrossTeamSample, enrolled: frozenset[_TeamKind]) -> builtins.list[object]:
        row_budget = RowBudget(MAX_CROSS_TEAM_ROWS)
        # Allow one attempt per team for a single kind. Give the replay the time of one shadow request.
        replay_budget = ReplayBudget(
            max_attempts=MAX_CROSS_TEAM_ATTEMPTS, duration_seconds=SHADOW_TIMEOUT_SECONDS, clock=self._clock
        )
        shadow = self._shadow()
        if isinstance(shadow, ServiceBackend):
            shadow = shadow.without_secrets(row_budget=row_budget, replay_budget=replay_budget)
        answers: builtins.list[object] = []
        for kinds, team_ids in _team_groups(enrolled):
            group_backend = shadow.for_teams(team_ids) if isinstance(shadow, ServiceBackend) else shadow
            answer = sample.repeat(group_backend, _narrowed_scope(sample.scope, kinds), team_ids)
            _validate_group_answer(answer, kinds, team_ids)
            if isinstance(shadow, ServiceBackend):
                replay_budget.remaining_seconds()
            else:
                row_budget.charge(_answer_rows(answer, sample.operation))
            answers.append(answer)
        return answers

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
            outcome = _service_error_outcome(error)
            _count_each(enrolled, outcome)
            logger.warning(
                "integrations_shadow_read_failed",
                team_id=sample.team_id,
                kinds=sorted(enrolled),
                operation=sample.operation,
                outcome=outcome.value,
                error_type=type(error).__name__,
            )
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

    def _run_cross_team(self, sample: _CrossTeamSample) -> None:
        enrolled = self._enrolled_pairs(sample)
        if not enrolled:
            return
        enrolled_kinds = _kinds(enrolled)
        if sample.too_large:
            _count_each(enrolled_kinds, ShadowOutcome.SKIPPED_LARGE)
            return
        expected = sample.expected
        if isinstance(expected, tuple):
            expected = _enrolled_rows(expected, enrolled)
        lossy = _lossy_kinds(expected, enrolled_kinds)
        if lossy:
            _count_each(lossy, ShadowOutcome.EXCLUDED_LOSSY_NUMBER)
            return
        observed = self._read_shadow_across_teams(sample, enrolled)
        if observed is None:
            return
        if isinstance(observed, tuple) and len(_enrolled_rows(observed, enrolled)) != len(observed):
            _report_out_of_scope(sample, enrolled)
            return
        _compare_across_teams(sample, enrolled, expected, observed)

    def _enrolled_pairs(self, sample: _CrossTeamSample) -> frozenset[_TeamKind]:
        """The pairs of the sample that both flags hold, after `sample_percent`. Empty stops the job."""
        settings = rollout.shadow_read_settings_for_teams(_teams(sample.pairs))
        flagged = frozenset(pair for pair in sample.pairs if settings[pair.team_id].includes(pair.kind))
        if not flagged or (sample.every_pair_required and flagged != sample.pairs):
            return frozenset()
        dual_write = rollout.dual_write_kinds_for_teams(_teams(flagged))
        dual_write_off = frozenset(pair for pair in flagged if not _holds(dual_write[pair.team_id], pair.kind))
        _count_each(_kinds(dual_write_off), ShadowOutcome.DUAL_WRITE_OFF)
        enrolled = flagged - dual_write_off
        if not enrolled or (sample.every_pair_required and dual_write_off):
            return frozenset()
        # One sample decision covers every team of the read, so the lowest percent of its teams applies.
        if self._rand() * 100 >= min(settings[team_id].sample_percent for team_id in _teams(enrolled)):
            return frozenset()
        return enrolled

    def _read_shadow_across_teams(
        self, sample: _CrossTeamSample, enrolled: frozenset[_TeamKind]
    ) -> ObservedResult | None:
        """The same read on the shadow backend, without secrets, or None after a failure that it counted."""
        try:
            with metrics.measure_duration():
                answers = self._replay_groups(sample, enrolled)
        except ServiceScopeMismatch:
            _report_out_of_scope(sample, enrolled)
            return None
        except Exception as error:
            if isinstance(error, IntegrationNotFound) and not isinstance(error, IntegrationKindForbidden):
                return NOT_FOUND
            outcome = _service_error_outcome(error)
            _count_each(_kinds(enrolled), outcome)
            logger.warning(
                "integrations_shadow_read_failed",
                team_ids=_teams(enrolled),
                kinds=sorted(_kinds(enrolled)),
                operation=sample.operation,
                service_op=sample.service_op,
                outcome=outcome.value,
                error_type=type(error).__name__,
                error_code=getattr(error, "code", None),
            )
            return None
        if len(answers) == 1:
            return _metadata_observed_result(answers[0])
        return _metadata_observed_result([row for answer in answers for row in cast(builtins.list, answer)])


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
    # Every key counts for `unreadable`, because the service refuses the whole row when one key is
    # unreadable. Only the keys that `resolve` returns are copied.
    readable, unreadable_keys = split_unreadable(record.sensitive_config)
    withheld = WITHHELD_OAUTH_SECRET_KEYS if record.auth_type == "oauth" else WITHHELD_SECRET_KEYS
    secrets = {key: copy.deepcopy(value) for key, value in readable.items() if key not in withheld}
    return dataclasses.replace(_metadata_expected(record), secrets=secrets, unreadable=bool(unreadable_keys))


def _observed(record: IntegrationRecord) -> Observed:
    unreturned = ServiceBackend.unreturned_secrets(record)
    if unreturned == UnreturnedSecrets.WITHHELD:
        raise ValueError("The shadow read returned a row without secrets")
    return dataclasses.replace(
        _metadata_observed(record),
        secrets={} if unreturned is not None else dict(record.sensitive_config),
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
    if isinstance(error, ServiceReplayBudgetExceeded):
        return ShadowOutcome.SKIPPED_BUDGET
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


def _teams(pairs: frozenset[_TeamKind]) -> builtins.list[int]:
    return sorted({pair.team_id for pair in pairs})


def _kinds(pairs: frozenset[_TeamKind]) -> frozenset[str]:
    return frozenset(pair.kind for pair in pairs)


def _team_groups(pairs: frozenset[_TeamKind]) -> builtins.list[tuple[frozenset[str], tuple[int, ...]]]:
    """The enrolled pairs as (kinds, teams) groups: each group holds the kinds that share the same enrolled teams."""
    teams_by_kind: dict[str, set[int]] = {}
    for pair in pairs:
        teams_by_kind.setdefault(pair.kind, set()).add(pair.team_id)
    kinds_by_teams: dict[tuple[int, ...], set[str]] = {}
    for kind, teams in teams_by_kind.items():
        kinds_by_teams.setdefault(tuple(sorted(teams)), set()).add(kind)
    return [(frozenset(kinds), teams) for teams, kinds in sorted(kinds_by_teams.items())]


def _with_enrolled_teams(
    operation: str,
    row_filter: RowFilter,
    newest_first: bool,
    backend: StorageBackend,
    shadow_scope: RowScope,
    team_ids: tuple[int, ...],
) -> object:
    """The replay of a `list`, `exists` or `count` with `team_ids`, for the enrolled teams only."""
    narrowed = dataclasses.replace(row_filter, team_ids=team_ids)
    if operation == "list":
        return backend.list(shadow_scope, narrowed, newest_first=newest_first)
    if operation == "exists":
        return backend.exists(shadow_scope, narrowed)
    return backend.count(shadow_scope, narrowed)


def _id_set(ids: tuple[int, ...] | None) -> tuple[int, ...] | None:
    # Membership filters ignore order and repeats, so equal filters share one limiter entry.
    return None if ids is None else tuple(sorted(set(ids)))


def _canonical_filter(cross_team_filter: CrossTeamFilter) -> str:
    canonical = dataclasses.replace(
        cross_team_filter,
        team_ids=_id_set(cross_team_filter.team_ids),
        exclude_team_ids=_id_set(cross_team_filter.exclude_team_ids) or (),
        created_by_ids=_id_set(cross_team_filter.created_by_ids),
        where_in={
            key: tuple(sorted(set(values), key=lambda value: json.dumps(value)))
            for key, values in cross_team_filter.where_in.items()
        },
    )
    return json.dumps(dataclasses.asdict(canonical), sort_keys=True, default=str)


def _holds(kinds: frozenset[str], kind: str) -> bool:
    return rollout.ALL_KINDS in kinds or kind in kinds


def _named_teams(cross_team_filter: CrossTeamFilter) -> tuple[int, ...] | None:
    if cross_team_filter.team_ids is None:
        return None
    excluded = set(cross_team_filter.exclude_team_ids)
    return tuple(team_id for team_id in cross_team_filter.team_ids if team_id not in excluded)


def _service_op_of_query(row_filter: RowFilter) -> str:
    """The service op of a `list`, `exists` or `count` without a `team_id`, as `ServiceBackend._select` picks it."""
    if row_filter.team_ids is not None:
        return "read"
    if row_filter.external_id is not None and not row_filter.where:
        return "read_by_external_id"
    return "list_across_teams"


def _cross_team_pairs(scope: RowScope, result: object, named_team_ids: tuple[int, ...] | None) -> _CrossTeamPairs:
    """The (team, kind) pairs of a read across teams. It reads at most `MAX_CROSS_TEAM_ROWS + 1` rows or teams.

    A list covers each named kind for each team of its rows and each team it names, so a row of a named
    kind that only the service holds still counts.
    """
    # The service reads across teams only for named kinds, and refuses source rows mixed with other rows
    # for a token that names kinds, so such a read would always end as `forbidden`.
    if scope.kinds is None or scope.source_rows == SourceRows.INCLUDE or result is None or result is NOT_FOUND:
        return _NO_PAIRS
    kinds = sorted({kind.kind for kind in scope.kinds})
    if isinstance(result, bool | int):
        # A value covers every team and kind that the read names. A read that names no team is not shadowed.
        if named_team_ids is None:
            return _NO_PAIRS
        teams = builtins.list(dict.fromkeys(named_team_ids[: MAX_CROSS_TEAM_ROWS + 1]))
        # The service reads every counted row, so a count above the row limit is too large as well.
        too_large = type(result) is int and result > MAX_CROSS_TEAM_ROWS
        every_pair_required = True
    elif isinstance(result, builtins.list):
        rows = result[: MAX_CROSS_TEAM_ROWS + 1]
        named = (named_team_ids or ())[: MAX_CROSS_TEAM_ROWS + 1]
        teams = builtins.list(dict.fromkeys([*(row.team_id for row in rows), *named]))
        too_large = len(result) > MAX_CROSS_TEAM_ROWS
        every_pair_required = False
    else:
        record: Any = result
        return _CrossTeamPairs(
            pairs=frozenset({_TeamKind(team_id=record.team_id, kind=record.kind)}), every_pair_required=True
        )
    if len(teams) > MAX_CROSS_TEAM_TEAMS:
        too_large = True
        teams = teams[:MAX_CROSS_TEAM_TEAMS]
    pairs = [_TeamKind(team_id=team_id, kind=kind) for team_id in teams for kind in kinds]
    if len(pairs) > MAX_CROSS_TEAM_ROWS:
        too_large = True
        pairs = pairs[:MAX_CROSS_TEAM_ROWS]
    return _CrossTeamPairs(pairs=frozenset(pairs), every_pair_required=every_pair_required, too_large=too_large)


def _cached_settings(pairs: frozenset[_TeamKind]) -> dict[int, rollout.ShadowReadSettings | None]:
    return {team_id: rollout.cached_shadow_read_settings(team_id) for team_id in _teams(pairs)}


def _possibly_enrolled(
    cached: dict[int, rollout.ShadowReadSettings | None], pairs: frozenset[_TeamKind], every_pair_required: bool
) -> bool:
    # A cache miss can still be enrolled. Only a cached value without the kind rules a pair out.
    possible = [(settings := cached[pair.team_id]) is None or settings.includes(pair.kind) for pair in pairs]
    return all(possible) if every_pair_required else any(possible)


def _cross_team_snapshot(result: object) -> ExpectedResult:
    if isinstance(result, bool | int):
        return result
    if isinstance(result, builtins.list):
        return tuple(_metadata_expected(row) for row in result)
    record: Any = result
    return _metadata_expected(record)


def _metadata_expected(record: IntegrationRecord) -> Expected:
    # Never reads `sensitive_config`, so no secret of another team leaves the row.
    config = record.config if isinstance(record.config, Mapping) else {}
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
        secrets={},
        row_version=_loaded_row_version(record),
    )


def _metadata_observed(record: IntegrationRecord) -> Observed:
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
        secrets={},
        source_version=record.source_version if isinstance(record, ServiceIntegrationRecord) else None,
    )


def _metadata_observed_result(answer: object) -> ObservedResult:
    if answer is None or answer is NOT_FOUND:
        return NOT_FOUND
    if isinstance(answer, bool | int):
        return answer
    if isinstance(answer, builtins.list):
        return tuple(_metadata_observed(record) for record in answer)
    return _metadata_observed(cast(IntegrationRecord, answer))


def _enrolled_rows[R: Expected | Observed](rows: tuple[R, ...], enrolled: frozenset[_TeamKind]) -> tuple[R, ...]:
    return tuple(row for row in rows if _TeamKind(team_id=row.team_id, kind=row.kind) in enrolled)


def _validate_group_answer(answer: object, kinds: frozenset[str], team_ids: tuple[int, ...]) -> None:
    if answer is None or answer is NOT_FOUND or isinstance(answer, bool | int):
        return
    rows: Sequence[IntegrationRecord] = (
        answer if isinstance(answer, builtins.list) else (cast(IntegrationRecord, answer),)
    )
    allowed_teams = frozenset(team_ids)
    for row in rows:
        if row.team_id not in allowed_teams or row.kind not in kinds:
            raise ServiceScopeMismatch()


def _answer_rows(answer: object, operation: str) -> int:
    if isinstance(answer, builtins.list):
        return len(answer)
    if operation == "count" and type(answer) is int:
        return answer
    return 1 if answer not in (None, NOT_FOUND, False) else 0


def _compare_across_teams(
    sample: _CrossTeamSample, enrolled: frozenset[_TeamKind], expected: ExpectedResult, observed: ObservedResult
) -> None:
    if isinstance(expected, tuple):
        if not isinstance(observed, tuple):
            raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")
        team_of = {row.id: row.team_id for row in observed} | {row.id: row.team_id for row in expected}
        for kind in sorted(_kinds(enrolled)):
            rows_comparison = compare_rows(expected, observed, enrolled_kinds={kind})
            legacy_ids = [record.id for record in rows_comparison.records if record.outcome != ShadowOutcome.MATCH]
            team_ids = sorted({team_of[legacy_id] for legacy_id in legacy_ids})
            _report_cross_team(sample, kind, rows_comparison, legacy_ids, team_ids)
        return
    if isinstance(expected, Expected):
        if not isinstance(observed, Observed | NotFound):
            raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")
        rows = [row for row in (expected, observed) if not isinstance(row, NotFound)]
        legacy_ids = [row.id for row in rows]
        team_ids = sorted({row.team_id for row in rows})
        _report_cross_team(sample, expected.kind, compare_record(expected, observed), legacy_ids, team_ids)
        return
    if isinstance(expected, bool | int) and isinstance(observed, bool | int):
        comparison = compare_value(expected, observed)
        for kind in sorted(_kinds(enrolled)):
            _report_cross_team(sample, kind, comparison, [], _teams(enrolled))
        return
    raise TypeError(f"{sample.operation} on the shadow answered {type(observed).__name__}")


def _report_out_of_scope(sample: _CrossTeamSample, enrolled: frozenset[_TeamKind]) -> None:
    _count_each(_kinds(enrolled), ShadowOutcome.MISMATCH)
    # No id of the unexpected rows: they belong to teams or kinds outside the sample.
    logger.warning(
        "integrations_shadow_read_differs",
        team_ids=_teams(enrolled),
        kinds=sorted(_kinds(enrolled)),
        operation=sample.operation,
        outcome=ShadowOutcome.MISMATCH.value,
        reason="outside_requested_scope",
    )


def _report_cross_team(
    sample: _CrossTeamSample,
    kind: str,
    comparison: Comparison | RowsComparison,
    legacy_ids: builtins.list[int],
    team_ids: builtins.list[int],
) -> None:
    metrics.count(kind, comparison.outcome)
    if comparison.outcome == ShadowOutcome.MATCH:
        return
    # Names only. A value or a digest of a value never goes to a log.
    logger.warning(
        "integrations_shadow_read_differs",
        team_ids=team_ids,
        legacy_ids=legacy_ids,
        kind=kind,
        operation=sample.operation,
        outcome=comparison.outcome.value,
        reason=str(comparison.reason),
        fields=builtins.list(comparison.fields),
    )
