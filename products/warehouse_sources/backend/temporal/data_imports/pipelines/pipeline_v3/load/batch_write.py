"""Write one transformed batch to Delta Lake."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

import pyarrow as pa
import deltalake as deltalake
import structlog
from asgiref.sync import async_to_sync

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    CURRENT_HISTORY_PARTITION,
    history_naming_of,
)
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    stage_history_batch,
    stages_history,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.scd2 import Scd2DeltaWriter
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer import (
    DeltaWriter,
    dedupe_incremental_batch,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_steps import (
    BatchContext,
    BatchStepTimer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    DELTA_WRITE_DURATION_SECONDS,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    ExportSignalMessage,
    SyncTypeLiteral,
)

logger = structlog.get_logger(__name__)

DeltaWriteType = Literal["incremental", "full_refresh", "append"]
# How a batch reaches the table. `keep_table` writes nothing: the batch only carried a replace scope.
WriteMode = Literal["history_stage", "scd2_append", "keep_table"] | DeltaWriteType


def _get_write_type(sync_type: SyncTypeLiteral) -> DeltaWriteType:
    """Convert sync type to write type for DeltaTableRef."""
    if sync_type in ("incremental", "cdc"):
        return "incremental"
    elif sync_type == "append":
        return "append"
    return "full_refresh"


def dedupe_before_write(pa_table: pa.Table, primary_keys: list[str]) -> pa.Table:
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


def file_count_after_write(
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


@frozen
class WritePlan:
    mode: WriteMode
    # First batch should overwrite the table, but only if not resuming
    should_overwrite_table: bool
    # Only an upsert deduplicates before the write. See `dedupe_before_write`.
    dedupes: bool


@frozen
class WrittenTable:
    table: deltalake.DeltaTable
    # The files that this write added minus the files that it removed, when deltalite made the commit.
    deltalite_file_count_change: int | None = None


def plan_write(export_signal: ExportSignalMessage, *, is_scope_carrier: bool) -> WritePlan:
    """Choose how the batch reaches the table. The caller refuses a scope carrier that has no table to keep."""
    should_overwrite_table = export_signal.batch_index == 0 and not export_signal.is_resume
    mode: WriteMode
    if stages_history(export_signal.cdc_write_mode, export_signal.sync_type):
        mode = "history_stage"
    elif export_signal.cdc_write_mode == "scd2_append":
        mode = "scd2_append"
    elif is_scope_carrier:
        mode = "keep_table"
    elif export_signal.replace_scope is not None and not export_signal.is_first_ever_sync:
        # The scope already removed every row this run brings again, so its batches only add rows.
        # A first sync or a reset keeps the incremental load, whose batch 0 overwrites the table.
        mode = "append"
    else:
        mode = _get_write_type(export_signal.sync_type)
    return WritePlan(
        mode=mode,
        should_overwrite_table=should_overwrite_table,
        dedupes=mode == "incremental" and bool(export_signal.primary_keys),
    )


@contextmanager
def measure_write(plan: WritePlan, timer: BatchStepTimer, *, sync_type: SyncTypeLiteral) -> Iterator[None]:
    """Time the write step. A batch that writes nothing records no write."""
    if plan.mode == "keep_table":
        yield
        return
    with timer.step("write"), DELTA_WRITE_DURATION_SECONDS.labels(write_type=plan.mode, sync_type=sync_type).time():
        yield


def write_batch(
    batch: BatchContext,
    pa_table: pa.Table,
    plan: WritePlan,
    *,
    existing_table: deltalake.DeltaTable | None,
    progress_callback: Callable[[], None] | None,
) -> WrittenTable:
    export_signal = batch.signal
    primary_keys = export_signal.primary_keys

    if plan.mode == "history_stage":
        return WrittenTable(
            table=async_to_sync(stage_history_batch)(
                batch.table_ref,
                pa_table,
                primary_keys=primary_keys or [],
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
            )
        )

    if plan.mode == "scd2_append":
        logger.debug(
            "writing_scd2_to_delta_lake",
            primary_keys=primary_keys,
            batch_index=export_signal.batch_index,
        )
        # The lane stamped the batch with its table's validity columns, so the batch names them.
        history = history_naming_of(pa_table.column_names)
        scd2_writer = Scd2DeltaWriter(
            batch.table_ref,
            valid_from_column=history.valid_from,
            valid_to_column=history.valid_to,
            partition_column=history.partition_column,
            current_partition=CURRENT_HISTORY_PARTITION,
        )
        return WrittenTable(
            table=async_to_sync(scd2_writer.write)(
                data=pa_table,
                primary_keys=primary_keys or [],
                commit_metadata=batch.batches.commit_metadata(),
            )
        )

    if plan.mode == "keep_table":
        assert existing_table is not None
        return WrittenTable(table=existing_table)

    logger.debug(
        "writing_to_delta_lake",
        write_type=plan.mode,
        should_overwrite_table=plan.should_overwrite_table,
        primary_keys=primary_keys,
        batch_index=export_signal.batch_index,
    )
    delta_writer = DeltaWriter(batch.table_ref)
    delta_table = async_to_sync(delta_writer.write)(
        data=pa_table,
        write_type=plan.mode,
        should_overwrite_table=plan.should_overwrite_table,
        primary_keys=primary_keys,
        progress_callback=progress_callback,
        commit_metadata=batch.batches.commit_metadata(),
    )
    return WrittenTable(table=delta_table, deltalite_file_count_change=delta_writer.deltalite_file_count_change)
