import time
import uuid as uuid_lib
import asyncio
import builtins
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import field
from datetime import timedelta
from enum import StrEnum
from typing import cast

from django.conf import settings
from django.utils import timezone

import structlog
from prometheus_client import Counter, Gauge, Histogram
from redis.exceptions import RedisError
from temporalio import common

from posthog.dataclasses import frozen
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import (
    ActivityContextBase,
    ActivityLog,
    Detail,
    LogActivityEntry,
    bulk_log_activity,
)
from posthog.models.async_deletion import AsyncDeletion, DeletionType
from posthog.models.instance_setting import get_instance_setting
from posthog.models.person import Person
from posthog.models.person.team_delete_batch_slots import BatchSlotWaitTimeout, TeamDeletePersonsBatchSlots
from posthog.models.person.util import (
    LIFECYCLE_DELETE_PERSONS_PER_RPC,
    DistinctIdForPerson,
    PersonDeletionConflict,
    PersonTombstone,
    PersonTombstonePublication,
    _fetch_persons_by_distinct_ids_via_personhog,
    _fetch_persons_by_uuids_via_personhog,
    _paginated_get_distinct_ids_for_person,
    get_person_tombstones,
    tombstone_persons_in_postgres,
    tombstone_persons_via_lifecycle,
)
from posthog.models.user import User
from posthog.temporal.common.client import sync_connect
from posthog.temporal.session_replay.delete_recordings.types import DeletionConfig, RecordingsWithPersonInput

from products.ai_training.backend.facade.api import queue_person_training_deletion

logger = structlog.get_logger(__name__)


class PersonDeletionStep(StrEnum):
    """The steps of a person deletion, in the order they run. Each failure names exactly one."""

    RESOLVE_PERSONS = "resolve_persons"
    FETCH_DISTINCT_IDS = "fetch_distinct_ids"
    QUEUE_TRAINING_DELETION = "queue_training_deletion"
    QUEUE_RECORDING_DELETION = "queue_recording_deletion"
    TOMBSTONE_POSTGRES = "tombstone_postgres"
    PUBLISH_CLICKHOUSE_TOMBSTONE = "publish_clickhouse_tombstone"
    LOG_ACTIVITY = "log_activity"


# Steps that run after the person's profile is deleted. A retry cannot resolve the person again,
# so a failure here is reported but never retried.
STEPS_AFTER_DELETION = frozenset({PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, PersonDeletionStep.LOG_ACTIVITY})


PERSON_DELETION_STEP_FAILURES_COUNTER = Counter(
    "posthog_person_deletion_step_failures_total",
    "Person deletion steps that raised, labelled by the step so a failing dependency is visible on its own.",
    labelnames=["step"],
)

# path: "sync" for the request-time delete, "queued" for the Celery task.
# outcome: "queued" when handed to the task, "deleted" once removed, "failed" per person per attempt,
# "deferred" per person per attempt that found no free persons batch slot.
PERSON_DELETION_PERSONS_COUNTER = Counter(
    "posthog_person_deletion_persons_total",
    "Persons handled by a deletion, by path and per-attempt outcome.",
    labelnames=["path", "outcome"],
)

PERSON_DELETION_DISTINCT_IDS_PER_PERSON = Histogram(
    "posthog_person_deletion_distinct_ids_per_person",
    "Distinct IDs fetched per person by the queued deletion, which shows how wide deleted persons are.",
    buckets=(1, 10, 100, 1_000, 10_000, 100_000, 1_000_000, float("inf")),
)

PERSON_DELETION_BATCH_SLOT_WAIT_SECONDS = Histogram(
    "posthog_person_deletion_batch_slot_wait_seconds",
    "Time that a queued person deletion batch waited for a persons batch slot.",
    buckets=(0.1, 0.5, 1, 2, 5, 10, float("inf")),
)

# result: "acquired", "timeout" when the cap stayed full for the whole wait, "redis_error" when the slot store
# was unreachable, "no_free_slot" when the attempt found no free slot before its reads and did not wait.
PERSON_DELETION_BATCH_SLOT_ACQUIRE_COUNTER = Counter(
    "posthog_person_deletion_batch_slot_acquire_total",
    "Attempts by a queued person deletion batch to take a persons batch slot, by result.",
    labelnames=["result"],
)

# Team deletions report their own share of the slots in posthog_team_delete_persons_jobs_*, so the two
# gauges together show which path holds the slots. livesum drops the series of exited Celery children.
PERSON_DELETION_BATCH_SLOT_JOBS = Gauge(
    "posthog_person_deletion_batch_slot_jobs",
    "Queued person deletion batches that wait for or hold a persons batch slot now, by state.",
    labelnames=["state"],
    multiprocess_mode="livesum",
)

# The starved error log has no Prometheus signal of its own, and a starved chunk never fails its Celery task.
PERSON_DELETION_SLOT_STARVED_COUNTER = Counter(
    "posthog_person_deletion_slot_starved_total",
    "Queued person deletion chunks deferred again after the deferral count at which they log an error.",
)

# The wait holds a Celery worker, so it stays short. A task that finds no free slot hands its persons back to
# the queue for a later attempt instead of waiting for the slot. An attempt checks for a free slot before its
# reads, so only an attempt that lost a free slot to another caller during its reads reaches this wait.
QUEUED_DELETION_SLOT_WAIT_SECONDS = 10


def _observe_person_outcomes(path: str, result: "PersonProfileDeletionResult") -> None:
    PERSON_DELETION_PERSONS_COUNTER.labels(path=path, outcome="deleted").inc(result.deleted_count)
    PERSON_DELETION_PERSONS_COUNTER.labels(path=path, outcome="failed").inc(len(result.errors))
    PERSON_DELETION_PERSONS_COUNTER.labels(path=path, outcome="deferred").inc(len(result.deferred))


@frozen
class PersonDeletionFailure:
    step: PersonDeletionStep
    # None when the step failed before any person was resolved.
    person_uuid: uuid_lib.UUID | None
    error: str


@frozen
class PersonProfileDeletionResult:
    deleted_count: int
    failures: list[PersonDeletionFailure] = field(default_factory=list)
    # Persons that no step ran for, because no persons batch slot came free. Only the queued deletion defers.
    deferred: list[uuid_lib.UUID] = field(default_factory=list)

    @property
    def errors(self) -> list[uuid_lib.UUID]:
        """Distinct UUIDs of persons that failed at any step, in first-failure order."""
        return self._person_uuids(self.failures)

    @property
    def retryable_errors(self) -> list[uuid_lib.UUID]:
        """Distinct UUIDs of persons that failed before their profile was deleted, so a retry can still find them."""
        return self._person_uuids(f for f in self.failures if f.step not in STEPS_AFTER_DELETION)

    @staticmethod
    def _person_uuids(failures: Iterable[PersonDeletionFailure]) -> list[uuid_lib.UUID]:
        seen: dict[uuid_lib.UUID, None] = {}
        for failure in failures:
            if failure.person_uuid is not None:
                seen.setdefault(failure.person_uuid, None)
        return list(seen)


def _record_step_failure(
    failures: builtins.list[PersonDeletionFailure],
    *,
    step: PersonDeletionStep,
    team_id: int,
    exc: Exception,
    person_uuids: Iterable[uuid_lib.UUID | None],
) -> None:
    """Record one step failure with its traceback."""
    uuids = list(person_uuids) or [None]
    PERSON_DELETION_STEP_FAILURES_COUNTER.labels(step=step.value).inc()
    logger.error(
        "person_deletion.step_failed",
        step=step.value,
        team_id=team_id,
        person_count=len([u for u in uuids if u is not None]),
        person_uuids=[str(u) for u in uuids[:20] if u is not None],
        error_type=type(exc).__name__,
        exc_info=exc,
    )
    error = f"{type(exc).__name__}: {exc}"
    failures.extend(PersonDeletionFailure(step=step, person_uuid=u, error=error) for u in uuids)


def resolve_persons_for_deletion(
    team_id: int,
    uuids: builtins.list[str] | None,
    distinct_ids: builtins.list[str] | None,
    *,
    with_distinct_ids: bool = True,
) -> builtins.list[Person]:
    """Materialize Persons matching either uuids or distinct_ids, via personhog.

    With ``with_distinct_ids`` the fetch of each person's distinct IDs is unbounded, which the
    synchronous callers need because recording deletion wants the full set per person. The
    queued path passes False and pages through them later, inside the task; a person resolved
    by distinct ID then carries only the requested distinct IDs that matched it.
    """
    from posthog.personhog_client.client import personhog_call

    if not uuids and not distinct_ids:
        return []

    limit = None if with_distinct_ids else 0

    def _fetch() -> builtins.list[Person]:
        if uuids:
            return _fetch_persons_by_uuids_via_personhog(team_id, uuids, distinct_id_limit=limit)
        return _fetch_persons_by_distinct_ids_via_personhog(
            team_id, cast(builtins.list[str], distinct_ids), distinct_id_limit=limit
        )

    return personhog_call("resolve_persons_for_deletion", _fetch, caller_tag="persons/deletion-resolve")


@frozen
class DeletionRun:
    """One deletion request as the lifecycle saga sees it, shared by every retry of that request.

    ``run_id`` goes into each saga op_id, so a retry of the same chunk attaches to the op it
    started instead of being refused or starting a second one. Callers with a retry loop pass
    the id that loop keeps (the Celery task id, the Temporal workflow run id, the Dagster run id);
    a caller without one takes a fresh id. ``rpc_timeout`` bounds each saga call for the request
    path; None keeps the lifecycle channel's default deadline.
    """

    run_id: str
    rpc_timeout: float | None = None

    @classmethod
    def fresh(cls, *, rpc_timeout: float | None = None) -> "DeletionRun":
        return cls(run_id=str(uuid_lib.uuid4()), rpc_timeout=rpc_timeout)


def delete_persons_profile(
    team_id: int,
    persons: builtins.list[Person],
    *,
    actor: User | None,
    request=None,
    organization_id=None,
    queue_ai_training_deletion: bool = True,
    run: DeletionRun | None = None,
) -> PersonProfileDeletionResult:
    """Tombstone the persons in Postgres and publish their ClickHouse tombstones.

    Activity logging is performed only when ``organization_id`` is provided (i.e. from a
    DRF endpoint). Dagster ops should leave it and ``actor`` as None.
    """
    if queue_ai_training_deletion:
        queue_person_training_deletion(
            team_id, [distinct_id for person in persons for distinct_id in person.distinct_ids]
        )

    result = _tombstone_and_delete_persons(
        team_id,
        persons,
        actor=actor,
        was_impersonated=is_impersonated(request),
        organization_id=organization_id,
        run=run,
    )
    _observe_person_outcomes("sync", result)
    return result


class PersonTombstoneFailed(Exception):
    """The Postgres tombstone failed for some persons, so they are still live and a retry must resolve them again."""


def tombstone_and_publish_persons(
    team_id: int, persons: builtins.list[Person], *, run: DeletionRun | None = None
) -> int:
    """Raise PersonTombstoneFailed when a Postgres tombstone fails, because that person is still live.

    A failed ClickHouse publish does not raise: the ClickHouse deletion sweep republishes from the tombstone queue.
    """
    result = delete_persons_profile(
        team_id,
        persons,
        actor=None,
        queue_ai_training_deletion=False,
        run=run,
    )
    if result.retryable_errors:
        first = next(f for f in result.failures if f.step not in STEPS_AFTER_DELETION)
        raise PersonTombstoneFailed(
            f"Postgres tombstone failed for {len(result.retryable_errors)} of {len(persons)} persons in team "
            f"{team_id}: {first.error}"
        )
    return result.deleted_count


# Page size for the keyset walk over a person's distinct IDs. Each page is one bounded RPC, so a
# person with hundreds of thousands of distinct IDs no longer hits the personhog request timeout.
QUEUED_DELETION_DISTINCT_ID_PAGE_SIZE = 5000

# A task chunk is sized by person count, which says nothing about how many distinct IDs it holds.
# The deletion steps run once this many distinct IDs are in memory, so several wide persons in one
# chunk cannot pile up on a worker; the bound is this cap plus one person's worth of IDs.
QUEUED_DELETION_DISTINCT_IDS_PER_BATCH = 20_000

# The replica tombstones each RPC in one transaction, and its distinct-ID update can read from disk for
# every row. This cap keeps that update well under the replica's bulk statement timeout. The step batch
# above stays larger, so the other deletion steps keep their batching.
TOMBSTONE_DISTINCT_IDS_PER_RPC = 1_000

# Below the replica's cap of 2,500 distinct IDs per person, so a person that returns this many may have more.
TOMBSTONE_DISTINCT_ID_PREFETCH_LIMIT = 100

# How far back to look for an entry of the same deletion; a retried or redelivered task finishes well within it.
# An entry from before deletions recorded their version matches on this window alone.
DELETION_LOG_DEDUPE_WINDOW = timedelta(hours=24)


@frozen(slots=False)  # The activity log encoder writes a context out through __dict__.
class PersonDeletionActivityContext(ActivityContextBase):
    # The version of the Postgres tombstone. A retry reports the same version, and a later deletion of the revived
    # person a higher one, so the version tells a retried deletion from a new one. None when the lifecycle saga
    # answered from an op recorded without one.
    person_version: int | None


@frozen
class _DeletedPerson:
    person: Person
    tombstone_version: int | None


def tombstone_and_publish_persons_by_uuids(
    team_id: int, person_uuids: builtins.list[str], *, run: DeletionRun | None = None
) -> int:
    """Like tombstone_and_publish_persons, but read distinct IDs in batches, page heavy persons, and bound each RPC."""
    from posthog.personhog_client.client import personhog_call

    def _fetch_distinct_ids(person_id: int) -> builtins.list[DistinctIdForPerson]:
        return personhog_call(
            "get_distinct_ids_for_tombstone",
            lambda: _paginated_get_distinct_ids_for_person(
                team_id, person_id, page_size=QUEUED_DELETION_DISTINCT_ID_PAGE_SIZE
            ),
            caller_tag="persons/deletion-distinct-ids",
        )

    persons = personhog_call(
        "resolve_persons_for_deletion",
        lambda: _fetch_persons_by_uuids_via_personhog(
            team_id, person_uuids, distinct_id_limit=TOMBSTONE_DISTINCT_ID_PREFETCH_LIMIT
        ),
        caller_tag="persons/deletion-resolve",
    )
    tombstoned = 0
    batch: builtins.list[Person] = []
    batch_distinct_id_count = 0
    for person in persons:
        if len(person._distinct_ids or []) >= TOMBSTONE_DISTINCT_ID_PREFETCH_LIMIT:
            person._distinct_ids = [d.id for d in _fetch_distinct_ids(person.pk)]
        batch.append(person)
        batch_distinct_id_count += len(person._distinct_ids or [])
        if batch_distinct_id_count >= QUEUED_DELETION_DISTINCT_IDS_PER_BATCH:
            tombstoned += _tombstone_batch_and_release(team_id, batch, run)
            batch, batch_distinct_id_count = [], 0
    if batch:
        tombstoned += _tombstone_batch_and_release(team_id, batch, run)
    return tombstoned


def _tombstone_batch_and_release(team_id: int, persons: builtins.list[Person], run: DeletionRun | None) -> int:
    tombstoned = tombstone_and_publish_persons(team_id, persons, run=run)
    # The resolved persons outlive their batch, so drop their ID strings to hold one batch of them at a time.
    for person in persons:
        person._distinct_ids = None
    return tombstoned


@frozen
class _QueuedDeletionOptions:
    delete_profile: bool
    delete_recordings: bool
    actor: User | None
    was_impersonated: bool
    organization_id: uuid_lib.UUID | None
    run: DeletionRun


def process_queued_person_deletion(
    team_id: int,
    person_uuids: builtins.list[str],
    *,
    delete_profile: bool,
    delete_recordings: bool,
    actor: User | None,
    was_impersonated: bool,
    organization_id: uuid_lib.UUID | None,
    unmatched_distinct_ids: builtins.list[str] | None = None,
    run_id: str | None = None,
) -> PersonProfileDeletionResult:
    """Run every distinct-ID-dependent deletion step for ``person_uuids`` from a background task.

    ``unmatched_distinct_ids`` are requested distinct IDs that resolved to no person. They can
    still own replay sessions, so their training deletion is queued here too; a failure is
    recorded against the training step with no person.

    Persons are re-resolved without distinct IDs, then each person's distinct IDs are paged
    through with keyset pagination. There is no unbounded fallback: a failed page fetch marks
    that person as an error and skips it in every later step, so the caller can retry it.
    Persons that no longer exist (already deleted by an earlier attempt) resolve to nothing.

    Every failure is recorded against the step it happened in. The profile delete only runs
    when the steps before it succeeded, because it removes the distinct IDs a retry of those
    steps would need.

    With ``delete_profile``, each batch takes a persons batch slot before its first step, because
    its tombstones add read load on the persons writer. An attempt that finds no free slot at its
    start returns every requested person as ``deferred`` before it reads them. When a later batch
    gets no slot in time, the attempt stops. That batch and every person after it are returned as
    ``deferred``, and no step ran for them, so a later attempt does not repeat a step.

    ``run_id`` is the task id, which Celery keeps across retries and redeliveries of the chunk.
    """
    from posthog.personhog_client.client import personhog_call

    options = _QueuedDeletionOptions(
        delete_profile=delete_profile,
        delete_recordings=delete_recordings,
        actor=actor,
        was_impersonated=was_impersonated,
        organization_id=organization_id,
        run=DeletionRun(run_id=run_id) if run_id else DeletionRun.fresh(),
    )
    failures: builtins.list[PersonDeletionFailure] = []
    requested = [uuid_lib.UUID(u) for u in person_uuids]

    deferred: builtins.list[uuid_lib.UUID] = []
    persons: builtins.list[Person] = []
    # A large delete queues many more chunks than there are slots, and the workers are shared with other tasks.
    # The check lets a chunk that cannot run now go back to the queue before it reads from personhog or waits.
    if options.delete_profile and requested and not _persons_batch_slot_may_be_free():
        PERSON_DELETION_BATCH_SLOT_ACQUIRE_COUNTER.labels(result="no_free_slot").inc()
        deferred = requested
        logger.info("person_deletion.deferred", team_id=team_id, person_count=len(deferred), before_reads=True)
    else:
        try:
            persons = personhog_call(
                "resolve_persons_for_queued_deletion",
                lambda: _fetch_persons_by_uuids_via_personhog(team_id, person_uuids, distinct_id_limit=0),
                caller_tag="persons/deletion-resolve",
            )
        except Exception as exc:
            _record_step_failure(
                failures, step=PersonDeletionStep.RESOLVE_PERSONS, team_id=team_id, exc=exc, person_uuids=requested
            )

    def _fetch_distinct_ids(person_id: int) -> builtins.list[DistinctIdForPerson]:
        return personhog_call(
            "get_distinct_ids_for_queued_deletion",
            lambda: _paginated_get_distinct_ids_for_person(
                team_id, person_id, page_size=QUEUED_DELETION_DISTINCT_ID_PAGE_SIZE
            ),
            caller_tag="persons/deletion-distinct-ids",
        )

    deleted_count = 0
    batch: builtins.list[Person] = []
    batch_distinct_id_count = 0
    unvisited = iter(persons)
    try:
        for person in unvisited:
            try:
                distinct_ids = _fetch_distinct_ids(person.pk)
            except Exception as exc:
                _record_step_failure(
                    failures,
                    step=PersonDeletionStep.FETCH_DISTINCT_IDS,
                    team_id=team_id,
                    exc=exc,
                    person_uuids=[person.uuid],
                )
                continue
            PERSON_DELETION_DISTINCT_IDS_PER_PERSON.observe(len(distinct_ids))
            person._distinct_ids = [d.id for d in distinct_ids]
            batch.append(person)
            batch_distinct_id_count += len(distinct_ids)
            if batch_distinct_id_count >= QUEUED_DELETION_DISTINCT_IDS_PER_BATCH:
                deleted_count += _run_batch_and_release(team_id, batch, failures, options)
                batch, batch_distinct_id_count = [], 0
        if batch:
            deleted_count += _run_batch_and_release(team_id, batch, failures, options)
    except _BatchSlotUnavailable:
        deferred = [person.uuid for person in [*batch, *unvisited]]
        logger.info("person_deletion.deferred", team_id=team_id, person_count=len(deferred))

    if unmatched_distinct_ids:
        try:
            queue_person_training_deletion(team_id, unmatched_distinct_ids)
        except Exception as exc:
            _record_step_failure(
                failures, step=PersonDeletionStep.QUEUE_TRAINING_DELETION, team_id=team_id, exc=exc, person_uuids=[]
            )

    result = PersonProfileDeletionResult(deleted_count=deleted_count, failures=failures, deferred=deferred)
    _observe_person_outcomes("queued", result)
    return result


def _run_batch_and_release(
    team_id: int,
    persons: builtins.list[Person],
    failures: builtins.list[PersonDeletionFailure],
    options: _QueuedDeletionOptions,
) -> int:
    with _persons_batch_slot(needed=options.delete_profile):
        deleted = _run_queued_deletion_steps(team_id, persons, failures, options)
    # The resolved person objects outlive the batch, so drop their ID strings too; without this the
    # per-batch memory bound only covers the dataclass wrappers. Any later read raises, on purpose.
    for person in persons:
        person._distinct_ids = None
    return deleted


class _BatchSlotUnavailable(Exception):
    """No persons batch slot was taken, so no step of the batch ran and the batch can wait for a later attempt."""


def _queued_deletion_slots() -> TeamDeletePersonsBatchSlots:
    return TeamDeletePersonsBatchSlots(
        lambda: get_instance_setting("TEAM_DELETE_PERSONS_MAX_CONCURRENT_BATCHES"),
        max_wait_seconds=QUEUED_DELETION_SLOT_WAIT_SECONDS,
    )


def _persons_batch_slot_may_be_free() -> bool:
    try:
        return _queued_deletion_slots().has_free_slot()
    except RedisError:
        # The attempt goes on to take the slot, and that step reports the slot store failure.
        return True


@contextmanager
def _persons_batch_slot(*, needed: bool) -> Iterator[None]:
    """Hold one of the persons batch slots that team deletions share, or raise _BatchSlotUnavailable."""
    if not needed:
        yield
        return
    slots = _queued_deletion_slots()
    wait_started = time.monotonic()
    try:
        with PERSON_DELETION_BATCH_SLOT_JOBS.labels(state="waiting").track_inprogress():
            slot_id = slots.acquire()
    except BatchSlotWaitTimeout as exc:
        PERSON_DELETION_BATCH_SLOT_ACQUIRE_COUNTER.labels(result="timeout").inc()
        raise _BatchSlotUnavailable() from exc
    except RedisError as exc:
        PERSON_DELETION_BATCH_SLOT_ACQUIRE_COUNTER.labels(result="redis_error").inc()
        logger.warning("person_deletion.batch_slot_redis_failed", exc_info=exc)
        raise _BatchSlotUnavailable() from exc
    PERSON_DELETION_BATCH_SLOT_ACQUIRE_COUNTER.labels(result="acquired").inc()
    PERSON_DELETION_BATCH_SLOT_WAIT_SECONDS.observe(time.monotonic() - wait_started)
    assert slot_id is not None
    with PERSON_DELETION_BATCH_SLOT_JOBS.labels(state="holding").track_inprogress(), slots.hold(slot_id):
        yield


# After this many consecutive per-person failures the fallback stops and marks the rest failed,
# so a systemic outage costs a handful of calls per attempt rather than one per person.
_TRAINING_DELETION_FALLBACK_FAILURE_LIMIT = 3


def _queue_training_deletion_isolating_failures(
    team_id: int,
    persons: builtins.list[Person],
    failures: builtins.list[PersonDeletionFailure],
) -> builtins.list[Person]:
    """Queue training deletion for ``persons`` and return the ones it succeeded for.

    The batch goes out as one flattened call, which only queues the replay lookup. Only when that
    raises are the persons retried one at a time, so a failure is pinned on the persons it affects.
    """
    try:
        queue_person_training_deletion(
            team_id, [distinct_id for person in persons for distinct_id in person.distinct_ids]
        )
        return persons
    except Exception:
        logger.warning(
            "person_deletion.training_deletion_batch_failed",
            team_id=team_id,
            person_count=len(persons),
            reason="retrying per person to isolate the failure",
        )

    queued: builtins.list[Person] = []
    consecutive_failures = 0
    for index, person in enumerate(persons):
        try:
            queue_person_training_deletion(team_id, person.distinct_ids)
        except Exception as exc:
            consecutive_failures += 1
            gave_up = consecutive_failures >= _TRAINING_DELETION_FALLBACK_FAILURE_LIMIT
            _record_step_failure(
                failures,
                step=PersonDeletionStep.QUEUE_TRAINING_DELETION,
                team_id=team_id,
                exc=exc,
                person_uuids=[p.uuid for p in (persons[index:] if gave_up else [person])],
            )
            if gave_up:
                break
            continue
        consecutive_failures = 0
        queued.append(person)
    return queued


def _run_queued_deletion_steps(
    team_id: int,
    persons: builtins.list[Person],
    failures: builtins.list[PersonDeletionFailure],
    options: _QueuedDeletionOptions,
) -> int:
    """Run the requested steps for persons whose distinct IDs are loaded; returns how many were deleted.

    A person that fails a step is left out of every later step, so a retry redoes that person
    alone.
    """
    eligible = list(persons)
    if options.delete_profile or options.delete_recordings:
        eligible = _queue_training_deletion_isolating_failures(team_id, eligible, failures)
    if options.delete_recordings and eligible:
        try:
            queue_person_recording_deletion(team_id, eligible, actor=options.actor, queue_ai_training_deletion=False)
        except Exception as exc:
            _record_step_failure(
                failures,
                step=PersonDeletionStep.QUEUE_RECORDING_DELETION,
                team_id=team_id,
                exc=exc,
                person_uuids=[person.uuid for person in eligible],
            )
            eligible = []

    if not options.delete_profile or not eligible:
        return 0
    skipped = len(persons) - len(eligible)
    if skipped:
        logger.warning(
            "person_deletion.profile_delete_skipped",
            team_id=team_id,
            person_count=skipped,
            reason="a step before the profile delete failed; those persons stay for the retry",
        )

    result = _tombstone_and_delete_persons(
        team_id,
        eligible,
        actor=options.actor,
        was_impersonated=options.was_impersonated,
        organization_id=options.organization_id,
        run=options.run,
    )
    failures.extend(result.failures)
    return result.deleted_count


def _tombstone_and_delete_persons(
    team_id: int,
    persons: builtins.list[Person],
    *,
    actor: User | None,
    was_impersonated: bool,
    organization_id: uuid_lib.UUID | None,
    run: DeletionRun | None,
) -> PersonProfileDeletionResult:
    """Tombstone each person in Postgres, publish the ClickHouse tombstones, then log the deletions.

    The activity log is written last so that a failed Postgres tombstone followed by a retry
    does not produce duplicate log rows (and the CDP events they fan out to). Logging needs
    an ``organization_id``; a missing ``actor`` (for example a user removed before a queued
    task ran) still records the deletion, with no user attached. A failed log write is
    recorded as its own step rather than raised: the persons are already gone by then, so
    raising would hide a completed deletion behind an error.
    """
    failures: builtins.list[PersonDeletionFailure] = []
    deleted = _tombstone_persons_at_exact_versions(team_id, persons, failures, run or DeletionRun.fresh())

    if organization_id is not None and deleted:
        try:
            # Person reads are eventually consistent, so a retry can resolve and delete a person that an earlier
            # attempt already removed. Skip a person whose recent entry records this tombstone version, so the
            # audit trail does not record the same deletion twice, but still log a revived person's new deletion.
            logged = _logged_deletion_versions(team_id, [d.person.pk for d in deleted])
            bulk_log_activity(
                [
                    LogActivityEntry(
                        organization_id=organization_id,
                        team_id=team_id,
                        user=actor,
                        was_impersonated=was_impersonated,
                        item_id=d.person.pk,
                        scope="Person",
                        activity="deleted",
                        detail=Detail(
                            name=str(d.person.uuid),
                            context=PersonDeletionActivityContext(person_version=d.tombstone_version),
                        ),
                    )
                    for d in deleted
                    if not _deletion_already_logged(logged.get(str(d.person.pk), set()), d.tombstone_version)
                ]
            )
        except Exception as exc:
            _record_step_failure(
                failures,
                step=PersonDeletionStep.LOG_ACTIVITY,
                team_id=team_id,
                exc=exc,
                person_uuids=[d.person.uuid for d in deleted],
            )

    return PersonProfileDeletionResult(deleted_count=len(deleted), failures=failures)


def _logged_deletion_versions(team_id: int, person_ids: builtins.list[int]) -> dict[str, set[int | None]]:
    """The tombstone versions of each person's recent "deleted" entries, None for an entry that records none."""
    versions: defaultdict[str, set[int | None]] = defaultdict(set)
    for item_id, detail in ActivityLog.objects.filter(
        team_id=team_id,
        scope="Person",
        activity="deleted",
        item_id__in=[str(person_id) for person_id in person_ids],
        created_at__gte=timezone.now() - DELETION_LOG_DEDUPE_WINDOW,
    ).values_list("item_id", "detail"):
        context = (detail or {}).get("context") or {}
        version = context.get("person_version")
        versions[str(item_id)].add(version if isinstance(version, int) else None)
    return versions


def _deletion_already_logged(logged_versions: set[int | None], tombstone_version: int | None) -> bool:
    return tombstone_version in logged_versions or None in logged_versions


def _tombstone_persons_at_exact_versions(
    team_id: int,
    persons: builtins.list[Person],
    failures: builtins.list[PersonDeletionFailure],
    run: DeletionRun,
) -> builtins.list[_DeletedPerson]:
    """Tombstone Postgres first, then publish ClickHouse tombstones at the versions it wrote.

    Postgres goes first because only the replica knows the versions. A person whose Postgres
    tombstone landed is deleted, so it is counted and logged even when the ClickHouse publish
    fails; that failure gets its own step and the weekly deletion sweep republishes it.

    On the leader write path the identity server's fenced saga does the whole job: it tells
    the person's leader before the row changes, and its publish outbox and the person changelog
    carry the ClickHouse rows, so nothing is published from here. The replica path must not
    serve a delete once writes go through the leader: the replica never tells the leader, so
    the leader's cached person outlives the tombstone and its next write revives the person.
    """
    if settings.PERSONHOG_WRITE_PATH == "leader":
        return _tombstone_persons_via_lifecycle(team_id, persons, failures, run)

    deleted: builtins.list[_DeletedPerson] = []
    person_by_uuid = {person.uuid: person for person in persons}
    publication = PersonTombstonePublication(team_id=team_id)

    for batch in _batches_by_distinct_id_count(persons, max_persons=None):
        uuids = [person.uuid for person in batch]
        try:
            tombstones = tombstone_persons_in_postgres(team_id, uuids)
        except Exception as exc:
            tombstones = _committed_tombstones(team_id, uuids, exc, failures)
        to_publish = [
            (tombstone, person_by_uuid[tombstone.uuid].created_at)
            for tombstone in tombstones
            if tombstone.uuid in person_by_uuid
        ]
        deleted.extend(
            _DeletedPerson(person=person_by_uuid[tombstone.uuid], tombstone_version=tombstone.version)
            for tombstone, _ in to_publish
        )
        publication.publish(to_publish)

    publication.await_and_ack()
    for failure in publication.failures:
        _record_step_failure(
            failures,
            step=PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE,
            team_id=team_id,
            exc=failure.error,
            person_uuids=[failure.person_uuid],
        )
    return deleted


def _tombstone_persons_via_lifecycle(
    team_id: int,
    persons: builtins.list[Person],
    failures: builtins.list[PersonDeletionFailure],
    run: DeletionRun,
) -> builtins.list[_DeletedPerson]:
    """Run the saga per batch; a person another live op holds is a retryable failure for the next attempt.

    A call that raises after the saga tombstoned the rows still counts them: the replica shows the
    tombstone, and the identity sweeper re-drives the op to completion, which is what writes the
    outbox pointer. Nothing here publishes to ClickHouse.

    Every person here was live when the caller resolved it, so a NOT_FOUND means it was tombstoned
    between that read and the saga's claim: by an earlier attempt's op that finished after its call
    failed, or by another deleter. Its tombstone is read back so the delete is counted and logged.
    """
    person_by_uuid = {person.uuid: person for person in persons}
    deleted: builtins.list[_DeletedPerson] = []
    for batch in _batches_by_distinct_id_count(persons, max_persons=LIFECYCLE_DELETE_PERSONS_PER_RPC):
        try:
            outcome = tombstone_persons_via_lifecycle(
                team_id, {person.pk: person.uuid for person in batch}, run_id=run.run_id, timeout=run.rpc_timeout
            )
        except Exception as exc:
            committed = _committed_tombstones(team_id, [person.uuid for person in batch], exc, failures)
            deleted.extend(
                _DeletedPerson(person=person_by_uuid[tombstone.uuid], tombstone_version=tombstone.version)
                for tombstone in committed
            )
            continue
        if outcome.conflicts:
            _record_step_failure(
                failures,
                step=PersonDeletionStep.TOMBSTONE_POSTGRES,
                team_id=team_id,
                exc=PersonDeletionConflict("another lifecycle operation holds the person; it stays live for a retry"),
                person_uuids=outcome.conflicts,
            )
        deleted.extend(
            _DeletedPerson(person=person_by_uuid[uuid], tombstone_version=version)
            for uuid, version in outcome.deleted.items()
        )
        deleted.extend(
            _DeletedPerson(person=person_by_uuid[tombstone.uuid], tombstone_version=tombstone.version)
            for tombstone in _tombstones_behind_not_found(team_id, outcome.not_found)
        )
    return deleted


def _tombstones_behind_not_found(
    team_id: int, person_uuids: builtins.list[uuid_lib.UUID]
) -> builtins.list[PersonTombstone]:
    """The tombstones of persons the saga did not find. A failed read drops the count rather than the run:
    the persons are deleted either way, and a failure here would retry into the same NOT_FOUND."""
    if not person_uuids:
        return []
    try:
        return get_person_tombstones(team_id, person_uuids)
    except Exception:
        logger.warning(
            "person_deletion.not_found_tombstone_check_failed",
            team_id=team_id,
            person_count=len(person_uuids),
            exc_info=True,
        )
        return []


class PersonTombstoneStateUnknown(Exception):
    """The tombstone RPC failed, and so did the check for what it committed before failing."""


def _committed_tombstones(
    team_id: int,
    person_uuids: builtins.list[uuid_lib.UUID],
    exc: Exception,
    failures: builtins.list[PersonDeletionFailure],
) -> builtins.list[PersonTombstone]:
    """Return the tombstones a failed RPC committed, and record every other person as a failure.

    When the check itself fails, every person in the batch is recorded, under an error that
    says the state is unknown rather than still live: a person the RPC did commit is deleted
    and queued for the weekly sweep, but not counted or logged here.
    """
    try:
        stored = get_person_tombstones(team_id, person_uuids)
    except Exception as check_exc:
        logger.warning(
            "person_deletion.committed_tombstone_check_failed",
            team_id=team_id,
            person_count=len(person_uuids),
            exc_info=True,
        )
        stored = []
        exc = PersonTombstoneStateUnknown(
            f"{type(exc).__name__}: {exc}; the committed-tombstone check failed too: "
            f"{type(check_exc).__name__}: {check_exc}"
        )
    committed = {tombstone.uuid for tombstone in stored}
    uncommitted = [u for u in person_uuids if u not in committed]
    if uncommitted:
        _record_step_failure(
            failures, step=PersonDeletionStep.TOMBSTONE_POSTGRES, team_id=team_id, exc=exc, person_uuids=uncommitted
        )
    return stored


def _batches_by_distinct_id_count(
    persons: builtins.list[Person], *, max_persons: int | None = None
) -> Iterator[builtins.list[Person]]:
    """Group persons so one RPC carries at most TOMBSTONE_DISTINCT_IDS_PER_RPC distinct IDs.

    Every caller resolves persons with their distinct IDs loaded, and Person.distinct_ids raises
    when they are not, so a person never counts as narrower than it is. A single person wider than
    the budget goes alone. ``max_persons`` also caps the persons in a batch, for the saga's id limit.
    """
    batch: builtins.list[Person] = []
    count = 0
    for person in persons:
        width = len(person.distinct_ids)
        if batch and (count + width > TOMBSTONE_DISTINCT_IDS_PER_RPC or len(batch) == max_persons):
            yield batch
            batch, count = [], 0
        batch.append(person)
        count += width
    if batch:
        yield batch


def queue_person_event_deletion(
    team_id: int,
    persons: builtins.list[Person],
    *,
    actor: User | None,
) -> None:
    queue_event_deletion_by_uuid(team_id, [str(person.uuid) for person in persons], actor=actor)


def queue_event_deletion_by_uuid(team_id: int, person_uuids: builtins.list[str], *, actor: User | None) -> None:
    """Queue event deletion for persons that may have no persons-DB row, because the rows only need the uuid."""
    if not person_uuids:
        return
    AsyncDeletion.objects.bulk_create(
        [
            AsyncDeletion(
                deletion_type=DeletionType.Person,
                team_id=team_id,
                key=person_uuid,
                created_by=actor,
            )
            for person_uuid in person_uuids
        ],
        ignore_conflicts=True,
    )


def queue_person_recording_deletion(
    team_id: int,
    persons: builtins.list[Person],
    *,
    actor: User | None,
    reason: str = "person deletion",
    queue_ai_training_deletion: bool = True,
) -> None:
    if not persons:
        return
    if queue_ai_training_deletion:
        queue_person_training_deletion(
            team_id, [distinct_id for person in persons for distinct_id in person.distinct_ids]
        )
    _start_recording_workflows(team_id, persons, actor, reason)


def queue_recording_deletion_by_distinct_id(
    team_id: int,
    distinct_ids: builtins.list[str],
    *,
    deleted_by: str,
    reason: str,
) -> builtins.list[str]:
    """Delete recordings and training data for distinct ids that have no ``Person`` to carry them.

    Returns the ids of the started workflows. Each workflow can still fail after it starts.
    """
    if not distinct_ids:
        return []
    queue_person_training_deletion(team_id, distinct_ids)
    return _start_recording_workflow_batches(
        team_id,
        [
            distinct_ids[i : i + _MAX_DISTINCT_IDS_PER_WORKFLOW]
            for i in range(0, len(distinct_ids), _MAX_DISTINCT_IDS_PER_WORKFLOW)
        ],
        deleted_by,
        reason,
    )


# Batch persons per workflow (not one each) to bound concurrent ClickHouse load queries; cap distinct IDs per chunk to stay under Temporal's payload limit.
_RECORDING_DELETION_PERSONS_PER_WORKFLOW = 100
_MAX_CONCURRENT_WORKFLOW_STARTS = 20
_MAX_DISTINCT_IDS_PER_WORKFLOW = 2000
# Recorded as the deleter when no user started the deletion, such as a Dagster job.
_SYSTEM_DELETED_BY = "system"


def _chunk_persons(persons: builtins.list[Person]) -> Iterator[builtins.list[Person]]:
    """Group persons into workflow batches, bounded by both person and distinct-ID count."""
    batch: builtins.list[Person] = []
    batch_distinct_ids = 0
    for person in persons:
        person_distinct_ids = len(person.distinct_ids)
        over_caps = len(batch) >= _RECORDING_DELETION_PERSONS_PER_WORKFLOW or (
            batch_distinct_ids + person_distinct_ids > _MAX_DISTINCT_IDS_PER_WORKFLOW
        )
        if batch and over_caps:
            yield batch
            batch = []
            batch_distinct_ids = 0
        batch.append(person)
        batch_distinct_ids += person_distinct_ids
    if batch:
        yield batch


def _start_recording_workflows(
    team_id: int,
    persons: builtins.list[Person],
    actor: User | None,
    reason: str,
) -> None:
    """Kick off ``delete-recordings-with-person`` workflows, batching persons per run."""
    # A single person can carry more distinct IDs than the per-workflow cap, so the batch's
    # distinct IDs are split again here rather than trusting the person-level chunking alone.
    batches = [
        distinct_ids[i : i + _MAX_DISTINCT_IDS_PER_WORKFLOW]
        for batch in _chunk_persons(persons)
        for distinct_ids in [sorted({distinct_id for person in batch for distinct_id in person.distinct_ids})]
        for i in range(0, len(distinct_ids), _MAX_DISTINCT_IDS_PER_WORKFLOW)
    ]
    deleted_by = getattr(actor, "email", None) or _SYSTEM_DELETED_BY
    _start_recording_workflow_batches(team_id, batches, deleted_by, reason)


def _start_recording_workflow_batches(
    team_id: int,
    batches: builtins.list[builtins.list[str]],
    deleted_by: str,
    reason: str,
) -> builtins.list[str]:
    """Start one ``delete-recordings-with-person`` workflow per batch of distinct ids, and return the workflow ids.

    The Temporal connection is established here (rather than in the caller) so
    that tests patching this seam don't need to mock ``sync_connect`` separately.
    """
    # Checked here and not on DeletionConfig, because workflows already started hold an empty value in their input.
    if not deleted_by:
        raise ValueError("deleted_by is empty, and the recording API rejects that after the workflow starts")
    temporal = sync_connect()
    config = DeletionConfig(deleted_by=deleted_by, reason=reason)

    async def start_all_workflows() -> builtins.list[str]:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_WORKFLOW_STARTS)

        async def start_workflow(distinct_ids: builtins.list[str]) -> str:
            workflow_input = RecordingsWithPersonInput(distinct_ids=distinct_ids, team_id=team_id, config=config)
            workflow_id = f"delete-recordings-{team_id}-persons-{uuid_lib.uuid4()}"
            async with semaphore:
                await temporal.start_workflow(
                    "delete-recordings-with-person",
                    workflow_input,
                    id=workflow_id,
                    task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
                    retry_policy=common.RetryPolicy(
                        maximum_attempts=2,
                        initial_interval=timedelta(minutes=1),
                    ),
                )
            return workflow_id

        # return_exceptions lets every start finish, so a failed batch neither cancels the others nor loses the ids
        # of workflows that already run.
        results = await asyncio.gather(*(start_workflow(batch) for batch in batches), return_exceptions=True)
        started = [result for result in results if isinstance(result, str)]
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            logger.warning(
                "recording_deletion.workflow_starts_failed",
                team_id=team_id,
                failed_batches=len(failures),
                started_workflow_ids=started,
            )
            raise failures[0]
        return started

    return asyncio.run(start_all_workflows())
