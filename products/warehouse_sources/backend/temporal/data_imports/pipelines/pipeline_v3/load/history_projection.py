"""The `scd2` projection: every version of each row, in the schema's history table in the warehouse.

The batch arrives as the source has it. This stamps when each version starts, stages it, and at the
run's final batch writes the staged rows as versions and publishes the history table.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pyarrow as pa
import structlog

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import HISTORY_NAMING, companion_resource_name
from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import pinned_history_naming
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    finalize_history_lane,
    history_staging_ref,
    stage_history_batch,
    stamp_history_batch,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
    PostLoadResult,
    run_post_load_operations,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    normalize_column_name,
    pyarrow_schema_from_arrow_exportable,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    ROW_ORDER_COLUMNS_KEY,
    SCD2_VALID_FROM_COLUMN_KEY,
    ExportSignalMessage,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3.reader import (
    read_parquet_first_values,
)

logger = structlog.get_logger(__name__)


class HistoryProjection:
    """Where one schema's history table is, and how its versions are stamped and ordered."""

    def __init__(self, schema: ExternalDataSchema, job: ExternalDataJob) -> None:
        naming = pinned_history_naming(schema)
        # The history writer names its columns `HISTORY_NAMING`; a legacy table keeps writing through lanes.
        if naming != HISTORY_NAMING:
            raise ValueError(f"{schema.name} writes a history table, but its history naming is {naming}")
        config = schema.sync_type_config or {}
        valid_from_column = config.get(SCD2_VALID_FROM_COLUMN_KEY)
        if not isinstance(valid_from_column, str) or not valid_from_column:
            raise ValueError(f"{schema.name} writes a history table, but its {SCD2_VALID_FROM_COLUMN_KEY} is not set")
        self._schema = schema
        self._job = job
        self._valid_from_column = normalize_column_name(valid_from_column)
        self.order_columns: Sequence[str] = [normalize_column_name(c) for c in config.get(ROW_ORDER_COLUMNS_KEY) or []]
        self.table = DeltaTableRef(resource_name=companion_resource_name(schema.name, naming), job=job, logger=logger)
        self.staging = history_staging_ref(self.table)

    def stamp(self, batch: pa.Table) -> pa.Table:
        return stamp_history_batch(
            batch,
            schema_name=self._schema.name,
            cursor=self._valid_from_column,
            naming=HISTORY_NAMING,
            # A row without a version time starts when its run did, so a reload versions it again.
            tracked_since=self._job.created_at,
        )

    async def stage(self, batch: pa.Table, signal: ExportSignalMessage) -> None:
        await stage_history_batch(
            self.table,
            batch,
            primary_keys=signal.primary_keys or [],
            run_uuid=signal.run_uuid,
            batch_index=signal.batch_index,
            order_columns=self.order_columns,
        )

    async def finalize_and_publish(self, signal: ExportSignalMessage) -> PostLoadResult:
        """Write the run's staged rows as versions, then register and publish the history table."""
        await finalize_history_lane(
            self.table,
            signal.primary_keys or [],
            run_uuid=signal.run_uuid,
            batch_index=signal.batch_index,
            order_columns=self.order_columns,
        )
        internal_schema = HogQLSchema()
        history_table = await self.table.get_delta_table()
        if history_table is not None:
            internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(history_table.schema()))
            # Only the batch tells a JSON string from a plain one.
            internal_schema.add_pyarrow_table(await asyncio.to_thread(read_parquet_first_values, signal.s3_path))
        return await run_post_load_operations(
            job=self._job,
            schema=self._schema,
            source=self._schema.source,
            delta_table_ref=self.table,
            row_count=signal.total_rows or 0,
            table_schema_dict=internal_schema.to_hogql_types(),
            resource_name=self.table.resource_name,
            logger=logger,
            writes_history=True,
        )
