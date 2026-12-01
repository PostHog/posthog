import uuid
import typing
import datetime as dt
import dataclasses
from typing import Any

from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.db.models import Max
from django.utils import timezone

import redis
from structlog.contextvars import bind_contextvars
from temporalio import activity

from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.logger import get_logger

from products.data_warehouse.backend.facade.api import delete_external_data_schedule
from products.warehouse_sources.backend.models.column_annotation import WarehouseColumnAnnotation
from products.warehouse_sources.backend.models.column_statistics import WarehouseColumnStatistics
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    mark_schema_running_unless_halted,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.sink_runs import create_sink_runs
from products.warehouse_sources.backend.temporal.data_imports.destinations.enablement import (
    NoActiveDestinationsError,
    destination_ids_for_run,
    is_multi_destination_enabled,
    is_sinks_enabled,
)
from products.warehouse_sources.backend.temporal.data_imports.external_product_hooks import (
    data_quality_checks_needed_for,
    emit_signals_enabled_for,
    person_property_sync_enabled_for,
    schema_binding,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry import (
    retry_on_operational_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
    repartition_activity_has_work,
    repartition_import_hold_reason,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    get_v3_pipeline_lock_holder,
)
from products.warehouse_sources.backend.temporal.data_imports.util import (
    NonRetryableException,
    retry_internal_db_operation,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.check_billing_limits import (
    billing_limit_reached,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

LOGGER = get_logger(__name__)


class SourceOrSchemaDeletedError(NonReportableError):
    """The source or schema was deleted while its sync schedule was still live.

    Deletion cancels the schedule, but a run Temporal already started keeps going, so this
    activity can find the rows gone. The run must still fail, because there is no schema left
    to create a job for. It is not a defect either, so subclassing ``NonReportableError`` keeps
    the race out of error tracking instead of opening an issue per orphaned run.

    Also raised when the deletion happens in the narrower window between the existence check
    above and the job insert (e.g. a team torn down mid-run cascades the source/schema away),
    which surfaces as an ``IntegrityError`` on the FK to the now-gone row instead.
    """


class V3PipelineLockLostError(NonReportableError):
    """Another run's lock takeover (see acquire_v3_lock.py) reassigned the v3 pipeline lock
    away from this run before it reached job creation. The takeover path only steals from a
    holder whose Temporal workflow already looks terminal, so a resumed run landing here is
    the mechanism working as designed, not a defect — subclassing ``NonReportableError`` keeps
    it out of error tracking, matching ``SourceOrSchemaDeletedError`` above.
    """


class JobCreationTimedOutError(NonReportableError):
    """The workflow stopped waiting for this activity before it created the job row.

    The activity is a sync function. Temporal times it out on the server and the worker does not
    stop its thread, so a late start still runs to the end. The workflow has already finalized
    the run by then, so a row created now would stay Running with no run to close it.
    """


JOB_CREATION_TIMED_OUT_MESSAGE = (
    "This run did not start in time, so it was closed. The next scheduled run syncs the data."
)


def _start_to_close_deadline_passed() -> bool:
    info = activity.info()
    if info.start_to_close_timeout is None:
        return False
    return dt.datetime.now(dt.UTC) >= info.started_time + info.start_to_close_timeout


class V2PipelineRemovedError(NonReportableError):
    """A workflow history recorded before every run moved to V3 asked for a V2 job.

    Only a replay of such a history can send ``is_v3=False``. The V2 pipeline no longer exists,
    so the run fails before it creates a job and the next scheduled run starts on V3.
    """


def _statistics_stale(team_id: int, table: DataWarehouseTable | None, *, wrote_rows: bool | None = None) -> bool:
    """Whether column statistics need recomputing: no stats yet, or the freshest column row is older
    than the minimum recompute interval. Mirrors compute_table_statistics' own skip check so we don't
    spawn a child that would immediately no-op on every sync.

    The post-import gate also says whether its sync wrote rows. For a sync that wrote nothing, the
    child then starts only when the activity could recompute: a column has no row, the oldest row is
    past the maximum interval, or no unchanged-version check ran in the last minimum interval. A sync
    that writes after such a check starts the child itself.
    """
    if table is None:
        # First-ever sync — the table is created during it, so let the (post-sync) profiling run once.
        return True
    # Lazy: compute_table_statistics drags deltalake/pyarrow; keep it off this activity's import path.
    from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.compute_table_statistics import (  # noqa: PLC0415
        MAX_RECOMPUTE_INTERVAL,
        MIN_RECOMPUTE_INTERVAL,
        _all_columns_have_stats,
        _most_recent_computed_at,
    )

    latest = (
        WarehouseColumnStatistics.objects.for_team(team_id)
        .filter(table_id=table.id)
        .aggregate(latest=Max("computed_at"))["latest"]
    )
    if latest is None:
        return True
    now = timezone.now()
    if now - latest < MIN_RECOMPUTE_INTERVAL:
        return False
    if wrote_rows is not False:
        return True
    # The activity skips an unchanged version only when every current column has a row, and it times
    # the maximum interval from the oldest of them, so a partly written run still has work.
    existing = {
        stat.column_name: stat for stat in WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table.id)
    }
    columns = table.columns or {}
    oldest = _most_recent_computed_at(existing, columns)
    if oldest is None or not _all_columns_have_stats(existing, columns) or now - oldest >= MAX_RECOMPUTE_INTERVAL:
        return True
    checked = [stamp for name in columns if (stamp := existing[name].checked_at) is not None]
    return not checked or now - max(checked) >= MIN_RECOMPUTE_INTERVAL


def _enrichment_pending(team_id: int, table: DataWarehouseTable | None, schema: ExternalDataSchema) -> bool:
    """Whether semantic enrichment has work to do: any column without an annotation, or a missing
    table-level description. Mirrors enrich_table_semantics' skip check. Computed from pre-sync state,
    so columns added by this sync are picked up on the next one (matching the activity's re-sync
    behaviour) rather than re-running enrichment on every sync."""
    if table is None:
        # First-ever sync — nothing is annotated yet, so there is work to do.
        return True
    # Lazy: enrich_table_semantics pulls in the LLM client; keep it off this activity's import path.
    from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.enrich_table_semantics import (  # noqa: PLC0415
        enrichable_column_names,
    )

    # Annotations use the HogQL-renamed names, so raw names would leave a renamed column pending forever.
    columns = enrichable_column_names(table)
    if not columns:
        return False
    annotated = set(
        WarehouseColumnAnnotation.objects.for_team(team_id)
        .filter(table_id=table.id)
        .values_list("column_name", flat=True)
    )
    new_columns = columns - annotated
    # "" is the table-level annotation; absent description on both schema and annotations means work.
    table_needs_description = not bool(schema.description) and "" not in annotated
    return bool(new_columns or table_needs_description)


def _verify_v3_lock_still_held(team_id: int, schema_id: uuid.UUID) -> None:
    """Fail fast if another run stole the v3 lock during this run's startup window,
    instead of double-writing the Delta table. Best-effort: skipped when Redis is down."""
    run_id = activity.info().workflow_run_id
    if not run_id:
        return
    holder = get_v3_pipeline_lock_holder(team_id, str(schema_id))
    if holder is None:
        return
    if holder != run_id:
        raise V3PipelineLockLostError("v3 pipeline lock lost to another run before job creation")


# `schema_metadata` is the source table's column list, not configuration. Copying it onto every
# job row would be most of the snapshot's storage cost.
_SNAPSHOT_EXCLUDED_CONFIG_KEYS = frozenset({"schema_metadata"})


def _build_schema_snapshot(schema: ExternalDataSchema) -> dict[str, Any]:
    """The schema as it was when this job started, for debugging a run after the fact.

    `post_import_job` reads `last_synced_at` back, and a CDC history lane's job adds
    `cdc_write_mode` for the jobs API. The rest is only ever read by a person: the schema audit log does not diff
    `sync_type_config`, so this is the one record of the cursor and reset flags a run ran with. A
    webhook-sync run that polls the API because no webhook is enabled adds `webhook_fallback`
    (see `WebhookSourceManager.record_webhook_fallback`), and keeps `sync_type` as it is.
    """
    sync_type_config = {
        key: value
        for key, value in (schema.sync_type_config or {}).items()
        if key not in _SNAPSHOT_EXCLUDED_CONFIG_KEYS
    }
    return {
        "name": schema.name,
        "sync_type": schema.sync_type,
        "sync_type_config": sync_type_config,
        "sync_frequency_interval": schema.sync_frequency_interval.total_seconds()
        if schema.sync_frequency_interval
        else None,
        "should_sync": schema.should_sync,
        "status": schema.status,
        "last_synced_at": schema.last_synced_at.isoformat() if schema.last_synced_at else None,
        "initial_sync_complete": schema.initial_sync_complete,
    }


def _create_sink_runs_without_failing(
    job: ExternalDataJob, schema: ExternalDataSchema, source_type: str, logger: Any
) -> None:
    """Record the run's sinks when the flag is on. A run left without them loads as it did before sinks."""
    try:
        # A CDC run resumes from the position the warehouse table reached, so another sink that
        # fails behind it would never get those changes again. Its single queue row delivers to
        # every destination before the warehouse write.
        if schema.is_cdc or not is_sinks_enabled(job.team_id, source_type):
            return
        create_sink_runs(
            job_id=str(job.id),
            team_id=job.team_id,
            schema_id=str(job.schema_id),
            destination_ids=list(job.destination_ids or []),
        )
    except Exception as e:
        logger.warning("Could not record the sinks of this run, it loads without them", exc_info=True)
        capture_exception(e)


@retry_on_operational_error
def _create_job(
    *,
    team_id: int,
    source_id: uuid.UUID,
    schema_id: uuid.UUID,
    pipeline_version: str,
    billable: bool,
    schema_snapshot: dict[str, Any],
    destination_ids: list[str] | None = None,
) -> ExternalDataJob:
    # A deadlock aborts the INSERT without creating a row, so retrying from scratch is safe. This
    # activity has no Temporal-level retry (see external_data_job.py), because a retry after job
    # creation succeeds would create a duplicate job — retrying just the INSERT avoids that.
    if _start_to_close_deadline_passed():
        raise JobCreationTimedOutError("The activity timed out before it created the job")
    return ExternalDataJob.objects.create(
        team_id=team_id,
        pipeline_id=source_id,
        schema_id=schema_id,
        status=ExternalDataJob.Status.RUNNING,
        rows_synced=0,
        workflow_id=activity.info().workflow_id,
        workflow_run_id=activity.info().workflow_run_id,
        pipeline_version=pipeline_version,
        billable=billable,
        schema_snapshot=schema_snapshot,
        destination_ids=destination_ids or [],
    )


# TODO: remove dependency


@dataclasses.dataclass(frozen=True)
class CreateExternalDataJobModelActivityInputs:
    team_id: int
    schema_id: uuid.UUID
    source_id: uuid.UUID
    billable: bool
    # Always True for new runs. Only a pre-patch workflow history can still send False.
    is_v3: bool = True
    # Admin resyncs and non-billable resumes start the workflow directly and must not become a full refresh.
    started_by_schedule: bool = False

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "schema_id": self.schema_id,
            "source_id": self.source_id,
            "billable": self.billable,
        }


FAST_RETURN_FULL_RUN_INTERVAL = dt.timedelta(hours=24)


def _fast_return_eligible(
    *,
    schema: ExternalDataSchema,
    team_id: int,
    enrichment_needed: bool,
    statistics_needed: bool,
) -> bool:
    """Whether this run may complete on a negative probe instead of extracting.

    Every condition here answers one of two questions: is the schema's own state simple enough
    that "no new source rows" means "nothing to do" (cursor-tracked, past its initial sync, no
    reset or repartition in flight), and does the pipeline owe this schema any repair work that
    only a full run performs? A repair loop that runs solely on the sync path — the managed-view
    sync, DuckLake copies, the person-property prefix sweep — would never run again on a schema
    that always fast-returns, so anything outstanding forces the full path, and
    FAST_RETURN_FULL_RUN_INTERVAL forces one anyway for whatever this list cannot see.
    """
    if not (schema.is_incremental or schema.is_append):
        return False
    # xmin and CDC keep their cursor outside `incremental_field_last_value`, and a webhook
    # schema's "source" is an S3 prefix rather than a queryable cursor.
    if schema.is_xmin or schema.is_cdc or schema.is_webhook:
        return False
    if not schema.initial_sync_complete or schema.incremental_field_last_value is None:
        return False
    if schema.reset_pipeline:
        return False
    # A lookback deliberately re-reads rows at or before the watermark, so "nothing past the
    # watermark" does not mean the sync would have written nothing.
    if schema.incremental_field_lookback_seconds:
        return False
    if (
        schema.repartition_pending is not None
        or schema.repartition_swap is not None
        or schema.delta_revive_required is not None
    ):
        return False
    if enrichment_needed or statistics_needed:
        return False
    if data_quality_checks_needed_for(team_id, schema.table_id):
        return False

    stamped = schema.last_full_run
    if stamped is None:
        return False
    return dt.datetime.now(dt.UTC) - stamped < FAST_RETURN_FULL_RUN_INTERVAL


@dataclasses.dataclass(frozen=True)
class CreateExternalDataJobModelActivityOutputs:
    job_id: str
    incremental_or_append: bool
    source_type: str
    schema_name: str
    # ISO timestamp of when the previous sync completed, used to detect new records
    last_synced_at: str | None = None
    emit_signals_enabled: bool = False
    # True when semantic enrichment is permitted (AI data processing approved). Kept on the payload for
    # in-flight workflows; the workflow branches on enrichment_needed.
    enrichment_enabled: bool = False
    # True when column-statistics profiling is permitted (feature flag on). No AI-data-processing consent
    # term: it reads only the Delta log and writes to our own DB — nothing leaves our infra.
    statistics_enabled: bool = False
    # True when enrichment is permitted AND there is actually work to do (unannotated columns or a missing
    # table description). The workflow gates the child on this so a steady-state sync — which re-fires
    # every few minutes — doesn't spawn a workflow + activity that just no-ops.
    enrichment_needed: bool = False
    # True when statistics are permitted AND stale (no row yet, or older than the recompute interval).
    statistics_needed: bool = False
    # True when the schema feeds at least one enabled person-target Customer analytics source, so the
    # workflow should start the person-property sync child. Gated up front to avoid a no-op child per sync.
    person_property_sync_enabled: bool = False
    # True when this run may complete without extracting if the source proves it has nothing new:
    # the schema tracks a cursor, is past its initial sync, and no repair work is outstanding.
    # Computed here because this activity already resolves the repair gates the decision needs.
    # Defaults False so a payload from a worker that predates the field takes the full path.
    fast_return_eligible: bool = False
    # The workflow hands this to the import, which resets only while the schema is still due. Nothing is
    # stored on the schema, so a run that stops before the wipe leaves no reset behind for later runs.
    scheduled_full_refresh: bool = False
    # True when the pre-extraction repartition activity has a rewrite, swap or on-disk measurement to
    # do. Defaults True so a payload from a worker that predates the field still schedules it.
    repartition_needed: bool = True
    # True when this activity already answered the billing-limit question, so the workflow reads
    # `hit_billing_limit` instead of scheduling the separate check. Defaults False so a payload
    # recorded before the field existed still replays the check activity it recorded.
    billing_limit_checked: bool = False
    hit_billing_limit: bool = False
    # True when the post-import source-templates activity has anything to create: only a Stripe
    # source's first completed sync does. Defaults True so a payload that predates the field still
    # schedules the activity its history recorded.
    source_templates_needed: bool = True
    # True when the workflow runs the import again itself after a worker hand-off, so the hand-off
    # uses no retry attempt. Read from settings here because a workflow must not: the value is
    # recorded with this activity's result, so a replay takes the same branch. Defaults False so a
    # payload that predates the field keeps the single import execution its history recorded.
    import_handoffs_are_free: bool = False
    # Runs of this schema that failed since its last completed run, this one excluded. The workflow
    # turns it into the import's retry cap (`retry_limits.import_retry_budget`). Read here because a
    # workflow must not read the DB, and recorded with this activity's result so a replay picks the
    # same cap. Defaults to 0 so a payload that predates the field keeps the full cap.
    failed_runs_in_a_row: int = 0


@activity.defn
def create_external_data_job_model_activity(
    inputs: CreateExternalDataJobModelActivityInputs,
) -> CreateExternalDataJobModelActivityOutputs:
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    close_old_connections()

    # Kept out of the try below so the generic handler does not log a stack trace for a
    # deletion race that the activity handles.
    source_exists = ExternalDataSource.objects.filter(id=inputs.source_id).exclude(deleted=True).exists()
    schema_exists = ExternalDataSchema.objects.filter(id=inputs.schema_id).exclude(deleted=True).exists()
    if not source_exists or not schema_exists:
        delete_external_data_schedule(str(inputs.schema_id))
        logger.info("Source or schema no longer exists, deleted the sync schedule")
        raise SourceOrSchemaDeletedError("Source or schema no longer exists - deleted temporal schedule")

    if not inputs.is_v3:
        raise V2PipelineRemovedError("The V2 import pipeline was removed. The next scheduled run uses V3.")

    try:
        schema = ExternalDataSchema.objects.get(team_id=inputs.team_id, id=inputs.schema_id)

        source: ExternalDataSource = schema.source

        _verify_v3_lock_still_held(inputs.team_id, inputs.schema_id)

        destination_ids: list[str] = []
        if is_multi_destination_enabled(inputs.team_id, source.source_type):
            try:
                destination_ids = destination_ids_for_run(schema)
            except NoActiveDestinationsError as e:
                # Fails before the job exists and before anything is extracted, so a paused
                # destination costs the source no reads.
                logger.info("Every destination of this table is paused, not running the sync")
                raise NonRetryableException() from e
        # A refresh run skips the repartition activity, the only thing that ends a repartition hold on
        # the import. A refresh while the import is held never wipes the table or restarts the clock,
        # so the refresh waits until the repartition resolves.
        scheduled_full_refresh = (
            inputs.started_by_schedule
            and not schema.reset_pipeline
            and schema.scheduled_full_refresh_due()
            and repartition_import_hold_reason(schema, logger) is None
        )
        schema_snapshot = _build_schema_snapshot(schema)
        if scheduled_full_refresh:
            schema_snapshot["scheduled_full_refresh"] = True
            logger.info("This sync is a scheduled full refresh. It re-imports every row of the table.")

        try:
            job = _create_job(
                team_id=inputs.team_id,
                source_id=inputs.source_id,
                schema_id=inputs.schema_id,
                pipeline_version=ExternalDataJob.PipelineVersion.V3,
                billable=inputs.billable,
                schema_snapshot=schema_snapshot,
                destination_ids=destination_ids,
            )
        except IntegrityError:
            # The source or schema can still be deleted (or its team torn down, cascading to
            # both) between the existence check above and this insert. Same race as
            # SourceOrSchemaDeletedError, just found a step later.
            delete_external_data_schedule(str(inputs.schema_id))
            logger.info("Source or schema was deleted before the job could be created, deleted the sync schedule")
            raise SourceOrSchemaDeletedError("Source or schema no longer exists - deleted temporal schedule") from None
        # The deadline can pass between the check before the insert and the insert itself. Close the
        # new row here, because the workflow has already finalized this run and nothing else will.
        if _start_to_close_deadline_passed():
            ExternalDataJob.objects.filter(id=job.id, status=ExternalDataJob.Status.RUNNING).update(
                status=ExternalDataJob.Status.FAILED,
                latest_error=JOB_CREATION_TIMED_OUT_MESSAGE,
                finished_at=timezone.now(),
                updated_at=timezone.now(),
            )
            raise JobCreationTimedOutError("The activity timed out while it created the job")
        _create_sink_runs_without_failing(job, schema, source.source_type, logger)
        # Persist the Running status only after the job row exists: a Running schema with no job
        # behind it can never be finalized, so it would stay stuck on Running forever. With the job
        # committed first, the workflow's finalizer can always resolve it and repaint the schema.
        mark_schema_running_unless_halted(schema)

        logger.info(
            f"Created external data job for external data source {inputs.source_id}",
        )

        # Both downstream gates (signals + semantic enrichment) need the team and its AI-processing consent.
        team = (
            Team.objects.filter(id=inputs.team_id)
            .select_related("organization")
            .only("uuid", "organization_id", "organization__is_ai_data_processing_approved")
            .first()
        )
        ai_data_processing_approved = team is not None and team.organization.is_ai_data_processing_approved is True

        # Whether to emit signals for this source. The gate is owned by the signals product,
        # which registers it via external_product_hooks (signals depends on warehouse_sources,
        # so we must not import it here).
        emit_signals_enabled = emit_signals_enabled_for(
            inputs.team_id, source.source_type, schema.name, ai_data_processing_approved
        )

        # Column-statistics profiling needs no consent term, only a team to attribute it to.
        statistics_should_run = team is not None

        # Narrow "permitted" down to "permitted AND has work to do" so steady-state syncs don't spawn
        # no-op metadata workflows. The activities re-check this themselves as a safety net.
        table = schema.table
        enrichment_needed = ai_data_processing_approved and _enrichment_pending(inputs.team_id, table, schema)
        statistics_needed = statistics_should_run and _statistics_stale(inputs.team_id, table)

        # Whether this schema feeds any enabled person-target Customer analytics source (owned by
        # customer_analytics via external_product_hooks; not imported here).
        person_property_sync_enabled = person_property_sync_enabled_for(inputs.team_id, schema_binding(schema.id))

        fast_return_eligible = not scheduled_full_refresh and _fast_return_eligible(
            schema=schema,
            team_id=inputs.team_id,
            enrichment_needed=enrichment_needed,
            statistics_needed=statistics_needed,
        )

        # The repartition activity re-checks this itself; deciding here lets the workflow skip
        # scheduling it at all, which for most syncs is its whole cost.
        repartition_needed = repartition_activity_has_work(schema, job)

        # Answered here, after the job row exists, in the order the separate activity ran it. A
        # transient app-DB failure is retried in place: this activity has one Temporal attempt.
        # A quota-limiter Redis outage that outlasts the in-place retries leaves the question
        # unanswered instead, so the workflow asks the separate activity, which has Temporal
        # retries of its own, rather than failing the run here.
        try:
            hit_billing_limit = retry_internal_db_operation(
                lambda: billing_limit_reached(job, source, inputs.team_id, logger)
            )
            billing_limit_checked = True
        except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError):
            logger.warning("Billing limit check could not reach Redis, deferring it to the billing activity")
            hit_billing_limit = False
            billing_limit_checked = False

        # Read before this run's own outcome can move it, so it is not counted against itself.
        failed_runs_in_a_row = schema.failed_runs_in_a_row

        source_templates_needed = source.source_type == ExternalDataSourceType.STRIPE and not (
            ExternalDataJob.objects.filter(
                team_id=inputs.team_id, pipeline_id=source.id, status=ExternalDataJob.Status.COMPLETED
            ).exists()
        )

        return CreateExternalDataJobModelActivityOutputs(
            job_id=str(job.id),
            incremental_or_append=schema.is_incremental or schema.is_append or schema.is_webhook,
            source_type=source.source_type,
            schema_name=schema.name,
            last_synced_at=schema.last_synced_at.isoformat() if schema.last_synced_at else None,
            emit_signals_enabled=emit_signals_enabled,
            enrichment_enabled=ai_data_processing_approved,
            statistics_enabled=statistics_should_run,
            enrichment_needed=enrichment_needed,
            statistics_needed=statistics_needed,
            person_property_sync_enabled=person_property_sync_enabled,
            fast_return_eligible=fast_return_eligible,
            scheduled_full_refresh=scheduled_full_refresh,
            repartition_needed=repartition_needed,
            billing_limit_checked=billing_limit_checked,
            hit_billing_limit=hit_billing_limit,
            source_templates_needed=source_templates_needed,
            import_handoffs_are_free=settings.DATA_WAREHOUSE_IMPORT_FREE_HANDOFFS_ENABLED,
            failed_runs_in_a_row=failed_runs_in_a_row,
        )
    except NonRetryableException:
        # Already classified and logged where it was raised.
        raise
    except JobCreationTimedOutError:
        logger.warning("Job creation started after the activity timeout, no job is left running")
        raise
    except V3PipelineLockLostError:
        # The takeover race the guard handles, not a defect — skip the generic handler's
        # stack trace log, same reasoning as SourceOrSchemaDeletedError above.
        raise
    except SourceOrSchemaDeletedError:
        # Raised (and already logged) from the IntegrityError handler around _create_job above.
        raise
    except Exception as e:
        logger.exception(
            f"External data job failed on create_external_data_job_model_activity for {str(inputs.source_id)} with error: {e}"
        )
        raise
