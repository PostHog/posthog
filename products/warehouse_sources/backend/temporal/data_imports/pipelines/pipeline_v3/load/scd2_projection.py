"""The `scd2` projection: every version of each row, in the schema's history table in the warehouse.

The batch arrives as the source has it. This stamps when each version starts, stages it, and at the
run's final batch writes the staged rows as versions and publishes the history table.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

import pyarrow as pa
import structlog
from asgiref.sync import async_to_sync

from posthog.hogql.database.models import StringJSONDatabaseField

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
    IncrementalHistoryUnavailableError,
    finalize_history_lane,
    history_staging_ref,
    projected_history_resource_name,
    stage_history_batch,
    stamp_history_versions,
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
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency import (
    is_batch_already_processed,
    mark_batch_as_processed,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    ROW_ORDER_COLUMNS_KEY,
    SCD2_PROJECTION,
    SCD2_VALID_FROM_COLUMN_KEY,
    ExportSignalMessage,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3.reader import (
    read_parquet_first_values,
)

if TYPE_CHECKING:
    import deltalake

logger = structlog.get_logger(__name__)

# The consumer matches it to fail the run without retries: every attempt of the batch fails the same way.
HISTORY_PROJECTION_ERROR = "The history table of this sync cannot be written"


class HistoryProjectionError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(f"{HISTORY_PROJECTION_ERROR}: {reason}")


class HistoryProjection:
    """Where one schema's history table is, and how its versions are stamped and ordered."""

    def __init__(self, schema: ExternalDataSchema, job: ExternalDataJob) -> None:
        resource_name = projected_history_resource_name(schema)
        config = schema.sync_type_config or {}
        valid_from_column = config.get(SCD2_VALID_FROM_COLUMN_KEY)
        if not isinstance(valid_from_column, str) or not valid_from_column:
            raise ValueError(f"{schema.name} writes a history table, but its {SCD2_VALID_FROM_COLUMN_KEY} is not set")
        self._schema = schema
        self._job = job
        self._valid_from_column = normalize_column_name(valid_from_column)
        self.order_columns: Sequence[str] = [normalize_column_name(c) for c in config.get(ROW_ORDER_COLUMNS_KEY) or []]
        self.table = DeltaTableRef(resource_name=resource_name, job=job, logger=logger)
        self.staging = history_staging_ref(self.table)

    def stamp(self, batch: pa.Table) -> pa.Table:
        return stamp_history_versions(
            batch,
            schema_name=self._schema.name,
            cursor=self._valid_from_column,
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
            batch_schema = HogQLSchema()
            batch_schema.add_pyarrow_table(await asyncio.to_thread(read_parquet_first_values, signal.s3_path))
            internal_schema = history_hogql_schema(history_table, batch_schema)
        return await run_post_load_operations(
            job=self._job,
            schema=self._schema,
            source=self._schema.source,
            delta_table_ref=self.table,
            row_count=signal.total_rows or 0,
            table_schema_dict=internal_schema.to_hogql_types(),
            resource_name=self.table.resource_name,
            logger=logger,
            writes_scd2=True,
        )


def history_hogql_schema(history_table: deltalake.DeltaTable, batch_schema: HogQLSchema) -> HogQLSchema:
    """The history table's column types, with the JSON string columns the batch declares.

    Only the batch tells a JSON string from a plain one, so those types carry over from it.
    """
    batch_types = batch_schema.to_hogql_types()
    internal_schema = HogQLSchema()
    internal_schema.add_pyarrow_schema(pyarrow_schema_from_arrow_exportable(history_table.schema()))
    internal_schema.schema.update(
        {
            name: hogql_type
            for name, hogql_type in batch_types.items()
            if hogql_type == StringJSONDatabaseField.__name__ and name in internal_schema.schema
        }
    )
    return internal_schema


def stage_history_projection(
    signal: ExportSignalMessage,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    batch: pa.Table,
    verify_ownership: Callable[[], None] | None,
    attempt: int,
) -> None:
    """Stage this batch's rows, as the source sent them, for the history table. Skips a batch staged already."""
    history = _projection(schema, job)
    if is_batch_already_processed(
        signal.team_id,
        signal.schema_id,
        signal.run_uuid,
        signal.batch_index,
        delta_table_ref=history.staging,
        is_first_attempt=attempt <= 1,
        projection=SCD2_PROJECTION,
    ):
        return
    try:
        stamped = history.stamp(batch)
    except IncrementalHistoryUnavailableError as e:
        raise HistoryProjectionError(str(e)) from e
    if verify_ownership is not None:
        verify_ownership()
    async_to_sync(history.stage)(stamped, signal)
    mark_batch_as_processed(
        signal.team_id, signal.schema_id, signal.run_uuid, signal.batch_index, projection=SCD2_PROJECTION
    )


def publish_history_projection(
    signal: ExportSignalMessage, job: ExternalDataJob, schema: ExternalDataSchema
) -> PostLoadResult:
    """Write the run's staged versions into the history table and publish it."""
    return async_to_sync(_projection(schema, job).finalize_and_publish)(signal)


def _projection(schema: ExternalDataSchema, job: ExternalDataJob) -> HistoryProjection:
    try:
        return HistoryProjection(schema, job)
    except ValueError as e:
        raise HistoryProjectionError(str(e)) from e
