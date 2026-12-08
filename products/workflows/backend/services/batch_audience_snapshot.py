"""Resolve a batch run's person audience once, store it, and page the stored result for the resolver."""

import hashlib
from dataclasses import field
from itertools import batched
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

import structlog
from clickhouse_driver.errors import UnknownPacketFromServerError
from rest_framework import exceptions

from posthog.dataclasses import frozen
from posthog.errors import CH_TRANSIENT_ERRORS, CHQueryErrorQueryWasCancelled, ClickHouseQueryTimeOut
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded
from posthog.exceptions_capture import capture_exception

from products.feature_flags.backend.person_sampling import bounded_memory_settings
from products.workflows.backend.facade.contracts import AudiencePage, WorkflowBatchJobNotFound
from products.workflows.backend.facade.enums import HogFlowBatchJobAudienceStatus, HogFlowBatchJobState
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob, HogFlowBatchJobAudienceMember
from products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job import batch_job_audience_filters
from products.workflows.backend.services.batch_audience import (
    get_batch_audience_person_ids_snapshot,
    person_audience_page_size,
)
from products.workflows.backend.services.batch_audience_test_accounts import skipped_test_account_filter_keys

logger = structlog.get_logger(__name__)

# One scan of the person table for the whole audience; the cohort calculator runs the same shape under this cap.
AUDIENCE_SNAPSHOT_QUERY_TIMEOUT_SECONDS = 1200
AUDIENCE_SNAPSHOT_WRITE_CHUNK = 5000

# Stored with the run because the project's test account filters can change after the audience resolves.
SKIPPED_TEST_ACCOUNT_FILTERS_KEY = "skipped_test_account_filters"

# The query only reads, so a stale pooled socket or a query a deploy cancelled is safe to run again too.
AUDIENCE_QUERY_TRANSIENT_ERRORS = (*CH_TRANSIENT_ERRORS, UnknownPacketFromServerError, CHQueryErrorQueryWasCancelled)

TERMINAL_STATES = {
    HogFlowBatchJobState.COMPLETED,
    HogFlowBatchJobState.PARTIALLY_FAILED,
    HogFlowBatchJobState.FAILED,
    HogFlowBatchJobState.CANCELLED,
}


@frozen
class AudienceSnapshotStatus:
    status: HogFlowBatchJobAudienceStatus
    audience_size: int | None
    error: str | None
    skipped_test_account_filters: list[str] = field(default_factory=list)


@frozen
class SnapshotMembers:
    """A chunk of an audience the resolver read itself, from `offset` in its list."""

    person_ids: list[str]
    offset: int
    done: bool


def _snapshot_status(job: HogFlowBatchJob) -> AudienceSnapshotStatus:
    if job.audience_status is None:
        raise ValueError(f"Batch run {job.id} has no audience snapshot")
    status = HogFlowBatchJobAudienceStatus(job.audience_status)
    return AudienceSnapshotStatus(
        status=status,
        audience_size=job.audience_size,
        error=job.audience_error,
        skipped_test_account_filters=(
            job.filters.get(SKIPPED_TEST_ACCOUNT_FILTERS_KEY, [])
            if status == HogFlowBatchJobAudienceStatus.READY
            else []
        ),
    )


def request_audience_snapshot(
    *,
    team_id: int,
    batch_job_id: str,
    dedupe_key: str | None,
    max_audience_size: int,
    members: SnapshotMembers | None = None,
) -> AudienceSnapshotStatus:
    """Start resolving the run's audience, once. Later calls report where the resolution got to."""
    try:
        job = HogFlowBatchJob.objects.get(id=batch_job_id, team_id=team_id)
    except (HogFlowBatchJob.DoesNotExist, DjangoValidationError, ValueError):
        # DjangoValidationError fires when the id is not a parseable UUID.
        raise WorkflowBatchJobNotFound()
    if members is not None and job.audience_status != HogFlowBatchJobAudienceStatus.READY:
        _store_copied_members(job, members, max_audience_size)
        job.refresh_from_db()
        return _snapshot_status(job)
    if job.audience_status is not None:
        return _snapshot_status(job)
    # The resolver can ask again after a crash mid-request. Only the call that claims the row enqueues the task.
    claimed = HogFlowBatchJob.objects.filter(pk=job.pk, audience_status__isnull=True).update(
        audience_status=HogFlowBatchJobAudienceStatus.RESOLVING, updated_at=timezone.now()
    )
    if not claimed:
        job.refresh_from_db()
        return _snapshot_status(job)
    from products.workflows.backend.tasks.batch_jobs import (  # noqa: PLC0415 — the task module imports this service
        resolve_batch_job_audience_snapshot,
    )

    try:
        resolve_batch_job_audience_snapshot.delay(team_id, str(job.id), dedupe_key, max_audience_size)
    except Exception:
        # Nothing will resolve the audience, so release the claim and let the resolver's next request try again.
        HogFlowBatchJob.objects.filter(pk=job.pk, audience_status=HogFlowBatchJobAudienceStatus.RESOLVING).update(
            audience_status=None, updated_at=timezone.now()
        )
        raise
    return AudienceSnapshotStatus(status=HogFlowBatchJobAudienceStatus.RESOLVING, audience_size=None, error=None)


def audience_failure_reason(error: Exception) -> str:
    """The reason the batch run's log stream shows. Internals stay out of it; a filter problem names itself."""
    if isinstance(error, ClickHouseQueryTimeOut):
        minutes = AUDIENCE_SNAPSHOT_QUERY_TIMEOUT_SECONDS // 60
        return (
            f"Audience query timed out after {minutes} minutes. "
            "Use fewer or simpler audience filters, or a smaller audience."
        )
    if isinstance(error, ClickHouseQueryMemoryLimitExceeded):
        return "Audience query ran out of memory. Use fewer or simpler audience filters, or a smaller audience."
    if isinstance(error, exceptions.ValidationError):
        return f"Audience filters can't be evaluated: {' '.join(_validation_messages(error.detail))}"
    if isinstance(error, DatabaseError):
        return "Audience couldn't be saved. Start the run again."
    return "Audience query failed. Start the run again."


def _validation_messages(detail: object) -> list[str]:
    """The plain messages inside DRF's nested error detail, without the field keys and codes."""
    if isinstance(detail, dict):
        return [message for value in detail.values() for message in _validation_messages(value)]
    if isinstance(detail, list):
        return [message for value in detail for message in _validation_messages(value)]
    return [str(detail)]


def resolve_audience_snapshot(
    *, team_id: int, batch_job_id: str, dedupe_key: str | None, max_audience_size: int
) -> None:
    """Run the audience query once and store every person id, then mark the run's audience ready or failed."""
    job = HogFlowBatchJob.objects.filter(id=batch_job_id, team_id=team_id).select_related("team", "hog_flow").first()
    if job is None or job.status in TERMINAL_STATES or job.audience_status == HogFlowBatchJobAudienceStatus.READY:
        return
    query_settings = bounded_memory_settings()
    query_settings.max_execution_time = AUDIENCE_SNAPSHOT_QUERY_TIMEOUT_SECONDS
    try:
        person_ids = get_batch_audience_person_ids_snapshot(
            job.team,
            batch_job_audience_filters(job),
            dedupe_key=dedupe_key,
            # One past the cap, so the resolver still sees the audience overflow and warns about it.
            limit=max_audience_size + 1,
            settings=query_settings,
        )
    except AUDIENCE_QUERY_TRANSIENT_ERRORS:
        raise
    except Exception as error:
        logger.exception("batch_audience_snapshot_failed", batch_job_id=str(job.id), team_id=team_id, error=str(error))
        capture_exception(error)
        record_audience_snapshot_failure(
            team_id=team_id, batch_job_id=str(job.id), reason=audience_failure_reason(error)
        )
        return
    _publish_audience(
        job,
        person_ids,
        skipped_test_account_filter_keys(job.team, batch_job_audience_filters(job)),
        max_audience_size,
    )


def record_audience_snapshot_failure(*, team_id: int, batch_job_id: str, reason: str) -> None:
    # A redelivered task can fail after the first delivery published, and must not take the ready audience away.
    HogFlowBatchJob.objects.filter(id=batch_job_id, team_id=team_id).exclude(
        audience_status=HogFlowBatchJobAudienceStatus.READY
    ).update(
        audience_status=HogFlowBatchJobAudienceStatus.FAILED,
        audience_error=reason,
        updated_at=timezone.now(),
    )


def _store_copied_members(job: HogFlowBatchJob, members: SnapshotMembers, max_audience_size: int) -> None:
    with transaction.atomic():
        # A copy that waited here behind another may find the audience already published, or the run ended.
        if not _lock_open_job(job):
            return
        if members.offset == 0:
            delete_audience_snapshot(team_id=job.team_id, batch_job_id=str(job.id))
        HogFlowBatchJobAudienceMember.objects.for_team(job.team_id).bulk_create(
            [
                HogFlowBatchJobAudienceMember(batch_job_id=job.id, team_id=job.team_id, person_id=UUID(person_id))
                for person_id in members.person_ids
            ],
            ignore_conflicts=True,
        )
        if not members.done:
            HogFlowBatchJob.objects.filter(pk=job.pk).update(
                audience_status=HogFlowBatchJobAudienceStatus.RESOLVING, updated_at=timezone.now()
            )
            return
        size = _rank_ab_test_arms(job, max_audience_size)
        HogFlowBatchJob.objects.filter(pk=job.pk).update(
            audience_status=HogFlowBatchJobAudienceStatus.READY,
            audience_size=size,
            audience_error=None,
            updated_at=timezone.now(),
        )


def _lock_open_job(job: HogFlowBatchJob) -> bool:
    return (
        HogFlowBatchJob.objects.select_for_update()
        .filter(pk=job.pk)
        .exclude(status__in=TERMINAL_STATES)
        .exclude(audience_status=HogFlowBatchJobAudienceStatus.READY)
        .values_list("pk", flat=True)
        .first()
        is not None
    )


def _rank_ab_test_arms(job: HogFlowBatchJob, max_audience_size: int) -> int:
    """Give each member of an A/B test send its arm, by a hash of the run and the person, after the cap keeps the
    first members by id as a plain send does. Returns the number of members the run sends to."""
    members = HogFlowBatchJobAudienceMember.objects.for_team(job.team_id).filter(batch_job_id=job.id)
    if not job.ab_test:
        return members.count()
    person_ids = [str(person_id) for person_id in members.order_by("person_id").values_list("person_id", flat=True)]
    overflow = person_ids[max_audience_size:]
    ranked = sorted(
        person_ids[:max_audience_size],
        key=lambda person_id: (hashlib.sha256(f"{job.id}:{person_id}".encode()).hexdigest(), person_id),
    )
    # The overflow has the highest ids, so it pages last and the resolver's cap drops it and reports the truncation.
    if job.ab_test.get("mode") == "pilot":
        pilot_size = len(ranked) // 10
        arms = {
            "control": ranked[:pilot_size],
            "test": ranked[pilot_size : 2 * pilot_size],
            "held": ranked[2 * pilot_size :] + overflow,
        }
    else:
        arms = {"control": ranked[0::2], "test": ranked[1::2] + overflow}
    for arm, arm_person_ids in arms.items():
        for chunk in batched(arm_person_ids, AUDIENCE_SNAPSHOT_WRITE_CHUNK, strict=False):
            members.filter(person_id__in=[UUID(person_id) for person_id in chunk]).update(ab_test_arm=arm)
    return len(ranked)


def _publish_audience(
    job: HogFlowBatchJob, person_ids: list[str], skipped_test_account_filters: list[str], max_audience_size: int
) -> None:
    # A redelivered task can run beside the first, and a run that ends waits here, so its cleanup sees these rows.
    with transaction.atomic():
        if not _lock_open_job(job):
            return
        _replace_audience_members(job, person_ids)
        HogFlowBatchJob.objects.filter(pk=job.pk).update(
            audience_status=HogFlowBatchJobAudienceStatus.READY,
            audience_size=_rank_ab_test_arms(job, max_audience_size),
            audience_error=None,
            filters={**job.filters, SKIPPED_TEST_ACCOUNT_FILTERS_KEY: skipped_test_account_filters},
            updated_at=timezone.now(),
        )


def _replace_audience_members(job: HogFlowBatchJob, person_ids: list[str]) -> None:
    delete_audience_snapshot(team_id=job.team_id, batch_job_id=str(job.id))
    for chunk in batched(person_ids, AUDIENCE_SNAPSHOT_WRITE_CHUNK, strict=False):
        HogFlowBatchJobAudienceMember.objects.for_team(job.team_id).bulk_create(
            [
                HogFlowBatchJobAudienceMember(batch_job_id=job.id, team_id=job.team_id, person_id=UUID(person_id))
                for person_id in chunk
            ]
        )


def get_audience_snapshot_page(
    *, team_id: int, batch_job_id: str, cursor: str | None, arms: list[str] | None = None
) -> AudiencePage:
    """One page of the stored audience, in person id order, so the resolver pages it like the live query."""
    page_size = person_audience_page_size()
    members = HogFlowBatchJobAudienceMember.objects.for_team(team_id).filter(batch_job_id=UUID(batch_job_id))
    if cursor:
        members = members.filter(person_id__gt=UUID(cursor))
    if arms is not None:
        members = members.filter(ab_test_arm__in=arms)
    rows = list(members.order_by("person_id").values_list("person_id", "ab_test_arm")[:page_size])
    return AudiencePage(
        ids=[str(person_id) for person_id, _ in rows],
        has_more=len(rows) == page_size,
        arms=[arm or "" for _, arm in rows] if arms is not None else None,
    )


def delete_audience_snapshot(*, team_id: int, batch_job_id: str) -> None:
    members = HogFlowBatchJobAudienceMember.objects.for_team(team_id).filter(batch_job_id=batch_job_id)
    while ids := list(members.values_list("id", flat=True)[:AUDIENCE_SNAPSHOT_WRITE_CHUNK]):
        members.filter(id__in=ids).delete()
