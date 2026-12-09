import sys
import asyncio
import decimal
import functools
from contextvars import ContextVar
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Optional, Protocol

from django.db.models import F

import pyarrow as pa
import pyarrow.compute as pc
import posthoganalytics
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.logger import get_logger

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema, process_incremental_value
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry import (
    retry_on_operational_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.metrics import POST_LOAD_DURATION_SECONDS
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import normalize_column_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.post_load_phases import (
    note_post_load_phase,
    post_load_phase,
    recorded_phase,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    sync_engineering_analytics_views,
    sync_revenue_analytics_views,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
    own_linked_table,
    set_initial_sync_complete,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import QueryFolderPointerHistory
from products.warehouse_sources.backend.temporal.data_imports.util import prepare_s3_files_for_querying
from products.warehouse_sources.backend.types import ExternalDataSourceType, IncrementalFieldType

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse

LOGGER = get_logger(__name__)


@frozen
class PostLoadResult:
    #: The query folder the table now serves from. None when there is no Delta table.
    queryable_folder: str | None
    #: True when post-load recorded the table size from the Delta log. When False, the caller has
    #: to get the size measured in another way.
    table_size_written: bool = False


async def update_job_row_count(job_id: str, count: int, logger: FilteringBoundLogger) -> None:
    await logger.adebug(f"Updating rows_synced with +{count}")
    await database_sync_to_async_pool(
        retry_on_operational_error(
            lambda: ExternalDataJob.objects.filter(id=job_id).update(rows_synced=F("rows_synced") + count)
        )
    )()


class IncrementalFieldMissingFromDataError(Exception):
    """The configured incremental field isn't a column in the extracted rows.

    A config error (e.g. a display label like "created_at" persisted instead of the real field
    "created", or a field the endpoint simply doesn't return) — retrying can never fix it, so the
    message is registered in ``Any_Source_Errors`` to pause the schema with user guidance instead
    of failing every scheduled sync with a raw pyarrow KeyError.
    """

    def __init__(self, field_name: str, table: pa.Table) -> None:
        super().__init__(
            f'Incremental field "{field_name}" was not found in the data returned by the source. '
            f"Edit the table's sync method and pick a valid incremental field. "
            f"Available columns: {', '.join(sorted(table.column_names)[:50])}"
        )


def get_incremental_field_value(
    schema: ExternalDataSchema | None, table: pa.Table, aggregate: Literal["max"] | Literal["min"] = "max"
) -> Any:
    # CDC and xmin schemas track their own cursor (CDC log position, xmin ceiling) outside of
    # sync_type_config["incremental_field"] — that key can be a stale leftover from a prior
    # incremental config and must not be looked up for these sync types.
    if schema is None or not schema.should_use_incremental_field:
        return None

    incremental_field_name: str | None = schema.sync_type_config.get("incremental_field")
    if incremental_field_name is None:
        return None

    normalized_field_name = normalize_column_name(incremental_field_name)
    if normalized_field_name not in table.column_names:
        raise IncrementalFieldMissingFromDataError(incremental_field_name, table)

    if aggregate not in ("max", "min"):
        raise Exception(f"Unsupported aggregate function for get_incremental_field_value: {aggregate}")

    column = table[normalized_field_name]
    values = [process_incremental_value(val, schema.incremental_field_type) for val in column.to_pylist()]
    # A decimal too wide for decimal128 (e.g. BigQuery BIGNUMERIC) reaches here as text. Parse it so
    # the aggregate orders numbers, not strings, and the watermark serializes as a number.
    if schema.incremental_field_type in (IncrementalFieldType.Integer, IncrementalFieldType.Numeric) and (
        pa.types.is_string(column.type) or pa.types.is_large_string(column.type)
    ):
        # Python aggregation also accepts values wider than Arrow's decimal256 limit.
        numeric_values = (decimal.Decimal(val) for val in values if val is not None)
        numeric_value = max(numeric_values, default=None) if aggregate == "max" else min(numeric_values, default=None)
        # Decimal-to-int bypasses Python's integer text limit; bound expansion before watermark serialization.
        max_digits = sys.get_int_max_str_digits() or sys.int_info.default_max_str_digits
        if numeric_value is not None and numeric_value.adjusted() >= max_digits:
            raise ValueError(
                "Incremental numeric cursor exceeds the supported integer digit limit. "
                "Choose a different incremental field."
            )
        return numeric_value

    processed_column = pa.array(values)

    if aggregate == "max":
        last_value = pc.max(processed_column)
    else:
        last_value = pc.min(processed_column)

    return last_value.as_py()


def supports_partial_data_loading(schema: ExternalDataSchema) -> bool:
    """
    We should be able to roll this out to all source types in the future.
    Currently only Stripe sources support partial data loading.
    """
    return schema.source.source_type == ExternalDataSourceType.STRIPE


async def notify_revenue_analytics_that_sync_has_completed(
    schema: ExternalDataSchema, source: "ExternalDataSource", logger: FilteringBoundLogger
) -> None:
    from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
        CHARGE_RESOURCE_NAME as STRIPE_CHARGE_RESOURCE_NAME,
    )

    try:

        def _check_and_notify():
            if (
                schema.name == STRIPE_CHARGE_RESOURCE_NAME
                and source.source_type == ExternalDataSourceType.STRIPE
                and source.revenue_analytics_config.enabled
                and not schema.team.revenue_analytics_config.notified_first_sync
            ):
                # For every admin in the org, send a revenue analytics ready event
                # This will trigger a Campaign in PostHog and send an email
                for user in schema.team.all_users_with_access():
                    if user.distinct_id is not None:
                        posthoganalytics.capture(
                            distinct_id=user.distinct_id,
                            event="revenue_analytics_ready",
                            properties={"source_type": source.source_type, "$update_person_last_seen_at": False},
                        )

                # Mark the team as notified, avoiding spamming emails
                schema.team.revenue_analytics_config.notified_first_sync = True
                schema.team.revenue_analytics_config.save()

        await database_sync_to_async_pool(retry_on_operational_error(_check_and_notify))()
    except Exception as e:
        # Silently fail, we don't want this to crash the pipeline
        # Sending an email is not critical to the pipeline
        await logger.aexception(f"Error notifying revenue analytics that sync has completed: {e}")
        capture_exception(e)


async def _seed_cdc_companion_from_snapshot(
    schema: ExternalDataSchema,
    job: ExternalDataJob,
    source: "ExternalDataSource",
    snapshot_delta_table_ref: "DeltaTableRef",
    logger: FilteringBoundLogger,
) -> None:
    """Populate the _cdc companion table with snapshot rows as synthetic INSERT events.

    Called after the initial full-refresh snapshot completes for a CDC schema that uses
    'cdc_only' or 'both' mode.  Any existing companion table is reset first so that a
    full resync always starts the _cdc history fresh from the new snapshot.

    Reads the snapshot in batches via PyArrow dataset scanning to avoid loading the
    entire table into memory.
    """
    import asyncio

    from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
        CDC_OP_COLUMN,
        CDC_TIMESTAMP_COLUMN,
        CURRENT_HISTORY_PARTITION,
        DELETED_AT_COLUMN,
        DELETED_COLUMN,
        companion_resource_name as build_companion_resource_name,
    )
    from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import history_naming
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.scd2 import Scd2DeltaWriter
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer import DeltaWriter
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema

    snapshot_dt = await snapshot_delta_table_ref.get_delta_table()
    if snapshot_dt is None:
        return
    history = await database_sync_to_async_pool(history_naming)(schema)

    dataset = await asyncio.to_thread(snapshot_dt.to_pyarrow_dataset)

    # Strip any pre-existing CDC metadata columns from the snapshot (defensive).
    cdc_meta_cols = {
        CDC_OP_COLUMN,
        CDC_TIMESTAMP_COLUMN,
        DELETED_COLUMN,
        DELETED_AT_COLUMN,
        *history.stamped_columns,
    }
    read_columns = [c for c in dataset.schema.names if c not in cdc_meta_cols]

    companion_resource_name = build_companion_resource_name(schema.name, history)
    companion_ref = DeltaTableRef(
        resource_name=companion_resource_name,
        job=job,
        logger=logger,
    )

    # Reset so a full resync always starts the companion fresh.
    await companion_ref.reset_table()

    hogql_schema = HogQLSchema()
    total_rows = 0

    SEED_BATCH_SIZE = 50_000
    reader = await asyncio.to_thread(
        lambda: dataset.scanner(columns=read_columns, batch_size=SEED_BATCH_SIZE).to_reader()
    )

    def _read_next_batch(r: pa.RecordBatchReader) -> pa.RecordBatch | None:
        try:
            return r.read_next_batch()
        except StopIteration:
            return None

    # Use Unix epoch (0) for the seed timestamp so that any real WAL commit timestamp
    # is guaranteed to be greater.  Without this, seeded rows end up with
    # valid_from > valid_to when the first CDC event has a commit time that predates
    # the snapshot ingestion time (e.g. changes captured during the initial snapshot load).
    ts_type = pa.timestamp("us", tz="UTC")
    epoch_us = 0

    while True:
        batch = await asyncio.to_thread(_read_next_batch, reader)
        if batch is None:
            break

        batch_table = pa.Table.from_batches([batch])
        if batch_table.num_rows == 0:
            continue

        n = batch_table.num_rows
        batch_table = (
            batch_table.append_column(pa.field(CDC_OP_COLUMN, pa.string()), pa.array(["I"] * n, type=pa.string()))
            .append_column(pa.field(CDC_TIMESTAMP_COLUMN, ts_type), pa.array([epoch_us] * n, type=ts_type))
            .append_column(pa.field(DELETED_COLUMN, pa.bool_()), pa.array([False] * n, type=pa.bool_()))
            .append_column(pa.field(DELETED_AT_COLUMN, ts_type), pa.array([None] * n, type=ts_type))
            .append_column(pa.field(history.valid_from, ts_type), pa.array([epoch_us] * n, type=ts_type))
            .append_column(pa.field(history.valid_to, ts_type), pa.array([None] * n, type=ts_type))
        )

        # Plain append — the companion table is freshly reset so there are no existing
        # rows to close, making SCD2 merge unnecessary.
        if history.partition_column is None:
            await DeltaWriter(companion_ref).write(
                data=batch_table,
                write_type="append",
                should_overwrite_table=False,
                primary_keys=None,
            )
        else:
            # The SCD2 writer creates the table partitioned and files each row. Without keys it closes nothing.
            await Scd2DeltaWriter(
                companion_ref,
                valid_from_column=history.valid_from,
                valid_to_column=history.valid_to,
                partition_column=history.partition_column,
                current_partition=CURRENT_HISTORY_PARTITION,
            ).write(data=batch_table, primary_keys=[])
        hogql_schema.add_pyarrow_table(batch_table)
        total_rows += n

    if total_rows == 0:
        return

    await run_post_load_operations(
        job=job,
        schema=schema,
        source=source,
        delta_table_ref=companion_ref,
        row_count=total_rows,
        table_schema_dict=hogql_schema.to_hogql_types(),
        resource_name=companion_resource_name,
        logger=logger,
        cdc_write_mode="scd2_append",
    )


@recorded_phase("delta_maintenance")
async def _run_delta_maintenance(
    schema: ExternalDataSchema,
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import HISTORY_PARTITION_COLUMN
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import (  # noqa: PLC0415 — keeps the heavy deltalake dep off this module's top-level import path
        DeltaMaintenance,
    )

    # Threshold maintenance for every sync type: most final batches leave the table with nothing
    # to compact, and an unconditional compact still lists and plans every file. Vacuum when the
    # commit or time cadence is due, then compact when compaction can remove files; see
    # DeltaMaintenance.run_scheduled. A non-CDC sync also compacts once its small merge files add up
    # (see compact_if_fragmented).
    logger.debug("Running threshold-based delta maintenance")
    with POST_LOAD_DURATION_SECONDS.labels(operation="maintenance").time():
        await DeltaMaintenance(delta_table_ref).run_scheduled(
            schema,
            is_cdc_companion=is_cdc_companion,
            compact_small_files=not schema.is_cdc,
        )
        if is_cdc_companion:
            await DeltaMaintenance(delta_table_ref).compact_history_partitions(HISTORY_PARTITION_COLUMN)


def _stored_sync_type_config(schema_id: Any, team_id: int) -> Any:
    """Read the schema's `sync_type_config` as committed rather than from the in-memory schema: the
    query folder pointer record was written by whichever run flipped the pointer, which a long-lived
    schema object may predate."""
    return (
        ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id)
        .values_list("sync_type_config", flat=True)
        .first()
    )


async def _live_file_sizes(delta_table_ref: "DeltaTableRef") -> dict[str, int]:
    """The size of each live file from the Delta log, keyed by its path relative to the table folder.

    Read from the same cached handle as the file URIs, so the two describe one snapshot. Empty when
    the log cannot give the sizes; the publish step then reads each size from S3 as before.
    """
    delta_table = await delta_table_ref.get_delta_table()
    if delta_table is None:
        return {}
    try:
        sizes = await asyncio.to_thread(delta_table._table.get_add_file_sizes)
    except Exception:
        return {}
    return {path: size for path, size in sizes.items() if isinstance(size, int)}


@recorded_phase("publish")
async def _publish_queryable_files(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table_ref: "DeltaTableRef",
    resource_name: str,
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> str:
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

    if is_cdc_companion:
        # Look up the existing companion table's queryable_folder (not the main schema.table).
        # build_table_name accesses job.pipeline (FK), so do it inside the sync wrapper.
        _resource_name = resource_name

        @database_sync_to_async_pool
        def _get_companion_queryable_folder():
            name = build_table_name(job.pipeline, _resource_name)
            return (
                DataWarehouseTable.objects.filter(
                    team_id=job.team_id,
                    name=name,
                    external_data_source_id=job.pipeline.id,
                    deleted=False,
                )
                .values_list("queryable_folder", flat=True)
                .first()
            )

        existing_queryable_folder = await _get_companion_queryable_folder()
    else:

        def _own_queryable_folder() -> str | None:
            table = own_linked_table(schema, job.pipeline)
            return table.queryable_folder if table is not None else None

        existing_queryable_folder = await database_sync_to_async_pool(_own_queryable_folder)()

    sync_type_config = await database_sync_to_async_pool(_stored_sync_type_config)(schema.id, job.team_id)
    pointer_history = QueryFolderPointerHistory.from_config(
        sync_type_config, f"{NamingConvention.normalize_identifier(resource_name)}__query"
    )

    # File URIs are listed after delta maintenance so the queryable folder serves the compacted
    # layout rather than the pre-compaction small files.
    file_sizes: dict[str, int] = {}

    async def _list_live_files() -> list[str]:
        uris = await delta_table_ref.get_file_uris()
        sizes = await _live_file_sizes(delta_table_ref)
        file_sizes.clear()
        file_sizes.update(sizes)
        return uris

    with post_load_phase("list_live_files"):
        file_uris = await _list_live_files()
        note_post_load_phase(live_files=len(file_uris))
    logger.debug(f"Preparing S3 files - total parquet files: {len(file_uris)}")
    with POST_LOAD_DURATION_SECONDS.labels(operation="prepare_s3").time():
        folder = await prepare_s3_files_for_querying(
            await database_sync_to_async_pool(job.folder_path)(),
            resource_name,
            file_uris,
            delete_existing=True,
            existing_queryable_folder=existing_queryable_folder,
            logger=logger,
            refresh_file_uris=_list_live_files,
            double_buffer=True,
            pointer_history=pointer_history,
            file_sizes=file_sizes,
        )
    return folder


@recorded_phase("sync_bookkeeping")
async def finalize_sync_bookkeeping(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    resource: "Optional[SourceResponse]",
    last_incremental_field_value: Any,
    logger: FilteringBoundLogger,
) -> None:
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import (
        finalize_desc_sort_incremental_value,
    )
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import update_last_synced_at

    logger.debug("Updating last synced at timestamp on schema")
    await update_last_synced_at(job_id=str(job.id), schema_id=str(schema.id), team_id=job.team_id)

    if not schema.initial_sync_complete:
        await logger.adebug("Setting initial_sync_complete on schema")
        await set_initial_sync_complete(schema_id=schema.id, team_id=job.team_id, logger=logger)

    if resource is not None:
        await finalize_desc_sort_incremental_value(resource, schema, last_incremental_field_value, logger)


@recorded_phase("register_table")
async def _register_table(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table_ref: "DeltaTableRef",
    row_count: int,
    table_schema_dict: dict[str, str],
    resource: "Optional[SourceResponse]",
    queryable_folder: str,
    logger: FilteringBoundLogger,
) -> bool:
    """Returns True when the table size from the Delta log went to the registration."""
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
        validate_schema_and_update_table,
    )

    # The handle is already open from the maintenance step, so the schema comes from the in-memory
    # snapshot rather than from another log read.
    delta_table = await delta_table_ref.get_delta_table()
    delta_schema_json = delta_table.schema().to_json() if delta_table is not None else None
    # The run count is not the table size, even for a full refresh: a run that resumes counts only
    # the rows of its last attempt. The handle is the one the publish step listed, so the count
    # matches the files the query folder now holds.
    live_row_count = await delta_table_ref.get_live_row_count()
    # Same handle, so the size is the size of the files the query folder now holds. Maintenance ran
    # before the publish step, so a compaction in this run is already in the number.
    live_size_mib = await delta_table_ref.get_live_size_mib()

    logger.debug("Validating schema and updating table")
    with POST_LOAD_DURATION_SECONDS.labels(operation="validate_schema").time():
        await validate_schema_and_update_table(
            run_id=str(job.id),
            team_id=job.team_id,
            schema_id=schema.id,
            table_schema_dict=table_schema_dict,
            row_count=row_count,
            queryable_folder=queryable_folder,
            table_format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            primary_keys=resource.primary_keys if resource is not None else None,
            delta_schema_json=delta_schema_json,
            live_row_count=live_row_count,
            live_size_mib=live_size_mib,
        )
    logger.debug("Finished validating schema and updating table")
    return live_size_mib is not None


@recorded_phase("cdc_post_load")
async def _run_cdc_post_load(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    row_count: int,
    table_schema_dict: dict[str, str],
    resource_name: str,
    queryable_folder: str,
    cdc_write_mode: Optional[str],
    is_cdc_companion: bool,
    is_initial_load: bool,
    logger: FilteringBoundLogger,
) -> bool:
    from products.warehouse_sources.backend.temporal.data_imports.incremental_history import registered_history_columns
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
        register_cdc_companion_table,
    )

    if is_cdc_companion:
        logger.debug("Registering CDC companion table")
        with POST_LOAD_DURATION_SECONDS.labels(operation="validate_schema").time():
            await register_cdc_companion_table(
                run_id=str(job.id),
                team_id=job.team_id,
                schema_id=schema.id,
                resource_name=resource_name,
                row_count=row_count,
                table_format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                queryable_folder=queryable_folder,
                table_schema_dict=table_schema_dict,
                set_as_schema_table=schema.cdc_table_mode == "cdc_only",
                live_row_count=await delta_table_ref.get_live_row_count(),
                live_size_mib=await delta_table_ref.get_live_size_mib(),
                # An incremental history table keeps the past values of a column the user stopped syncing.
                project_columns=(
                    functools.partial(
                        registered_history_columns,
                        enabled_columns=schema.enabled_columns,
                        primary_keys=schema.primary_key_columns,
                        incremental_field=schema.incremental_field,
                    )
                    if schema.is_incremental and schema.keeps_history
                    else None
                ),
            )
        logger.debug("Finished registering CDC companion table")
        return False

    # After the initial snapshot load for a CDC schema, seed the companion _cdc table
    # with the snapshot rows as synthetic INSERT events. Seeding resets the companion, so
    # it must happen only on the initial load: a missing cdc_write_mode alone does not mean
    # "initial" — a redelivered final batch reaches post-load without one, and re-seeding
    # there throws away every SCD2 version the stream has accumulated since.
    should_seed = (
        (is_initial_load or _mask_rebuild_requires_history_reseed(schema.sync_type_config))
        and cdc_write_mode is None
        and schema.cdc_table_mode in ("cdc_only", "both")
    )
    logger.info(
        "cdc_seed_check",
        should_seed=should_seed,
        cdc_write_mode=cdc_write_mode,
        is_initial_load=is_initial_load,
        sync_type=schema.sync_type,
        cdc_table_mode=schema.cdc_table_mode,
    )
    if should_seed:
        logger.info("Seeding CDC companion table from snapshot")
        await _seed_cdc_companion_from_snapshot(
            schema=schema,
            job=job,
            source=source,
            snapshot_delta_table_ref=delta_table_ref,
            logger=logger,
        )
        logger.info("Finished seeding CDC companion table from snapshot")
        return True
    return False


class PostLoadStep(Protocol):
    async def __call__(
        self,
        *,
        job: ExternalDataJob,
        schema: ExternalDataSchema,
        source: "ExternalDataSource",
        delta_table_ref: "DeltaTableRef",
        is_cdc_companion: bool,
        logger: FilteringBoundLogger,
    ) -> None: ...


class _Unset(Enum):
    TOKEN = "unset"


_UNSET = _Unset.TOKEN
_EXPECTED_MASK_GENERATION: ContextVar[int | None | _Unset] = ContextVar("_expected_mask_generation", default=_UNSET)
_CDC_HISTORY_RESEEDED: ContextVar[bool] = ContextVar("_cdc_history_reseeded", default=False)


def _mask_rebuild_requires_history_reseed(config: Any) -> bool:
    if not isinstance(config, dict) or config.get("mask_rebuild_pending") is not True:
        return False
    pending = config.get("pending_masked_columns")
    if isinstance(pending, list):
        return len(pending) > 0
    return True


def _mask_generation_matches(config: dict[str, Any], expected_mask_generation: int | None | _Unset) -> bool:
    if expected_mask_generation is _UNSET:
        return True
    current = config.get("mask_rebuild_generation")
    current_gen = current if isinstance(current, int) else None
    return current_gen is None or expected_mask_generation == current_gen


def _clear_history_pending_masks_for_table(config: dict[str, Any], table_id: Any) -> bool:
    if table_id is None:
        return False
    raw_by_table = config.get("history_pending_masks_by_table_id")
    if not isinstance(raw_by_table, dict):
        return False
    table_key = str(table_id)
    if table_key not in raw_by_table:
        return False
    updated = dict(raw_by_table)
    updated.pop(table_key, None)
    if updated:
        config["history_pending_masks_by_table_id"] = updated
    else:
        config.pop("history_pending_masks_by_table_id", None)
    return True


def _invalidate_masked_materializations_for_schema(
    schema: ExternalDataSchema,
    *,
    expected_mask_generation: int | None | _Unset = _UNSET,
    history_reseeded: bool = False,
) -> None:
    from django.db import transaction
    from django.utils import timezone

    from products.data_modeling.backend.facade import api as data_modeling_api

    rebuilt_at = timezone.now().isoformat()
    with transaction.atomic():
        locked = (
            ExternalDataSchema.objects.select_for_update(of=("self",))
            .select_related("table")
            .get(id=schema.id, team_id=schema.team_id)
        )
        config = dict(locked.sync_type_config or {})
        if config.get("mask_rebuild_pending") is not True:
            return
        if not _mask_generation_matches(config, expected_mask_generation):
            return
        if (
            locked.sync_type == ExternalDataSchema.SyncType.CDC
            and locked.cdc_table_mode in ("cdc_only", "both")
            and _mask_rebuild_requires_history_reseed(config)
            and not history_reseeded
        ):
            return
        data_modeling_api.invalidate_materializations_for_warehouse_table(locked.team_id, locked.table_id)
        if history_reseeded:
            from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import (
                registered_history_table,
            )

            history_table = registered_history_table(locked)
            _clear_history_pending_masks_for_table(config, history_table.id if history_table is not None else None)
        if locked.table is not None and not locked.table.is_history_table:
            _clear_history_pending_masks_for_table(config, locked.table.id)
        config.pop("mask_rebuild_pending", None)
        config.pop("pending_masked_columns", None)
        config["last_mask_rebuild_at"] = rebuilt_at
        config["materialization_invalidated_at"] = rebuilt_at
        locked.sync_type_config = config
        locked.save(update_fields=["sync_type_config", "updated_at"], skip_activity_log=True)

    schema.sync_type_config = locked.sync_type_config
    from products.warehouse_sources.backend.facade.api import invalidate_team_warehouse_projection_revision

    invalidate_team_warehouse_projection_revision(locked.team_id)


def _delete_queryable_snapshot_folders(
    schema: ExternalDataSchema, resource_name: str, existing_queryable_folder: str | None
) -> None:
    from django.conf import settings

    from products.data_warehouse.backend.facade.api import get_s3_client

    folder_name = NamingConvention.normalize_identifier(resource_name)
    query_prefix = f"{folder_name}__query"
    s3 = get_s3_client()
    s3.invalidate_cache()
    try:
        entries = s3.ls(f"{settings.BUCKET_URL}/{schema.folder_path()}", detail=False)
    except FileNotFoundError:
        return

    targets = [
        entry
        for entry in entries
        if (leaf := entry.rstrip("/").rsplit("/", 1)[-1]) == folder_name
        or leaf.startswith(query_prefix)
        or (existing_queryable_folder is not None and leaf == existing_queryable_folder)
    ]
    if targets:
        s3.rm(targets, recursive=True)


def retire_table_for_empty_mask_rebuild(
    schema: ExternalDataSchema,
    resource_name: str,
    *,
    expected_mask_generation: int | None | _Unset = _UNSET,
) -> None:
    """Remove pre-mask S3 snapshots when a mask rebuild extracts zero rows, preserving table identity and ACLs."""
    if not (isinstance(schema.sync_type_config, dict) and schema.sync_type_config.get("mask_rebuild_pending") is True):
        return

    from django.db import transaction
    from django.utils import timezone

    from products.data_modeling.backend.facade import api as data_modeling_api
    from products.warehouse_sources.backend.models.column_statistics import delete_stale_column_statistics
    from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import QUERY_FOLDER_STATE_KEY

    rebuilt_at = timezone.now().isoformat()
    query_folder_key = f"{NamingConvention.normalize_identifier(resource_name)}__query"
    with transaction.atomic():
        locked = (
            ExternalDataSchema.objects.select_for_update(of=("self",))
            .select_related("table")
            .get(id=schema.id, team_id=schema.team_id)
        )
        config = dict(locked.sync_type_config or {})
        if config.get("mask_rebuild_pending") is not True:
            return
        if not _mask_generation_matches(config, expected_mask_generation):
            return

        from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import companion_resource_name
        from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import _registered_history

        table = locked.table
        existing_queryable_folder = table.queryable_folder if table is not None else None
        _delete_queryable_snapshot_folders(locked, resource_name, existing_queryable_folder)

        tables_to_retire: list[tuple[DataWarehouseTable, str]] = []
        if table is not None:
            tables_to_retire.append((table, query_folder_key))

        should_retire_history = (
            locked.sync_type == ExternalDataSchema.SyncType.CDC
            and locked.cdc_table_mode in ("cdc_only", "both")
            and _mask_rebuild_requires_history_reseed(config)
        )
        history_entry = _registered_history(locked) if should_retire_history else None
        if history_entry is not None:
            history_table, history_naming = history_entry
            if table is None or history_table.id != table.id:
                history_resource_name = companion_resource_name(locked.name, history_naming)
                _delete_queryable_snapshot_folders(locked, history_resource_name, history_table.queryable_folder)
                tables_to_retire.append(
                    (history_table, f"{NamingConvention.normalize_identifier(history_resource_name)}__query")
                )

        states = config.get(QUERY_FOLDER_STATE_KEY)
        updated_states = dict(states) if isinstance(states, dict) else None
        for retire_table, retire_folder_key in tables_to_retire:
            data_modeling_api.invalidate_materializations_for_warehouse_table(locked.team_id, retire_table.id)
            delete_stale_column_statistics(locked.team_id, retire_table.id, ())
            retire_table.queryable_folder = None
            retire_table.row_count = 0
            retire_table.size_in_s3_mib = None
            retire_table.save(update_fields=["queryable_folder", "row_count", "size_in_s3_mib", "updated_at"])
            if updated_states is not None:
                updated_states.pop(retire_folder_key, None)
        for retire_table, _retire_folder_key in tables_to_retire:
            _clear_history_pending_masks_for_table(config, retire_table.id)
        config.pop("mask_rebuild_pending", None)
        config.pop("pending_masked_columns", None)
        config["last_mask_rebuild_at"] = rebuilt_at
        config["materialization_invalidated_at"] = rebuilt_at
        if updated_states is not None:
            updated_states.pop(query_folder_key, None)
            config[QUERY_FOLDER_STATE_KEY] = updated_states
        locked.sync_type_config = config
        locked.save(update_fields=["sync_type_config", "updated_at"], skip_activity_log=True)

    schema.sync_type_config = locked.sync_type_config
    from products.warehouse_sources.backend.facade.api import invalidate_team_warehouse_projection_revision

    invalidate_team_warehouse_projection_revision(locked.team_id)


async def _invalidate_masked_materializations_step(
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "Optional[DeltaTableRef]",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    if is_cdc_companion or not (
        isinstance(schema.sync_type_config, dict) and schema.sync_type_config.get("mask_rebuild_pending") is True
    ):
        return

    expected_mask_generation = _EXPECTED_MASK_GENERATION.get()
    history_reseeded = _CDC_HISTORY_RESEEDED.get()
    await database_sync_to_async_pool(
        functools.partial(
            _invalidate_masked_materializations_for_schema,
            expected_mask_generation=expected_mask_generation,
            history_reseeded=history_reseeded,
        )
    )(schema)


async def _notify_revenue_analytics_step(
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    logger.debug("Notifying revenue analytics that sync has completed")
    await notify_revenue_analytics_that_sync_has_completed(schema, source, logger)


async def _sync_revenue_analytics_views_step(
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    logger.debug("Syncing revenue analytics views if needed")
    await database_sync_to_async_pool(sync_revenue_analytics_views)(schema, source)


async def _sync_engineering_analytics_views_step(
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    logger.debug("Syncing engineering analytics views if needed")
    await database_sync_to_async_pool(sync_engineering_analytics_views)(schema, source)


async def _maybe_flag_repartition_step(
    *,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    # Measure partition sizes and flag the table for an in-place repartition if a partition has grown
    # past the memory-safe budget. CDC tables are excluded for now (their companion-table semantics
    # need separate validation). Detection never raises — it must not break post-load.
    if is_cdc_companion or schema.sync_type == ExternalDataSchema.SyncType.CDC:
        return

    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
        maybe_flag_for_repartition,
    )

    delta_table = await delta_table_ref.get_delta_table()
    if delta_table is not None:
        await maybe_flag_for_repartition(schema, source, job, delta_table, logger, phase="post_load")


# Product-facing side effects outside the core publish/register flow. Entries share the PostLoadStep
# signature so other products can eventually register theirs here instead of editing this module
# (see external_product_hooks.py for the registry pattern).
POST_LOAD_STEPS: tuple[PostLoadStep, ...] = (
    _invalidate_masked_materializations_step,
    _notify_revenue_analytics_step,
    _sync_revenue_analytics_views_step,
    _sync_engineering_analytics_views_step,
    _maybe_flag_repartition_step,
)


def _post_load_step_phase_name(step: PostLoadStep) -> str:
    name = getattr(step, "__name__", type(step).__name__)
    return name.strip("_").removesuffix("_step")


async def _run_post_load_steps(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "DeltaTableRef",
    is_cdc_companion: bool,
    logger: FilteringBoundLogger,
) -> None:
    for step in POST_LOAD_STEPS:
        with post_load_phase(_post_load_step_phase_name(step)):
            await step(
                job=job,
                schema=schema,
                source=source,
                delta_table_ref=delta_table_ref,
                is_cdc_companion=is_cdc_companion,
                logger=logger,
            )


async def run_post_load_operations(
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    source: "ExternalDataSource",
    delta_table_ref: "Optional[DeltaTableRef]",
    row_count: int,
    table_schema_dict: dict[str, str],
    resource_name: str,
    logger: FilteringBoundLogger,
    last_incremental_field_value: Any = None,
    resource: "Optional[SourceResponse]" = None,
    cdc_write_mode: Optional[str] = None,
    mask_rebuild_generation: int | None | _Unset = _UNSET,
) -> PostLoadResult:
    """
    Orchestrator that runs all post-load operations, in order:
        1. Delta maintenance (compact when fragmented, otherwise vacuum on commit cadence)
        2. Prepare S3 files for querying
        3. Sync bookkeeping (last_synced_at, initial_sync_complete, desc-sort incremental finalization)
        4. Register the table (skipped for CDC companion writes and cdc_only initial loads)
        5. CDC post-load (companion registration or snapshot seeding), for CDC schemas only
        6. POST_LOAD_STEPS: product side effects (revenue notification, revenue/engineering
           analytics views, repartition detection)

    Returns the queryable folder the table now serves from (None when there is no delta table), and
    whether the register step recorded the table size.
    """
    if delta_table_ref is None or await delta_table_ref.get_delta_table() is None:
        # A clean run that wrote zero rows creates no delta table, so there is nothing to publish or
        # register. Finalize the sync bookkeeping anyway: without it last_synced_at and
        # initial_sync_complete never advance, leaving the schema stuck "completed but not
        # initial-synced" on every subsequent run.
        logger.debug("No deltalake table; finalizing bookkeeping for a zero-row run")
        await finalize_sync_bookkeeping(job, schema, resource, last_incremental_field_value, logger)
        if (
            cdc_write_mode != "scd2_append"
            and not (resource is not None and resource.webhook_only)
            and isinstance(schema.sync_type_config, dict)
            and schema.sync_type_config.get("mask_rebuild_pending") is True
        ):
            await database_sync_to_async_pool(
                functools.partial(
                    retire_table_for_empty_mask_rebuild,
                    expected_mask_generation=mask_rebuild_generation,
                )
            )(schema, resource_name)
        return PostLoadResult(queryable_folder=None)

    # Detect CDC companion writes — scd2_append writes always go to the companion _cdc resource.
    # In this case we must NOT touch schema.table (the snapshot table) and must register the companion
    # table independently, otherwise we overwrite the snapshot queryable_folder with the SCD2 path.
    is_cdc_companion = cdc_write_mode == "scd2_append"
    is_cdc_schema = schema.sync_type == ExternalDataSchema.SyncType.CDC
    # Read before the bookkeeping below sets the flag, which would otherwise make every run
    # look like a continuation.
    is_initial_load = not schema.initial_sync_complete

    await _run_delta_maintenance(schema, delta_table_ref, is_cdc_companion, logger)

    queryable_folder = await _publish_queryable_files(
        job, schema, delta_table_ref, resource_name, is_cdc_companion, logger
    )

    await finalize_sync_bookkeeping(job, schema, resource, last_incremental_field_value, logger)

    # For cdc_only mode during the initial load, skip registering the consolidated
    # DataWarehouseTable — only the _cdc companion table should be visible.
    # The DeltaLake files still exist on S3 for the seeding step to read from.
    is_cdc_only_initial = cdc_write_mode is None and is_cdc_schema and schema.cdc_table_mode == "cdc_only"

    table_size_written = False
    if not is_cdc_companion and not is_cdc_only_initial:
        table_size_written = await _register_table(
            job, schema, delta_table_ref, row_count, table_schema_dict, resource, queryable_folder, logger
        )

    history_reseeded = False
    if is_cdc_companion or is_cdc_schema:
        history_reseeded = await _run_cdc_post_load(
            job=job,
            schema=schema,
            source=source,
            delta_table_ref=delta_table_ref,
            row_count=row_count,
            table_schema_dict=table_schema_dict,
            resource_name=resource_name,
            queryable_folder=queryable_folder,
            cdc_write_mode=cdc_write_mode,
            is_cdc_companion=is_cdc_companion,
            is_initial_load=is_initial_load,
            logger=logger,
        )

    token = _EXPECTED_MASK_GENERATION.set(mask_rebuild_generation)
    reseed_token = _CDC_HISTORY_RESEEDED.set(history_reseeded)
    try:
        await _run_post_load_steps(job, schema, source, delta_table_ref, is_cdc_companion, logger)
    finally:
        _EXPECTED_MASK_GENERATION.reset(token)
        _CDC_HISTORY_RESEEDED.reset(reseed_token)

    return PostLoadResult(queryable_folder=queryable_folder, table_size_written=table_size_written)
