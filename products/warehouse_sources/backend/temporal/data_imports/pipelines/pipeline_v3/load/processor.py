import uuid
import socket
import asyncio
import dataclasses
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from django.conf import settings
from django.db import close_old_connections, transaction

import pyarrow as pa
import deltalake as deltalake
import structlog
import pyarrow.compute as pc
import posthoganalytics
from asgiref.sync import async_to_sync
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from posthog.hogql.database.models import StringJSONDatabaseField

from posthog.exceptions_capture import capture_exception
from posthog.utils import get_machine_id

from products.data_warehouse.backend.facade.api import update_external_job_status
from products.warehouse_sources.backend.ad_hoc_sync import resume_schedule_after_ad_hoc_run
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    attempt_of,
    sync_frequency_interval_to_sync_frequency,
)
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    CDC_OP_COLUMN,
    CDC_TIMESTAMP_COLUMN,
    CURRENT_HISTORY_PARTITION,
    TOAST_OMITTED_COLUMN,
    enrich_delete_rows,
    enrich_toast_omitted_rows,
    history_naming_of,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.companion_jobs import (
    COMPANION_RUN_SUFFIX,
    run_completed_on_every_table,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import (
    SCD2_APPEND_MODE,
    has_engine_seq,
    resolve_batch,
    verify_delete_enrichment,
)
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    finalize_history_lane,
    stage_history_batch,
    stages_history,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
    PostLoadResult,
    finalize_sync_bookkeeping,
    run_post_load_operations,
    supports_partial_data_loading,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    SchemaColumnTypeChangedException,
    evolve_pyarrow_schema,
    pyarrow_schema_from_arrow_exportable,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.auto_widen_resync import (
    maybe_schedule_auto_widen_resync,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import DeltaMaintenance
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.memory_governor import get_governor
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.rss_sampler import RssPeakSampler
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.scd2 import Scd2DeltaWriter
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer import (
    DeltaWriter,
    commit_members_tag,
    dedupe_incremental_batch,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    append_partition_key_to_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.post_load_phases import (
    post_load_phase,
    record_post_load_phases,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
    validate_schema_and_update_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.coalescing import (
    CoalesceMember,
    runs_in_order,
    set_violation,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.append_rollback import (
    UnfinishedAppendRuns,
    clear_append_run_marker,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_steps import (
    BatchStepTimer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.history_projection import (
    HistoryProjection,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency import (
    is_batch_already_processed,
    mark_batch_as_processed,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    CDC_BATCH_ROWS,
    CDC_DELETE_ENRICHMENT_VIOLATIONS_TOTAL,
    CDC_FRESHNESS_SECONDS,
    CDC_MERGE_DURATION_SECONDS,
    CDC_SEQ_GUARD_ROWS_DROPPED_TOTAL,
    CDC_TABLE_FILE_COUNT,
    CDC_TABLE_MODES,
    DELTA_COMPACT_DURING_REBUILD_TOTAL,
    DELTA_ROWS_WRITTEN_TOTAL,
    DELTA_WRITE_DURATION_SECONDS,
    IDEMPOTENCY_HIT_TOTAL,
    INCOMPLETE_RUN_COMPLETIONS_REFUSED_TOTAL,
    LOADED_PREFIX_PROMOTION_TOTAL,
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
    SyncTypeLiteral,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.replace_scope import ReplaceScopeRun
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import (
    read_parquet,
    read_parquet_first_values,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    release_v3_pipeline_lock,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.table_rebuild import TableRebuildRun
from products.warehouse_sources.backend.temporal.data_imports.row_tracking import finish_row_tracking
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_schema_flag_enabled
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import merge_cursor_payloads
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import (
    delete_consumed_webhook_files,
)
from products.warehouse_sources.backend.temporal.data_imports.util import prepare_s3_files_for_querying
from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase, workload_reporting
from products.warehouse_sources_queue.backend.core.batch_consumer import CoalescingDeclined, OwnershipLostError
from products.warehouse_sources_queue.backend.core.jobs_db import BatchQueue

logger = structlog.get_logger(__name__)

# Batch interval at which `batch_written_to_delta_lake` carries a file count. Frequent enough to
# show a table fragmenting over a multi-hundred-batch load, rare enough that the listing it needs
# stays off the per-batch path.
FILE_COUNT_LOG_SAMPLE_EVERY = 100
# The check lists the add-file sizes of the open snapshot, O(files in table), so it skips most batches.
REBUILD_COMPACT_CHECK_EVERY = 10
REBUILD_COMPACTION_FLAG = "warehouse-rebuild-run-compaction"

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


def _get_write_type(sync_type: SyncTypeLiteral) -> Literal["incremental", "full_refresh", "append"]:
    """Convert sync type to write type for DeltaTableRef."""
    if sync_type in ("incremental", "cdc"):
        return "incremental"
    elif sync_type == "append":
        return "append"
    return "full_refresh"


def _read_existing_rows_by_first_pk(
    existing_delta_table: deltalake.DeltaTable,
    first_pk: str,
    first_components: list[Any],
    partition: tuple[str, str] | None = None,
) -> pa.Table:
    """Read the existing rows whose `first_pk` value is in `first_components`.

    Prefers Delta filter pushdown (prunes files, cheap). pyarrow >= 21 materializes
    string columns as `string_view`, whose `equal`/`greater_equal` compute kernels are
    unimplemented, so pushing an `in` predicate down onto a string primary key raises
    `ArrowNotImplementedError`. When that happens, read the table and filter in PyArrow
    after casting the key to `string`, which has working kernels.

    `partition` limits both reads to one partition, as `(column, value)`.
    """
    partitions = None if partition is None else [(partition[0], "=", partition[1])]
    try:
        return existing_delta_table.to_pyarrow_table(filters=[(first_pk, "in", first_components), *(partitions or [])])
    except pa.lib.ArrowNotImplementedError:
        logger.warning("cdc_delete_enrichment_pushdown_fallback", primary_key=first_pk)
        existing = existing_delta_table.to_pyarrow_table(partitions=partitions)
        key = existing.column(first_pk).cast(pa.string())
        wanted = pa.array(first_components, pa.string())
        return existing.filter(pc.is_in(key, value_set=wanted))


def _enrich_cdc_rows(
    pa_table: pa.Table,
    *,
    primary_keys: list[str] | None,
    cdc_write_mode: str | None,
    existing_delta_table: deltalake.DeltaTable | None,
    batch_index: int,
    verify_deletes: bool = False,
) -> pa.Table:
    """Cross-batch CDC enrichment against the existing DeltaLake state.

    Batch-internal enrichment was already applied in the extraction activity; this
    fills what only the target table knows:
    - DELETE rows with no preceding INSERT/UPDATE for the same PK in the batch.
    - Unchanged-TOAST (omitted) UPDATE columns whose last value is not in the batch.

    Always strips TOAST_OMITTED_COLUMN before returning — it is transport metadata
    for this enrichment and must never reach DeltaLake.
    """
    if cdc_write_mode is None:
        return pa_table

    if primary_keys and existing_delta_table is not None and CDC_OP_COLUMN in pa_table.column_names:
        present_pks = [col for col in primary_keys if col in pa_table.column_names]
        if present_pks:
            ops = pa_table.column(CDC_OP_COLUMN).to_pylist()
            pk_arrays = [pa_table.column(col).to_pylist() for col in present_pks]
            delete_key_set: set[tuple[Any, ...]] = set()
            for i, op in enumerate(ops):
                if op == "D":
                    delete_key_set.add(tuple(arr[i] for arr in pk_arrays))

            toast_key_set: set[tuple[Any, ...]] = set()
            if TOAST_OMITTED_COLUMN in pa_table.column_names:
                omitted_lists = pa_table.column(TOAST_OMITTED_COLUMN).to_pylist()
                for i, omitted in enumerate(omitted_lists):
                    if omitted:
                        toast_key_set.add(tuple(arr[i] for arr in pk_arrays))

            enrich_key_set = delete_key_set | toast_key_set
            if enrich_key_set:
                logger.debug(
                    "cdc_delete_enrichment",
                    delete_row_count=len(delete_key_set),
                    toast_omitted_row_count=len(toast_key_set),
                    primary_key_count=len(present_pks),
                    cdc_write_mode=cdc_write_mode,
                    batch_index=batch_index,
                )
                # Delta-rs: single-column IN avoids tuple filters (weak NULL semantics).
                # For composite PKs that IN is a superset — narrow in PyArrow below.
                first_pk = present_pks[0]
                first_components = list({t[0] for t in enrich_key_set})
                history = history_naming_of(pa_table.column_names) if cdc_write_mode == "scd2_append" else None
                # The open rows of a partitioned history table all sit in its current partition.
                partition_column = history.partition_column if history is not None else None
                current_partition = (
                    (partition_column, CURRENT_HISTORY_PARTITION)
                    if partition_column is not None
                    and partition_column in (existing_delta_table.metadata().partition_columns or [])
                    else None
                )
                existing_rows = _read_existing_rows_by_first_pk(
                    existing_delta_table, first_pk, first_components, current_partition
                )

                # For composite PKs the IN filter is a superset — narrow to exact matches.
                if len(present_pks) > 1 and existing_rows.num_rows > 0:
                    if all(col in existing_rows.column_names for col in present_pks):
                        ex_pk_arrays = [existing_rows.column(col).to_pylist() for col in present_pks]
                        match_indices = [
                            j
                            for j in range(existing_rows.num_rows)
                            if tuple(arr[j] for arr in ex_pk_arrays) in enrich_key_set
                        ]
                        # Explicit int64 so an empty result doesn't infer a null-typed index array.
                        existing_rows = existing_rows.take(pa.array(match_indices, type=pa.int64()))
                    else:
                        existing_rows = existing_rows.take(pa.array([], type=pa.int64()))

                # For SCD2 tables, keep only "current" rows (valid_to IS NULL) so we
                # enrich with the most recent state rather than a historical one.
                if (
                    history is not None
                    and existing_rows.num_rows > 0
                    and history.valid_to in existing_rows.column_names
                ):
                    existing_rows = existing_rows.filter(pc.is_null(existing_rows.column(history.valid_to)))

                # TOAST fill first so DELETE enrichment copies resolved values,
                # not the nulls standing in for omitted columns.
                pa_table = enrich_toast_omitted_rows(pa_table, primary_keys, existing_rows)
                pa_table = enrich_delete_rows(pa_table, primary_keys, existing_rows, history)

                # Only place the previous state is still in hand to compare against.
                if verify_deletes and delete_key_set:
                    report = verify_delete_enrichment(pa_table, present_pks, existing_rows, history)
                    if not report.ok:
                        CDC_DELETE_ENRICHMENT_VIOLATIONS_TOTAL.inc(report.rows_with_nulled_columns)
                        logger.warning(
                            "cdc_delete_enrichment_violation",
                            delete_rows_checked=report.delete_rows_checked,
                            rows_with_nulled_columns=report.rows_with_nulled_columns,
                            columns=list(report.columns),
                            cdc_write_mode=cdc_write_mode,
                            batch_index=batch_index,
                        )

    if TOAST_OMITTED_COLUMN in pa_table.column_names:
        pa_table = pa_table.drop_columns([TOAST_OMITTED_COLUMN])

    return pa_table


def _resolve_cdc_positions(
    pa_table: pa.Table,
    *,
    primary_keys: list[str],
    cdc_write_mode: str | None,
) -> pa.Table:
    """Collapse a merge batch to one row per key — the write engine rejects duplicates."""
    if not has_engine_seq(pa_table):
        return pa_table

    pa_table, stats = resolve_batch(
        pa_table,
        primary_keys,
        cdc_write_mode=cdc_write_mode,
    )
    if stats.duplicate_key:
        CDC_SEQ_GUARD_ROWS_DROPPED_TOTAL.labels(reason="duplicate_key").inc(stats.duplicate_key)

    return pa_table


def _apply_partitioning(
    export_signal: ExportSignalMessage,
    pa_table: pa.Table,
    existing_delta_table: deltalake.DeltaTable | None,
    schema: ExternalDataSchema,
) -> pa.Table:
    """Apply partitioning to the table if configured."""
    partition_keys = export_signal.partition_keys

    if not partition_keys:
        logger.debug("No partition keys, skipping partitioning")
        return pa_table

    if existing_delta_table:
        # Check the table's *partition columns* — not its schema columns. A delta
        # table can contain `_ph_partition_key` in its schema without being
        # partitioned by it (e.g. leftover from a prior write that included the
        # column but was committed with `partition_by=None`). Writing with
        # `partition_by=PARTITION_KEY` in that case raises
        # `DeltaError: Specified table partitioning does not match table partitioning`.
        partition_columns = getattr(existing_delta_table.metadata(), "partition_columns", None) or []
        if PARTITION_KEY not in partition_columns:
            logger.debug("Delta table already exists without partitioning, skipping partitioning")
            return pa_table

    partition_result = append_partition_key_to_table(
        table=pa_table,
        partition_count=export_signal.partition_count,
        partition_size=export_signal.partition_size,
        partition_keys=partition_keys,
        partition_mode=export_signal.partition_mode,
        partition_format=export_signal.partition_format,
        logger=logger,
    )

    if partition_result is not None:
        pa_table = partition_result.table

        if (
            not schema.partitioning_enabled
            or schema.partition_mode != partition_result.partition_mode
            or schema.partition_format != partition_result.partition_format
            or schema.partitioning_keys != partition_result.partition_keys
        ):
            logger.debug(
                f"Setting partitioning_enabled on schema with: partition_keys={partition_keys}. partition_count={export_signal.partition_count}. partition_mode={partition_result.partition_mode}. partition_format={partition_result.partition_format}"
            )
            schema.set_partitioning_enabled(
                partition_result.partition_keys,
                export_signal.partition_count,
                export_signal.partition_size,
                partition_result.partition_mode,
                partition_result.partition_format,
            )

    return pa_table


def _dedupe_before_write(pa_table: pa.Table, primary_keys: list[str]) -> pa.Table:
    """Drop the rows that `DeltaWriter.write` would drop, before the batch goes to the writer.

    The writer deduplicates too, but its caller holds the batch until the write returns. If only
    the writer deduplicated, the batch as read and its deduplicated copy would both stay in memory
    for the whole upsert. The caller rebinds its batch to this result, so the batch as read is freed
    first, and a set holds one Arrow copy of its rows through the write (see `_ARROW_COPIES_HELD`).

    This keys on the partition column whenever the batch has one. The writer keys on it only when
    the table is partitioned by it, so these keys are never fewer than the keys of the writer. The
    last row of each writer key is also the last row of its key here, so the rows that land do not
    change. When both use the same keys, the pass in the writer finds no repeated key and makes no
    copy.
    """
    deduped, dedupe_keys = dedupe_incremental_batch(
        pa_table, primary_keys, use_partitioning=PARTITION_KEY in pa_table.column_names
    )
    dropped = pa_table.num_rows - deduped.num_rows
    if dropped > 0:
        logger.warning(
            "dropped_duplicate_primary_key_rows",
            dropped=dropped,
            dedupe_keys=dedupe_keys,
            batch_rows=pa_table.num_rows,
        )
    return deduped


def _partial_data_loading_applies(
    export_signal: ExportSignalMessage, schema: ExternalDataSchema, job: ExternalDataJob
) -> bool:
    """Whether this batch feeds partial data loading (first-ever sync of a new table, Stripe only).

    A reset or full refresh also loads the table from empty, but readers already query that
    table. It keeps its served copy until the final batch publishes the complete new one, so a
    reader never sees part of the rows. Only a table that this job created publishes each batch.

    Read before the write as well as after: `previous_file_uris` only exists to serve this
    feature, and collecting it means listing every file in the table. A history table never feeds
    it: partial loading publishes into the schema's own table, and incremental history batches go to
    a staging table first.
    """
    if (
        not export_signal.is_first_ever_sync
        or export_signal.cdc_write_mode == SCD2_APPEND_MODE
        or not supports_partial_data_loading(schema)
    ):
        return False
    served_table = schema.table
    return served_table is None or served_table.created_at >= job.created_at


def _rebuild_compaction_due(
    export_signal: ExportSignalMessage,
    schema: ExternalDataSchema,
    job: ExternalDataJob,
    members: list[tuple[str, int]],
) -> bool:
    """Whether this write of a rebuild run checks the table for compaction (see `compact_during_rebuild`).

    A rebuild run (first sync, reset, full refresh) loads the table from empty, so a compaction
    rewrites only files of the same run. A run that adds to an existing table would compact files
    from before it, which the rollback of an unfinished append run restores.
    Not for CDC: each CDC run is short and ends with its own post-load pass.
    Not for partial data loading: it publishes the files of each batch, and a compaction replaces them.
    """
    return (
        (export_signal.is_first_ever_sync or export_signal.sync_type == "full_refresh")
        and export_signal.cdc_write_mode is None
        and not _partial_data_loading_applies(export_signal, schema, job)
        and all(run_uuid == export_signal.run_uuid for run_uuid, _ in members)
        and any(index > 0 and index % REBUILD_COMPACT_CHECK_EVERY == 0 for _, index in members)
        and is_schema_flag_enabled(schema, REBUILD_COMPACTION_FLAG)
    )


async def _handle_partial_data_loading(
    export_signal: ExportSignalMessage,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table: deltalake.DeltaTable,
    previous_file_uris: list[str],
    internal_schema: HogQLSchema,
) -> None:
    """Make data available for querying during first-ever sync for Stripe sources."""
    if not _partial_data_loading_applies(export_signal, schema, job):
        return

    current_file_uris = delta_table.file_uris()

    if export_signal.batch_index == 0:
        new_file_uris = current_file_uris
    else:
        new_file_uris = list(set(current_file_uris) - set(previous_file_uris))
        modified_files = set(previous_file_uris) - set(current_file_uris)
        if modified_files:
            logger.warning(
                "Found modified files during first sync, skipping partial data loading",
                batch_index=export_signal.batch_index,
                modified_count=len(modified_files),
            )
            capture_exception(Exception(f"Found {len(modified_files)} modified delta files during first sync"))
            return

    if not new_file_uris:
        logger.debug("No new files to make queryable", batch_index=export_signal.batch_index)
        return

    logger.debug(
        "partial_data_loading",
        batch_index=export_signal.batch_index,
        new_file_count=len(new_file_uris),
        cumulative_row_count=export_signal.cumulative_row_count,
    )

    queryable_folder = await prepare_s3_files_for_querying(
        folder_path=job.folder_path(),
        table_name=export_signal.resource_name,
        file_uris=new_file_uris,
        delete_existing=(export_signal.batch_index == 0),
        use_timestamped_folders=False,
        logger=logger,
    )

    await validate_schema_and_update_table(
        run_id=str(job.id),
        team_id=job.team_id,
        schema_id=schema.id,
        table_schema_dict=internal_schema.to_hogql_types(),
        row_count=export_signal.cumulative_row_count,
        queryable_folder=queryable_folder,
        table_format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
        primary_keys=export_signal.primary_keys,
    )

    logger.debug(
        "partial_data_loading_complete",
        batch_index=export_signal.batch_index,
        queryable_folder=queryable_folder,
    )


def _file_count_after_write(
    delta_table: deltalake.DeltaTable, delta_table_ref: DeltaTableRef, deltalite_file_count_change: int | None
) -> int | None:
    """The table's file count after the write, from memory, or None when the handle cannot give it.

    A handle at the newest known version has the count. A handle one commit behind is behind by the
    deltalite commit of this write, whose added and removed files give the difference. Any other
    distance means a commit this process did not make, so the caller must read the log.
    """
    try:
        commits_behind = delta_table_ref.latest_known_version(delta_table) - delta_table.version()
    except Exception:
        return None
    if commits_behind == 0:
        return len(delta_table.file_uris())
    if commits_behind == 1 and isinstance(deltalite_file_count_change, int):
        return len(delta_table.file_uris()) + deltalite_file_count_change
    return None


def _oldest_cdc_commit_time(pa_table: pa.Table) -> datetime | None:
    """The source commit time of the batch's oldest change, or None when no row carries one."""
    if CDC_TIMESTAMP_COLUMN not in pa_table.column_names:
        return None
    column = pa_table.column(CDC_TIMESTAMP_COLUMN)
    if not pa.types.is_timestamp(column.type):
        return None
    oldest = pc.min(column).as_py()
    if oldest is None:
        return None
    return oldest.replace(tzinfo=UTC) if oldest.tzinfo is None else oldest


def _sync_frequency_label(interval: timedelta | None) -> str:
    try:
        return sync_frequency_interval_to_sync_frequency(interval) or "never"
    except ValueError:
        return "other"


def _record_cdc_load_metrics(
    *,
    schema: ExternalDataSchema,
    cdc_write_mode: str | None,
    rows: int,
    write_seconds: float | None,
    file_count: int | None,
    oldest_commit_time: datetime | None,
) -> None:
    # The create payload can store any string as the table mode, so an unknown one must not add series.
    table_mode = schema.cdc_table_mode if schema.cdc_table_mode in CDC_TABLE_MODES else "unknown"
    # A streaming table loads on its own sync schedule, which sets most of its freshness.
    labels = {
        "table_mode": table_mode,
        "write_mode": cdc_write_mode or "none",
        "sync_frequency": _sync_frequency_label(schema.sync_frequency_interval),
    }
    CDC_BATCH_ROWS.labels(**labels).observe(rows)
    if write_seconds is not None:
        CDC_MERGE_DURATION_SECONDS.labels(**labels).observe(write_seconds)
    if file_count is not None:
        CDC_TABLE_FILE_COUNT.labels(**labels).observe(file_count)
    if oldest_commit_time is not None:
        CDC_FRESHNESS_SECONDS.labels(**labels).observe(
            max(0.0, (datetime.now(UTC) - oldest_commit_time).total_seconds())
        )


def _run_post_load_for_already_processed_batch(export_signal: ExportSignalMessage) -> PostLoadResult:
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


def _mark_job_completed(export_signal: ExportSignalMessage, after_completion: Callable[[], None] | None = None) -> None:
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
            _promote_staged_cursor(export_signal)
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
        _resume_schedule_after_ad_hoc_run(export_signal)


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


# tonic's timeout layer cancels a call that outruns the client's per-request RPC deadline and
# surfaces it as status CANCELLED with the message "Timeout expired" — the client-side analog of
# DEADLINE_EXCEEDED above — and a connection closed mid-request as CANCELLED with "operation was
# canceled". Match the phrase rather than the whole status so a genuine cancellation still
# surfaces. Same phrases the data-imports source client (sources/temporalio/temporalio.py) and the
# Temporal schedule helpers (posthog/temporal/common/schedule.py) treat as transient.
_RETRYABLE_RPC_MESSAGES_BY_STATUS: dict[RPCStatusCode, tuple[str, ...]] = {
    RPCStatusCode.CANCELLED: ("Timeout expired", "operation was canceled"),
}


def _is_retryable_temporal_rpc_error(exc: BaseException) -> bool:
    # These fire-and-forget starts run outside a Temporal workflow, so unlike
    # `workflow.start_child_workflow` they get none of the server-side retry a durable
    # workflow command would have — a bare client RPC timeout would otherwise drop the
    # trigger permanently.
    if isinstance(exc, RPCError):
        if exc.status in (RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.UNAVAILABLE):
            return True
        if any(phrase in exc.message for phrase in _RETRYABLE_RPC_MESSAGES_BY_STATUS.get(exc.status, ())):
            return True

    # `async_connect()` runs before any service client exists, so a transient failure to
    # reach the Temporal frontend (DNS blip, connection refused/reset) surfaces as the Rust
    # bridge's untyped RuntimeError rather than an RPCError — treat it the same way.
    return isinstance(exc, RuntimeError) and str(exc).startswith("Failed client connect:")


@retry(
    retry=retry_if_exception(_is_retryable_temporal_rpc_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential_jitter(initial=1, max=5),
    reraise=True,
)
def _resume_schedule_with_retry(export_signal: ExportSignalMessage) -> bool:
    return resume_schedule_after_ad_hoc_run(export_signal.schema_id, export_signal.team_id, export_signal.job_id)


def _resume_schedule_after_ad_hoc_run(export_signal: ExportSignalMessage) -> None:
    try:
        if _resume_schedule_with_retry(export_signal):
            logger.info(
                "schedule_resumed_after_ad_hoc_run",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                external_data_job_id=export_signal.job_id,
            )
    except Exception as e:
        # The job is already Completed, so a failed unpause must not fail and retry the batch.
        logger.error(
            "failed_to_resume_schedule_after_ad_hoc_run",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)


def _ducklake_registration_allowed(team_id: int) -> bool | None:
    """Shadow of the registration gate's first condition, logged with the start. None when it cannot answer."""
    try:
        from posthog.models import Team

        from products.managed_warehouse.backend.facade.access import data_imports_registration_allowed

        organization_id = Team.objects.only("organization_id").get(id=team_id).organization_id
        return data_imports_registration_allowed(str(organization_id))
    except Exception:
        logger.warning("ducklake_registration_precheck_failed", team_id=team_id, exc_info=True)
        return None


def _trigger_ducklake_register_data_imports(export_signal: ExportSignalMessage, prepared_queryable_folder: str) -> None:
    """Fire-and-forget start of `ducklake-register.data-imports` after a V3 final batch lands.

    V2 triggers this as a child workflow after `import_data_activity_sync`, but V3's
    `external-data-job` ends at extraction — the prepared Parquet generation only exists
    once this consumer's post-load operations prepare it, so the trigger lives here
    instead. The child starts only when this consumer's `*_load` deployment has Temporal
    client env vars configured; without them the trigger is skipped (load still succeeds).
    """
    if (
        export_signal.cdc_write_mode == "scd2_append"
        or export_signal.sync_type == "cdc"
        or IDENTITY_PROJECTION not in export_signal.projections
    ):
        # CDC finals land once per flush tick, so registering each one would copy a full
        # prepared generation into DuckLake continuously. An `incremental_merge` tick does
        # advance schema.table, so this leaves CDC schemas out of per-generation
        # registration entirely — a deliberate gap until that cadence is worked out.
        # scd2_append writes go to the _cdc companion, which the registration's staleness
        # check discards anyway.
        return

    try:
        from posthog.temporal.common.client import async_connect

        from products.managed_warehouse.backend.facade.temporal import (
            DuckLakeRegisterDataImportsInputs,
            DuckLakeRegisterDataImportsWorkflow,
            build_register_data_imports_workflow_id,
        )

        # Connect and start inside one event loop: sync_connect() builds the client in
        # asgiref's loop, and the start would then run on the loop async_to_sync spins up
        # here. Start is fire-and-forget — we only need the start ack, not the result.
        @retry(
            retry=retry_if_exception(_is_retryable_temporal_rpc_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1, max=5),
            reraise=True,
        )
        async def _start() -> None:
            temporal = await async_connect()
            await temporal.start_workflow(
                DuckLakeRegisterDataImportsWorkflow.run,
                DuckLakeRegisterDataImportsInputs(
                    team_id=export_signal.team_id,
                    job_id=export_signal.job_id,
                    schema_id=uuid.UUID(export_signal.schema_id),
                    prepared_queryable_folder=prepared_queryable_folder,
                ),
                id=build_register_data_imports_workflow_id(
                    team_id=export_signal.team_id,
                    schema_id=export_signal.schema_id,
                ),
                task_queue=settings.DUCKLAKE_TASK_QUEUE,
            )

        async_to_sync(_start)()
        # After the start, so a deployment that cannot start workflows pays nothing for the shadow.
        registration_allowed = _ducklake_registration_allowed(export_signal.team_id)
        logger.info(
            "ducklake_registration_workflow_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            registration_allowed=registration_allowed,
        )
    except WorkflowAlreadyStartedError:
        # The id is one per schema, so a collision means a register is already
        # in flight. The next import after that run finishes can start.
        logger.info(
            "ducklake_registration_workflow_already_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except Exception as e:
        logger.error(
            "failed_to_start_ducklake_registration_workflow",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)


def _trigger_post_import_workflow(export_signal: ExportSignalMessage, table_size_written: bool = False) -> None:
    """Fire-and-forget start of `data-import-post-import` after a V3 final batch lands.

    V2 starts the same workflow from `external-data-job` after the COMPLETED status
    write, but on V3 that workflow ends at extraction — the loaded table only exists
    once this consumer's post-load operations and job completion finish, so the trigger
    lives here instead. Same tolerance as `_trigger_ducklake_register_data_imports`: the
    start only happens when this `*_load` deployment has Temporal client env vars
    configured; any failure is logged and captured without failing the load.
    """
    if (
        export_signal.cdc_write_mode == "scd2_append"
        or export_signal.sync_type == "cdc"
        or IDENTITY_PROJECTION not in export_signal.projections
    ):
        # CDC finals land once per flush tick; running the post-import fan-out on every
        # tick would spam these steps continuously. This also mirrors the pre-existing
        # workflow behavior: CDC streaming schemas return early from `external-data-job`
        # with skip_post_import_activities, so these steps never ran per tick there
        # either. Deliberate gap, same as the DuckLake registration trigger above.
        return

    try:
        from posthog.temporal.common.client import async_connect

        from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
            PostImportWorkflow,
            PostImportWorkflowInputs,
            build_post_import_workflow_id,
        )

        # Connect and start inside one event loop (see the DuckLake trigger above).
        # ALLOW_DUPLICATE_FAILED_ONLY keyed by job id: a redelivered final batch can't
        # double-run a completed post-import, but can retry a failed one.
        @retry(
            retry=retry_if_exception(_is_retryable_temporal_rpc_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1, max=5),
            reraise=True,
        )
        async def _start() -> None:
            temporal = await async_connect()
            await temporal.start_workflow(
                PostImportWorkflow.run,
                PostImportWorkflowInputs(
                    team_id=export_signal.team_id,
                    job_id=export_signal.job_id,
                    schema_id=export_signal.schema_id,
                    source_id=export_signal.source_id,
                    table_size_written=table_size_written,
                ),
                id=build_post_import_workflow_id(export_signal.job_id),
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                task_queue=settings.DATA_WAREHOUSE_TASK_QUEUE,
            )

        async_to_sync(_start)()
        logger.info(
            "post_import_workflow_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "post_import_workflow_already_started",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
        )
    except Exception as e:
        logger.error(
            "failed_to_start_post_import_workflow",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            external_data_job_id=export_signal.job_id,
            exc_info=True,
        )
        capture_exception(e)


def _promote_staged_cursor(export_signal: ExportSignalMessage) -> None:
    # Runs inside the completion transaction; failures roll it back so the batch retries.
    # A descending source stages the newest value of its run from the first batch, so a resumed
    # attempt can start from it. That staged `last_value` sits above rows that are not loaded yet,
    # so it must be promoted only here, when the final batch completes the job. A run that completes
    # outside the loader (a run with zero batches) must not promote it.
    schema = ExternalDataSchema.objects.get(id=export_signal.schema_id, team_id=export_signal.team_id)
    # The tables of a `both` run share one read, and each completes its own job. The last one to complete
    # promotes the cursor, so a table that failed reads the run's rows again on the next sync. Each
    # completion holds the schema row's lock, so the second one reads the first as committed.
    run_uuid = export_signal.run_uuid
    if export_signal.sync_type == "incremental":
        if not run_completed_on_every_table(export_signal.job_id, export_signal.team_id):
            logger.info(
                "staged_cursor_waits_for_companion_table",
                run_uuid=export_signal.run_uuid,
                team_id=export_signal.team_id,
                external_data_job_id=export_signal.job_id,
                external_data_schema_id=export_signal.schema_id,
            )
            return
        run_uuid = run_uuid.removesuffix(COMPANION_RUN_SUFFIX)

    def merge_source_cursors(current: Any, candidate: Any) -> dict[str, Any]:
        source = SourceRegistry.get_source(schema.source.source_type)
        return merge_cursor_payloads(source, current, candidate, logger)

    promoted = schema.promote_staged_incremental_values(run_uuid, merge_source_cursors=merge_source_cursors)
    if promoted:
        logger.info(
            "staged_cursor_promoted",
            run_uuid=export_signal.run_uuid,
            team_id=export_signal.team_id,
            external_data_job_id=export_signal.job_id,
            external_data_schema_id=export_signal.schema_id,
        )
    elif schema.should_use_incremental_field:
        # The watermark stays where it was, so the next run re-reads this run's window. A source with
        # no watermark at all re-reads its full history.
        logger.warning(
            "staged_cursor_missing",
            run_uuid=export_signal.run_uuid,
            team_id=export_signal.team_id,
            external_data_job_id=export_signal.job_id,
            external_data_schema_id=export_signal.schema_id,
        )


def _promote_loaded_prefixes(
    signals: list[ExportSignalMessage], finals: list[ExportSignalMessage], schema: ExternalDataSchema
) -> None:
    """Move the watermark over the loaded prefix of each run in this write that does not complete here.

    A run that completes here promotes its full staged cursor in its completion instead. A failed
    promotion only leaves the watermark lower, so it never fails the batch, which already landed.
    """
    if not settings.DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED:
        return
    if (schema.keeps_history and schema.cdc_table_mode == "both") or any(
        SCD2_PROJECTION in signal.projections for signal in signals
    ):
        # The history table loads apart from these batches, so only the run's completion moves the cursor.
        return
    completed = {signal.run_uuid for signal in finals}
    signals_by_run: dict[str, list[ExportSignalMessage]] = {}
    for signal in signals:
        if signal.sync_type == "incremental" and signal.cdc_write_mode is None and not signal.is_first_ever_sync:
            signals_by_run.setdefault(signal.run_uuid, []).append(signal)
    for run_uuid, run_signals in signals_by_run.items():
        if run_uuid in completed:
            continue
        try:
            outcome = _promote_loaded_prefix(run_signals, schema)
        except Exception as e:
            outcome = "error"
            capture_exception(e)
            logger.warning(
                "loaded_prefix_promotion_failed",
                team_id=run_signals[0].team_id,
                external_data_schema_id=run_signals[0].schema_id,
                run_uuid=run_uuid,
                exc_info=True,
            )
        if outcome is not None:
            LOADED_PREFIX_PROMOTION_TOTAL.labels(outcome=outcome).inc()


def _promote_loaded_prefix(run_signals: list[ExportSignalMessage], schema: ExternalDataSchema) -> str | None:
    """Promote the watermark that the last batch of this write recorded, when every earlier batch is loaded.

    Returns the metric outcome, or None for a batch that recorded no watermark.
    """
    head = run_signals[0]
    prefix = BatchQueue.get_loaded_prefix_sync(
        settings.WAREHOUSE_SOURCES_DATABASE_URL,
        team_id=head.team_id,
        schema_id=head.schema_id,
        run_uuid=head.run_uuid,
        first_batch_index=min(signal.batch_index for signal in run_signals),
        last_batch_index=max(signal.batch_index for signal in run_signals),
    )
    cursor = prefix.cursor
    if not isinstance(cursor, dict):
        return None
    field, value, job_rows_synced = cursor.get("field"), cursor.get("value"), cursor.get("job_rows_synced")
    if not isinstance(field, str) or value is None or not isinstance(job_rows_synced, int):
        return None
    if not prefix.is_complete:
        return "incomplete"
    moved = schema.promote_loaded_prefix_value(
        run_uuid=head.run_uuid, job_id=head.job_id, field=field, value=value, job_rows_synced=job_rows_synced
    )
    if not moved:
        return "kept"
    logger.info(
        "loaded_prefix_cursor_promoted",
        team_id=head.team_id,
        external_data_schema_id=head.schema_id,
        external_data_job_id=head.job_id,
        run_uuid=head.run_uuid,
        last_batch_index=max(signal.batch_index for signal in run_signals),
    )
    return "promoted"


def _mark_job_failed(export_signal: ExportSignalMessage, error: Exception) -> None:
    # Short-circuit if the job is already FAILED: redelivered DLQ'd messages
    # (the retry state stays in Redis until its 72h TTL) would otherwise spam
    # status updates and latest_error rewrites for a terminal job.
    existing = ExternalDataJob.objects.filter(
        id=export_signal.job_id, team_id=export_signal.team_id, status=ExternalDataJob.Status.FAILED
    ).first()
    if existing is not None:
        logger.info(
            "job_already_marked_failed",
            external_data_job_id=export_signal.job_id,
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
        )
        return

    update_external_job_status(
        job_id=export_signal.job_id,
        team_id=export_signal.team_id,
        status=ExternalDataJob.Status.FAILED,
        logger=logger,
        latest_error=str(error),
    )

    logger.info(
        "job_marked_failed",
        external_data_job_id=export_signal.job_id,
        team_id=export_signal.team_id,
        external_data_schema_id=export_signal.schema_id,
        error=str(error),
    )

    _release_pipeline_lock_for_job(export_signal)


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


def _complete_run(run_signal: ExportSignalMessage, post_load_result: PostLoadResult) -> None:
    """Mark the job completed, then start the DuckLake registration and post-import workflows."""
    report_phase("finalize")
    with post_load_phase("job_completion"):
        _mark_job_completed(run_signal)

    if post_load_result.queryable_folder:
        with post_load_phase("ducklake_trigger"):
            _trigger_ducklake_register_data_imports(run_signal, post_load_result.queryable_folder)

    with post_load_phase("post_import_trigger"):
        _trigger_post_import_workflow(run_signal, post_load_result.table_size_written)


def _load_job(job_id: str) -> ExternalDataJob:
    return ExternalDataJob.objects.prefetch_related("schema", "schema__source", "schema__table").get(id=job_id)


def _finalize_run(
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
            post_load_result = async_to_sync(run_post_load_operations)(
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
        if SCD2_PROJECTION in run_signal.projections:
            history_post_load = _publish_history_projection(run_signal, job, schema)
            post_load_result = post_load_result or history_post_load
        assert post_load_result is not None

        # Post-load can run minutes (compaction, S3 prep) — re-check before
        # completion promotes the cursor and releases the lock under a new owner.
        if verify_ownership is not None:
            verify_ownership()

        _complete_run(run_signal, post_load_result)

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
    export_signal = ExportSignalMessage.from_dict(message)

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
        _process_message_reported(message, export_signal, progress_callback, verify_ownership, attempt)


def combine_export_signals(signals: list[ExportSignalMessage]) -> ExportSignalMessage:
    """The message one write of several consecutive batches stands for.

    It starts where the first batch starts, so batch 0 keeps its overwrite and its partial-loading
    semantics, and it ends how the last batch ends, so a final batch in the set completes the run.
    When the set spans runs the message carries the first run's identity; each run's own completion
    comes from `final_run_signals`.
    """
    head, tail = signals[0], signals[-1]
    return dataclasses.replace(
        head,
        row_count=sum(signal.row_count for signal in signals),
        byte_size=sum(signal.byte_size for signal in signals),
        is_final_batch=tail.is_final_batch,
        total_batches=tail.total_batches,
        total_rows=tail.total_rows,
        data_folder=tail.data_folder or head.data_folder,
        schema_path=tail.schema_path or head.schema_path,
        cumulative_row_count=tail.cumulative_row_count,
    )


def final_run_signals(constituents: list[ExportSignalMessage]) -> list[ExportSignalMessage]:
    """One combined message per run whose last member of the set is its final batch, in load order.

    Each run completes on its own: its post-load, its job status and its cursor promotion happen
    in the order the runs were loaded, which is the order the loader would have completed them
    one batch at a time.
    """
    members = [CoalesceMember.from_signal(signal) for signal in constituents]
    finals: list[ExportSignalMessage] = []
    for run_uuid in runs_in_order(members):
        run_signals = [signal for signal in constituents if signal.run_uuid == run_uuid]
        if run_signals[-1].is_final_batch:
            finals.append(combine_export_signals(run_signals))
    return finals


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
    combined = combine_export_signals(signals)

    with workload_reporting(
        team_id=combined.team_id,
        schema_id=str(combined.schema_id),
        run_id=f"{combined.job_id}:load",
        host=socket.gethostname(),
        initial_phase="load",
    ):
        _process_message_reported(
            messages[0], combined, progress_callback, verify_ownership, attempt, constituents=signals
        )


def _process_external_destinations_only(
    export_signal: "ExportSignalMessage",
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    verify_ownership: Callable[[], None] | None,
) -> None:
    """Deliver a batch for a run that writes to external destinations only.

    Same lifecycle as any other run, minus everything Delta-specific. The batch is done when
    every destination has taken it, and the final batch completes the job.
    """

    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery import (  # noqa: PLC0415
        deliver_batch_to_destinations,
    )

    report_phase("deliver")
    deliver_batch_to_destinations(export_signal)

    if not export_signal.is_final_batch:
        return

    # Minutes may have passed, so re-check ownership before completion promotes the cursor.
    if verify_ownership is not None:
        verify_ownership()

    report_phase("finalize")
    # Sources read initial_sync_complete to switch from a full read to an incremental one, so
    # without it every run extracts the whole table again. The flag also moves a CDC table to
    # streaming, so only a run whose completion landed may set it.
    _mark_job_completed(
        export_signal,
        after_completion=lambda: async_to_sync(finalize_sync_bookkeeping)(job, schema, None, None, logger),
    )


def _read_constituents(constituents: list[ExportSignalMessage]) -> pa.Table:
    """Read every constituent's parquet file and concatenate them in load order.

    Batches of one run were converged onto one accumulated schema when they were staged, so they
    normally concatenate as they are; a later batch, or a later run, can still carry a column an
    earlier one lacked, which permissive promotion fills with nulls. Anything that still does not
    fit declines the set, since nothing has been written yet.

    The order matters: the writer keeps the last row per key, so a later run's row for a key an
    earlier run also carried is the one that lands.
    """
    tables = [read_parquet(signal.s3_path) for signal in constituents]
    try:
        return pa.concat_tables(tables, promote_options="permissive")
    except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError) as e:
        raise CoalescingDeclined(f"batch schemas do not concatenate: {e}") from e


def _compact_during_rebuild(
    delta_table_ref: DeltaTableRef, verify_ownership: Callable[[], None] | None, timer: BatchStepTimer
) -> None:
    if verify_ownership is not None:
        verify_ownership()
    report_phase("compact_during_rebuild")
    with timer.step("compact_during_rebuild"):
        outcome = async_to_sync(DeltaMaintenance(delta_table_ref).compact_during_rebuild)(
            settings.DATA_WAREHOUSE_REBUILD_COMPACT_MIN_REMOVABLE_FILES,
            settings.DATA_WAREHOUSE_REBUILD_COMPACT_MAX_PARTITIONS,
        )
    DELTA_COMPACT_DURING_REBUILD_TOTAL.labels(outcome=outcome).inc()


_KNOWN_PROJECTIONS = (IDENTITY_PROJECTION, SCD2_PROJECTION)


def _refuse_unsupported_projections(export_signal: ExportSignalMessage) -> None:
    if not export_signal.projections or set(export_signal.projections) - set(_KNOWN_PROJECTIONS):
        raise ValueError(
            f"Batch {export_signal.batch_index} of run {export_signal.run_uuid} asks for projections "
            f"{export_signal.projections}, and this loader writes only {list(_KNOWN_PROJECTIONS)}"
        )
    # A change stream and a lane's batch keep their history through their own write mode for now.
    if SCD2_PROJECTION in export_signal.projections and (
        export_signal.sync_type == "cdc" or export_signal.cdc_write_mode is not None
    ):
        raise ValueError(
            f"Batch {export_signal.batch_index} of run {export_signal.run_uuid} asks for {SCD2_PROJECTION} "
            f"with sync type {export_signal.sync_type} and write mode {export_signal.cdc_write_mode}"
        )


def _stage_history_projection(
    export_signal: ExportSignalMessage,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    verify_ownership: Callable[[], None] | None,
    attempt: int,
) -> pa.Table | None:
    """Stage this batch for the history table. Returns the batch it read, or None when it was staged already."""
    history = HistoryProjection(schema, job)
    if is_batch_already_processed(
        export_signal.team_id,
        export_signal.schema_id,
        export_signal.run_uuid,
        export_signal.batch_index,
        delta_table_ref=history.staging,
        is_first_attempt=attempt <= 1,
        projection=SCD2_PROJECTION,
    ):
        return None
    batch = read_parquet(export_signal.s3_path)
    stamped = history.stamp(batch)
    if verify_ownership is not None:
        verify_ownership()
    async_to_sync(history.stage)(stamped, export_signal)
    mark_batch_as_processed(
        export_signal.team_id,
        export_signal.schema_id,
        export_signal.run_uuid,
        export_signal.batch_index,
        projection=SCD2_PROJECTION,
    )
    return batch


def _publish_history_projection(
    run_signal: ExportSignalMessage, job: ExternalDataJob, schema: ExternalDataSchema
) -> PostLoadResult:
    """Write the run's staged versions into the history table and publish it."""
    return async_to_sync(HistoryProjection(schema, job).finalize_and_publish)(run_signal)


def _process_message_reported(
    message: Any,
    export_signal: "ExportSignalMessage",
    progress_callback: Callable[[], None] | None,
    verify_ownership: Callable[[], None] | None,
    attempt: int = 1,
    constituents: list[ExportSignalMessage] | None = None,
) -> None:
    # The (run, batch index) pairs this write stands for: one for an ordinary batch, every member for a set.
    members = (
        [(signal.run_uuid, signal.batch_index) for signal in constituents]
        if constituents is not None
        else [(export_signal.run_uuid, export_signal.batch_index)]
    )

    # Reconnect stale app-DB connections up front so the ORM queries below don't burn all batch attempts.
    close_old_connections()

    timer = BatchStepTimer()
    # Taken before any step that can raise, so a batch that fails leaves no handle for its retry.
    retained_table = GROUP_TABLE_HANDLES.take(export_signal, attempt=attempt)

    # Imported here, not at module scope: `load/__init__` imports this module, and delivery
    # imports `load.idempotency`, so a module-level import closes the cycle.
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery import (  # noqa: PLC0415
        deliver_batch_to_destinations,
        warehouse_is_a_destination,
    )

    try:
        _refuse_unsupported_projections(export_signal)

        # Build the helper early so the idempotency check can use it as a
        # delta-history fallback when the Redis dedup flag is missing — the case
        # where the writer crashed between `DeltaWriter.write` committing and
        # `mark_batch_as_processed` being called.
        with timer.step("job_load"):
            job = _load_job(export_signal.job_id)
        schema = job.schema
        if schema is None:
            raise ValueError(f"ExternalDataJob {export_signal.job_id} has no schema")

        delta_table_ref = DeltaTableRef(
            resource_name=export_signal.resource_name,
            job=job,
            logger=logger,
            is_first_sync=export_signal.is_first_ever_sync,
            # Batch 0 of a first sync writes the table, so only that batch expects to find none.
            expect_missing=export_signal.is_first_ever_sync and export_signal.batch_index == 0,
        )

        if SCD2_PROJECTION in export_signal.projections and not warehouse_is_a_destination(export_signal):
            raise ValueError(f"Run {export_signal.run_uuid} keeps history, which lives in the warehouse only")

        if not warehouse_is_a_destination(export_signal):
            # The customer asked for their data elsewhere and not here, so there is no delta
            # write, no table to register and no post-import to run.
            _process_external_destinations_only(export_signal, job, schema, verify_ownership)
            return

        append_runs = (
            UnfinishedAppendRuns(schema, delta_table_ref)
            if export_signal.sync_type == "append" and export_signal.cdc_write_mode is None
            else None
        )
        if append_runs is not None and any(append_runs.is_replaced_attempt(run_uuid) for run_uuid, _ in members):
            if constituents is not None:
                raise CoalescingDeclined("a batch belongs to an attempt that a later attempt replaced")
            logger.info(
                "append_batch_of_replaced_attempt_skipped",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
            )
            return

        if export_signal.sync_type == "incremental" and export_signal.cdc_write_mode is None:
            rebuild = TableRebuildRun(schema.sync_type_config)
            replace_run = ReplaceScopeRun(schema.sync_type_config)
            if any(rebuild.replaces(run_uuid) or replace_run.replaces(run_uuid) for run_uuid, _ in members):
                if constituents is not None:
                    raise CoalescingDeclined("a batch belongs to an attempt that a later attempt replaced")
                logger.info(
                    "rebuild_batch_of_replaced_attempt_skipped",
                    team_id=export_signal.team_id,
                    external_data_schema_id=export_signal.schema_id,
                    run_uuid=export_signal.run_uuid,
                    batch_index=export_signal.batch_index,
                )
                return

        history_batch: pa.Table | None = None
        if SCD2_PROJECTION in export_signal.projections:
            # Staged before the table is written, so a retry after a failed table write still has it.
            # The versions are published at completion, after the table's final write.
            history_batch = _stage_history_projection(export_signal, job, schema, verify_ownership, attempt)
            if IDENTITY_PROJECTION not in export_signal.projections:
                if export_signal.is_final_batch:
                    _finalize_run(
                        export_signal,
                        job=job,
                        schema=schema,
                        delta_table_ref=delta_table_ref,
                        internal_schema=HogQLSchema(),
                        verify_ownership=verify_ownership,
                    )
                return

        with timer.step("idempotency_check"):
            if constituents is not None:
                # A set is all-or-nothing: a member that already landed means the others must be checked
                # and written one at a time, which the single-batch path knows how to do.
                for run_uuid, index in members:
                    if is_batch_already_processed(
                        export_signal.team_id,
                        export_signal.schema_id,
                        run_uuid,
                        index,
                        delta_table_ref=delta_table_ref,
                        is_first_attempt=attempt <= 1,
                    ):
                        raise CoalescingDeclined(f"batch {index} of run {run_uuid} was already processed")
                already_processed = False
            else:
                already_processed = is_batch_already_processed(
                    export_signal.team_id,
                    export_signal.schema_id,
                    export_signal.run_uuid,
                    export_signal.batch_index,
                    delta_table_ref=delta_table_ref,
                    is_first_attempt=attempt <= 1,
                )

        # The warehouse having this batch says nothing about the other destinations, so
        # delivery runs on every path and decides for itself what is left to do. Gating it on
        # the warehouse's marker would strand a destination that failed, and gating publication
        # on the write marker would leave a full refresh staged and never swapped in.
        report_phase("deliver")
        with timer.step("deliver"):
            deliver_batch_to_destinations(export_signal)

        if already_processed and not export_signal.is_final_batch:
            IDEMPOTENCY_HIT_TOTAL.inc()
            logger.info(
                "batch_already_processed",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
            )
            return

        if already_processed and export_signal.is_final_batch:
            logger.info(
                "batch_already_processed_running_post_load",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
            )
            if verify_ownership is not None:
                verify_ownership()
            with _record_post_load_phases(export_signal):
                report_phase("post_load")
                post_load_result = _run_post_load_for_already_processed_batch(export_signal)
                if SCD2_PROJECTION in export_signal.projections:
                    _refuse_incomplete_run(export_signal)
                    _publish_history_projection(export_signal, job, schema)
                # Post-load can run minutes (compaction, S3 prep) — re-check before
                # completion promotes the cursor and releases the lock under a new owner.
                if verify_ownership is not None:
                    verify_ownership()
                _complete_run(export_signal, post_load_result)
            return

        if append_runs is not None:
            # Before the table is read, so the batch is fitted to the schema that the restore leaves.
            if verify_ownership is not None:
                verify_ownership()
            append_runs.start_run(export_signal)

        if replace_scope_applies(export_signal):
            # Before the table is read, so the batch is fitted to the table that the deletes leave.
            if verify_ownership is not None:
                verify_ownership()
            report_phase("replace_rows")
            with timer.step("replace_rows"):
                apply_replace_scope(export_signal, schema, delta_table_ref, verify_ownership)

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

        primary_keys = export_signal.primary_keys
        cdc_write_mode = export_signal.cdc_write_mode

        report_phase("read")
        with timer.step("parquet_read"), PARQUET_READ_DURATION_SECONDS.time():
            if constituents is not None:
                pa_table = _read_constituents(constituents)
            else:
                pa_table = history_batch if history_batch is not None else read_parquet(export_signal.s3_path)

        logger.debug(
            "parquet_file_read",
            batch_index=export_signal.batch_index,
            s3_path=export_signal.s3_path,
            num_rows=pa_table.num_rows,
            num_columns=pa_table.num_columns,
            column_names=pa_table.column_names,
        )

        table_handle_reused = False
        if retained_table is not None and cdc_write_mode is None:
            with timer.step("table_refresh"):
                table_handle_reused = async_to_sync(delta_table_ref.adopt_open_table)(retained_table)
        retained_table = None
        if table_handle_reused:
            existing_delta_table = async_to_sync(delta_table_ref.get_delta_table)()
        else:
            with timer.step("table_open"):
                existing_delta_table = async_to_sync(delta_table_ref.get_delta_table)()

        # A run whose source read no rows sends one empty batch only to carry its replace scope.
        is_scope_carrier = export_signal.replace_scope is not None and pa_table.num_rows == 0
        if is_scope_carrier and existing_delta_table is None:
            # Writing the carrier would create a table that holds only the scope column.
            raise ValueError(
                f"The Delta table of schema {export_signal.schema_id} is missing, so the empty batch of "
                f"run {export_signal.run_uuid} cannot apply its replace scope"
            )
        skips_write = is_scope_carrier

        # A history table keeps its own layout, whatever partitioning the main table uses.
        if not skips_write and not stages_history(cdc_write_mode, export_signal.sync_type):
            with timer.step("partition"):
                pa_table = _apply_partitioning(export_signal, pa_table, existing_delta_table, schema)

        # Capture file URIs before write for partial data loading. The listing is O(files in
        # table), so skip it entirely when no consumer wants it — during a long first sync the
        # table can hold millions of files and every batch would pay to build a list nothing reads.
        previous_file_uris = (
            existing_delta_table.file_uris()
            if existing_delta_table is not None and _partial_data_loading_applies(export_signal, schema, job)
            else []
        )

        deltalite_file_count_change: int | None = None

        # Tag every delta commit with (run_uuid, batch_index) so that a redelivery after a writer
        # crash can detect "already committed" even when the Redis dedup flag is missing. A set
        # names every member, so each one's redelivery finds the commit. See `is_batch_already_processed`.
        commit_metadata = {
            "run_uuid": export_signal.run_uuid,
            "batch_index": str(export_signal.batch_index),
        }
        if constituents is not None:
            commit_metadata["batch_indexes"] = ",".join(
                str(index) for run_uuid, index in members if run_uuid == export_signal.run_uuid
            )
            if any(run_uuid != export_signal.run_uuid for run_uuid, _ in members):
                commit_metadata["members"] = commit_members_tag(members)

        # An incremental history batch holds source rows, not change events, so no CDC row handling applies.
        resolution_enabled = cdc_write_mode is not None and not stages_history(cdc_write_mode, export_signal.sync_type)

        # Resolution keeps one row per key, which can drop the batch's oldest change.
        oldest_cdc_commit_time = _oldest_cdc_commit_time(pa_table) if export_signal.sync_type == "cdc" else None

        with timer.step("cdc_resolve"):
            pa_table = _enrich_cdc_rows(
                pa_table,
                primary_keys=primary_keys,
                cdc_write_mode=cdc_write_mode if resolution_enabled else None,
                existing_delta_table=existing_delta_table,
                batch_index=export_signal.batch_index,
                verify_deletes=resolution_enabled,
            )

            if resolution_enabled:
                pa_table = _resolve_cdc_positions(
                    pa_table,
                    primary_keys=primary_keys or [],
                    cdc_write_mode=cdc_write_mode,
                )

        if existing_delta_table is not None:
            with timer.step("schema_evolve"):
                try:
                    pa_table = evolve_pyarrow_schema(
                        pa_table,
                        existing_delta_table.schema(),
                        merge_key_columns=[*(primary_keys or []), *(export_signal.partition_keys or [])],
                    )
                except SchemaColumnTypeChangedException as e:
                    # A safe numeric widening is mechanically recoverable: stamp reset_pipeline so the
                    # next scheduled sync resets and re-syncs the table, and reword the failure so
                    # latest_error stops telling the customer to reset manually. Unsafe transitions
                    # (and everything with the flag off) re-raise unchanged.
                    amended_message = maybe_schedule_auto_widen_resync(schema=schema, job=job, error=e)
                    if amended_message is not None:
                        e.args = (amended_message,)
                    raise

        if verify_ownership is not None:
            with timer.step("ownership_check"):
                verify_ownership()

        # The row metrics count the batch as read, before the dedupe below drops repeated keys.
        source_rows = pa_table.num_rows

        # The writer narrows this to `merge` for an upsert; an append stays `write` to its commit.
        report_phase("write")
        if stages_history(cdc_write_mode, export_signal.sync_type):
            with (
                timer.step("write"),
                DELTA_WRITE_DURATION_SECONDS.labels(write_type="history_stage").time(),
            ):
                delta_table = async_to_sync(stage_history_batch)(
                    delta_table_ref,
                    pa_table,
                    primary_keys=primary_keys or [],
                    run_uuid=export_signal.run_uuid,
                    batch_index=export_signal.batch_index,
                )
        elif cdc_write_mode == "scd2_append":
            logger.debug(
                "writing_scd2_to_delta_lake",
                primary_keys=primary_keys,
                batch_index=export_signal.batch_index,
            )

            with (
                timer.step("write"),
                DELTA_WRITE_DURATION_SECONDS.labels(write_type="scd2_append").time(),
            ):
                # The lane stamped the batch with its table's validity columns, so the batch names them.
                history = history_naming_of(pa_table.column_names)
                scd2_writer = Scd2DeltaWriter(
                    delta_table_ref,
                    valid_from_column=history.valid_from,
                    valid_to_column=history.valid_to,
                    partition_column=history.partition_column,
                    current_partition=CURRENT_HISTORY_PARTITION,
                )
                delta_table = async_to_sync(scd2_writer.write)(
                    data=pa_table,
                    primary_keys=primary_keys or [],
                    commit_metadata=commit_metadata,
                )
        elif skips_write and existing_delta_table is not None:
            delta_table = existing_delta_table
        else:
            # The scope already removed every row this run brings again, so its batches only add rows.
            # A first sync or a reset keeps the incremental load, whose batch 0 overwrites the table.
            write_type: Literal["incremental", "full_refresh", "append"] = (
                "append"
                if export_signal.replace_scope is not None and not export_signal.is_first_ever_sync
                else _get_write_type(export_signal.sync_type)
            )

            # First batch should overwrite the table, but only if not resuming
            should_overwrite_table = export_signal.batch_index == 0 and not export_signal.is_resume

            logger.debug(
                "writing_to_delta_lake",
                write_type=write_type,
                should_overwrite_table=should_overwrite_table,
                primary_keys=primary_keys,
                batch_index=export_signal.batch_index,
            )

            with (
                timer.step("write"),
                DELTA_WRITE_DURATION_SECONDS.labels(write_type=write_type).time(),
            ):
                if write_type == "incremental" and primary_keys:
                    pa_table = _dedupe_before_write(pa_table, primary_keys)
                delta_writer = DeltaWriter(delta_table_ref)
                delta_table = async_to_sync(delta_writer.write)(
                    data=pa_table,
                    write_type=write_type,
                    should_overwrite_table=should_overwrite_table,
                    primary_keys=primary_keys,
                    progress_callback=progress_callback,
                    commit_metadata=commit_metadata,
                )
                deltalite_file_count_change = delta_writer.deltalite_file_count_change

        DELTA_ROWS_WRITTEN_TOTAL.inc(source_rows)

        # Marked as soon as the commit lands, before post-load: the final row of a run carries its own
        # data now, so a post-load failure must send the retry down the post-load-only path rather
        # than through the write again.
        with timer.step("mark_processed"):
            for run_uuid, index in members:
                mark_batch_as_processed(export_signal.team_id, export_signal.schema_id, run_uuid, index)

        # file_count is the signal that shows a table fragmenting during a long load, so it stays —
        # but listing every file costs O(files in table), which is the very thing it measures. Sample
        # it instead: the trend is what matters, and the version is cheap enough to log every batch.
        sample_file_count = export_signal.batch_index % FILE_COUNT_LOG_SAMPLE_EVERY == 0
        file_count = (
            _file_count_after_write(delta_table, delta_table_ref, deltalite_file_count_change)
            if sample_file_count
            else None
        )

        # The handle `write` returns can be one deltalite commit behind the log. Column names and
        # types cannot differ across that commit, so the schema below reads it as is; a file list
        # can, so the readers of one go through the ref, which catches the handle up first. The
        # sampled count needs that read only when the commit's own numbers cannot give it: batch 0
        # is a sample, so the read would otherwise cost each run a log listing.
        with timer.step("post_write"):
            if (sample_file_count and file_count is None) or _partial_data_loading_applies(export_signal, schema, job):
                current_delta_table = async_to_sync(delta_table_ref.get_delta_table)()
                if current_delta_table is not None:
                    delta_table = current_delta_table
                if sample_file_count and file_count is None:
                    file_count = len(delta_table.file_uris())

            internal_schema = HogQLSchema()
            # Build from the Delta table schema first to cover all columns from
            # all batches, then overlay the current batch for JSON detection.
            internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(delta_table.schema()))
            internal_schema.add_pyarrow_table(pa_table)

        if export_signal.sync_type == "cdc":
            # The batch is already committed, so a metric error must not fail its load.
            try:
                _record_cdc_load_metrics(
                    schema=schema,
                    cdc_write_mode=cdc_write_mode,
                    rows=source_rows,
                    write_seconds=timer.seconds("write"),
                    file_count=file_count,
                    oldest_commit_time=oldest_cdc_commit_time,
                )
            except Exception as e:
                logger.warning(
                    "cdc_load_metrics_failed", external_data_schema_id=export_signal.schema_id, exc_info=True
                )
                capture_exception(e)

        logger.debug(
            "batch_written_to_delta_lake",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            batch_index=export_signal.batch_index,
            rows_written=source_rows,
            batch_count=len(members),
            delta_version=delta_table_ref.latest_known_version(delta_table),
            file_count=file_count,
            table_handle="reused" if table_handle_reused else "opened",
            **timer.log_fields(),
        )

        async_to_sync(_handle_partial_data_loading)(
            export_signal=export_signal,
            job=job,
            schema=schema,
            delta_table=delta_table,
            previous_file_uris=previous_file_uris,
            internal_schema=internal_schema,
        )

        # Post-load compaction owns a full governor slot. Drop the input batch before entering it so
        # Arrow's buffers do not remain resident alongside the compaction working set.
        del pa_table

        # Every run whose final batch landed in this write completes now, in load order.
        if constituents is not None:
            finals = final_run_signals(constituents)
        else:
            finals = [export_signal] if export_signal.is_final_batch else []
        if not finals and _rebuild_compaction_due(export_signal, schema, job, members):
            _compact_during_rebuild(delta_table_ref, verify_ownership, timer)
        _promote_loaded_prefixes(constituents if constituents is not None else [export_signal], finals, schema)
        for run_signal in finals:
            run_job = job if run_signal.job_id == export_signal.job_id else _load_job(run_signal.job_id)
            run_schema = run_job.schema
            if run_schema is None:
                raise ValueError(f"ExternalDataJob {run_signal.job_id} has no schema")
            _finalize_run(
                run_signal,
                job=run_job,
                schema=run_schema,
                delta_table_ref=delta_table_ref,
                internal_schema=internal_schema,
                verify_ownership=verify_ownership,
            )

        # A run that completed here ran its post-load maintenance, and the next run can reset the
        # table, so only a write that stays inside one unfinished run hands its handle on.
        if not finals and cdc_write_mode is None and all(run_uuid == export_signal.run_uuid for run_uuid, _ in members):
            open_table = delta_table_ref.pop_cached_table()
            if open_table is not None:
                GROUP_TABLE_HANDLES.retain(
                    export_signal, open_table, last_batch_index=max(index for _, index in members)
                )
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
