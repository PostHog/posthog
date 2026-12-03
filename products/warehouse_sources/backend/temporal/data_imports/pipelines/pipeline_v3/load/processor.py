"""Load one batch, or one coalesced set of batches, into Delta Lake and every destination.

`_load_batches` is the sequence of steps for one write. Each step is a call to a module that owns
one concern, so this module only says the order. See `pipelines/README.md` for the diagram.
"""

import socket
from collections.abc import Callable
from typing import Any

from django.db import close_old_connections

import pyarrow as pa
import deltalake as deltalake
import structlog
import posthoganalytics
from asgiref.sync import async_to_sync

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.utils import get_machine_id

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import finalize_sync_bookkeeping
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    SchemaColumnTypeChangedException,
    pyarrow_schema_from_arrow_exportable,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.auto_widen_resync import (
    maybe_schedule_auto_widen_resync,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.coalescing import (
    CoalesceMember,
    set_violation,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.append_rollback import (
    UnfinishedAppendRuns,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_steps import (
    BatchContext,
    BatchStepTimer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.history_projection import (
    HistoryProjectionError,
    stage_history_projection,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency import (
    is_batch_already_processed,
    mark_batch_as_processed,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    DELTA_ROWS_WRITTEN_TOTAL,
    IDEMPOTENCY_HIT_TOTAL,
    PARQUET_READ_DURATION_SECONDS,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.replace_rows import (
    apply_replace_scope,
    replace_scope_applies,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.table_handles import (
    GROUP_TABLE_HANDLES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    IDENTITY_PROJECTION,
    SCD2_PROJECTION,
    ExportSignalMessage,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.replace_scope import ReplaceScopeRun
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.table_rebuild import TableRebuildRun
from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase, workload_reporting
from products.warehouse_sources_queue.backend.core.batch_consumer import CoalescingDeclined, OwnershipLostError

from . import (
    batch_set,
    batch_write,
    cdc_rows,
    cursor_promotion,
    partial_loading,
    rebuild_compaction,
    row_transforms,
    run_completion,
)

logger = structlog.get_logger(__name__)


# Batch interval at which `batch_written_to_delta_lake` carries a file count. Frequent enough to
# show a table fragmenting over a multi-hundred-batch load, rare enough that the listing it needs
# stays off the per-batch path.
FILE_COUNT_LOG_SAMPLE_EVERY = 100


def process_message(
    message: Any,
    progress_callback: Callable[[], None] | None = None,
    verify_ownership: Callable[[], None] | None = None,
    attempt: int = 1,
) -> None:
    """Load one batch into Delta Lake. ``verify_ownership`` raises if the group lease was lost;
    re-checked before each lasting side effect since the heartbeat only detects loss between beats.

    ``attempt`` is this batch's delivery number, counting from 1. It selects how hard the
    idempotency check works: only a redelivery can have a half-finished predecessor to detect.
    """
    batches = batch_set.BatchSet.single(ExportSignalMessage.from_dict(message))
    _load_reported(batches, progress_callback, verify_ownership, attempt)


def process_messages(
    messages: list[Any],
    progress_callback: Callable[[], None] | None = None,
    verify_ownership: Callable[[], None] | None = None,
    attempt: int = 1,
) -> None:
    """Load consecutive batches of one run, or of consecutive runs, into Delta Lake as one write.

    Raises ``CoalescingDeclined`` before any side effect when the set cannot be loaded as one
    (a constituent already landed, or the batches' schemas do not concatenate); the engine then
    loads the constituents one by one.
    """
    signals = [ExportSignalMessage.from_dict(message) for message in messages]
    violation = set_violation([CoalesceMember.from_signal(signal) for signal in signals])
    if violation is not None:
        raise CoalescingDeclined(violation)
    _load_reported(batch_set.BatchSet.coalesce(signals), progress_callback, verify_ownership, attempt)


def _load_reported(
    batches: batch_set.BatchSet,
    progress_callback: Callable[[], None] | None,
    verify_ownership: Callable[[], None] | None,
    attempt: int,
) -> None:
    export_signal = batches.signal

    # The consumer is where v3 merges — the memory-heavy phase — actually run, so it must self-report
    # like the import activity does. Its own span key: extract (activity) and load (here) run
    # concurrently for the same job and must not clobber each other's reports.
    with workload_reporting(
        team_id=export_signal.team_id,
        schema_id=str(export_signal.schema_id),
        run_id=f"{export_signal.job_id}:load",
        host=socket.gethostname(),
        initial_phase="load",
    ):
        # Reconnect stale app-DB connections up front so the ORM queries below don't burn all batch attempts.
        close_old_connections()
        try:
            _load_batches(batches, progress_callback, verify_ownership, attempt)
        except OwnershipLostError:
            # Benign fencing abandon: the engine re-raises this without writing a
            # failure status, so it must not count as a load failure in analytics either.
            raise
        except Exception as e:
            posthoganalytics.capture(
                distinct_id=get_machine_id(),
                event="warehouse_v3_load_failed",
                properties={
                    "team_id": export_signal.team_id,
                    "schema_id": export_signal.schema_id,
                    "source_id": export_signal.source_id,
                    "resource_name": export_signal.resource_name,
                    "sync_type": export_signal.sync_type,
                    "batch_index": export_signal.batch_index,
                    "error_type": type(e).__name__,
                    "error_message": str(e)[:1000],
                },
            )
            raise


def _load_job(job_id: str) -> ExternalDataJob:
    return ExternalDataJob.objects.prefetch_related("schema", "schema__source", "schema__table").get(id=job_id)


_KNOWN_PROJECTIONS = (IDENTITY_PROJECTION, SCD2_PROJECTION)


def _refuse_unsupported_projections(export_signal: ExportSignalMessage) -> None:
    if not export_signal.projections or set(export_signal.projections) - set(_KNOWN_PROJECTIONS):
        raise ValueError(
            f"Batch {export_signal.batch_index} of run {export_signal.run_uuid} asks for projections "
            f"{export_signal.projections}, and this loader writes only {list(_KNOWN_PROJECTIONS)}"
        )
    # Only an incremental run keeps history through the projection; a change stream and a lane's batch keep
    # theirs through their own write mode for now.
    if SCD2_PROJECTION in export_signal.projections and (
        export_signal.sync_type != "incremental" or export_signal.cdc_write_mode is not None
    ):
        raise ValueError(
            f"Batch {export_signal.batch_index} of run {export_signal.run_uuid} asks for {SCD2_PROJECTION} "
            f"with sync type {export_signal.sync_type} and write mode {export_signal.cdc_write_mode}"
        )


def _load_batches(
    batches: batch_set.BatchSet,
    progress_callback: Callable[[], None] | None,
    verify_ownership: Callable[[], None] | None,
    attempt: int,
) -> None:
    """The steps of one write, in order. The batch's rows stay in the one local `pa_table`.

    Each step that replaces the rows rebinds `pa_table`, so the rows it replaced are freed at once.
    No context object holds the rows, because one would keep each replaced copy in memory.
    """
    export_signal = batches.signal
    timer = BatchStepTimer()
    # Taken before any step that can raise, so a batch that fails leaves no handle for its retry.
    retained_table = GROUP_TABLE_HANDLES.take(export_signal, attempt=attempt)

    # Imported here, not at module scope: `load/__init__` imports this module, and delivery
    # imports `load.idempotency`, so a module-level import closes the cycle.
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery import (  # noqa: PLC0415
        deliver_batch_to_destinations,
        external_destinations_for,
        warehouse_is_a_destination,
    )

    _refuse_unsupported_projections(export_signal)

    # Build the table ref early so the idempotency check can use it as a delta-history fallback
    # when the Redis dedup flag is missing — the case where the writer crashed between
    # `DeltaWriter.write` committing and `mark_batch_as_processed` being called.
    with timer.step("job_load"):
        job = _load_job(export_signal.job_id)
    schema = job.schema
    if schema is None:
        raise ValueError(f"ExternalDataJob {export_signal.job_id} has no schema")

    batch = BatchContext(
        batches=batches,
        job=job,
        schema=schema,
        table_ref=DeltaTableRef(
            resource_name=export_signal.resource_name,
            job=job,
            logger=logger,
            is_first_sync=export_signal.is_first_ever_sync,
            # Batch 0 of a first sync writes the table, so only that batch expects to find none.
            expect_missing=export_signal.is_first_ever_sync and export_signal.batch_index == 0,
        ),
        timer=timer,
        attempt=attempt,
        verify_ownership=verify_ownership,
    )

    if SCD2_PROJECTION in export_signal.projections:
        if not warehouse_is_a_destination(export_signal):
            raise HistoryProjectionError(
                f"run {export_signal.run_uuid} keeps history, which lives in the warehouse only"
            )
        # The table is the only thing a destination takes, so a run without it would complete owing them its rows.
        if IDENTITY_PROJECTION not in export_signal.projections and external_destinations_for(export_signal):
            raise HistoryProjectionError(
                f"run {export_signal.run_uuid} keeps only history but has external destinations"
            )

    if not warehouse_is_a_destination(export_signal):
        # The customer asked for their data elsewhere and not here, so there is no delta
        # write, no table to register and no post-import to run.
        _process_external_destinations_only(batch)
        return

    append_runs = (
        UnfinishedAppendRuns(schema, batch.table_ref)
        if export_signal.sync_type == "append" and export_signal.cdc_write_mode is None
        else None
    )
    if _belongs_to_replaced_attempt(batch, append_runs):
        return

    history_rows: pa.Table | None = None
    if SCD2_PROJECTION in export_signal.projections:
        # Staged before the table is written, so a retry after a failed table write still has it.
        # The versions are published at completion, after the table's final write.
        history_rows = stage_history_projection(export_signal, job, schema, verify_ownership, attempt)
        if IDENTITY_PROJECTION not in export_signal.projections:
            history_rows = None
            if export_signal.is_final_batch:
                run_completion.finalize_run(
                    export_signal,
                    job=job,
                    schema=schema,
                    delta_table_ref=batch.table_ref,
                    internal_schema=HogQLSchema(),
                    verify_ownership=verify_ownership,
                )
            return

    already_processed = _is_already_processed(batch)

    # The warehouse having this batch says nothing about the other destinations, so
    # delivery runs on every path and decides for itself what is left to do. Gating it on
    # the warehouse's marker would strand a destination that failed, and gating publication
    # on the write marker would leave a full refresh staged and never swapped in.
    with batch.step("deliver", phase="deliver"):
        deliver_batch_to_destinations(export_signal)

    if already_processed:
        _finish_already_processed_batch(batch)
        return

    _prepare_table_for_run(batch, append_runs)

    logger.debug(
        "message_received",
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        resource_name=export_signal.resource_name,
        batch_index=export_signal.batch_index,
        is_final_batch=export_signal.is_final_batch,
        row_count=export_signal.row_count,
        s3_path=export_signal.s3_path,
        sync_type=export_signal.sync_type,
    )

    with batch.step("parquet_read", phase="read"), PARQUET_READ_DURATION_SECONDS.time():
        pa_table = history_rows if history_rows is not None else batches.read_rows()
    # One name for the rows, so each transform below frees the copy it replaced.
    history_rows = None

    logger.debug(
        "parquet_file_read",
        batch_index=export_signal.batch_index,
        s3_path=export_signal.s3_path,
        num_rows=pa_table.num_rows,
        num_columns=pa_table.num_columns,
        column_names=pa_table.column_names,
    )

    existing_delta_table, table_handle_reused = _open_table(batch, retained_table)
    retained_table = None

    # A run whose source read no rows sends one empty batch only to carry its replace scope.
    is_scope_carrier = export_signal.replace_scope is not None and pa_table.num_rows == 0
    if is_scope_carrier and existing_delta_table is None:
        # Writing the carrier would create a table that holds only the scope column.
        raise ValueError(
            f"The Delta table of schema {export_signal.schema_id} is missing, so the empty batch of "
            f"run {export_signal.run_uuid} cannot apply its replace scope"
        )

    # Capture file URIs before write for partial data loading. The listing is O(files in
    # table), so skip it entirely when no consumer wants it — during a long first sync the
    # table can hold millions of files and every batch would pay to build a list nothing reads.
    previous_file_uris = (
        existing_delta_table.file_uris()
        if existing_delta_table is not None and partial_loading.partial_data_loading_applies(export_signal, schema, job)
        else []
    )

    # Resolution keeps one row per key, which can drop the batch's oldest change.
    oldest_cdc_commit_time = cdc_rows.oldest_cdc_commit_time(pa_table) if export_signal.sync_type == "cdc" else None

    # Each transform rebinds `pa_table`, so only the rows before and after one transform are held.
    transform_inputs = row_transforms.TransformInputs(
        signal=export_signal, existing_table=existing_delta_table, is_scope_carrier=is_scope_carrier
    )
    for transform in row_transforms.ROW_TRANSFORMS:
        if transform.applies(transform_inputs):
            with batch.timer.step(transform.step):
                pa_table = _apply_row_transform(batch, transform, pa_table, transform_inputs)

    with batch.step("ownership_check"):
        batch.check_ownership()

    # The row metrics count the batch as read, before the dedupe below drops repeated keys.
    source_rows = pa_table.num_rows

    # The writer narrows this to `merge` for an upsert; an append stays `write` to its commit.
    report_phase("write")
    plan = batch_write.plan_write(export_signal, is_scope_carrier=is_scope_carrier)
    with batch_write.measure_write(plan, batch.timer):
        if plan.dedupes:
            # Rebinds the batch, so the rows as read are freed before the upsert holds the deduplicated copy.
            pa_table = batch_write.dedupe_before_write(pa_table, export_signal.primary_keys or [])
        written = batch_write.write_batch(
            batch, pa_table, plan, existing_table=existing_delta_table, progress_callback=progress_callback
        )

    DELTA_ROWS_WRITTEN_TOTAL.inc(source_rows)

    # Marked as soon as the commit lands, before post-load: the final row of a run carries its own
    # data now, so a post-load failure must send the retry down the post-load-only path rather
    # than through the write again.
    with batch.timer.step("mark_processed"):
        for run_uuid, index in batches.members:
            mark_batch_as_processed(export_signal.team_id, export_signal.schema_id, run_uuid, index)

    after_write = _describe_written_table(batch, written, pa_table)

    if export_signal.sync_type == "cdc":
        # The batch is already committed, so a metric error must not fail its load.
        try:
            cdc_rows.record_cdc_load_metrics(
                schema=schema,
                cdc_write_mode=export_signal.cdc_write_mode,
                rows=source_rows,
                write_seconds=batch.timer.seconds("write"),
                file_count=after_write.file_count,
                oldest_commit_time=oldest_cdc_commit_time,
            )
        except Exception as e:
            logger.warning("cdc_load_metrics_failed", external_data_schema_id=export_signal.schema_id, exc_info=True)
            capture_exception(e)

    logger.debug(
        "batch_written_to_delta_lake",
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        batch_index=export_signal.batch_index,
        rows_written=source_rows,
        batch_count=len(batches.members),
        delta_version=batch.table_ref.latest_known_version(after_write.delta_table),
        file_count=after_write.file_count,
        table_handle="reused" if table_handle_reused else "opened",
        **batch.timer.log_fields(),
    )

    async_to_sync(partial_loading.handle_partial_data_loading)(
        export_signal=export_signal,
        job=job,
        schema=schema,
        delta_table=after_write.delta_table,
        previous_file_uris=previous_file_uris,
        internal_schema=after_write.internal_schema,
    )

    # Post-load compaction owns a full governor slot. Drop the input batch before entering it so
    # Arrow's buffers do not remain resident alongside the compaction working set.
    del pa_table

    finals = _complete_finished_runs(batch, after_write.internal_schema)
    _retain_table_handle(batch, finals)


def _process_external_destinations_only(batch: BatchContext) -> None:
    """Deliver a batch for a run that writes to external destinations only.

    Same lifecycle as any other run, minus everything Delta-specific. The batch is done when
    every destination has taken it, and the final batch completes the job.
    """

    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery import (  # noqa: PLC0415
        deliver_batch_to_destinations,
    )

    export_signal = batch.signal
    report_phase("deliver")
    deliver_batch_to_destinations(export_signal)

    if not export_signal.is_final_batch:
        return

    # Minutes may have passed, so re-check ownership before completion promotes the cursor.
    batch.check_ownership()

    report_phase("finalize")
    # Sources read initial_sync_complete to switch from a full read to an incremental one, so
    # without it every run extracts the whole table again. The flag also moves a CDC table to
    # streaming, so only a run whose completion landed may set it.
    run_completion.mark_job_completed(
        export_signal,
        after_completion=lambda: async_to_sync(finalize_sync_bookkeeping)(batch.job, batch.schema, None, None, logger),
    )


def _belongs_to_replaced_attempt(batch: BatchContext, append_runs: UnfinishedAppendRuns | None) -> bool:
    """Whether the batch belongs to an attempt that a later attempt of its run replaced, so it must not load.

    A coalesced set raises `CoalescingDeclined` instead, so its members load one at a time.
    """
    export_signal = batch.signal
    run_uuids = [run_uuid for run_uuid, _ in batch.batches.members]
    skipped_event: str | None = None
    if append_runs is not None:
        if any(append_runs.is_replaced_attempt(run_uuid) for run_uuid in run_uuids):
            skipped_event = "append_batch_of_replaced_attempt_skipped"
    elif export_signal.sync_type == "incremental" and export_signal.cdc_write_mode is None:
        rebuild = TableRebuildRun(batch.schema.sync_type_config)
        replace_run = ReplaceScopeRun(batch.schema.sync_type_config)
        if any(rebuild.replaces(run_uuid) or replace_run.replaces(run_uuid) for run_uuid in run_uuids):
            skipped_event = "rebuild_batch_of_replaced_attempt_skipped"

    if skipped_event is None:
        return False
    if batch.batches.coalesced:
        raise CoalescingDeclined("a batch belongs to an attempt that a later attempt replaced")
    logger.info(
        skipped_event,
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        run_uuid=export_signal.run_uuid,
        batch_index=export_signal.batch_index,
    )
    return True


def _is_already_processed(batch: BatchContext) -> bool:
    """Whether the batch already landed in the table.

    A set is all-or-nothing: a member that already landed means the others must be checked
    and written one at a time, which the single-batch path knows how to do.
    """
    export_signal = batch.signal
    with batch.timer.step("idempotency_check"):
        for run_uuid, index in batch.batches.members:
            if is_batch_already_processed(
                export_signal.team_id,
                export_signal.schema_id,
                run_uuid,
                index,
                delta_table_ref=batch.table_ref,
                is_first_attempt=batch.attempt <= 1,
            ):
                if batch.batches.coalesced:
                    raise CoalescingDeclined(f"batch {index} of run {run_uuid} was already processed")
                return True
    return False


def _finish_already_processed_batch(batch: BatchContext) -> None:
    export_signal = batch.signal
    if not export_signal.is_final_batch:
        IDEMPOTENCY_HIT_TOTAL.inc()
        logger.info(
            "batch_already_processed",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            run_uuid=export_signal.run_uuid,
            batch_index=export_signal.batch_index,
        )
        return

    logger.info(
        "batch_already_processed_running_post_load",
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        run_uuid=export_signal.run_uuid,
        batch_index=export_signal.batch_index,
    )
    run_completion.complete_already_written_run(export_signal, batch.verify_ownership)


def _prepare_table_for_run(batch: BatchContext, append_runs: UnfinishedAppendRuns | None) -> None:
    if append_runs is not None:
        # Before the table is read, so the batch is fitted to the schema that the restore leaves.
        batch.check_ownership()
        append_runs.start_run(batch.signal)

    if replace_scope_applies(batch.signal):
        # Before the table is read, so the batch is fitted to the table that the deletes leave.
        with batch.step("replace_rows", phase="replace_rows", lasting=True):
            apply_replace_scope(batch.signal, batch.schema, batch.table_ref, batch.verify_ownership)


def _open_table(
    batch: BatchContext, retained_table: deltalake.DeltaTable | None
) -> tuple[deltalake.DeltaTable | None, bool]:
    """The table before the write, and whether the handle that the previous batch kept was reused."""
    table_handle_reused = False
    if retained_table is not None and batch.signal.cdc_write_mode is None:
        with batch.timer.step("table_refresh"):
            table_handle_reused = async_to_sync(batch.table_ref.adopt_open_table)(retained_table)
    if table_handle_reused:
        return async_to_sync(batch.table_ref.get_delta_table)(), True
    with batch.timer.step("table_open"):
        return async_to_sync(batch.table_ref.get_delta_table)(), False


def _apply_row_transform(
    batch: BatchContext,
    transform: row_transforms.RowTransform,
    pa_table: pa.Table,
    inputs: row_transforms.TransformInputs,
) -> pa.Table:
    try:
        result = transform.apply(pa_table, inputs)
    except SchemaColumnTypeChangedException as e:
        # A safe numeric widening is mechanically recoverable: stamp reset_pipeline so the
        # next scheduled sync resets and re-syncs the table, and reword the failure so
        # latest_error stops telling the customer to reset manually. Unsafe transitions
        # (and everything with the flag off) re-raise unchanged.
        if isinstance(transform, row_transforms.SchemaEvolve):
            amended_message = maybe_schedule_auto_widen_resync(schema=batch.schema, job=batch.job, error=e)
            if amended_message is not None:
                e.args = (amended_message,)
        raise
    if result.partitioning is not None:
        _record_partitioning(batch.schema, batch.signal, result.partitioning)
    return result.table


def _record_partitioning(
    schema: ExternalDataSchema, export_signal: ExportSignalMessage, used: row_transforms.PartitioningUsed
) -> None:
    if (
        not schema.partitioning_enabled
        or schema.partition_mode != used.partition_mode
        or schema.partition_format != used.partition_format
        or schema.partitioning_keys != used.partition_keys
    ):
        logger.debug(
            f"Setting partitioning_enabled on schema with: partition_keys={export_signal.partition_keys}. partition_count={export_signal.partition_count}. partition_mode={used.partition_mode}. partition_format={used.partition_format}"
        )
        schema.set_partitioning_enabled(
            used.partition_keys,
            export_signal.partition_count,
            export_signal.partition_size,
            used.partition_mode,
            used.partition_format,
        )


@frozen
class _TableAfterWrite:
    delta_table: deltalake.DeltaTable
    # Sampled every `FILE_COUNT_LOG_SAMPLE_EVERY` batches, so None for most batches.
    file_count: int | None
    internal_schema: HogQLSchema


def _describe_written_table(
    batch: BatchContext, written: batch_write.WrittenTable, pa_table: pa.Table
) -> _TableAfterWrite:
    """The table after the write, its sampled file count, and the HogQL schema to register."""
    export_signal = batch.signal
    delta_table = written.table

    # file_count is the signal that shows a table fragmenting during a long load, so it stays —
    # but listing every file costs O(files in table), which is the very thing it measures. Sample
    # it instead: the trend is what matters, and the version is cheap enough to log every batch.
    sample_file_count = export_signal.batch_index % FILE_COUNT_LOG_SAMPLE_EVERY == 0
    file_count = (
        batch_write.file_count_after_write(delta_table, batch.table_ref, written.deltalite_file_count_change)
        if sample_file_count
        else None
    )

    # The handle `write` returns can be one deltalite commit behind the log. Column names and
    # types cannot differ across that commit, so the schema below reads it as is; a file list
    # can, so the readers of one go through the ref, which catches the handle up first. The
    # sampled count needs that read only when the commit's own numbers cannot give it: batch 0
    # is a sample, so the read would otherwise cost each run a log listing.
    with batch.timer.step("post_write"):
        if (sample_file_count and file_count is None) or partial_loading.partial_data_loading_applies(
            export_signal, batch.schema, batch.job
        ):
            current_delta_table = async_to_sync(batch.table_ref.get_delta_table)()
            if current_delta_table is not None:
                delta_table = current_delta_table
            if sample_file_count and file_count is None:
                file_count = len(delta_table.file_uris())

        internal_schema = HogQLSchema()
        # Build from the Delta table schema first to cover all columns from
        # all batches, then overlay the current batch for JSON detection.
        internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(delta_table.schema()))
        internal_schema.add_pyarrow_table(pa_table)

    return _TableAfterWrite(delta_table=delta_table, file_count=file_count, internal_schema=internal_schema)


def _complete_finished_runs(batch: BatchContext, internal_schema: HogQLSchema) -> list[ExportSignalMessage]:
    """Complete every run whose final batch landed in this write, in load order. Returns those runs."""
    export_signal = batch.signal
    finals = batch.batches.final_runs()
    if not finals and rebuild_compaction.rebuild_compaction_due(
        export_signal, batch.schema, batch.job, batch.batches.members
    ):
        rebuild_compaction.compact_during_rebuild_run(batch)
    cursor_promotion.promote_loaded_prefixes(list(batch.batches.constituents), finals, batch.schema)
    for run_signal in finals:
        run_job = batch.job if run_signal.job_id == export_signal.job_id else _load_job(run_signal.job_id)
        run_schema = run_job.schema
        if run_schema is None:
            raise ValueError(f"ExternalDataJob {run_signal.job_id} has no schema")
        run_completion.finalize_run(
            run_signal,
            job=run_job,
            schema=run_schema,
            delta_table_ref=batch.table_ref,
            internal_schema=internal_schema,
            verify_ownership=batch.verify_ownership,
        )
    return finals


def _retain_table_handle(batch: BatchContext, finals: list[ExportSignalMessage]) -> None:
    # A run that completed here ran its post-load maintenance, and the next run can reset the
    # table, so only a write that stays inside one unfinished run hands its handle on.
    if finals or batch.signal.cdc_write_mode is not None or not batch.batches.spans_one_run:
        return
    open_table = batch.table_ref.pop_cached_table()
    if open_table is not None:
        GROUP_TABLE_HANDLES.retain(
            batch.signal, open_table, last_batch_index=max(index for _, index in batch.batches.members)
        )
