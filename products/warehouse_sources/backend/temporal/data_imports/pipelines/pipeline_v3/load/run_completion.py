"""Complete a run whose final batch landed: post-load, job status, lock release and follow-up work."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from django.conf import settings
from django.db import close_old_connections, transaction

import structlog
import posthoganalytics
from asgiref.sync import async_to_sync

from posthog.hogql.database.models import StringJSONDatabaseField

from posthog.exceptions_capture import capture_exception
from posthog.utils import get_machine_id

from products.data_warehouse.backend.facade.api import update_external_job_status
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema, attempt_of
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    finalize_history_lane,
    stages_history,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
    PostLoadResult,
    run_post_load_operations,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    pyarrow_schema_from_arrow_exportable,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.memory_governor import get_governor
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.rss_sampler import RssPeakSampler
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.post_load_phases import (
    post_load_phase,
    record_post_load_phases,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.append_rollback import (
    clear_append_run_marker,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.history_projection import (
    publish_history_projection,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    INCOMPLETE_RUN_COMPLETIONS_REFUSED_TOTAL,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    IDENTITY_PROJECTION,
    SCD2_PROJECTION,
    ExportSignalMessage,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import read_parquet_first_values
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    release_v3_pipeline_lock,
)
from products.warehouse_sources.backend.temporal.data_imports.row_tracking import finish_row_tracking
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import (
    delete_consumed_webhook_files,
)
from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase
from products.warehouse_sources_queue.backend.core.jobs_db import BatchQueue

from . import completion_triggers, cursor_promotion

logger = structlog.get_logger(__name__)


# Shown to the customer verbatim as latest_error. The consumer also matches it to fail the run
# without retries, because the earlier batches cannot load on a later attempt of this run.
INCOMPLETE_RUN_ERROR = (
    "Some batches of this sync run did not load, so the sync did not complete. "
    "The next scheduled sync retries automatically. No action is needed."
)


class IncompleteRunError(Exception):
    """A final batch arrived while earlier batches of its run had not loaded."""

    def __init__(self) -> None:
        super().__init__(INCOMPLETE_RUN_ERROR)


def run_post_load_for_already_processed_batch(export_signal: ExportSignalMessage) -> PostLoadResult:
    """Run post-load operations for a final batch whose data was already written to Delta Lake.

    Two deliveries land here: a redelivered final row whose earlier attempt committed the write
    but failed before post-load finished, and the final-only marker row an older producer inserts
    as a copy of the run's last data batch. Either way the data is in the table; only the post-load
    operations (compaction, S3 queryable folder prep, schema validation) are left.

    All async operations are run within a single async_to_sync call to avoid
    event loop lifecycle issues with aiohttp/s3fs clients.

    Returns the post-load result, with no queryable folder if post-load couldn't run.
    """

    async def _run() -> PostLoadResult:
        job = await ExternalDataJob.objects.prefetch_related("schema", "schema__source", "schema__table").aget(
            id=export_signal.job_id
        )
        schema = job.schema
        if schema is None:
            raise ValueError(f"ExternalDataJob {export_signal.job_id} has no schema")

        delta_table_ref = DeltaTableRef(
            resource_name=export_signal.resource_name,
            job=job,
            logger=logger,
        )
        if stages_history(export_signal.cdc_write_mode, export_signal.sync_type):
            # The staged rows of a history lane become versions only here, and finalize runs again safely.
            await finalize_history_lane(
                delta_table_ref,
                export_signal.primary_keys or [],
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
            )

        delta_table = await delta_table_ref.get_delta_table()
        if delta_table is None:
            logger.error(
                "no_delta_table_for_post_load",
                external_data_job_id=export_signal.job_id,
                batch_index=export_signal.batch_index,
            )
            return PostLoadResult(queryable_folder=None)

        # The batch only decides which string columns hold JSON, and the first non-null value of a
        # column decides that. The rows are already in the table, so they are not read again.
        internal_schema = HogQLSchema()
        internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(delta_table.schema()))
        # In a thread, because this coroutine runs on the consumer's event loop, and a truncated read
        # sleeps and reads again.
        internal_schema.add_pyarrow_table(await asyncio.to_thread(read_parquet_first_values, export_signal.s3_path))
        table_schema_dict = internal_schema.to_hogql_types()

        post_load_result = await run_post_load_operations(
            job=job,
            schema=schema,
            source=schema.source,
            delta_table_ref=delta_table_ref,
            row_count=export_signal.total_rows or 0,
            table_schema_dict=table_schema_dict,
            resource_name=export_signal.resource_name,
            logger=logger,
            cdc_write_mode=export_signal.cdc_write_mode,
        )

        logger.debug("post_load_operations_complete_for_already_processed_batch")
        return post_load_result

    if stages_history(export_signal.cdc_write_mode, export_signal.sync_type):
        _refuse_incomplete_run(export_signal)
    return async_to_sync(_run)()


def _release_pipeline_lock_for_job(export_signal: ExportSignalMessage) -> None:
    try:
        job = ExternalDataJob.objects.only("workflow_run_id").get(
            id=export_signal.job_id, team_id=export_signal.team_id
        )
        if job.workflow_run_id:
            release_v3_pipeline_lock(
                team_id=export_signal.team_id,
                schema_id=export_signal.schema_id,
                token=job.workflow_run_id,
            )
    except Exception as e:
        logger.error(
            "failed_to_release_v3_pipeline_lock",
            job_id=export_signal.job_id,
            schema_id=export_signal.schema_id,
            exc_info=True,
        )
        capture_exception(e)


def _refuse_incomplete_run(export_signal: ExportSignalMessage) -> None:
    """Raise when an earlier batch of the run did not load, before the job completes.

    The claim gates do not see a batch that aged out of the claim window, so the later batches of
    its run can still load. Completing such a run would promote the staged cursor past rows that
    never loaded, and the next sync would never read them again. A failed job keeps the committed
    cursor, so the next sync extracts those rows again.

    ``batch_index`` is the first batch this write loaded for the run, so every batch of the run
    below it loaded in an earlier write.
    """
    unfinished = BatchQueue.get_unfinished_earlier_batches_sync(
        settings.WAREHOUSE_SOURCES_DATABASE_URL,
        team_id=export_signal.team_id,
        schema_id=export_signal.schema_id,
        run_uuid=export_signal.run_uuid,
        before_batch_index=export_signal.batch_index,
    )
    if unfinished.count == 0:
        _refuse_unloaded_continued_jobs(export_signal)
        return

    INCOMPLETE_RUN_COMPLETIONS_REFUSED_TOTAL.inc()
    logger.error(
        "run_completion_refused_unfinished_batches",
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        external_data_job_id=export_signal.job_id,
        run_uuid=export_signal.run_uuid,
        before_batch_index=export_signal.batch_index,
        unfinished_batches=unfinished.count,
        first_unfinished_batch_index=unfinished.first_batch_index,
        unfinished_states=list(unfinished.states),
    )
    raise IncompleteRunError()


def _refuse_unloaded_continued_jobs(export_signal: ExportSignalMessage) -> None:
    """Raise when a batch of a job whose cursor this run continues did not load.

    Those batches hold the rows before the continued cursor, and no later run reads them again
    once this run completes. A failed job keeps the committed cursor, and the next job does not
    continue it, so that job reads those rows again.
    """
    if not export_signal.continued_job_ids:
        return
    unfinished = BatchQueue.get_unfinished_batches_of_jobs_sync(
        settings.WAREHOUSE_SOURCES_DATABASE_URL,
        team_id=export_signal.team_id,
        schema_id=export_signal.schema_id,
        job_ids=export_signal.continued_job_ids,
    )
    if unfinished.count == 0:
        return

    INCOMPLETE_RUN_COMPLETIONS_REFUSED_TOTAL.inc()
    logger.error(
        "run_completion_refused_unfinished_continued_job_batches",
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        external_data_job_id=export_signal.job_id,
        continued_job_ids=export_signal.continued_job_ids,
        unfinished_batches=unfinished.count,
        unfinished_states=list(unfinished.states),
    )
    raise IncompleteRunError()


def mark_job_completed(export_signal: ExportSignalMessage, after_completion: Callable[[], None] | None = None) -> None:
    """Complete the run's job. ``after_completion`` runs only when the Completed write landed."""
    _refuse_incomplete_run(export_signal)

    # Reconnect stale connections before the transaction; close_old_connections must never
    # run inside an atomic block since it can drop the connection mid-transaction.
    close_old_connections()

    # The Completed write and cursor promotion share one transaction so they commit together:
    # if promotion raises, the completion rolls back and the batch retries, never stranding a
    # terminal job with a stale cursor that a later append sync would re-extract past.
    with transaction.atomic():
        model = update_external_job_status(
            job_id=export_signal.job_id,
            team_id=export_signal.team_id,
            status=ExternalDataJob.Status.COMPLETED,
            logger=logger,
            latest_error=None,
        )

        job_completed = model.status == ExternalDataJob.Status.COMPLETED
        if job_completed:
            # Promote only when the Completed write landed: if the job was cancelled (absorbing
            # Failed) after the final batch passed should_process_batch, the staged incremental
            # cursor must not advance past data that was never fully loaded.
            cursor_promotion.promote_staged_cursor(export_signal)
            if export_signal.sync_type == "append":
                # In the same transaction as the cursor, so a later run never finds the marker of
                # a run whose watermark already covers its rows.
                clear_append_run_marker(
                    export_signal.schema_id,
                    export_signal.team_id,
                    export_signal.job_id,
                    export_signal.run_uuid,
                )

    if job_completed:
        if after_completion is not None:
            # Before the lock release below, so the next run starts with what this writes.
            after_completion()
        async_to_sync(finish_row_tracking)(export_signal.team_id, export_signal.schema_id)
        if (model.schema_snapshot or {}).get("sync_type") == ExternalDataSchema.SyncType.WEBHOOK:
            _delete_consumed_webhook_files(export_signal)

        logger.info(
            "job_marked_completed",
            external_data_job_id=export_signal.job_id,
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
        )
    else:
        logger.info(
            "job_completion_suppressed_terminal_status",
            external_data_job_id=export_signal.job_id,
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            status=model.status,
        )

    _release_pipeline_lock_for_job(export_signal)

    if job_completed:
        completion_triggers.resume_schedule_after_run(export_signal)


def _delete_consumed_webhook_files(export_signal: ExportSignalMessage) -> None:
    """Delete the webhook files whose rows the attempt that completed this job loaded.

    Runs before the pipeline lock is released, so the next run does not read these files again.
    A failed delete leaves the files for the next run, which merges their rows again on the primary
    key, so it does not fail the completed job.
    """
    parsed = attempt_of(export_signal.run_uuid)
    if parsed is None:
        # Without the attempt, the files that this attempt queued are unknown. They stay for the next run.
        logger.warning(
            "webhook_consumed_files_attempt_unknown",
            external_data_job_id=export_signal.job_id,
            run_uuid=export_signal.run_uuid,
        )
        return
    try:
        deleted = async_to_sync(delete_consumed_webhook_files)(
            export_signal.team_id, export_signal.schema_id, export_signal.job_id, parsed[1]
        )
    except Exception as e:
        capture_exception(e)
        logger.warning(
            "webhook_consumed_files_delete_failed",
            external_data_job_id=export_signal.job_id,
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            exc_info=True,
        )
        return
    logger.info(
        "webhook_consumed_files_deleted",
        external_data_job_id=export_signal.job_id,
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        file_count=deleted,
    )


def _post_load_rss_sampler() -> RssPeakSampler | None:
    try:
        return get_governor().rss_sampler
    except Exception:
        logger.debug("post_load_rss_sampler_unavailable", exc_info=True)
        return None


def _record_post_load_phases(run_signal: ExportSignalMessage) -> AbstractContextManager[Any]:
    return record_post_load_phases(
        logger,
        _post_load_rss_sampler(),
        team_id=run_signal.team_id,
        external_data_schema_id=run_signal.schema_id,
        external_data_job_id=run_signal.job_id,
        source_id=run_signal.source_id,
        resource_name=run_signal.resource_name,
        run_uuid=run_signal.run_uuid,
        batch_index=run_signal.batch_index,
        sync_type=run_signal.sync_type,
    )


def complete_run(run_signal: ExportSignalMessage, post_load_result: PostLoadResult) -> None:
    """Mark the job completed, then start the DuckLake registration and post-import workflows."""
    report_phase("finalize")
    with post_load_phase("job_completion"):
        mark_job_completed(run_signal)

    if post_load_result.queryable_folder:
        with post_load_phase("ducklake_trigger"):
            completion_triggers.trigger_ducklake_register_data_imports(run_signal, post_load_result.queryable_folder)

    with post_load_phase("post_import_trigger"):
        completion_triggers.trigger_post_import_workflow(run_signal, post_load_result.table_size_written)


def finalize_run(
    run_signal: ExportSignalMessage,
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table_ref: DeltaTableRef,
    internal_schema: HogQLSchema,
    verify_ownership: Callable[[], None] | None,
) -> None:
    """Complete one run whose final batch is in the table: post-load, job status, cursor, triggers."""
    logger.info(
        "final_batch_received",
        external_data_job_id=run_signal.job_id,
        run_uuid=run_signal.run_uuid,
        batch_index=run_signal.batch_index,
        total_batches=run_signal.total_batches,
        total_rows=run_signal.total_rows,
        cdc_write_mode=run_signal.cdc_write_mode,
        cdc_table_mode=run_signal.cdc_table_mode,
        sync_type=run_signal.sync_type,
        schema_sync_type=schema.sync_type,
        schema_cdc_table_mode=schema.cdc_table_mode,
        resource_name=run_signal.resource_name,
    )

    # Minutes may have passed since the write — re-check before post-load commits and job
    # completion promote the staged cursor under a new owner.
    if verify_ownership is not None:
        verify_ownership()

    with _record_post_load_phases(run_signal):
        report_phase("post_load")
        post_load_result: PostLoadResult | None = None
        if SCD2_PROJECTION in run_signal.projections:
            _refuse_incomplete_run(run_signal)
        if IDENTITY_PROJECTION in run_signal.projections:
            post_load_result = _table_post_load(
                run_signal, job=job, schema=schema, delta_table_ref=delta_table_ref, internal_schema=internal_schema
            )
        if SCD2_PROJECTION in run_signal.projections:
            # Publishing clears the run's staging, which a new owner may be reading after a long table post-load.
            if verify_ownership is not None:
                verify_ownership()
            # After the table's post-load, which moves the schema's sync bookkeeping only once the table is written.
            history_post_load = publish_history_projection(run_signal, job, schema)
            post_load_result = post_load_result or history_post_load
        assert post_load_result is not None

        # Post-load can run minutes (compaction, S3 prep) — re-check before
        # completion promotes the cursor and releases the lock under a new owner.
        if verify_ownership is not None:
            verify_ownership()

        complete_run(run_signal, post_load_result)

    logger.debug("post_load_operations_complete", external_data_job_id=run_signal.job_id)

    posthoganalytics.capture(
        distinct_id=get_machine_id(),
        event="warehouse_v3_load_completed",
        properties={
            "team_id": run_signal.team_id,
            "schema_id": run_signal.schema_id,
            "source_id": run_signal.source_id,
            "resource_name": run_signal.resource_name,
            "sync_type": run_signal.sync_type,
            "total_batches": run_signal.total_batches,
            "total_rows": run_signal.total_rows,
        },
    )


def _table_post_load(
    run_signal: ExportSignalMessage,
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table_ref: DeltaTableRef,
    internal_schema: HogQLSchema,
) -> PostLoadResult:
    """Post-load for the run's own table: register and publish it."""
    if stages_history(run_signal.cdc_write_mode, run_signal.sync_type):
        # Versions written past a batch that never loaded would make its rows look older on the re-read.
        _refuse_incomplete_run(run_signal)
        # Before post-load, which registers and publishes the history table this writes.
        async_to_sync(finalize_history_lane)(
            delta_table_ref,
            run_signal.primary_keys or [],
            run_uuid=run_signal.run_uuid,
            batch_index=run_signal.batch_index,
        )
        history_table = async_to_sync(delta_table_ref.get_delta_table)()
        if history_table is not None:
            # Only the batch tells a JSON string from a plain one, so those types carry over from it.
            batch_types = internal_schema.to_hogql_types()
            internal_schema = HogQLSchema()
            internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(history_table.schema()))
            internal_schema.schema.update(
                {
                    name: hogql_type
                    for name, hogql_type in batch_types.items()
                    if hogql_type == StringJSONDatabaseField.__name__ and name in internal_schema.schema
                }
            )
    return async_to_sync(run_post_load_operations)(
        job=job,
        schema=schema,
        source=schema.source,
        delta_table_ref=delta_table_ref,
        row_count=run_signal.total_rows or 0,
        table_schema_dict=internal_schema.to_hogql_types(),
        resource_name=run_signal.resource_name,
        logger=logger,
        cdc_write_mode=run_signal.cdc_write_mode,
    )


def complete_already_written_run(run_signal: ExportSignalMessage, verify_ownership: Callable[[], None] | None) -> None:
    """Complete a run whose final batch is already in the table: post-load, job status, cursor, triggers."""
    if verify_ownership is not None:
        verify_ownership()
    with _record_post_load_phases(run_signal):
        report_phase("post_load")
        post_load_result = run_post_load_for_already_processed_batch(run_signal)
        if SCD2_PROJECTION in run_signal.projections:
            _refuse_incomplete_run(run_signal)
            job = ExternalDataJob.objects.prefetch_related("schema", "schema__source").get(id=run_signal.job_id)
            assert job.schema is not None
            if verify_ownership is not None:
                verify_ownership()
            publish_history_projection(run_signal, job, job.schema)
        # Post-load can run minutes (compaction, S3 prep) — re-check before
        # completion promotes the cursor and releases the lock under a new owner.
        if verify_ownership is not None:
            verify_ownership()
        complete_run(run_signal, post_load_result)
