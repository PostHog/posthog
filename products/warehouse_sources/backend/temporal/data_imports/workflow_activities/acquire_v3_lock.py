import uuid
import dataclasses
from datetime import UTC, datetime
from typing import Any

from django.db import close_old_connections

import psycopg
import structlog
from asgiref.sync import async_to_sync
from structlog.contextvars import bind_contextvars
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus

from posthog.exceptions_capture import capture_exception
from posthog.settings import WAREHOUSE_SOURCES_DATABASE_URL
from posthog.temporal.common.client import sync_connect
from posthog.temporal.common.db_errors import is_transient_db_error
from posthog.temporal.common.logger import get_logger

from products.data_warehouse.backend.facade.api import update_external_job_status
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.metrics import (
    LOCK_TAKEOVER_LATEST_ERROR,
    TERMINAL_JOB_STATUSES,
)
from products.warehouse_sources.backend.temporal.data_imports.organization_state import organization_deactivated
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    acquire_v3_pipeline_lock,
    get_v3_pipeline_lock_holder,
    get_v3_pipeline_lock_meta,
    release_v3_pipeline_lock,
    write_v3_pipeline_lock_meta,
)
from products.warehouse_sources.backend.temporal.data_imports.retry_limits import min_gap_between_runs
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_source_type_paused
from products.warehouse_sources_queue.backend.sdk import BatchQueue

LOGGER = get_logger(__name__)

# A live loader past this hold still keeps the lock, because taking over lets the new run's
# batch 0 overwrite the table while the old loader is still writing to it. Past the cap the
# skip is logged as a warning, so a schema stuck behind a long load is visible.
TAKEOVER_MAX_HOLD_SECONDS = 24 * 60 * 60

# Must outlast the healthy startup tail (SET NX → job-row commit, minutes under
# backlog); real no-job-row cleanups are hours old, so a generous grace delays nothing.
NO_JOB_ROW_TAKEOVER_GRACE_SECONDS = 900

CDC_NOTHING_TO_LOAD = "cdc_nothing_to_load"
SOURCE_TYPE_PAUSED = "source_type_paused"


@dataclasses.dataclass(frozen=True)
class CheckPipelineVersionActivityInputs:
    team_id: int
    source_id: uuid.UUID
    # Optional so payloads recorded before this field existed still deserialize on replay.
    schema_id: uuid.UUID | None = None


@dataclasses.dataclass(frozen=True)
class CheckPipelineVersionActivityOutputs:
    is_v3: bool


@dataclasses.dataclass
class AcquireV3LockActivityInputs:
    team_id: int
    schema_id: uuid.UUID


@dataclasses.dataclass(frozen=True)
class AcquireV3LockActivityOutputs:
    acquired: bool
    token: str
    # True when the run stood down before the lock, rather than because another run holds it. The
    # workflow skips either way, so this only separates the two in the logs and the metrics. Defaults
    # False so a payload that predates the field reads as the lock miss its history recorded.
    deferred: bool = False
    # Why a deferred run stood down. None means the schema's runs keep failing.
    stood_down_reason: str | None = None
    # True when the run stood down because the team's organization is deactivated. Same skip as a
    # lock miss for the workflow, so old workflow code that ignores the field still records no job.
    organization_deactivated: bool = False


@dataclasses.dataclass
class ReleaseV3LockActivityInputs:
    team_id: int
    schema_id: uuid.UUID
    token: str


@activity.defn
def check_pipeline_version_activity(inputs: CheckPipelineVersionActivityInputs) -> CheckPipelineVersionActivityOutputs:
    # Only a workflow history recorded before the "data-imports-v3-only-2026-10" patch schedules
    # this activity. Every run is V3 now, so the answer is fixed.
    return CheckPipelineVersionActivityOutputs(is_v3=True)


@activity.defn
def acquire_v3_pipeline_lock_activity(inputs: AcquireV3LockActivityInputs) -> AcquireV3LockActivityOutputs:
    bind_contextvars(team_id=inputs.team_id)

    logger = LOGGER.bind()

    token = activity.info().workflow_run_id or ""
    if not token:
        logger.error("v3_pipeline_lock_missing_workflow_run_id", schema_id=str(inputs.schema_id))
        return AcquireV3LockActivityOutputs(acquired=False, token="")

    # Before the lock, so a stood-down run never takes one and never needs to release one.
    if _organization_deactivated(inputs, logger):
        return AcquireV3LockActivityOutputs(acquired=False, token=token, organization_deactivated=True)

    schema = _read_schema(inputs, logger)
    if _source_type_paused(schema, inputs, logger):
        return AcquireV3LockActivityOutputs(
            acquired=False, token=token, deferred=True, stood_down_reason=SOURCE_TYPE_PAUSED
        )
    if _defer_failing_schema(schema, inputs, logger):
        return AcquireV3LockActivityOutputs(acquired=False, token=token, deferred=True)
    if schema is not None and schema.is_cdc:
        from products.warehouse_sources.backend.temporal.data_imports.cdc.dispatch import consumer_tick_stands_down

        if consumer_tick_stands_down(inputs.schema_id, inputs.team_id, logger):
            return AcquireV3LockActivityOutputs(
                acquired=False, token=token, deferred=True, stood_down_reason=CDC_NOTHING_TO_LOAD
            )

    acquired = acquire_v3_pipeline_lock(inputs.team_id, str(inputs.schema_id), token)
    if not acquired:
        acquired = _take_over_lock_if_holder_finished(inputs, token, logger)

    if acquired:
        # Best-effort: lets a later contender describe this workflow even before
        # the job row exists. Missing meta degrades to the age-grace fallback.
        write_v3_pipeline_lock_meta(
            inputs.team_id,
            str(inputs.schema_id),
            run_id=token,
            workflow_id=activity.info().workflow_id or "",
        )

    logger.info(
        "v3_pipeline_lock_acquire_result",
        schema_id=str(inputs.schema_id),
        acquired=acquired,
        lock_run_id=token,
    )

    return AcquireV3LockActivityOutputs(acquired=acquired, token=token)


def _organization_deactivated(inputs: AcquireV3LockActivityInputs, logger: Any) -> bool:
    """Whether this run stands down because the team's organization is deactivated.

    The run stops before it creates a job, so it calls no source, writes no status, sends no
    billing or failure alert and adds nothing to the failure streak. Nothing is paused or
    disabled here, so the first run after reactivation syncs as before. Resets and manual syncs
    stop too, because a deactivated organization must run nothing. CDC capture is stopped
    separately, by the hourly CDC sweep.

    False on any error, for the same reason as `_defer_failing_schema`. The next run checks again.
    """
    try:
        deactivated = organization_deactivated(inputs.team_id)
    except Exception as e:
        logger.warning("data_import_organization_active_check_failed", schema_id=str(inputs.schema_id), error=str(e))
        return False

    if not deactivated:
        return False

    logger.info("data_import_run_skipped_organization_deactivated", schema_id=str(inputs.schema_id))
    return True


def _read_schema(inputs: AcquireV3LockActivityInputs, logger: Any) -> ExternalDataSchema | None:
    try:
        return (
            ExternalDataSchema.objects.filter(id=inputs.schema_id, team_id=inputs.team_id)
            .select_related("source")
            .only("sync_type", "sync_type_config", "source", "source__source_type")
            .first()
        )
    except Exception as e:
        logger.warning("data_import_run_defer_check_failed", schema_id=str(inputs.schema_id), error=str(e))
        return None


def _source_type_paused(schema: ExternalDataSchema | None, inputs: AcquireV3LockActivityInputs, logger: Any) -> bool:
    """Whether this run stands down because `WAREHOUSE_SOURCES_PAUSED_FLAG` pauses its source type.

    Like a deactivated organization, the run stops before it creates a job, so it calls no source and
    adds nothing to the failure streak. Resets and manual syncs stop too, because the pause exists to
    keep every connection away from the source type.

    False when the schema could not be read, for the same reason as `_defer_failing_schema`.
    """
    if schema is None:
        return False

    source_type = schema.source.source_type
    if not is_source_type_paused(inputs.team_id, source_type):
        return False

    logger.info("data_import_run_skipped_source_type_paused", schema_id=str(inputs.schema_id), source_type=source_type)
    return True


def _defer_failing_schema(schema: ExternalDataSchema | None, inputs: AcquireV3LockActivityInputs, logger: Any) -> bool:
    """Whether this run stands down because the schema's runs keep failing.

    The schedule keeps its cadence and its runs are spaced out instead, so a source nothing can
    reach costs one run per gap rather than one per slot. A reset or a manual sync always goes
    ahead, because a person asked for it.

    False on any error. This decides whether a sync runs at all, and the retry cap already bounds
    what one failing run costs, so going ahead is the safe answer.
    """
    try:
        if schema is None or schema.reset_pipeline or schema.manual_run_requested:
            return False

        gap = min_gap_between_runs(schema.failed_runs_in_a_row)
        last_failed_at = schema.failure_streak_last_failed_at
        if gap is None or last_failed_at is None:
            return False

        since_last_failure = datetime.now(UTC) - last_failed_at
        if since_last_failure >= gap:
            return False

        logger.info(
            "data_import_run_deferred",
            schema_id=str(inputs.schema_id),
            failed_runs_in_a_row=schema.failed_runs_in_a_row,
            gap_seconds=int(gap.total_seconds()),
            since_last_failure_seconds=int(since_last_failure.total_seconds()),
        )
        return True
    except Exception as e:
        logger.warning("data_import_run_defer_check_failed", schema_id=str(inputs.schema_id), error=str(e))
        return False


def _take_over_lock_if_holder_finished(inputs: AcquireV3LockActivityInputs, token: str, logger: Any) -> bool:
    """Decide whether to take over the Redis pipeline lock from its current holder.

    Decision matrix (fail closed on any ambiguity):
    1. Holder workflow still RUNNING per Temporal describe -> fail closed.
    2. Holder workflow terminal + no job row -> take over; if terminal was only
       assumed (no workflow_id anywhere), a young holder fails closed instead.
    3. Holder workflow terminal + job terminal -> take over.
    4. Holder workflow terminal + job RUNNING -> consult queue DB:
       - no batches, all-terminal, or no recent loader progress -> fail its
         leftover batches, mark job FAILED, take over.
       - non-terminal batches with recent loader progress -> fail closed,
         whatever the hold time.
    5. Describe error / queue DB error -> fail closed.
    """
    holder = get_v3_pipeline_lock_holder(inputs.team_id, str(inputs.schema_id))
    if holder is None:
        return acquire_v3_pipeline_lock(inputs.team_id, str(inputs.schema_id), token)

    close_old_connections()

    # Meta is only trustworthy if it describes the current holder — a failed
    # cleanup can leave meta from a previous run behind.
    meta = get_v3_pipeline_lock_meta(inputs.team_id, str(inputs.schema_id))
    meta_found = meta is not None and meta.get("run_id") == holder
    meta_workflow_id: str | None = None
    if meta_found and meta is not None:
        raw_workflow_id = meta.get("workflow_id")
        if isinstance(raw_workflow_id, str) and raw_workflow_id:
            meta_workflow_id = raw_workflow_id

    holder_age_seconds = _holder_token_age_seconds(holder)

    # Step 1: check if the holder's Temporal workflow is still running
    description = _describe_holder_workflow(inputs, holder, meta_workflow_id, logger)
    if description.status is None:
        # Describe failed - fail closed (ambiguous)
        logger.warning(
            "v3_pipeline_lock_takeover_ambiguous",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder,
            reason="temporal_describe_failed",
            holder_age_seconds=holder_age_seconds,
            meta_found=meta_found,
        )
        return False

    if description.status == WorkflowExecutionStatus.RUNNING:
        if description.job is None:
            # Near-miss race: a healthy holder still pre-job-row — log so these
            # show up in prod.
            logger.info(
                "v3_pipeline_lock_takeover_skipped",
                schema_id=str(inputs.schema_id),
                holder_run_id=holder,
                reason="holder_running_no_job_row",
                holder_age_seconds=holder_age_seconds,
                meta_found=meta_found,
            )
        return False

    # Step 2/3: workflow is terminal, check the job row
    if description.job is None:
        if (
            description.status_is_assumed
            and holder_age_seconds is not None
            and holder_age_seconds < NO_JOB_ROW_TAKEOVER_GRACE_SECONDS
        ):
            logger.warning(
                "v3_pipeline_lock_takeover_ambiguous",
                schema_id=str(inputs.schema_id),
                holder_run_id=holder,
                reason="no_job_row_holder_too_young",
                holder_age_seconds=holder_age_seconds,
                meta_found=meta_found,
            )
            return False

        # Worker crashed before creating the job row - safe to take over
        # (holder_age_seconds=None: token wasn't UUIDv7, grace not applicable).
        logger.warning(
            "v3_pipeline_lock_taking_over",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder,
            reason="no_job_row",
            holder_age_seconds=holder_age_seconds,
            meta_found=meta_found,
            holder_status_assumed=description.status_is_assumed,
        )
        return _release_and_acquire(inputs, holder, token)

    if description.job.status in TERMINAL_JOB_STATUSES:
        logger.warning(
            "v3_pipeline_lock_taking_over",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder,
            reason="job_terminal",
            holder_job_status=description.job.status,
            holder_age_seconds=holder_age_seconds,
            meta_found=meta_found,
        )
        return _release_and_acquire(inputs, holder, token)

    # Step 4: workflow terminal but job still RUNNING - consult queue DB
    return _take_over_stale_running_job(inputs, holder, token, description.job, logger)


def _holder_token_age_seconds(token: str) -> float | None:
    """Age of the holder token derived from its UUIDv7 timestamp, or None if not a UUIDv7."""
    try:
        holder_uuid = uuid.UUID(token)
    except (ValueError, AttributeError, TypeError):
        return None
    if holder_uuid.version != 7:
        return None
    # UUIDv7: top 48 bits are unix milliseconds
    created_at_ms = holder_uuid.int >> 80
    age = (datetime.now(UTC) - datetime.fromtimestamp(created_at_ms / 1000, tz=UTC)).total_seconds()
    return round(age, 1)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class HolderWorkflowDescription:
    status: WorkflowExecutionStatus | None
    job: ExternalDataJob | None
    status_is_assumed: bool


def _describe_holder_workflow(
    inputs: AcquireV3LockActivityInputs,
    holder_run_id: str,
    meta_workflow_id: str | None,
    logger: Any,
) -> HolderWorkflowDescription:
    """status_is_assumed=True when no workflow_id exists anywhere so TERMINATED is
    a guess; status=None on describe error."""
    try:
        holder_job = (
            ExternalDataJob.objects.filter(
                team_id=inputs.team_id,
                schema_id=inputs.schema_id,
                workflow_run_id=holder_run_id,
            )
            .order_by("-created_at")
            .only("id", "status", "workflow_id", "created_at")
            .first()
        )
        workflow_id = (holder_job.workflow_id if holder_job is not None else None) or meta_workflow_id
        if not workflow_id:
            return HolderWorkflowDescription(
                status=WorkflowExecutionStatus.TERMINATED, job=holder_job, status_is_assumed=True
            )

        temporal: Client = sync_connect()
        handle = temporal.get_workflow_handle(workflow_id, run_id=holder_run_id)
        desc = async_to_sync(handle.describe)()
        return HolderWorkflowDescription(status=desc.status, job=holder_job, status_is_assumed=False)
    except Exception as e:
        logger.warning(
            "v3_pipeline_lock_describe_failed",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder_run_id,
            error=str(e),
        )
        if not is_transient_db_error(e):
            capture_exception(e)
        return HolderWorkflowDescription(status=None, job=None, status_is_assumed=False)


def _take_over_stale_running_job(
    inputs: AcquireV3LockActivityInputs,
    holder: str,
    token: str,
    holder_job: ExternalDataJob,
    logger: Any,
) -> bool:
    """Consult queue DB for a RUNNING job whose workflow is terminal."""
    try:
        conn = psycopg.Connection.connect(WAREHOUSE_SOURCES_DATABASE_URL, autocommit=True)
    except Exception as e:
        logger.warning(
            "v3_pipeline_lock_takeover_ambiguous",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder,
            reason="queue_db_connect_failed",
            error=str(e),
        )
        if not is_transient_db_error(e):
            capture_exception(e)
        return False

    try:
        try:
            summary = BatchQueue.get_run_activity_summary(
                conn,
                job_id=str(holder_job.id),
                workflow_run_id=holder,
            )
        except Exception as e:
            logger.warning(
                "v3_pipeline_lock_takeover_ambiguous",
                schema_id=str(inputs.schema_id),
                holder_run_id=holder,
                reason="queue_db_query_failed",
                error=str(e),
            )
            if not is_transient_db_error(e):
                capture_exception(e)
            return False

        hold_seconds = (datetime.now(UTC) - holder_job.created_at).total_seconds()

        if summary.has_non_terminal and not summary.is_stale:
            # The loader is making progress on this run's batches - don't steal. Failing its
            # batches does not stop a merge already in flight, so a takeover here lets two
            # runs write the same table.
            max_hold_exceeded = hold_seconds > TAKEOVER_MAX_HOLD_SECONDS
            log = logger.warning if max_hold_exceeded else logger.info
            log(
                "v3_pipeline_lock_takeover_skipped",
                schema_id=str(inputs.schema_id),
                holder_run_id=holder,
                reason="max_hold_exceeded_live_holder" if max_hold_exceeded else "active_consumer",
                holder_job_id=str(holder_job.id),
                last_status_write_age_seconds=summary.last_status_write_age_seconds,
                oldest_unclaimed_age_seconds=summary.oldest_unclaimed_age_seconds,
                hold_seconds=round(hold_seconds, 1),
            )
            return False

        # Leftover claimable batches must go terminal before the job is failed:
        # loaded afterwards they could stale-overwrite newer data or flip the
        # FAILED job back to COMPLETED via the final-batch sentinel.
        try:
            failed_batches = BatchQueue.fail_batches_for_job_sync(
                conn,
                job_id=str(holder_job.id),
                reason=LOCK_TAKEOVER_LATEST_ERROR,
            )
        except Exception as e:
            logger.warning(
                "v3_pipeline_lock_takeover_ambiguous",
                schema_id=str(inputs.schema_id),
                holder_run_id=holder,
                reason="queue_batch_fail_failed",
                error=str(e),
            )
            if not is_transient_db_error(e):
                capture_exception(e)
            return False
    finally:
        conn.close()

    takeover_logger = structlog.get_logger(__name__).bind(team_id=inputs.team_id)
    try:
        update_external_job_status(
            job_id=str(holder_job.id),
            team_id=inputs.team_id,
            status=ExternalDataJob.Status.FAILED,
            logger=takeover_logger,
            latest_error=LOCK_TAKEOVER_LATEST_ERROR,
            # The stuck run never reported an outcome, so it says nothing about the source.
            counts_as_source_failure=False,
        )
    except Exception as e:
        logger.warning(
            "v3_pipeline_lock_takeover_job_fail_error",
            schema_id=str(inputs.schema_id),
            holder_run_id=holder,
            error=str(e),
        )
        if not is_transient_db_error(e):
            capture_exception(e)
        return False

    logger.warning(
        "v3_pipeline_lock_taking_over",
        schema_id=str(inputs.schema_id),
        holder_run_id=holder,
        reason="stale_running_job",
        holder_job_id=str(holder_job.id),
        has_batches=summary.has_batches,
        is_stale=summary.is_stale,
        failed_batches=failed_batches,
        last_status_write_age_seconds=summary.last_status_write_age_seconds,
        oldest_unclaimed_age_seconds=summary.oldest_unclaimed_age_seconds,
        hold_seconds=round(hold_seconds, 1),
    )
    return _release_and_acquire(inputs, holder, token)


def _release_and_acquire(inputs: AcquireV3LockActivityInputs, holder: str, token: str) -> bool:
    release_v3_pipeline_lock(inputs.team_id, str(inputs.schema_id), holder)
    return acquire_v3_pipeline_lock(inputs.team_id, str(inputs.schema_id), token)


@activity.defn
def release_v3_pipeline_lock_activity(inputs: ReleaseV3LockActivityInputs) -> None:
    bind_contextvars(team_id=inputs.team_id)
    release_v3_pipeline_lock(inputs.team_id, str(inputs.schema_id), inputs.token)
