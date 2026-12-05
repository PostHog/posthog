import time
import uuid
import socket
import asyncio
import datetime as dt
import functools
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NoReturn, Optional

from django.conf import settings
from django.db import InterfaceError, InternalError, OperationalError
from django.db.models import F, Prefetch
from django.db.models.functions import Greatest

import redis.exceptions as redis_exceptions
from jsonpath_ng.exceptions import JSONPathError
from requests.exceptions import HTTPError
from structlog.contextvars import bind_contextvars
from structlog.typing import FilteringBoundLogger
from temporalio import activity

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.credentials_service.errors import CredentialsServiceFailure
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.integration import UndecryptedIntegrationSecretError
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.activity_context import current_activity_attempt
from posthog.temporal.common.errors import NonReportableApplicationError, NonReportableError
from posthog.temporal.common.heartbeat import LivenessHeartbeater as Heartbeater
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.shutdown import DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT, ShutdownMonitor, WorkerShuttingDownError
from posthog.temporal.common.utils import is_stale_connection_read_only_error

from products.warehouse_sources.backend.facade.contracts import UnreadableSourceInputsError
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.external_data_destination_delivery import ExternalDataDestinationDelivery
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    SYNC_RUN_STALLED_MESSAGE,
    WORKER_RESTART_ERROR_MESSAGE,
    ExternalDataSchema,
    UnsupportedSyncTypeError,
    apply_incremental_lookback,
    get_schema_if_exists,
    prefix_promotion_rows_synced,
    process_incremental_value,
    resolve_sync_type,
    self_managed_table_ref,
    staged_handoff_resume_point,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.ssh_tunnel import SSHGatewayClosedBeforeBannerError
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.self_managed_access import AdoptionAccessError, adoption_access_error
from products.warehouse_sources.backend.temporal.data_imports.destinations.enablement import (
    external_destination_ids_for,
)
from products.warehouse_sources.backend.temporal.data_imports.import_attempt import (
    current_import_attempt,
    set_attempts_before_this_execution,
)
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    IncrementalHistoryUnavailableError,
    attach_history_lanes,
)
from products.warehouse_sources.backend.temporal.data_imports.metrics import (
    TERMINAL_JOB_STATUSES,
    get_import_attempt_duration_metric,
    get_progressless_stand_down_metric,
    get_worker_shutdown_handoff_metric,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import (
    KeptTableCorruptError,
    count_worker_deaths,
    handle_non_retryable_error,
    report_heartbeat_timeout,
    reset_pipeline_requested,
    trim_source_job_inputs,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.preemption import PreemptionConfig
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.ride_out import (
    DurableProgress,
    RideOutConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    SchemaColumnTypeChangedException,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    is_invalid_version_race,
    is_transient_delta_maintenance_error,
    is_transient_object_store_error,
    is_warehouse_bucket_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
    capture_repartition_event,
    repartition_import_hold_reason,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.typings import PipelineResult
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
    PipelineInputs,
    find_replaced_self_managed_table,
    relink_orphan_table,
)
from products.warehouse_sources.backend.temporal.data_imports.retry_limits import PROGRESSLESS_RESUMABLE_ATTEMPTS
from products.warehouse_sources.backend.temporal.data_imports.row_tracking import setup_row_tracking
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    FAST_RETURN_PROBE_TIMEOUT,
    AnySource,
    ResumableSource,
    SimpleSource,
    SourceExtractionNotImplementedError,
    error_message_matches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import (
    SourceCursorManager,
    build_cursor_manager,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.errors import (
    is_transient_egress_proxy_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.history_window import (
    history_start_for_schema,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.retry_policy import RetryableHTTPError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.job_context import bind_job_context
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import TemporaryHostResolutionError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import known_source_key
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth import (
    OAuth2AuthRequestError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client import (
    RESTClientNonRetryableError,
    RESTClientRetryableError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import UnknownResourceError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    RowFilterValidationError,
    validate_and_coerce_row_filters,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.util import (
    NonRetryableException,
    PostHogInternalDatabaseError,
)
from products.warehouse_sources.backend.temporal.data_imports.workload_report import aworkload_reporting
from products.warehouse_sources.backend.types import ExternalDataSchemaSyncType
from products.warehouse_sources_queue.backend.sdk import BatchQueue

LOGGER = get_logger(__name__)

# The source type is known only after the job row loads. The attempt wrapper reads it on exit.
_attempt_source_type: ContextVar[str | None] = ContextVar("import_attempt_source_type", default=None)


@frozen
class ImportDataActivityInputs:
    team_id: int
    schema_id: uuid.UUID
    source_id: uuid.UUID
    run_id: str
    reset_pipeline: Optional[bool] = None
    # From `create_external_data_job_model_activity` (`_fast_return_eligible`): the schema tracks
    # a cursor, is past its initial sync, and owes no repair work, so a negative probe may
    # complete this run without extracting. Defaults False so old payloads keep the full path.
    fast_return_eligible: bool = False
    # Kept apart from `reset_pipeline`, which every retry would read again and wipe the table again.
    scheduled_full_refresh: bool = False
    # Set by a workflow that runs this activity again after a hand-off. The activity then returns
    # a `handed_off` result when its worker shuts down, instead of raising for a Temporal retry.
    # Defaults False so the payload of a workflow that predates the field keeps the retry.
    handoffs_are_free: bool = False
    handoff_count: int = 0
    # Attempts that earlier executions of this activity used in the same workflow run.
    prior_attempts: int = 0
    # True when the workflow gave this run the resumable retry cap. Defaults False so a payload
    # that predates the field keeps every attempt its history recorded.
    on_resumable_retry_budget: bool = False

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "schema_id": self.schema_id,
            "source_id": self.source_id,
            "run_id": self.run_id,
            "reset_pipeline": self.reset_pipeline,
            "fast_return_eligible": self.fast_return_eligible,
            "scheduled_full_refresh": self.scheduled_full_refresh,
            "handoffs_are_free": self.handoffs_are_free,
            "handoff_count": self.handoff_count,
            "prior_attempts": self.prior_attempts,
        }


def _resolve_reset_pipeline(
    inputs: ImportDataActivityInputs, schema: ExternalDataSchema, *, job_created_at: dt.datetime
) -> bool:
    return reset_pipeline_requested(
        schema,
        workflow_reset_pipeline=inputs.reset_pipeline,
        scheduled_full_refresh=inputs.scheduled_full_refresh,
        job_created_at=job_created_at,
    )


@database_sync_to_async_pool
def _get_external_data_job(run_id: str) -> ExternalDataJob:
    return ExternalDataJob.objects.prefetch_related(
        "pipeline", Prefetch("schema", queryset=ExternalDataSchema.objects.prefetch_related("source"))
    ).get(id=run_id)


@database_sync_to_async_pool
def _get_external_data_schema(schema_id: uuid.UUID, team_id: int) -> ExternalDataSchema:
    return (
        ExternalDataSchema.objects.prefetch_related("source", "table")
        .exclude(deleted=True)
        .get(id=schema_id, team_id=team_id)
    )


def self_managed_adoption_error(schema: ExternalDataSchema) -> str | None:
    """The error that stops this run before it extracts anything, or None.

    The first sync of a migration schema replaces a self-managed table. When the access rules changed
    since the migration linked the table, the publish step would refuse to replace it, so the copy
    would be wasted.
    """
    if schema.table_id is not None or self_managed_table_ref(schema) is None:
        return None
    table = find_replaced_self_managed_table(schema, schema.source)
    if table is None or table.external_data_source_id is not None:
        return None
    return adoption_access_error(table, schema.source)


@database_sync_to_async_pool
def _has_completed_schema_job(schema_id: uuid.UUID, team_id: int) -> bool:
    return ExternalDataJob.objects.filter(
        schema_id=schema_id, team_id=team_id, status=ExternalDataJob.Status.COMPLETED
    ).exists()


# The v3 pipeline queues these sync types as `incremental`, and the loader still loads the queued
# batches of a failed `incremental` run (`_drainable_after_failure` in the v3 consumer). Only these
# can continue a failed job's cursor without losing the rows that job extracted.
CONTINUABLE_SYNC_TYPES = frozenset(
    {
        ExternalDataSchema.SyncType.INCREMENTAL,
        ExternalDataSchema.SyncType.WEBHOOK,
        ExternalDataSchema.SyncType.XMIN,
    }
)


# The errors of a job that PostHog's side stopped: hand-offs from workers that shut down, or an
# activity that timed out. The stalled error covers a worker that died or stopped heartbeating, and
# also a bookkeeping activity that timed out before or after the import, so a job with it may have
# no cursor (`_continue_newest_cursor`) or a cursor from a finished walk
# (`_jobs_before_a_finished_extraction`). The loader still drains the queued batches of both
# (`loader_drains_failed_job`), so the next job can continue the cursor without losing a row.
CONTINUABLE_JOB_ERRORS = frozenset({WORKER_RESTART_ERROR_MESSAGE, SYNC_RUN_STALLED_MESSAGE})


# Bounds the walk back over a chain of jobs that each continued the one before. The loader only sees
# batches of the last 14 days anyway, which is a handful of jobs at the hand-off cap.
MAX_CONTINUED_JOBS = 20

# A source that kills or freezes the worker at one position would stall every job that continues at
# that position. Stalled runs are platform failures, so the failure streak and the retry budget never
# slow that loop down. After this many stalled jobs in a row that synced no new rows, the next job
# reads the source from the start, as it did before jobs continued stalled jobs.
MAX_STALLED_JOBS_WITHOUT_PROGRESS = 3


def _graceful_shutdown_timeout_seconds() -> float:
    grace = settings.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS
    return float(grace) if grace is not None else DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT.total_seconds()


def _import_shutdown_grace_seconds() -> float:
    # At most half the SDK's graceful shutdown timeout, so the hand-off after the grace always has
    # time to finish before the SDK cancels the activity.
    grace = min(settings.DATA_WAREHOUSE_IMPORT_SHUTDOWN_GRACE_SECONDS, _graceful_shutdown_timeout_seconds() / 2)
    return max(grace, 0.0)


@database_sync_to_async_pool
def _jobs_to_continue(job: ExternalDataJob, schema: ExternalDataSchema) -> list[ExternalDataJob]:
    """The jobs before this one that PostHog's side stopped, newest first, when this job can continue their cursor.

    This job continues the cursor of the newest one that committed a cursor
    (`_continue_newest_cursor`). Each job of the chain continued the one before it, so the rows
    before that cursor are in the queued batches of all of them. The job finalizer
    leaves those batches to the loader (see `update_external_job_status`), and the loader does not
    complete this job while one of them is unloaded (`continued_job_ids`).

    A reset in the chain is not visible on the job row, so the chain can include jobs before it.
    Their batches then only make the loader refuse to complete this job once, and the next job
    reads the source from the start.
    """
    if schema.sync_type not in CONTINUABLE_SYNC_TYPES:
        return []
    previous_jobs = (
        ExternalDataJob.objects.filter(team_id=job.team_id, schema_id=schema.id, created_at__lt=job.created_at)
        .order_by("-created_at")
        .only("id", "status", "latest_error", "schema_snapshot", "workflow_run_id", "rows_synced")[:MAX_CONTINUED_JOBS]
    )
    chain: list[ExternalDataJob] = []
    for previous in previous_jobs:
        if previous.status != ExternalDataJob.Status.FAILED or previous.latest_error not in CONTINUABLE_JOB_ERRORS:
            break
        # A cursor belongs to the query that wrote it, and another sync type reads the source with another query.
        if (previous.schema_snapshot or {}).get("sync_type") != schema.sync_type:
            break
        chain.append(previous)
    if _stalled_jobs_without_progress(chain) >= MAX_STALLED_JOBS_WITHOUT_PROGRESS:
        return []
    return chain


def _stalled_jobs_without_progress(chain: list[ExternalDataJob]) -> int:
    """How many stalled jobs at the head of the chain synced no more rows than the job before them.

    A job that continues another carries its `rows_synced` (`_carry_billable_usage`), so a job that
    stalls at the position it continued from has no more rows than the job it continued.
    """
    rows_of_older_job = [older.rows_synced or 0 for older in chain[1:]] + [0]
    count = 0
    for newer, older_rows in zip(chain, rows_of_older_job):
        if newer.latest_error != SYNC_RUN_STALLED_MESSAGE or (newer.rows_synced or 0) > older_rows:
            break
        count += 1
    return count


def _jobs_before_a_finished_extraction(
    chain: list[ExternalDataJob], finished_job_ids: set[str]
) -> list[ExternalDataJob]:
    """The jobs of the chain that are newer than the newest job whose extraction finished.

    A stalled job can be one whose import finished before a later bookkeeping activity timed out.
    Its cursor then belongs to a finished walk, and a resume state can hold tokens that only live
    as long as one walk, such as an export or report id. Such a job queued the final batch of its
    run, so the chain stops before it and the next job reads the source from the start.
    """
    for index, previous in enumerate(chain):
        if str(previous.id) in finished_job_ids:
            return chain[:index]
    return chain


def _continue_newest_cursor(
    resumable_source_manager: ResumableSourceManager, chain: list[ExternalDataJob]
) -> ExternalDataJob | None:
    """Copy the cursor of the newest job in the chain that committed one, and return that job.

    A job that stalled before its import ran committed no cursor, and an older job of the chain can
    still hold one. None when no job of the chain has a cursor, or when this job has its own state.
    """
    # `continue_from_job` also returns False when this job has state, so without this check a later
    # execution would try every job of the chain.
    if resumable_source_manager.has_job_state():
        return None
    for previous in chain:
        if resumable_source_manager.continue_from_job(str(previous.id)):
            return previous
    return None


def _publishes_staged_full_refresh(
    job: ExternalDataJob, sync_type: ExternalDataSchemaSyncType | None, team_id: int
) -> bool:
    """Whether an external destination stages this full refresh and publishes it on the final batch.

    A destination writer stages a full refresh under the run id of one attempt, and each attempt
    has its own run id. An attempt that resumes from the cursor of an earlier attempt or job
    stages only the rows after that cursor, and its final batch publishes that part as the whole table.
    """
    if sync_type not in (None, ExternalDataSchema.SyncType.FULL_REFRESH):
        return False
    return bool(external_destination_ids_for(team_id, list(job.destination_ids or [])))


@database_sync_to_async_pool
def _carry_billable_usage(job: ExternalDataJob, continued: ExternalDataJob) -> None:
    """Move the usage the continued job counted onto `job`, which continues it.

    Only a Completed job bills, and the continued job failed, so without this the rows it read
    and the egress it delivered before the cursor never bill. `Greatest` keeps a repeated call
    from counting the rows twice, and the delivery rows can only move once.
    """
    # The rows carry the job's own team id, so the filter takes it as given.
    ExternalDataDestinationDelivery.objects.for_team(job.team_id, canonical=True).filter(job_id=continued.id).update(
        job_id=job.id
    )
    carried = continued.rows_synced or 0
    if carried <= 0:
        return
    ExternalDataJob.objects.filter(id=job.id).update(rows_synced=Greatest(F("rows_synced"), carried))
    job.rows_synced = max(job.rows_synced or 0, carried)


# An allow-list, not a deny-list: every sync type here leaves one row per key, and the reader
# streams the table with no dedupe state. Append keeps a row per sync and CDC keeps change
# history, so either would fan the child out once per duplicate. Webhook qualifies because its
# drains merge on the primary key — the pipeline maps it to `sync_type = "incremental"`.
WAREHOUSE_READABLE_PARENT_SYNC_TYPES = frozenset(
    {
        ExternalDataSchema.SyncType.FULL_REFRESH,
        ExternalDataSchema.SyncType.INCREMENTAL,
        ExternalDataSchema.SyncType.WEBHOOK,
    }
)


if TYPE_CHECKING:
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3 import PipelineV3

# Opening the parent's Delta table costs a few seconds that paging the vendor listing does not:
# resolve the table, read the transaction log, start the scan. That cost is fixed, while the
# listing it replaces grows with the parent, so a small parent pays more than it saves. Measured
# after the conversion shipped, the swap costs ~3s a run against a listing of ~0.5s per 100-row
# page, putting break-even near 700 rows. This floor sits above it with margin.
MIN_WAREHOUSE_PARENT_ROWS = 1_000

# The longest server-provided delay that the next import attempt waits for. Anthropic's Claude Code
# report asks for about an hour. The cap stops a wrong header from pushing a run back by days.
MAX_SERVER_RETRY_DELAY = dt.timedelta(hours=2)


def _parent_unusable_reason(parent: ExternalDataSchema | None) -> str | None:
    """Why a fan-out child can't read this parent from the warehouse, or None when it can.

    Reads the parent's row count, so callers have to run this where a query is allowed.
    """
    if parent is None:
        return "missing"
    if not parent.should_sync:
        return "disabled"
    if parent.sync_type not in WAREHOUSE_READABLE_PARENT_SYNC_TYPES:
        return "unsupported_sync_type"
    if not parent.initial_sync_complete:
        return "no_initial_sync"
    parent_rows = parent.table.row_count if parent.table else None
    if parent_rows is None or parent_rows < MIN_WAREHOUSE_PARENT_ROWS:
        # An unknown count is treated as too small: it cannot be shown to pay for the read, and
        # the API path it falls back to is what the child does today anyway.
        return "parent_too_small"
    return None


async def _warehouse_parent_reuse_available(
    source: AnySource,
    schema: ExternalDataSchema,
    source_id: uuid.UUID,
    team_id: int,
    logger: FilteringBoundLogger,
) -> bool:
    """Whether this run reads its fan-out parents from the warehouse instead of the parent API.

    Reuse is an optimization, never a requirement: any parent the child can't read falls the
    whole run back to the legacy parent-API path, so it can't break a schema that syncs today.
    Sources consume the result via `SourceInputs.fanout_warehouse_reuse`.

    A parent that is mid-sync doesn't force the fallback: `resolve_parent_table_ref` pins the
    read to the parent's last completed snapshot (Delta time travel), so a concurrent rewrite
    can't hand the child a torn table.
    """
    required_parents = source.get_required_parent_schemas(schema.name)
    if not required_parents:
        return False

    for parent_name in required_parents:
        parent = await database_sync_to_async_pool(get_schema_if_exists)(parent_name, team_id, source_id)
        unusable_reason = await database_sync_to_async_pool(_parent_unusable_reason)(parent)
        if unusable_reason is not None:
            await logger.ainfo(
                "data_imports.fanout_parent_unusable",
                schema=schema.name,
                parent=parent_name,
                reason=unusable_reason,
            )
            return False

    return True


def _import_held_for_repartition(schema: ExternalDataSchema | None, logger: FilteringBoundLogger) -> bool:
    """Whether an in-flight repartition should pause this schema's import for one run."""
    if schema is None:
        return False

    reason = repartition_import_hold_reason(schema, logger)
    if reason == "swap_staged":
        swap = schema.repartition_swap or {}
        logger.warning(
            "Holding import: a repartition swap is staged, so the table's partition layout is mid-change",
            schema_id=str(schema.id),
            temp_uri=swap.get("temp_uri"),
        )
        capture_repartition_event(
            "warehouse_repartition_import_held",
            {
                "team_id": schema.team_id,
                "schema_id": str(schema.id),
                "resource_name": schema.name,
                "reason": "swap_staged",
            },
        )
        return True

    if reason == "rewrite_converging":
        rewrite = schema.repartition_rewrite or {}
        logger.info(
            "Holding import: a repartition rewrite is converging on this table",
            schema_id=str(schema.id),
            rows_written=rewrite.get("rows_written"),
            held_at=rewrite.get("held_at"),
        )
        capture_repartition_event(
            "warehouse_repartition_import_held",
            {
                "team_id": schema.team_id,
                "schema_id": str(schema.id),
                "resource_name": schema.name,
                "reason": "rewrite_converging",
                "rows_written": rewrite.get("rows_written"),
                "held_at": rewrite.get("held_at"),
            },
        )
        return True

    return False


async def _probe_found_new_data(
    source: AnySource,
    config: Any,
    source_inputs: SourceInputs,
    logger: FilteringBoundLogger,
) -> bool:
    """False only when the source proves it has nothing past the watermark; True on any doubt.

    The timeout bounds how long the run waits, but cannot interrupt the probe's thread: a probe
    stuck on a remote call keeps running until the source's own bound fires (implementations cap
    their query server-side, see `probe_new_data`). Either way this run continues into the full
    sync, so a slow or broken probe costs time, never data.
    """
    try:
        has_new_data = await asyncio.wait_for(
            database_sync_to_async_pool(source.probe_new_data)(config, source_inputs),
            timeout=FAST_RETURN_PROBE_TIMEOUT.total_seconds(),
        )
    except TimeoutError:
        await logger.ainfo("Fast-return probe timed out, running the full sync")
        return True
    except Exception as e:
        await logger.ainfo(f"Fast-return probe failed, running the full sync: {e}")
        return True

    if has_new_data is False:
        await logger.ainfo("Fast-return probe: source has no new data")
        return False
    return True


def v3_pipeline_class(source_response: SourceResponse) -> "type[PipelineV3]":
    """A source feeding several tables from one read declares lanes; everything else runs the
    base class untouched."""
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3 import (
        LanedPipelineV3,
        PipelineV3,
    )

    return LanedPipelineV3 if source_response.lanes else PipelineV3


@activity.defn
async def import_data_activity_sync(inputs: ImportDataActivityInputs) -> PipelineResult:
    started_at = time.monotonic()
    outcome = "failed"
    _attempt_source_type.set(None)
    try:
        result = await _run_import_attempt(inputs)
        outcome = "handed_off" if result.get("handed_off") else "completed"
        return result
    except WorkerShuttingDownError:
        outcome = "handed_off"
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        if activity.in_activity():
            get_import_attempt_duration_metric(_attempt_source_type.get(), outcome).record(
                time.monotonic() - started_at
            )


async def _run_import_attempt(inputs: ImportDataActivityInputs) -> PipelineResult:
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()
    tag_queries(team_id=inputs.team_id, product=Product.WAREHOUSE, feature=Feature.IMPORT_PIPELINE)
    set_attempts_before_this_execution(inputs.prior_attempts)

    await asyncio.to_thread(report_heartbeat_timeout, inputs, logger)

    # Async variant: teardown joins the sampler thread and talks to Redis, which must not block
    # this activity's event loop (or its heartbeats).
    async with aworkload_reporting(
        team_id=inputs.team_id,
        schema_id=str(inputs.schema_id),
        run_id=str(inputs.run_id),
        host=socket.gethostname(),
        # Retries share the run_id; the attempt lets the newest reporter own the run key while a
        # zombie predecessor stands down (its heartbeat timed out, but it may still be running).
        attempt=current_import_attempt(),
    ):
        progress = DurableProgress(carry_over_counts=settings.DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED)
        try:
            return await _import_data_with_reporting(inputs, logger, progress)
        except WorkerShuttingDownError:
            if not inputs.handoffs_are_free:
                raise
            # A result, not a failure, so the hand-off uses no retry attempt. The workflow reads it
            # and runs the import again.
            return PipelineResult(
                should_trigger_cdp_producer=False,
                handed_off=True,
                handoff_attempts_used=current_activity_attempt(),
                handoff_made_progress=progress.has_progress,
                handoff_reason=progress.handoff_reason or "unknown",
            )
        except (OperationalError, InterfaceError, InternalError, PostHogInternalDatabaseError) as e:
            # The setup phase (resolving the job/schema/source rows for this run) reads PostHog's
            # own app DB through the Django ORM before the source's error handling takes over. A
            # transient blip there — a PgBouncer server_login_retry cooldown, or a pooled connection
            # left on a demoted standby by a failover, which rejects our writes as InternalError —
            # raises these exception types, which can only mean our own infra, never the customer's
            # source (every source talks to a customer database over a raw driver connection, not
            # the ORM). Re-raise as NonReportableError so Temporal retries the whole activity and it
            # self-heals. The raw driver string stays in the log but must not become the message
            # that escapes: see POSTHOG_DATABASE_UNAVAILABLE_MESSAGE. _handle_import_error already
            # classifies these types this way once the run is under way; this covers the setup calls
            # that run before it.
            if isinstance(e, InternalError) and not is_stale_connection_read_only_error(e):
                # InternalError also covers corrupted data/indexes and failed-transaction states.
                # Those are deterministic defects, so retrying burns the budget, and NonReportableError
                # would keep them out of error tracking behind a message saying nothing is wrong.
                raise
            await logger.awarning(str(e))
            raise NonReportableError(POSTHOG_DATABASE_UNAVAILABLE_MESSAGE) from e


async def _import_data_with_reporting(
    inputs: ImportDataActivityInputs, logger: FilteringBoundLogger, progress: DurableProgress
) -> PipelineResult:
    shutdown_grace_seconds = _import_shutdown_grace_seconds()
    async with Heartbeater(factor=30), ShutdownMonitor(grace_seconds=shutdown_grace_seconds) as shutdown_monitor:
        await setup_row_tracking(inputs.team_id, inputs.schema_id)

        try:
            model = await _get_external_data_job(inputs.run_id)
        except ExternalDataJob.DoesNotExist as e:
            # The same condition check_billing_limits_activity, repartition_table.py and
            # calculate_table_size.py already treat as benign: this run_id can point at a job
            # that was never created, e.g. external_data_job.py's legacy-tuple safety net
            # handing through an older worker's create_external_data_job_model_activity result
            # during a rolling deploy. NonReportableError keeps a deploy skew out of error
            # tracking; Temporal retries the activity, and the next scheduled run recreates the
            # job if these retries don't land on a consistent worker.
            await logger.awarning(str(e))
            raise NonReportableError(f"Job {inputs.run_id} does not exist") from e

        if model.pipeline_version != ExternalDataJob.PipelineVersion.V3:
            # Only a job created before every run moved to V3 can get here, and the V2 pipeline
            # that ran it no longer exists.
            raise NonRetryableException(
                f"Job {inputs.run_id} uses pipeline version {model.pipeline_version}. Only V3 jobs can run."
            )

        attempt = current_import_attempt()
        if attempt > 1 and model.status in TERMINAL_JOB_STATUSES:
            await logger.ainfo(
                "Skipping retry - job already terminal",
                status=model.status,
                attempt=attempt,
            )
            # The consumer already finalized this run (that's how it became terminal), so the
            # workflow must not overwrite the status or release the lock — see PipelineResult.
            return PipelineResult(
                should_trigger_cdp_producer=False,
                consumer_manages_job_status=True,
            )

        # A rewrite spanning several activity budgets resumes only while live stays at the Delta
        # version its checkpoint was built against, and the merge below is what moves it. Importing
        # here invalidates the checkpoint the previous run wrote, so the rewrite restarts from row 0
        # and the table never converges. Skipping leaves this run a clean no-op: the workflow
        # finalizes as usual and the next sync picks the data up once the rewrite lands. The hold
        # lapses on its own if the rewrite stops advancing, so a stuck one costs freshness rather
        # than ingestion.
        if await database_sync_to_async_pool(_import_held_for_repartition)(model.schema, logger):
            return PipelineResult(should_trigger_cdp_producer=False, consumer_manages_job_status=False)

        await logger.adebug("Running import_data_activity")

        # A plugin key imports its vendor module on first use, which must not block the activity loop.
        source_type = await database_sync_to_async_pool(known_source_key)(model.pipeline.source_type)
        _attempt_source_type.set(str(source_type))

        bind_job_context(
            team_id=inputs.team_id,
            source_type=str(source_type),
            external_data_source_id=inputs.source_id,
            external_data_schema_id=inputs.schema_id,
            external_data_job_id=inputs.run_id,
            schema_name=model.schema.name if model.schema is not None else None,
            sync_type=model.schema.sync_type if model.schema is not None else None,
            pipeline_version=model.pipeline_version,
            workflow_run_id=activity.info().workflow_run_id if activity.in_activity() else None,
        )
        shutdown_monitor.run_on_shutdown(functools.partial(_log_worker_shutdown_during_import, logger))

        job_inputs = PipelineInputs(
            source_id=inputs.source_id,
            schema_id=inputs.schema_id,
            run_id=inputs.run_id,
            team_id=inputs.team_id,
            job_type=source_type,
            dataset_name=await database_sync_to_async_pool(model.folder_path)(),
        )

        await trim_source_job_inputs(model.pipeline)

        schema: ExternalDataSchema | None = model.schema
        assert schema is not None

        try:
            schema = await _get_external_data_schema(inputs.schema_id, inputs.team_id)
        except ExternalDataSchema.DoesNotExist as e:
            await _handle_import_error(job_inputs, logger, e)

        # Checked before anything is extracted, so a refused move costs no copy. The publish step
        # checks again before it changes the table.
        adoption_error = await database_sync_to_async_pool(self_managed_adoption_error)(schema)
        if adoption_error is not None:
            # The workflow reads the message from the cause, so chain the refusal.
            raise NonRetryableException(adoption_error) from AdoptionAccessError(adoption_error)

        reset_pipeline = _resolve_reset_pipeline(inputs, schema, job_created_at=model.created_at)

        await logger.adebug(f"schema.sync_type_config = {schema.sync_type_config}")
        await logger.adebug(f"reset_pipeline = {reset_pipeline}")

        processed_incremental_last_value = None
        processed_incremental_earliest_value = None
        # The cursor as stored, before the lookback shift below moves it back.
        incremental_last_value_before_lookback = None
        kept_rows_synced: int | None = None

        # A pending corrupt-delta revive rebuilds this table inside this run: handle_corrupted_delta_log
        # resets the Delta table before extraction, so the loader overwrites it from batch 0. The
        # extraction has to re-pull every row to match that overwrite. Keeping the incremental cursor
        # would extract only the rows after the stored watermark and collapse the table to that slice.
        delta_rebuild_pending = schema.delta_revive_required is not None
        if delta_rebuild_pending:
            await logger.adebug("Ignoring the incremental cursor: a corrupt-delta revive rebuilds the table this run")

        use_stored_cursors = reset_pipeline is not True and not delta_rebuild_pending
        if use_stored_cursors:
            # Read from the same config as the watermark, so the count matches the rows this attempt skips.
            kept_rows_synced = prefix_promotion_rows_synced(schema.sync_type_config, str(model.id))
            processed_incremental_last_value = process_incremental_value(
                schema.sync_type_config.get("incremental_field_last_value"),
                schema.sync_type_config.get("incremental_field_type"),
            )
            processed_incremental_earliest_value = process_incremental_value(
                schema.incremental_field_earliest_value,
                schema.incremental_field_type,
            )

            # Shift the watermark back by the user-configured lookback for the source query only
            # (the stored watermark is untouched), so each incremental run re-reads a rolling
            # overlap window and catches late or backdated rows. Incremental merge makes the
            # re-read idempotent — append would duplicate, so it's gated to incremental.
            if schema.is_incremental:
                incremental_last_value_before_lookback = processed_incremental_last_value
                processed_incremental_last_value = apply_incremental_lookback(
                    processed_incremental_last_value,
                    schema.incremental_field_type,
                    schema.incremental_field_lookback_seconds,
                )

        # An earlier attempt of this workflow run queued every row up to this value, and the loader
        # promotes the stored watermark only when the whole run completes. Reading after the value
        # skips the rows that are already queued. A run that fails later leaves the stored watermark
        # where it was, so the next run extracts those rows again.
        incremental_checkpoints_allowed = use_stored_cursors and schema.is_incremental
        resumed_incremental_run_uuid = None
        resumed_incremental_value = None
        if incremental_checkpoints_allowed and settings.DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED:
            resume_point = staged_handoff_resume_point(schema.sync_type_config, model.workflow_run_id)
            if resume_point is not None:
                resumed_incremental_run_uuid, resumed_incremental_value = resume_point
                resumed_incremental_value = process_incremental_value(
                    resumed_incremental_value,
                    schema.incremental_field_type,
                )
                if resumed_incremental_value is None:
                    resumed_incremental_run_uuid = None
        if resumed_incremental_value is not None:
            # The earlier attempt already read the lookback window, so the value is used as it is.
            processed_incremental_last_value = resumed_incremental_value
            incremental_last_value_before_lookback = resumed_incremental_value
            await logger.ainfo(
                "Continuing the incremental import after the last batch an earlier attempt queued",
                attempt=attempt,
            )

        # Preemption makes hand-offs frequent, so it applies only to a run whose hand-offs use no
        # retry attempt.
        preemption: PreemptionConfig | None = None
        if settings.DATA_WAREHOUSE_IMPORT_PREEMPTION_ENABLED and inputs.handoffs_are_free:
            preemption = PreemptionConfig(
                quiet_period_seconds=settings.DATA_WAREHOUSE_IMPORT_PREEMPTION_QUIET_PERIOD_SECONDS,
                watermark_carry_over_enabled=settings.DATA_WAREHOUSE_IMPORT_WATERMARK_CARRY_OVER_ENABLED,
            )
        # A deadline hand-off on the retry path would cost an attempt, so the same rule as preemption.
        ride_out: RideOutConfig | None = None
        if inputs.handoffs_are_free:
            # The ride-out's stopwatch starts when the monitor reports the shutdown, after the shutdown grace.
            ride_out = RideOutConfig(
                grace_seconds=_graceful_shutdown_timeout_seconds() - shutdown_grace_seconds,
                max_seconds=settings.DATA_WAREHOUSE_IMPORT_RIDE_OUT_MAX_SECONDS,
            )

        if schema.should_use_incremental_field:
            await logger.adebug(f"Incremental last value being used is: {processed_incremental_last_value}")

        if processed_incremental_earliest_value:
            await logger.adebug(f"Incremental earliest value being used is: {processed_incremental_earliest_value}")

        # None for a source that reads everything, which is most of them.
        history_start = await database_sync_to_async_pool(history_start_for_schema)(schema, inputs.run_id)
        if history_start is not None:
            await logger.adebug(f"History start for this schema is: {history_start}")

        # Re-validate against current metadata so a stale filter (dropped column, changed type)
        # fails here with an actionable message rather than emitting a broken query downstream.
        filterable_columns = (
            SourceRegistry.get_source(source_type).row_filter_columns_for_schema(schema.name)
            if schema.row_filters and SourceRegistry.is_registered(source_type)
            else None
        )
        try:
            row_filters = validate_and_coerce_row_filters(
                schema.row_filters, schema.schema_metadata, filterable_columns
            )
        except RowFilterValidationError as e:
            raise RowFilterValidationError(
                f"Row filter on schema '{schema.name}' no longer matches the current table schema ({e}). "
                f"Fix or remove the row filter in the schema's configuration to resume syncing."
            ) from e

        if SourceRegistry.is_registered(source_type):
            new_source = SourceRegistry.get_source(source_type)

            fanout_warehouse_reuse = await _warehouse_parent_reuse_available(
                new_source, schema, inputs.source_id, inputs.team_id, logger
            )
            # INFO so it's visible without DEBUG: confirms which parent-source path a fan-out
            # child took, and doubles as rollout-adoption telemetry. Only fan-out children
            # (schemas with required parents) log it; every other schema stays quiet.
            if new_source.get_required_parent_schemas(schema.name):
                await logger.ainfo(
                    "data_imports.fanout_parent_source",
                    schema=schema.name,
                    parent_source="warehouse" if fanout_warehouse_reuse else "api",
                    source_type=source_type,
                )

            # A reset or a revive empties the table, so the run starts from no cursor, like the watermark above.
            source_cursor_manager = build_cursor_manager(
                new_source, schema.sync_type_config if use_stored_cursors else None, logger
            )

            try:
                resolved_sync_type = resolve_sync_type(schema.sync_type)
            except UnsupportedSyncTypeError as e:
                await handle_non_retryable_error(
                    job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, str(e), logger, e
                )

            source_inputs = SourceInputs(
                schema_name=schema.name,
                sync_type=resolved_sync_type,
                schema_id=str(schema.id),
                source_id=str(inputs.source_id),
                team_id=inputs.team_id,
                should_use_incremental_field=schema.should_use_incremental_field,
                incremental_field=schema.incremental_field if schema.should_use_incremental_field else None,
                incremental_field_type=schema.incremental_field_type if schema.should_use_incremental_field else None,
                db_incremental_field_last_value=processed_incremental_last_value
                if schema.should_use_incremental_field
                else None,
                db_incremental_field_earliest_value=processed_incremental_earliest_value
                if schema.should_use_incremental_field
                else None,
                db_incremental_field_last_value_before_lookback=incremental_last_value_before_lookback,
                history_start=history_start,
                last_synced_at=schema.last_synced_at if use_stored_cursors else None,
                schema_has_ever_synced=schema.last_synced_at is not None
                or await _has_completed_schema_job(inputs.schema_id, inputs.team_id),
                logger=logger,
                job_id=inputs.run_id,
                reset_pipeline=reset_pipeline,
                enabled_columns=schema.enabled_columns,
                row_filters=row_filters,
                primary_keys=schema.primary_key_columns,
                verified_primary_keys=schema.verified_primary_keys,
                schema_metadata=schema.schema_metadata,
                s3_folder_name=schema.resolved_s3_folder_name,
                # A schema-level override (user-managed) wins over the source pin.
                api_version=new_source.resolve_api_version(schema.api_version or model.pipeline.api_version),
                fanout_warehouse_reuse=fanout_warehouse_reuse,
                activity_attempt=current_import_attempt(),
                worker_deaths=await asyncio.to_thread(count_worker_deaths, inputs, logger),
                source_cursor=source_cursor_manager,
            )

            try:
                pipeline_job_inputs = await SourceInputsStore.aload(model.pipeline)
            except UnreadableSourceInputsError as e:
                # `job_inputs` that do not decode, or a stripped source whose credentials row is lost
                # (`SourceCredentialsMissingError`), fail the same way on every attempt. Any other error, such as
                # a database timeout while reading the credentials row, propagates so the activity retries.
                await handle_non_retryable_error(
                    job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, str(e), logger, e
                )
            try:
                config = new_source.parse_config(pipeline_job_inputs)
            except CredentialsServiceFailure as e:
                # A source whose config carries a PostHog-owned credential resolves it here, so a
                # failure at this point is ours and not a corrupt `job_inputs`. Route it through the
                # shared policy: the branch below would read it as an unparseable config and disable
                # the customer's schema over a rotation they can't see and didn't cause.
                await _handle_import_error(job_inputs, logger, e)
            except Exception as e:
                # A stored config that can't be parsed (corrupt or double-encoded `job_inputs`)
                # fails identically on every attempt — there is nothing to retry. Treat it as
                # non-retryable so the job gives up cleanly instead of crash-looping and spamming
                # error tracking. Mirrors the skip in `sync_new_schemas_activity`.
                await handle_non_retryable_error(
                    job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, str(e), logger, e
                )

            # Probing before source setup is what makes the fast return cheap: everything past
            # this point (connections, metadata queries, the delta log read) is spent whether or
            # not the sync has anything to move. The probe reads the same `source_inputs` the
            # extraction below would, so watermark processing and row filters cannot drift.
            # `reset_pipeline` is re-checked here because a reset asked for through the workflow
            # input never reaches `sync_type_config`, which is all eligibility can see.
            # A continuing attempt probes after its resume value. A negative answer there says nothing
            # about the rows the earlier attempts queued, and a fast return would leave their
            # watermark without a final batch to promote it.
            if inputs.fast_return_eligible and not reset_pipeline and resumed_incremental_value is None:
                if not await _probe_found_new_data(new_source, config, source_inputs, logger):
                    # The run checked the source, so the schema must not read as stale. Mirrors
                    # `update_last_synced_at` on the extracting path (which also stamps
                    # `last_full_run_at`; a fast return deliberately does not).
                    await database_sync_to_async_pool(
                        ExternalDataSchema.objects.filter(id=schema.id, team_id=inputs.team_id).update
                    )(
                        last_synced_at=model.created_at,
                        last_checked_at=model.created_at,
                        updated_at=dt.datetime.now(dt.UTC),
                    )
                    return PipelineResult(
                        should_trigger_cdp_producer=False,
                        skip_post_import_activities=True,
                        fast_returned=True,
                    )

            resumable_source_manager: ResumableSourceManager | None = None
            continued_workflow_run_id: str | None = None
            continued_job_ids: tuple[str, ...] = ()
            try:
                # Some source setup functions bridge back to async code. Keep their outer blocking
                # call off the shared default executor so that nested work cannot deadlock behind it.
                executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="warehouse-source-setup")
                try:
                    if isinstance(new_source, ResumableSource):
                        resumable_source_manager = new_source.get_resumable_source_manager(source_inputs)
                        reads_from_start = await database_sync_to_async_pool(_publishes_staged_full_refresh)(
                            model, resolved_sync_type, inputs.team_id
                        )
                        if reads_from_start:
                            await database_sync_to_async_pool(resumable_source_manager.clear_job_state)()
                            await logger.ainfo(
                                "Reading the source from the start: an external destination publishes this full refresh from one attempt"
                            )
                        jobs_to_continue = (
                            await _jobs_to_continue(model, schema)
                            if use_stored_cursors and not reads_from_start
                            else []
                        )
                        if jobs_to_continue:
                            finished_job_ids = await asyncio.to_thread(
                                BatchQueue.get_jobs_with_final_batch_sync,
                                settings.WAREHOUSE_SOURCES_DATABASE_URL,
                                team_id=schema.team_id,
                                schema_id=str(schema.id),
                                job_ids=[str(previous.id) for previous in jobs_to_continue],
                            )
                            jobs_to_continue = _jobs_before_a_finished_extraction(jobs_to_continue, finished_job_ids)
                        if jobs_to_continue:
                            # The copy runs only while this job has no state of its own, so a later
                            # execution never brings back a namespace this job already cleared.
                            continued = await database_sync_to_async_pool(_continue_newest_cursor)(
                                resumable_source_manager, jobs_to_continue
                            )
                            continued_workflow_run_id = (continued or jobs_to_continue[0]).workflow_run_id
                            continued_job_ids = tuple(str(previous.id) for previous in jobs_to_continue)
                            if continued is not None:
                                await _carry_billable_usage(model, continued)
                                await logger.ainfo(
                                    "Continuing the resumable cursor of the previous job, which stopped before it finished",
                                    previous_job_id=str(continued.id),
                                    continued_job_count=len(jobs_to_continue),
                                )
                        source_response = await database_sync_to_async_pool(
                            new_source.source_for_pipeline, executor=executor
                        )(config, resumable_source_manager, source_inputs)
                    elif isinstance(new_source, SimpleSource):
                        source_response = await database_sync_to_async_pool(
                            new_source.source_for_pipeline, executor=executor
                        )(config, source_inputs)
                    else:
                        raise TypeError(
                            f"{new_source.__class__.__name__} does not implement either SimpleSource or ResumableSource"
                        )
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
            except SourceExtractionNotImplementedError as e:
                # Web refuses to create a source whose implementation it does not have, so the
                # stub is only reachable while this worker still runs the build from before the
                # source shipped. Temporal's retry picks up a caught-up worker, so keep retrying
                # and keep a rollout window out of error tracking.
                await logger.awarning(
                    "Source extraction is not implemented in this build, leaving retry to Temporal",
                    source_type=source_type,
                )
                raise NonReportableError(SOURCE_ROLLOUT_IN_PROGRESS_MESSAGE) from e
            except Exception as e:
                # Some sources connect to the remote during setup rather than lazily during
                # the run — e.g. for a `mongodb+srv://` URI pymongo resolves the SRV DNS
                # record inside the MongoClient constructor. A non-retryable error raised
                # here (deleted/misconfigured cluster hostname, revoked credentials) would
                # otherwise bypass the guard in `_run` and be retried up to the activity's
                # maximum on every scheduled sync. Route it through the same policy.
                await _handle_import_error(
                    job_inputs,
                    logger,
                    e,
                    resumable_source_manager=resumable_source_manager,
                    on_resumable_retry_budget=inputs.on_resumable_retry_budget,
                )

            try:
                await database_sync_to_async_pool(attach_history_lanes)(
                    schema, source_response, destination_ids=list(model.destination_ids or [])
                )
            except IncrementalHistoryUnavailableError as e:
                await _handle_import_error(job_inputs, logger, e)

            return await _run(
                job_inputs=job_inputs,
                source_response=source_response,
                logger=logger,
                reset_pipeline=reset_pipeline,
                shutdown_monitor=shutdown_monitor,
                resumable_source_manager=resumable_source_manager,
                source_cursor_manager=source_cursor_manager,
                incremental_checkpoints_allowed=incremental_checkpoints_allowed,
                on_resumable_retry_budget=inputs.on_resumable_retry_budget,
                resumed_incremental_run_uuid=resumed_incremental_run_uuid,
                resumed_incremental_value=resumed_incremental_value,
                preemption=preemption,
                kept_rows_synced=kept_rows_synced,
                continued_workflow_run_id=continued_workflow_run_id,
                continued_job_ids=continued_job_ids,
                ride_out=ride_out,
                progress=progress,
                shutdown_grace_seconds=shutdown_grace_seconds,
            )
        else:
            raise ValueError(f"Source type {model.pipeline.source_type} not supported")


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class ImportJobModels:
    job: ExternalDataJob
    schema: ExternalDataSchema
    source: ExternalDataSource
    table: DataWarehouseTable | None
    # The run's destinations minus the PostHog warehouse. Resolved here because this is the
    # run's one async-safe ORM fetch: the pipeline is built inside an async activity, where
    # the same query raises `SynchronousOnlyOperation`.
    external_destination_ids: list[str] = dataclasses.field(default_factory=list)


@database_sync_to_async_pool
def _get_models(
    job_id: str,
) -> ImportJobModels:
    # `schema__source` is prefetched so `job.folder_path()` (via `schema.source.source_type`, called
    # repeatedly through the run by `DeltaTableRef._get_delta_table_uri`) never triggers a lazy
    # relation load later on a pooled connection the transaction pooler may have dropped mid-sync,
    # which raises a transient `OperationalError`/DNS failure.
    job = ExternalDataJob.objects.select_related("schema", "schema__table", "schema__source").get(id=job_id)
    schema: ExternalDataSchema | None = job.schema
    source: ExternalDataSource | None = job.pipeline
    if schema is None:
        raise Exception("No schema attached to job")
    if source is None:
        raise Exception("No source attached to job")

    # The pipeline reads `schema.table` to decide if this run is a first sync, so an orphan is linked first.
    table: DataWarehouseTable | None = relink_orphan_table(schema, source, LOGGER.bind(team_id=job.team_id))
    return ImportJobModels(
        job=job,
        schema=schema,
        source=source,
        table=table,
        external_destination_ids=external_destination_ids_for(job.team_id, list(job.destination_ids or [])),
    )


# What a customer reads when a PostHog-managed credential is unavailable. Deliberately says
# nothing about which credential: the name is ours (`HUBSPOT_APP_CLIENT_SECRET`), it means nothing
# to them, and naming it invites them to go looking for a setting they do not have. The full
# detail goes to the logs and, when a person needs to act, to error tracking.
INTEGRATION_CREDENTIAL_UNAVAILABLE_MESSAGE = (
    "A PostHog-managed credential for this source is temporarily unavailable. This sync will "
    "retry automatically — no action is needed on your side."
)


# What a customer reads while a newly shipped source is still rolling out across the workers.
SOURCE_ROLLOUT_IN_PROGRESS_MESSAGE = (
    "Support for this source is still rolling out. This sync will retry automatically, and no "
    "action is needed on your side."
)


# What a customer reads when a lookup against PostHog's own app DB fails. It deliberately repeats
# none of the driver wording: the workflow hands whatever message escapes an activity to the
# finalization activity, which substring-matches it against every source's non-retryable patterns,
# and the Postgres map carries the same "in a read-only transaction" and "server login has been
# failing" strings our own pooler and failovers produce. A raw message there disables a working
# sync and tells the customer to go fix their database. The raw text stays in the logs.
POSTHOG_DATABASE_UNAVAILABLE_MESSAGE = (
    "This sync stopped because of a temporary problem on PostHog's side. Your source is fine, "
    "and the sync will run again automatically."
)


def _log_worker_shutdown_during_import(logger: FilteringBoundLogger) -> None:
    # One line per import still running when the shutdown grace after SIGTERM ended. A matching
    # hand-off line from _handle_import_error means the import moved to another pod; without one,
    # the import held this pod until it finished or the graceful shutdown timeout ran out.
    info = activity.info()
    logger.info(
        "Worker shutdown detected while import is running",
        attempt=current_import_attempt(),
        attempt_elapsed_seconds=round((dt.datetime.now(dt.UTC) - info.started_time).total_seconds()),
    )


def _spent_resumable_cap_without_resuming(
    resumable_source_manager: ResumableSourceManager | None,
    on_resumable_retry_budget: bool,
) -> bool:
    """Whether this run has used its progressless share of the resumable cap.

    The resumable cap is large because each attempt continues where the last stopped. An attempt
    that never checkpointed restarts from row 0 instead, so a run that has committed nothing by
    now would re-read the same rows for every attempt that is left.

    False on any error reading the checkpoint, because keeping the attempts is the safe answer.
    """
    if not on_resumable_retry_budget or resumable_source_manager is None:
        return False
    if current_import_attempt() <= PROGRESSLESS_RESUMABLE_ATTEMPTS:
        return False
    try:
        return not resumable_source_manager.can_resume()
    except Exception:
        return False


async def _handle_import_error(
    job_inputs: PipelineInputs,
    logger: FilteringBoundLogger,
    error: Exception,
    resumable_source_manager: ResumableSourceManager | None = None,
    on_resumable_retry_budget: bool = False,
) -> NoReturn:
    """Route an import error through the source's non-retryable error policy.

    Errors the source classifies as non-retryable (bad credentials, a deleted or
    misconfigured remote — e.g. a MongoDB ``mongodb+srv://`` hostname whose DNS record no
    longer resolves) are handed to ``handle_non_retryable_error``, which stops the job after
    a few attempts instead of retrying up to the activity's maximum.

    Errors the source classifies as retryable (rate limits, transient 5xx) reach us only after
    the source's own retries are exhausted. Temporal retries the whole activity and the error is
    transient and self-recovering, so we log at ``warning`` rather than ``exception`` and re-raise
    as ``NonReportableError`` — log level alone doesn't stop the activity interceptor
    (``posthog/temporal/common/posthog_client.py``) from reporting whatever exception type escapes
    the activity; only that marker type does. ``RESTClientRetryableError`` gets the same treatment
    by type, since it's already a ``NonReportableError`` subclass and every REST-based source hits
    that condition already. A transient object-store hiccup talking to our own data-warehouse
    bucket is re-raised as ``NonReportableError`` the same way, as is a Django
    ``OperationalError``/``InterfaceError`` (a connection-pool blip against our own app DB) and a
    ``redis.exceptions.ConnectionError``/``TimeoutError`` (a blip against our own DATA_WAREHOUSE_REDIS).

    Everything else is logged as an exception and re-raised so Temporal retries it as usual.
    """
    if isinstance(error, WorkerShuttingDownError):
        # An expected hand-off, not a failure. Another worker continues the import: the workflow runs
        # the activity again when hand-offs are free, and Temporal retries it otherwise.
        if activity.in_activity():
            get_worker_shutdown_handoff_metric(str(job_inputs.job_type)).add(1)
        await logger.ainfo("Handing the import off to another worker because this worker is shutting down")
        raise error

    source_cls = SourceRegistry.get_source(job_inputs.job_type)
    error_msg = str(error)

    # The schema this activity is running for can be deleted (or soft-deleted) between the job
    # being created and this activity's mid-run re-fetch of it — every retry re-reads the same
    # gone row, so it never turns into data regardless of source. Classify it here by type rather
    # than depending on each source listing the message in get_non_retryable_errors.
    if isinstance(error, ExternalDataSchema.DoesNotExist):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # The schema's settings or the source's shape rule out its history table, or the table that holds the only
    # copy of its data is corrupt, so a retry fails the same way.
    if isinstance(error, IncrementalHistoryUnavailableError | KeptTableCorruptError):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # The shared REST engine raises RESTClientNonRetryableError only for responses retrying can
    # never turn into data (a non-JSON body on an otherwise-successful response). Honor that
    # contract by type so every REST-based source stops immediately, rather than depending on each
    # source listing the message in get_non_retryable_errors.
    if isinstance(error, RESTClientNonRetryableError):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # The shared REST engine compiles data_selector/cursor_path/next_url_path/resolve-param fields
    # as JSONPath at sync time (jsonpath_utils.compile_path), not at manifest-validation time. A
    # malformed path is a fixed string, so parsing it fails identically on every retry regardless
    # of source — classify it here by type (message text varies across jsonpath_ng's several parse-
    # and lex-error shapes, so it can't be matched via get_non_retryable_errors).
    if isinstance(error, JSONPathError):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # Every credential the credentials service holds is PostHog's own — the OAuth app secrets and
    # API keys we own, not anything the customer configured. So none of its failure states are
    # theirs to fix, and none are permanent: a key in recovery is re-provisioned, a missing key is
    # added, an unreachable service comes back. Retry, and if the budget runs out let the run fail
    # and the next scheduled sync pick it up.
    #
    # What must not happen is `handle_non_retryable_error`, which disables the schema and makes a
    # customer re-enable a sync they never broke. That is the whole reason this is classified here
    # by type rather than left to fall through: one credential going into recovery would otherwise
    # disable every sync of that source type, across every customer, until each was re-enabled by
    # hand — turning a reversible platform action into a wide manual recovery.
    #
    # Checked before the bare-404 rule below on purpose. That rule reads a 404 as "the customer's
    # endpoint is gone", and a misrouted CREDENTIALS_SERVICE_URL answers 404 as well; the client
    # wraps its transport failures so the two can't be confused, and this ordering keeps that true
    # even if something later leaks a raw HTTPError.
    if isinstance(error, CredentialsServiceFailure):
        if error.reportable:
            # A gap only PostHog can close (a key never added for this environment, a
            # half-configured deployment). Capture explicitly rather than letting it escape raw:
            # the message the customer ends up reading must not carry an internal credential name,
            # and error tracking still needs the real exception to group and route it.
            capture_exception(error)
            await logger.aexception(error_msg)
        else:
            await logger.awarning(error_msg)
        await logger.adebug("Credentials service credential unavailable - re-raising for Temporal retry")
        raise NonReportableError(INTEGRATION_CREDENTIAL_UNAVAILABLE_MESSAGE) from error

    # A 404 from the shared REST engine's fallback `raise_for_status()` path means the configured
    # endpoint/resource doesn't exist — every retry replays the identical request against the same
    # dead URL. Unlike 401 (a token needing refresh, which the REST engine's own retry re-mints) or
    # 429/5xx (already RESTClientRetryableError), there's no self-recovering path for a 404, so
    # classify it here rather than depending on each REST-based source listing it.
    if isinstance(error, HTTPError) and error.response is not None and error.response.status_code == 404:
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # Raised in shared pipeline code when incoming data can't be cast into the stored (narrower)
    # Delta column type. delta-rs can't change a column's type in place, so this fails identically
    # on every retry regardless of source — classify it non-retryable by type here rather than
    # relying on each source listing the message in get_non_retryable_errors.
    if isinstance(error, SchemaColumnTypeChangedException):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # An OAuth `Integration.access_token`/`refresh_token` that still looks like Fernet ciphertext
    # (a lost/rotated encryption key, a corrupted row) fails identically on every retry — the
    # third-party API sees the same garbage credential every time. Classify by type here, shared
    # across every OAuth-based source, rather than depending on each source's
    # get_non_retryable_errors to recognise this message.
    if isinstance(error, UndecryptedIntegrationSecretError):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # RESTClientRetryableError only escapes the shared REST engine's own tenacity retry loop once
    # that budget (rate limits, transient 5xx, connection resets/timeouts) is exhausted — the same
    # "reaches us only after internal retries exhaust" contract as get_retryable_errors below.
    # Honor it by type so every REST-based source gets this benign, self-recovering failure logged
    # as a warning, rather than depending on each source separately listing "HTTP 429"/"HTTP 5xx"
    # in get_retryable_errors.
    # `RetryableHTTPError` is the same contract for a bespoke client on `vendor_retry`.
    if isinstance(error, RESTClientRetryableError | RetryableHTTPError):
        await logger.awarning(error_msg)
        await logger.adebug("REST client exhausted its retries - re-raising for Temporal retry")
        if error.retry_after:
            # Defer the next Temporal attempt past the server's window instead of holding a worker in it.
            raise NonReportableApplicationError(
                error_msg,
                type=type(error).__name__,
                # Clamp the float first: timedelta raises OverflowError for inf or huge header values.
                next_retry_delay=dt.timedelta(seconds=min(error.retry_after, MAX_SERVER_RETRY_DELAY.total_seconds())),
            ) from error
        raise error

    # The web pods and the data-import workers deploy separately, so a table that ships in one
    # release is selectable in the schema picker about an hour before every worker can resolve it.
    # The next attempt lands on a rolled-out worker and the sync recovers on its own, so this must
    # not disable the schema or report as a bug. Classified by type here because the condition is
    # the deploy skew rather than any one source.
    if isinstance(error, UnknownResourceError):
        await logger.awarning(error_msg)
        await logger.adebug("Resource unknown to this worker - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # The host policy's own lookup answered "try again" rather than a verdict on the host, so the
    # source is fine and a fresh attempt recovers. Classify it by type: every SQL source reaches
    # this through the shared tunnel layer, and the message carries the host, so no source could
    # list it in get_retryable_errors.
    if isinstance(error, TemporaryHostResolutionError):
        await logger.awarning(error_msg)
        await logger.adebug("Temporary host resolution failure - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # The SSH server closed new connections because too many arrived at once. Every schema of a source
    # opens its own session, so the server refuses some of them while it serves the others. A later
    # attempt gets through, so this must not disable the schema or report as a bug.
    if isinstance(error, SSHGatewayClosedBeforeBannerError):
        await logger.awarning(error_msg)
        await logger.adebug("SSH server closed the connection before the handshake - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # PostHog's own egress proxy throttled or refused the connection, whichever source was talking.
    # The next attempt recovers and there is nothing on the customer's side to fix, so classify it
    # here rather than in each source's get_retryable_errors. The original text carries through so
    # `external_data_job.Transient_Error_Messages` still rewrites it for the customer.
    if is_transient_egress_proxy_error(error_msg):
        await logger.awarning(error_msg)
        await logger.adebug("Transient egress-proxy error - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # A transient S3/object-store hiccup talking to our own data-warehouse bucket (IMDS/STS
    # blip, SlowDown throttling) that surfaced during this run — e.g. resetting or opening the
    # Delta table. Not a PostHog defect and not a customer credential problem (see
    # TRANSIENT_OBJECT_STORE_ERRORS), and retrying resolves it, so it shouldn't page anyone.
    # The text check also catches our bucket's error after another exception type wrapped it, so
    # the source's own patterns below never read its 403 body as a customer access denial.
    if is_transient_object_store_error(error) or is_warehouse_bucket_error(error_msg):
        await logger.awarning(error_msg)
        await logger.adebug("Transient object-store error - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # The same concurrent-maintenance/reset race `is_transient_delta_maintenance_error` already
    # covers for the writer's own table (a full-refresh purging `_delta_log` out from under a
    # still-running maintenance pass) can just as well hit a *parent* table a warehouse-parent
    # fan-out reader (sources/common/rest_source/warehouse_parent.py) opened at a pinned version:
    # the parent resyncs and resets its table between the pin and the read. Same self-healing
    # race, different table role, so classify it the same way here rather than letting it escape raw.
    if is_transient_delta_maintenance_error(error):
        await logger.awarning(error_msg)
        await logger.adebug("Transient Delta maintenance/reset race - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # execute_with_conflict_retry (ops.py) already refreshes the table handle and retries this exact
    # race a bounded number of times - sustained contention (most commonly a heartbeat-timed-out
    # zombie attempt still committing against the same table during a rolling deploy, see
    # batch_consumer.py's MAX_INTERRUPTIONS comment) can still exhaust that budget. The race is
    # self-healing on the next attempt, same as the maintenance-path race above, so it must not be
    # captured as a bug either.
    if is_invalid_version_race(error):
        await logger.awarning(error_msg)
        await logger.adebug("Delta commit-conflict race exhausted its internal retries - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # DATA_WAREHOUSE_REDIS backs resumable-source checkpoints, row tracking, and sync locks — it's
    # PostHog's own instance, never anything a customer's source touches. A connectivity blip there
    # (unreachable, refusing connections while restarting) clears on its own once the instance is
    # reachable again, so it shouldn't disable the schema or page anyone. Narrowed to
    # Connection/TimeoutError rather than the broader RedisError so a real command-level defect
    # (ResponseError) still reaches error tracking.
    if isinstance(error, redis_exceptions.ConnectionError | redis_exceptions.TimeoutError):
        await logger.awarning(error_msg)
        await logger.adebug("Transient data-warehouse Redis error - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # A Django OperationalError/InterfaceError/InternalError here comes from a lookup against
    # PostHog's own app DB (e.g. resolving a team or CustomPropertySource for the person-property
    # staging hook) — every source that talks to a customer's own database (Postgres, MySQL,
    # Redshift) does so over a raw driver connection, never Django's ORM, so these exception types
    # can only mean a transient blip on our side, not a customer data or config problem. The blip is
    # a connection-pool one for OperationalError/InterfaceError (e.g. a PgBouncer query_wait_timeout
    # under load) and a failover for InternalError: a pooled connection that outlived a primary
    # switchover now points at a demoted standby, so our writes come back as psycopg's
    # ReadOnlySqlTransaction. InternalError alone is too broad for that — it also covers corrupted
    # data/indexes and failed-transaction states, which are deterministic defects that must stay
    # reportable — so it is matched through the shared read-only predicate. Same classification already used
    # for app-DB blips in delta_table_ref.is_transient_maintenance_error. PostHogInternalDatabaseError
    # is the same condition already reclassified by shared pipeline code (e.g. cdp_producer's
    # should_run check) specifically so it wouldn't be mistaken for a customer-side failure here —
    # honor that by type.
    if isinstance(
        error, OperationalError | InterfaceError | PostHogInternalDatabaseError
    ) or is_stale_connection_read_only_error(error):
        await logger.awarning(error_msg)
        await logger.adebug("Transient app-DB error - re-raising for Temporal retry")
        raise NonReportableError(POSTHOG_DATABASE_UNAVAILABLE_MESSAGE) from error

    # Cross-source non-retryable errors (missing primary key on an incremental table, bad SSH tunnel
    # auth, a widened column type) are raised from shared pipeline code, not any one source. The
    # finalization activity already consults this shared dict; this in-activity handler decides whether
    # to re-raise for a full retry, so without it a shared config error retries the activity's whole
    # budget and reports on every attempt. Merge it in — source-specific entries win on overlap.
    from products.warehouse_sources.backend.temporal.data_imports.external_data_job import (  # noqa: PLC0415 — deferred to break the external_data_job -> import_data_sync import cycle
        Any_Source_Errors,
    )

    non_retryable_errors = {**Any_Source_Errors, **source_cls.get_non_retryable_errors()}
    if error_message_matches(error_msg, non_retryable_errors):
        await handle_non_retryable_error(
            job_inputs.team_id, str(job_inputs.source_id), job_inputs.run_id, error_msg, logger, error
        )

    # A 429, a 5xx, or a connection failure at the customer's own OAuth2 token endpoint, raised
    # while minting the token before the sync starts. The next attempt mints again, so it must not
    # report as a bug. Checked after the non-retryable match above, so a permanent token error
    # (which carries OAUTH2_PERMANENT_ERROR_MARKER) still stops the sync.
    if isinstance(error, OAuth2AuthRequestError) and not error.is_permanent:
        await logger.awarning(error_msg)
        await logger.adebug("Transient OAuth2 token endpoint error - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    # Below the classified branches, which are PostHog-side or vendor-side blips that another
    # attempt does clear. Raised `from error` so the finalizer still classifies the real failure
    # and the customer still reads its message rather than this decision.
    if _spent_resumable_cap_without_resuming(resumable_source_manager, on_resumable_retry_budget):
        await logger.awarning(error_msg)
        await logger.ainfo(
            "No attempt of this run has anything to resume from, so it stops retrying",
            attempt=current_import_attempt(),
        )
        if activity.in_activity():
            get_progressless_stand_down_metric(str(job_inputs.job_type)).add(1)
        raise NonRetryableException() from error

    retryable_errors = source_cls.get_retryable_errors()
    if error_message_matches(error_msg, retryable_errors):
        await logger.awarning(error_msg)
        await logger.adebug("Source-classified retryable error - re-raising for Temporal retry")
        raise NonReportableError(error_msg) from error

    await logger.aexception(error_msg)
    await logger.adebug("Error encountered during import_data_activity - re-raising")
    raise error


async def _run(
    job_inputs: PipelineInputs,
    source_response: SourceResponse,
    logger: FilteringBoundLogger,
    reset_pipeline: bool,
    shutdown_monitor: ShutdownMonitor,
    resumable_source_manager: ResumableSourceManager | None,
    source_cursor_manager: SourceCursorManager[Any] | None = None,
    incremental_checkpoints_allowed: bool = False,
    resumed_incremental_run_uuid: str | None = None,
    resumed_incremental_value: Any = None,
    preemption: PreemptionConfig | None = None,
    on_resumable_retry_budget: bool = False,
    kept_rows_synced: int | None = None,
    continued_workflow_run_id: str | None = None,
    continued_job_ids: tuple[str, ...] = (),
    ride_out: RideOutConfig | None = None,
    progress: DurableProgress | None = None,
    shutdown_grace_seconds: float = 0.0,
) -> PipelineResult:
    try:
        reset_pipeline = (
            reset_pipeline or source_response.destination_reset_required
        ) and not source_response.reset_handed_over
        models = await _get_models(job_inputs.run_id)

        pipeline = v3_pipeline_class(source_response)(
            source_response,
            logger,
            job_inputs.run_id,
            reset_pipeline,
            shutdown_monitor,
            resumable_source_manager,
            models=models,
            source_cursor_manager=source_cursor_manager,
            incremental_checkpoints_allowed=incremental_checkpoints_allowed,
            resumed_incremental_run_uuid=resumed_incremental_run_uuid,
            resumed_incremental_value=resumed_incremental_value,
            preemption=preemption,
            kept_rows_synced=kept_rows_synced,
            continued_workflow_run_id=continued_workflow_run_id,
            continued_job_ids=continued_job_ids,
            ride_out=ride_out,
            progress=progress,
            shutdown_grace_seconds=shutdown_grace_seconds,
        )

        result = await pipeline.run()
        del pipeline
        await logger.adebug("Finished running pipeline")
        return result
    except Exception as e:
        await _handle_import_error(
            job_inputs,
            logger,
            e,
            resumable_source_manager=resumable_source_manager,
            on_resumable_retry_budget=on_resumable_retry_budget,
        )
