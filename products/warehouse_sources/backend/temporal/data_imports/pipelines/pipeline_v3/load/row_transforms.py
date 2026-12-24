"""The transforms that fit a batch's rows to the table before the write.

Each transform is a function of the rows and of a read-only view of the table. A transform does
not write to the app database: it returns what must be recorded, and the orchestrator records it.
The orchestrator runs `ROW_TRANSFORMS` in order, one transform at a time.
"""

from typing import Protocol

import pyarrow as pa
import deltalake as deltalake
import structlog

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.incremental_history import stages_history
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import evolve_pyarrow_schema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    PartitionFormat,
    PartitionMode,
    append_partition_key_to_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_steps import BatchStep
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage

from . import cdc_rows

logger = structlog.get_logger(__name__)


@frozen
class TransformInputs:
    """What a transform reads besides the rows: the write instructions and the table before the write."""

    signal: ExportSignalMessage
    existing_table: deltalake.DeltaTable | None
    # An empty batch that only carries a replace scope. Nothing of it is written.
    is_scope_carrier: bool


@frozen
class PartitioningUsed:
    """The partitioning that a batch was written with, which the schema must record."""

    partition_keys: list[str]
    partition_mode: PartitionMode
    partition_format: PartitionFormat | None


@frozen
class TransformResult:
    table: pa.Table
    partitioning: PartitioningUsed | None = None


class RowTransform(Protocol):
    # The timer step, and so the label of the step histogram.
    step: BatchStep

    def applies(self, inputs: TransformInputs) -> bool: ...

    def apply(self, table: pa.Table, inputs: TransformInputs) -> TransformResult: ...


def apply_partitioning(
    export_signal: ExportSignalMessage,
    pa_table: pa.Table,
    existing_delta_table: deltalake.DeltaTable | None,
) -> TransformResult:
    """Apply partitioning to the table if configured."""
    partition_keys = export_signal.partition_keys

    if not partition_keys:
        logger.debug("No partition keys, skipping partitioning")
        return TransformResult(table=pa_table)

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
            return TransformResult(table=pa_table)

    partition_result = append_partition_key_to_table(
        table=pa_table,
        partition_count=export_signal.partition_count,
        partition_size=export_signal.partition_size,
        partition_keys=partition_keys,
        partition_mode=export_signal.partition_mode,
        partition_format=export_signal.partition_format,
        logger=logger,
    )
    if partition_result is None:
        return TransformResult(table=pa_table)

    return TransformResult(
        table=partition_result.table,
        partitioning=PartitioningUsed(
            partition_keys=partition_result.partition_keys,
            partition_mode=partition_result.partition_mode,
            partition_format=partition_result.partition_format,
        ),
    )


class Partition(RowTransform):
    """Add the partition key column when the table is partitioned by it, or when there is no table yet."""

    step: BatchStep = "partition"

    def applies(self, inputs: TransformInputs) -> bool:
        # A history table keeps its own layout, whatever partitioning the main table uses.
        return not inputs.is_scope_carrier and not stages_history(inputs.signal.cdc_write_mode, inputs.signal.sync_type)

    def apply(self, table: pa.Table, inputs: TransformInputs) -> TransformResult:
        return apply_partitioning(inputs.signal, table, inputs.existing_table)


def _resolves_cdc_rows(inputs: TransformInputs) -> bool:
    # An incremental history batch holds source rows, not change events, so no CDC row handling applies.
    return inputs.signal.cdc_write_mode is not None and not stages_history(
        inputs.signal.cdc_write_mode, inputs.signal.sync_type
    )


class CdcEnrich(RowTransform):
    """Fill the CDC rows that only the table's current state can complete: deletes and unchanged TOAST columns."""

    step: BatchStep = "cdc_enrich"

    def applies(self, inputs: TransformInputs) -> bool:
        return _resolves_cdc_rows(inputs)

    def apply(self, table: pa.Table, inputs: TransformInputs) -> TransformResult:
        signal = inputs.signal
        return TransformResult(
            table=cdc_rows.enrich_cdc_rows(
                table,
                primary_keys=signal.primary_keys,
                cdc_write_mode=signal.cdc_write_mode,
                existing_delta_table=inputs.existing_table,
                batch_index=signal.batch_index,
                verify_deletes=True,
            )
        )


class CdcResolve(RowTransform):
    """Keep one row for each key, because the write engine rejects a batch with a repeated key."""

    step: BatchStep = "cdc_resolve"

    def applies(self, inputs: TransformInputs) -> bool:
        return _resolves_cdc_rows(inputs)

    def apply(self, table: pa.Table, inputs: TransformInputs) -> TransformResult:
        signal = inputs.signal
        return TransformResult(
            table=cdc_rows.resolve_cdc_positions(
                table,
                primary_keys=signal.primary_keys or [],
                cdc_write_mode=signal.cdc_write_mode,
            )
        )


class SchemaEvolve(RowTransform):
    """Fit the batch's columns and types to the table's schema.

    Raises `SchemaColumnTypeChangedException` when a column's type cannot change to the table's type.
    """

    step: BatchStep = "schema_evolve"

    def applies(self, inputs: TransformInputs) -> bool:
        return inputs.existing_table is not None

    def apply(self, table: pa.Table, inputs: TransformInputs) -> TransformResult:
        assert inputs.existing_table is not None
        signal = inputs.signal
        return TransformResult(
            table=evolve_pyarrow_schema(
                table,
                inputs.existing_table.schema(),
                merge_key_columns=[*(signal.primary_keys or []), *(signal.partition_keys or [])],
            )
        )


# Partition runs before SchemaEvolve. The evolve adds each table column that the batch lacks, so
# the reverse order adds the partition column once there and once here, and the write fails.
# CdcEnrich runs before CdcResolve: resolution keeps one row per key, so it can drop the delete
# rows that enrichment fills. They are two transforms so that the orchestrator frees the rows as
# read before resolution runs.
# The writer's dedupe also keys on the partition column, and it runs after all of these.
ROW_TRANSFORMS: tuple[RowTransform, ...] = (
    Partition(),
    CdcEnrich(),
    CdcResolve(),
    SchemaEvolve(),
)
