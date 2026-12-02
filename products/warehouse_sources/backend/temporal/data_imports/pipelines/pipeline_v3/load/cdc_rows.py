"""CDC row handling in the loader: enrichment against the table, position resolution and CDC load metrics."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pyarrow as pa
import deltalake as deltalake
import structlog
import pyarrow.compute as pc

from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    sync_frequency_interval_to_sync_frequency,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    CDC_OP_COLUMN,
    CDC_TIMESTAMP_COLUMN,
    CURRENT_HISTORY_PARTITION,
    TOAST_OMITTED_COLUMN,
    enrich_delete_rows,
    enrich_toast_omitted_rows,
    history_naming_of,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import (
    has_engine_seq,
    resolve_batch,
    verify_delete_enrichment,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    CDC_BATCH_ROWS,
    CDC_DELETE_ENRICHMENT_VIOLATIONS_TOTAL,
    CDC_FRESHNESS_SECONDS,
    CDC_MERGE_DURATION_SECONDS,
    CDC_SEQ_GUARD_ROWS_DROPPED_TOTAL,
    CDC_TABLE_FILE_COUNT,
    CDC_TABLE_MODES,
)

logger = structlog.get_logger(__name__)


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


def enrich_cdc_rows(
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


def resolve_cdc_positions(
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


def oldest_cdc_commit_time(pa_table: pa.Table) -> datetime | None:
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


def record_cdc_load_metrics(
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
