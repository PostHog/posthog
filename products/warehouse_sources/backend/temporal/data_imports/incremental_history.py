"""History tables for incremental syncs: a second output lane into `_history`, chosen by `cdc_table_mode`.

Each version starts at the row's incremental field value, and the lane writes versions once per run (see `history_upsert`).
"""

import uuid
import functools
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypeVar

import pyarrow as pa
import deltalake
import structlog
import pyarrow.compute as pc

from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.warehouse_sources.backend.facade.contracts import LegacyHistoryTableError
from products.warehouse_sources.backend.facade.types import IncrementalFieldType
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    ExternalDataSchemaDestination,
    resolve_destinations,
)
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    CAPTURE_COLUMNS,
    HISTORY_NAMING,
    HistoryNaming,
    companion_resource_name,
    history_columns,
    reserved_column_collisions,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import (
    HISTORY_STAGING_SUFFIX,
    HistoryTableNameTakenError,
    incremental_history_naming,
    pin_history_naming,
    pinned_history_naming,
    registered_stamped_history_table,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import SCD2_APPEND_MODE
from products.warehouse_sources.backend.temporal.data_imports.destinations.enablement import (
    external_destination_ids_for,
    includes_the_warehouse,
    is_multi_destination_enabled,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import resolve_primary_keys
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import normalize_column_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta import history_upsert
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.history_upsert import (
    HistoryFinalizeResult,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    IDENTITY_PROJECTION,
    ROW_ORDER_COLUMNS_KEY,
    SCD2_PROJECTION,
    SCD2_VALID_FROM_COLUMN_KEY,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_schema_flag_enabled
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
    filter_dwh_columns_by_enabled_columns,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import OutputLane, SourceResponse

logger = structlog.get_logger(__name__)

INCREMENTAL_HISTORY_FLAG = "dwh-incremental-history"
# With it on for a source, the run writes the history table from its own batches instead of a companion job.
HISTORY_LOAD_LOOP_FLAG = "warehouse-history-load-loop"
# A date cursor stays equal for every change made the same day, so those changes would make no version
# while the consolidated table takes each of them.
HISTORY_CURSOR_TYPES = frozenset({IncrementalFieldType.DateTime, IncrementalFieldType.Timestamp})
_VALID_FROM_TYPE = pa.timestamp("us", tz="UTC")

_TColumn = TypeVar("_TColumn")


class IncrementalHistoryUnavailableError(Exception):
    """A run can't write its history table. Non-retryable: a retry fails the same way."""


def incremental_history_refusal(*, incremental_field: str | None, incremental_field_type: str | None) -> str | None:
    if not incremental_field or incremental_field_type not in HISTORY_CURSOR_TYPES:
        return (
            "A history table needs an incremental field that holds a date and time, "
            "so each version can say when the row changed."
        )
    return None


HISTORY_NEEDS_THE_WAREHOUSE = (
    "History tables are kept in the PostHog warehouse, and this table doesn't sync there. "
    "Add the PostHog warehouse to its destinations to keep a history table."
)
HISTORY_ONLY_STAYS_IN_THE_WAREHOUSE = (
    "A table that keeps only its history table can't sync to other destinations. "
    "Keep both tables, or sync this table to the PostHog warehouse only."
)


def history_destination_types_refusal(types: Collection[str], *, history_only: bool) -> str | None:
    if ExternalDataDestination.Type.POSTHOG_WAREHOUSE not in types:
        return HISTORY_NEEDS_THE_WAREHOUSE
    if history_only and set(types) != {ExternalDataDestination.Type.POSTHOG_WAREHOUSE}:
        return HISTORY_ONLY_STAYS_IN_THE_WAREHOUSE
    return None


def history_destinations_refusal(team_id: int, schema_id: uuid.UUID | str, *, history_only: bool) -> str | None:
    """Why the schema's saved destinations can't take its history table, the same check a run makes."""
    schema = ExternalDataSchema.objects.select_related("source").get(id=schema_id, team_id=team_id)
    if not is_multi_destination_enabled(schema.team_id, schema.source.source_type):
        return None
    types = {destination.type for destination in resolve_destinations(schema)}
    return history_destination_types_refusal(types, history_only=history_only)


def source_destinations_history_refusal(
    team_id: int, source_id: uuid.UUID | str, destination_types: Collection[str]
) -> str | None:
    """Why a source's new destinations can't take the history table of a table that follows them, naming the table.

    A table with destinations of its own doesn't follow its source, so the source's set doesn't reach it.
    """
    schemas = ExternalDataSchema.objects.filter(team_id=team_id, source_id=source_id).exclude(deleted=True)
    keeping = [schema for schema in schemas if schema.is_incremental and schema.keeps_history]
    if not keeping:
        return None
    overridden = set(
        ExternalDataSchemaDestination.objects.for_team(team_id)
        .filter(schema_id__in=[schema.id for schema in keeping])
        .values_list("schema_id", flat=True)
    )
    following = [schema for schema in keeping if schema.id not in overridden]
    if not following:
        return None
    source_type = ExternalDataSource.objects.values_list("source_type", flat=True).get(id=source_id, team_id=team_id)
    if not is_multi_destination_enabled(team_id, source_type):
        return None
    for schema in following:
        history_only = schema.cdc_table_mode == "cdc_only"
        if refusal := history_destination_types_refusal(destination_types, history_only=history_only):
            return f"{schema.name}: {refusal}"
    return None


def is_incremental_history_enabled_for_team(team: Team) -> bool:
    return feature_enabled_or_false(
        INCREMENTAL_HISTORY_FLAG,
        str(team.organization_id),
        groups={"organization": str(team.organization_id)},
        group_properties={"organization": {"id": str(team.organization_id)}},
    )


def attach_history_lanes(
    schema: ExternalDataSchema, source_response: SourceResponse, *, destination_ids: Sequence[str] = ()
) -> None:
    """Add the history lane. With the flag off, a `both` run skips it and a history-only run fails."""
    if not (schema.is_incremental and schema.keeps_history):
        return
    history_only = schema.cdc_table_mode == "cdc_only"
    if not is_incremental_history_enabled_for_team(schema.team):
        if history_only:
            raise IncrementalHistoryUnavailableError(
                f"{schema.name} keeps only a history table, and history tables for incremental syncs are turned off"
            )
        logger.warning("incremental_history_lane_skipped", schema_id=str(schema.id), reason="flag_off")
        return
    if not includes_the_warehouse(schema.team_id, destination_ids):
        raise IncrementalHistoryUnavailableError(
            f"{schema.name} keeps a history table, which lives in the PostHog warehouse, but it doesn't sync there"
        )
    if history_only and external_destination_ids_for(schema.team_id, destination_ids):
        # The run's first lane delivers to the destinations, and in this mode that lane is the history table.
        raise IncrementalHistoryUnavailableError(
            f"{schema.name} keeps only a history table, which can't sync to other destinations. "
            "Keep both tables to sync it there too."
        )
    if source_response.lanes or source_response.replace_scope is not None:
        raise IncrementalHistoryUnavailableError(
            f"{schema.name} keeps a history table, but its source replaces rows instead of merging them by key"
        )
    if not resolve_primary_keys(schema, source_response):
        raise IncrementalHistoryUnavailableError(f"{schema.name} keeps a history table, which needs a primary key")
    if schema.incremental_field is None:
        raise IncrementalHistoryUnavailableError(
            f"{schema.name} keeps a history table, which needs an incremental field"
        )
    try:
        naming = incremental_history_naming(schema)
    except (LegacyHistoryTableError, HistoryTableNameTakenError) as e:
        raise IncrementalHistoryUnavailableError(str(e)) from e
    history_lane = OutputLane(
        name=companion_resource_name(schema.name, naming),
        cdc_write_mode=SCD2_APPEND_MODE,
        # One stream bills once: the consolidated lane's rows when it runs, else the history lane's.
        billable=history_only,
        transform=functools.partial(
            stamp_history_batch,
            schema_name=schema.name,
            cursor=normalize_column_name(schema.incremental_field),
            naming=naming,
            tracked_since=datetime.now(UTC),
        ),
    )
    # A history-only run keeps its companion job, which guards the history table as the run's own table.
    if (
        not history_only
        and is_schema_flag_enabled(schema, HISTORY_LOAD_LOOP_FLAG)
        and _prepare_history_projection(schema, naming)
    ):
        source_response.projections = [IDENTITY_PROJECTION, SCD2_PROJECTION]
        return
    if history_only:
        source_response.lanes = [history_lane]
        source_response.name = history_lane.name
    else:
        source_response.lanes = [OutputLane(name=source_response.name), history_lane]


def _prepare_history_projection(schema: ExternalDataSchema, naming: HistoryNaming) -> bool:
    """Record what the loader reads to write the history table. False keeps this run on a companion job.

    The loader reads these when it loads a batch, so they change only while no batch of the schema is queued.
    """
    from products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager import (  # noqa: PLC0415
        has_queued_batches,
    )

    if naming != HISTORY_NAMING:
        return False
    config = schema.sync_type_config or {}
    wanted: dict[str, Any] = {SCD2_VALID_FROM_COLUMN_KEY: schema.incremental_field}
    pin_history_naming(wanted, naming)
    if all(config.get(key) == value for key, value in wanted.items()) and ROW_ORDER_COLUMNS_KEY not in config:
        return True
    if has_queued_batches(schema):
        logger.info("history_projection_waits_for_queue", schema_id=str(schema.id))
        return False
    schema.sync_type_config = update_sync_type_config_keys(
        schema.id, schema.team_id, updates=wanted, removes=[ROW_ORDER_COLUMNS_KEY]
    )
    return True


def projected_history_resource_name(schema: ExternalDataSchema) -> str:
    """The history table the `scd2` projection writes. Its naming is pinned on the schema before the first run."""
    naming = pinned_history_naming(schema)
    # The history writer names its columns `HISTORY_NAMING`; a legacy table keeps writing through lanes.
    if naming != HISTORY_NAMING:
        raise ValueError(f"{schema.name} writes a history table, but its history naming is {naming}")
    return companion_resource_name(schema.name, naming)


def stamp_history_versions(table: pa.Table, *, schema_name: str, cursor: str, tracked_since: datetime) -> pa.Table:
    return stamp_history_batch(
        table, schema_name=schema_name, cursor=cursor, naming=HISTORY_NAMING, tracked_since=tracked_since
    )


def stamp_history_batch(
    table: pa.Table, *, schema_name: str, cursor: str, naming: HistoryNaming, tracked_since: datetime
) -> pa.Table:
    """Add `valid_from` from the cursor, or the run's time for a row without one, so a reload versions it again."""
    taken = reserved_column_collisions(table.column_names, history_columns(naming))
    if taken:
        raise IncrementalHistoryUnavailableError(
            f"{schema_name} has source column(s) {taken}, which the history table uses itself. "
            "Stop syncing or rename them, or keep the consolidated table only."
        )
    values = table.column(cursor)
    # Some sources declare an epoch-number cursor as a date and time, and a cast would read it as microseconds.
    # A date-only cursor stays equal for every change made the same day (see `HISTORY_CURSOR_TYPES`).
    if not (
        pa.types.is_timestamp(values.type) or pa.types.is_string(values.type) or pa.types.is_large_string(values.type)
    ):
        raise IncrementalHistoryUnavailableError(
            f"{schema_name} keeps a history table, which needs its incremental field {cursor} to hold a date and "
            f"time, but the source sends {values.type}"
        )
    try:
        try:
            valid_from = pc.cast(values, _VALID_FROM_TYPE)
        except pa.ArrowInvalid:
            # A text cursor without a zone offset is read as UTC, as the incremental filter reads it.
            valid_from = pc.cast(pc.cast(values, pa.timestamp("us")), _VALID_FROM_TYPE)
    except pa.ArrowInvalid:
        # Arrow's message quotes the cell, a source value that must not reach the job error or error tracking.
        raise IncrementalHistoryUnavailableError(
            f"{schema_name} keeps a history table, which needs every value of its incremental field {cursor} to be "
            "a date and time it can read, such as 2026-01-02T03:04:05Z"
        ) from None
    valid_from = valid_from.fill_null(pa.scalar(tracked_since, _VALID_FROM_TYPE))
    return table.append_column(pa.field(naming.valid_from, _VALID_FROM_TYPE), valid_from)


def registered_history_columns(
    columns: Mapping[str, _TColumn],
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None,
    incremental_field: str | None,
) -> dict[str, _TColumn]:
    """The synced columns plus the history columns. The table keeps an unselected column's past values, so only its
    registration can hide it."""
    synced = filter_dwh_columns_by_enabled_columns(dict(columns), enabled_columns, primary_keys, incremental_field)
    kept = HISTORY_NAMING.stamped_columns | CAPTURE_COLUMNS
    return {name: column for name, column in columns.items() if name in synced or name in kept}


def incremental_history_table(schema: ExternalDataSchema) -> DataWarehouseTable | None:
    """The registered `_history` table of a schema that doesn't sync with CDC, also after it stopped keeping history."""
    return None if schema.is_cdc else registered_stamped_history_table(schema)


def stages_history(cdc_write_mode: str | None, sync_type: str | None) -> bool:
    """Whether a batch belongs to an incremental history lane. CDC history still closes per batch."""
    return cdc_write_mode == SCD2_APPEND_MODE and sync_type != "cdc"


def history_staging_ref(table: DeltaTableRef) -> DeltaTableRef:
    # The staging table sits in the schema's folder and is never registered, so no query sees it.
    return DeltaTableRef(
        resource_name=f"{table.resource_name}{HISTORY_STAGING_SUFFIX}", job=table.job, logger=table.logger
    )


async def stage_history_batch(
    table: DeltaTableRef,
    data: pa.Table,
    *,
    primary_keys: Sequence[str],
    run_uuid: str,
    batch_index: int,
    order_columns: Sequence[str] = (),
) -> deltalake.DeltaTable:
    staging = history_staging_ref(table)
    await history_upsert.stage(
        staging,
        data,
        key_columns=primary_keys,
        naming=HISTORY_NAMING,
        run_uuid=run_uuid,
        batch_index=batch_index,
        order_columns=order_columns,
    )
    staged = await staging.get_delta_table()
    if staged is None:
        raise ValueError(f"The staging table of {table.resource_name} is missing after an append")
    return staged


async def finalize_history_lane(
    table: DeltaTableRef,
    primary_keys: Sequence[str],
    *,
    run_uuid: str,
    batch_index: int,
    order_columns: Sequence[str] = (),
) -> HistoryFinalizeResult | None:
    """Write the run's staged rows as versions, at the run's final batch. None when the lane staged nothing."""
    return await history_upsert.finalize(
        table,
        history_staging_ref(table),
        key_columns=primary_keys,
        naming=HISTORY_NAMING,
        commit_metadata={"run_uuid": run_uuid, "batch_index": str(batch_index)},
        order_columns=order_columns,
    )
