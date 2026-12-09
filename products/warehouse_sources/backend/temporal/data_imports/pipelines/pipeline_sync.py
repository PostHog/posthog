import json
import uuid
import hashlib
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

import dlt
import pyarrow
import pendulum
import dlt.common
import dlt.common.libs
import dlt.common.libs.pyarrow
from clickhouse_driver.errors import ServerException
from structlog.types import FilteringBoundLogger

from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.utils import retry_on_db_connection_drop

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    mark_initial_sync_complete,
    self_managed_table_ref,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.models.util import hogql_type_name_for_clickhouse_type
from products.warehouse_sources.backend.self_managed_access import assert_adoption_keeps_access
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    HISTORY_NAMING,
    LEGACY_HISTORY_NAMING,
    companion_resource_name,
    history_naming_of,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.history_table import (
    HistoryTableNameTakenError,
    not_another_schemas_table,
)
from products.warehouse_sources.backend.temporal.data_imports.history_access_rules import (
    lock_schema_for_history_registration,
    run_pending_access_rules_copy,
)
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry import (
    retry_on_operational_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    build_table_name,
    resolve_table_and_folder_names,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import advance_query_folder_pointer
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import (
    filter_dwh_columns_by_enabled_columns,
)
from products.warehouse_sources.backend.types import DataWarehouseTableCreatedVia, DataWarehouseTableFormat, SourceKey

LOGGER = get_logger(__name__)


def _record_query_folder_pointer(
    schema_id: uuid.UUID,
    team_id: int,
    previous_folder: Optional[str],
    queryable_folder: str,
    job_id: str,
    logger: FilteringBoundLogger,
) -> None:
    """Record the pointer move, so the publish step knows when each slot stopped being read.

    Written right after the pointer write rather than inside it, because the pointer lives on the
    table row and the record on the schema row. A crash between the two leaves a move unrecorded,
    which the next record detects and treats as unknown history, so the gap is safe. Best effort for
    the same reason: the pointer has landed, and failing the sync here would discard a load that
    succeeded.
    """

    def _mutate(config: dict[str, Any]) -> None:
        advance_query_folder_pointer(
            config, previous_folder=previous_folder, queryable_folder=queryable_folder, job_id=job_id
        )

    try:
        retry_on_db_connection_drop(lambda: update_sync_type_config_keys(schema_id, team_id, mutate=_mutate))
    except Exception:
        logger.warning(f"Could not record the query folder pointer move to {queryable_folder}", exc_info=True)


# `sync_type_config` key holding the fingerprint of the inputs the table's `columns` were last built
# from, so a sync whose inputs match can skip introspecting the table again.
REGISTERED_SCHEMA_FINGERPRINT_KEY = "registered_schema_fingerprint"
# Extract stages each run's source-to-storage mapping under this key so live readers keep using the
# active snapshot's mapping until load switches `queryable_folder` and promotes the mapping atomically.
PENDING_COLUMN_SOURCE_NAMES_KEY = "pending_column_source_names_by_run_id"
SNAPSHOT_COLUMN_MAPPINGS_KEY = "snapshot_column_mappings_by_folder"
COLUMN_MAPPING_FOLDER_BY_TABLE_KEY = "column_source_names_folder_by_table_id"
_MAX_PENDING_COLUMN_MAPPINGS = 8
_MAX_SNAPSHOT_MAPPINGS_PER_TABLE = 4


def apply_column_source_names_update(
    target: dict[str, Any],
    *,
    batch_mapping: dict[str, str],
    run_ambiguous: list[str],
    is_full_replace: bool,
) -> bool:
    has_renamed = any(source_name != storage_name for storage_name, source_name in batch_mapping.items())
    if (
        not has_renamed
        and not run_ambiguous
        and "column_source_names" not in target
        and "ambiguous_storage_columns" not in target
    ):
        return False
    if is_full_replace:
        target["column_source_names"] = dict(batch_mapping)
        if run_ambiguous:
            target["ambiguous_storage_columns"] = list(run_ambiguous)
        else:
            target.pop("ambiguous_storage_columns", None)
        return True
    existing = target.get("column_source_names")
    merged = dict(existing) if isinstance(existing, dict) else {}
    raw_ambiguous = target.get("ambiguous_storage_columns")
    ambiguous = [name for name in raw_ambiguous if isinstance(name, str)] if isinstance(raw_ambiguous, list) else []
    ambiguous_set = set(ambiguous)
    for storage_name in run_ambiguous:
        merged.pop(storage_name, None)
        if storage_name not in ambiguous_set:
            ambiguous.append(storage_name)
            ambiguous_set.add(storage_name)
    for storage_name, source_name in batch_mapping.items():
        previous_source = merged.get(storage_name)
        if storage_name in ambiguous_set or (previous_source is not None and previous_source != source_name):
            merged.pop(storage_name, None)
            if storage_name not in ambiguous_set:
                ambiguous.append(storage_name)
                ambiguous_set.add(storage_name)
        else:
            merged[storage_name] = source_name
    target["column_source_names"] = merged
    if ambiguous:
        target["ambiguous_storage_columns"] = ambiguous
    return True


def _record_snapshot_column_mapping(
    schema_config: dict[str, Any],
    table_key: str,
    queryable_folder: str | None,
    mapping: dict[str, str] | None,
    ambiguous: list[str] | None,
    *,
    previous_queryable_folder: str | None = None,
    previous_mapping: dict[str, str] | None = None,
    previous_ambiguous: list[str] | None = None,
) -> None:
    if not queryable_folder:
        return
    raw_by_folder = schema_config.get(SNAPSHOT_COLUMN_MAPPINGS_KEY)
    by_folder = dict(raw_by_folder) if isinstance(raw_by_folder, dict) else {}
    prefix = f"{table_key}:"
    if (
        previous_queryable_folder
        and previous_queryable_folder != queryable_folder
        and previous_mapping is not None
        and f"{prefix}{previous_queryable_folder}" not in by_folder
    ):
        by_folder[f"{prefix}{previous_queryable_folder}"] = {
            "mapping": dict(previous_mapping),
            "ambiguous": list(previous_ambiguous or ()),
        }
    if mapping is not None:
        folder_key = f"{prefix}{queryable_folder}"
        by_folder.pop(folder_key, None)
        by_folder[folder_key] = {
            "mapping": dict(mapping),
            "ambiguous": list(ambiguous or ()),
        }
        table_keys = [k for k in by_folder if isinstance(k, str) and k.startswith(prefix)]
        for stale_key in table_keys[:-_MAX_SNAPSHOT_MAPPINGS_PER_TABLE]:
            by_folder.pop(stale_key, None)
        schema_config[SNAPSHOT_COLUMN_MAPPINGS_KEY] = by_folder
        raw_folders = schema_config.get(COLUMN_MAPPING_FOLDER_BY_TABLE_KEY)
        folders = dict(raw_folders) if isinstance(raw_folders, dict) else {}
        folders[table_key] = queryable_folder
        schema_config[COLUMN_MAPPING_FOLDER_BY_TABLE_KEY] = folders
        schema_config["snapshot_mapping_updated_at"] = timezone.now().isoformat()


def promote_pending_column_source_names(
    schema_config: dict[str, Any],
    table_id: uuid.UUID,
    run_id: str,
    *,
    queryable_folder: str | None = None,
    previous_queryable_folder: str | None = None,
    update_schema_config: bool = True,
) -> bool:
    """Promote staged column mapping for `run_id` into server-owned `schema_config` keyed by `table_id` and `queryable_folder`.

    Returns whether `schema_config` was modified.
    """
    table_key = str(table_id)
    raw_by_table = schema_config.get("column_source_names_by_table_id")
    by_table = dict(raw_by_table) if isinstance(raw_by_table, dict) else {}
    raw_ambig_by_table = schema_config.get("ambiguous_storage_columns_by_table_id")
    ambig_by_table = dict(raw_ambig_by_table) if isinstance(raw_ambig_by_table, dict) else {}

    prior_table_map = (
        {k: v for k, v in by_table[table_key].items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(by_table.get(table_key), dict)
        else (
            {k: v for k, v in schema_config["column_source_names"].items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(schema_config.get("column_source_names"), dict)
            else None
        )
    )
    prior_table_ambig = (
        [name for name in ambig_by_table[table_key] if isinstance(name, str)]
        if isinstance(ambig_by_table.get(table_key), list)
        else (
            [name for name in schema_config["ambiguous_storage_columns"] if isinstance(name, str)]
            if isinstance(schema_config.get("ambiguous_storage_columns"), list)
            else None
        )
    )

    table_target: dict[str, Any] = {}
    if isinstance(by_table.get(table_key), dict):
        table_target["column_source_names"] = dict(by_table[table_key])
    if isinstance(ambig_by_table.get(table_key), list):
        table_target["ambiguous_storage_columns"] = list(ambig_by_table[table_key])

    raw_pending = schema_config.get(PENDING_COLUMN_SOURCE_NAMES_KEY)
    entry = raw_pending.get(run_id) if isinstance(raw_pending, dict) else None
    if isinstance(entry, dict):
        raw_map = entry.get("mapping")
        batch_mapping = (
            {k: v for k, v in raw_map.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_map, dict)
            else {}
        )
        raw_ambiguous = entry.get("ambiguous")
        run_ambiguous = (
            [name for name in raw_ambiguous if isinstance(name, str)] if isinstance(raw_ambiguous, list) else []
        )
        is_full_replace = bool(entry.get("is_full_replace"))
        changed = False
        if apply_column_source_names_update(
            table_target,
            batch_mapping=batch_mapping,
            run_ambiguous=run_ambiguous,
            is_full_replace=is_full_replace,
        ):
            if "column_source_names" in table_target:
                by_table[table_key] = table_target["column_source_names"]
                schema_config["column_source_names_by_table_id"] = by_table
            if "ambiguous_storage_columns" in table_target:
                ambig_by_table[table_key] = table_target["ambiguous_storage_columns"]
                schema_config["ambiguous_storage_columns_by_table_id"] = ambig_by_table
            elif table_key in ambig_by_table:
                ambig_by_table.pop(table_key, None)
                if ambig_by_table:
                    schema_config["ambiguous_storage_columns_by_table_id"] = ambig_by_table
                else:
                    schema_config.pop("ambiguous_storage_columns_by_table_id", None)
            _record_snapshot_column_mapping(
                schema_config,
                table_key,
                queryable_folder,
                table_target.get("column_source_names"),
                table_target.get("ambiguous_storage_columns"),
                previous_queryable_folder=previous_queryable_folder,
                previous_mapping=prior_table_map,
                previous_ambiguous=prior_table_ambig,
            )
            changed = True
        if update_schema_config:
            apply_column_source_names_update(
                schema_config,
                batch_mapping=batch_mapping,
                run_ambiguous=run_ambiguous,
                is_full_replace=is_full_replace,
            )
            remaining = {k: v for k, v in raw_pending.items() if k != run_id} if isinstance(raw_pending, dict) else {}
            if remaining:
                schema_config[PENDING_COLUMN_SOURCE_NAMES_KEY] = remaining
            else:
                schema_config.pop(PENDING_COLUMN_SOURCE_NAMES_KEY, None)
            changed = True
        return changed

    if not update_schema_config:
        # CDC companion seeding in `both` mode runs after the main table already promoted `pending[run_id]`;
        # copy the promoted snapshot mapping onto the companion table entry so it tracks its own files.
        raw_schema_map = schema_config.get("column_source_names")
        raw_schema_ambiguous = schema_config.get("ambiguous_storage_columns")
        changed = False
        copied_map: dict[str, str] | None = None
        copied_ambig: list[str] | None = None
        if isinstance(raw_schema_map, dict):
            copied_map = {k: v for k, v in raw_schema_map.items() if isinstance(k, str) and isinstance(v, str)}
            if by_table.get(table_key) != copied_map:
                by_table[table_key] = copied_map
                schema_config["column_source_names_by_table_id"] = by_table
                changed = True
        if isinstance(raw_schema_ambiguous, list):
            copied_ambig = [name for name in raw_schema_ambiguous if isinstance(name, str)]
            if ambig_by_table.get(table_key) != copied_ambig:
                ambig_by_table[table_key] = copied_ambig
                schema_config["ambiguous_storage_columns_by_table_id"] = ambig_by_table
                changed = True
        elif table_key in ambig_by_table:
            ambig_by_table.pop(table_key, None)
            if ambig_by_table:
                schema_config["ambiguous_storage_columns_by_table_id"] = ambig_by_table
            else:
                schema_config.pop("ambiguous_storage_columns_by_table_id", None)
            changed = True
        if copied_map is not None and queryable_folder:
            _record_snapshot_column_mapping(
                schema_config,
                table_key,
                queryable_folder,
                copied_map,
                copied_ambig,
                previous_queryable_folder=previous_queryable_folder,
                previous_mapping=prior_table_map,
                previous_ambiguous=prior_table_ambig,
            )
            changed = True
        return changed

    return False


def _schema_column_mapping_for_table(
    schema_config: Any, table_id: uuid.UUID
) -> tuple[dict[str, str] | None, list[str] | None]:
    cfg = schema_config if isinstance(schema_config, dict) else {}
    table_key = str(table_id)
    raw_by_table = cfg.get("column_source_names_by_table_id")
    raw_table_map = raw_by_table.get(table_key) if isinstance(raw_by_table, dict) else None
    has_table_map = isinstance(raw_table_map, dict)
    raw_source_map = raw_table_map if has_table_map else cfg.get("column_source_names")
    column_source_names = (
        {k: v for k, v in raw_source_map.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_source_map, dict)
        else None
    )
    raw_ambig_by_table = cfg.get("ambiguous_storage_columns_by_table_id")
    if isinstance(raw_ambig_by_table, dict) and table_key in raw_ambig_by_table:
        raw_ambiguous = raw_ambig_by_table.get(table_key)
    elif has_table_map:
        raw_ambiguous = None
    else:
        raw_ambiguous = cfg.get("ambiguous_storage_columns")
    ambiguous_storage_columns = (
        [col for col in raw_ambiguous if isinstance(col, str)] if isinstance(raw_ambiguous, list) else None
    )
    return column_source_names, ambiguous_storage_columns


def registered_schema_fingerprint(
    delta_schema_json: str,
    table_schema_dict: dict[str, str],
    enabled_columns: Any,
    primary_keys: Any,
    incremental_field: Any,
) -> str:
    """Hash of everything `columns` is a pure function of, apart from the introspection itself.

    The ClickHouse DESCRIBE reads the Delta log's schema, so the same Delta schema gives the same
    introspection. The rest are the projection inputs applied after it, which a user can change
    between syncs (the column picker, a primary key) and which must invalidate the skip.
    """
    payload = {
        "delta_schema": delta_schema_json,
        "table_schema": table_schema_dict,
        "enabled_columns": enabled_columns,
        "primary_keys": primary_keys,
        "incremental_field": incremental_field,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _record_registered_schema_fingerprint(
    schema_id: uuid.UUID, team_id: int, fingerprint: str, logger: FilteringBoundLogger
) -> None:
    # Best effort: without the stamp the next sync introspects again, which is the safe direction.
    try:
        retry_on_db_connection_drop(
            lambda: update_sync_type_config_keys(
                schema_id, team_id, updates={REGISTERED_SCHEMA_FINGERPRINT_KEY: fingerprint}
            )
        )
    except Exception:
        logger.warning("Could not record the registered schema fingerprint", exc_info=True)


def merge_columns(
    db_columns: dict[str, str],
    table_schema_dict: dict[str, str],
    existing_columns: dict[str, Any],
) -> dict[str, Any]:
    """Build column metadata, preserving StringJSONDatabaseField from prior runs.

    db_columns comes from ClickHouse introspection of the published files, so it is the
    authority on which columns exist and what each one holds. table_schema_dict only refines
    that typing: ClickHouse reports a plain string column and a JSON string column both as
    String, and the Arrow schema of the written data is the only place that distinction
    survives. A column the Arrow schema never carried is therefore still a real column, so it
    takes its type from ClickHouse. Do not skip such a column, because skipping it removes it
    from the table metadata, and so from HogQL, on every sync.

    Columns present in existing_columns but absent from db_columns are preserved
    to avoid losing schema information when get_columns() returns incomplete
    results during a sync (e.g., transient S3/ClickHouse introspection failures).
    """
    columns: dict[str, Any] = {}
    for column_name, db_column_type in db_columns.items():
        hogql_type = table_schema_dict.get(column_name) or hogql_type_name_for_clickhouse_type(db_column_type)

        existing_column = existing_columns.get(column_name)
        existing_hogql_type = existing_column.get("hogql") if isinstance(existing_column, dict) else None
        if existing_hogql_type == "StringJSONDatabaseField" and hogql_type == "StringDatabaseField":
            hogql_type = "StringJSONDatabaseField"

        columns[column_name] = {
            "clickhouse": db_column_type,
            "hogql": hogql_type,
        }

    # Preserve columns from prior syncs that are missing from the current introspection.
    # This prevents column loss when get_columns() returns partial results mid-sync.
    for column_name, column_meta in existing_columns.items():
        if column_name in columns:
            continue

        if isinstance(column_meta, dict):
            columns[column_name] = column_meta
        elif isinstance(column_meta, str):
            columns[column_name] = {
                "clickhouse": column_meta,
                "hogql": table_schema_dict.get(column_name, "StringDatabaseField"),
            }

    return columns


def _from_arrow_scalar(arrow_value: pyarrow.Scalar) -> Any:
    """Converts arrow scalar into Python type. Currently adds "UTC" to naive date times and converts all others to UTC"""
    row_value = arrow_value.as_py()

    if isinstance(row_value, date) and not isinstance(row_value, datetime):
        return row_value
    elif isinstance(row_value, datetime):
        row_value = pendulum.instance(row_value).in_tz("UTC")
    return row_value


dlt.common.libs.pyarrow.from_arrow_scalar = _from_arrow_scalar  # ty: ignore[invalid-assignment]


@dataclass(frozen=False)
class PipelineInputs:
    source_id: uuid.UUID
    run_id: str
    schema_id: uuid.UUID
    dataset_name: str
    job_type: SourceKey
    team_id: int


async def update_last_synced_at(job_id: str, schema_id: str, team_id: int) -> None:
    @database_sync_to_async_pool
    @retry_on_operational_error
    def _update():
        job = ExternalDataJob.objects.get(pk=job_id)
        # `last_full_run_at` rides along in the same locked write: only a run that reached
        # post-load extracted anything, which is what bounds how long a schema can go on
        # negative probes alone (see `_fast_return_eligible`). The helper's select_for_update
        # also stops this save from clobbering a concurrent `sync_type_config` update.
        update_sync_type_config_keys(
            schema_id,
            team_id,
            updates={"last_full_run_at": dt.datetime.now(dt.UTC).isoformat()},
            extra_model_fields={"last_synced_at": job.created_at, "last_checked_at": job.created_at},
        )

    await _update()


def _purge_stale_buffer_then_mark_initial_sync_complete(
    schema_id: str, team_id: int, logger: FilteringBoundLogger
) -> None:
    # cdc.source_manager pulls in pipeline_v3, whose package __init__ imports common.load, which
    # imports this module back — a true cycle only a deferred import breaks.
    from products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager import (  # noqa: PLC0415
        purge_buffer_before_handover,
    )

    # The row lock is held from the marker read through the flip. Capture sets the marker under the
    # same lock before it writes the table's first file, so it cannot mark the table and write
    # between the read and a purge that would delete what it wrote.
    with transaction.atomic():
        schema = ExternalDataSchema.objects.select_for_update().exclude(deleted=True).get(id=schema_id, team_id=team_id)
        # About to flip a CDC schema snapshot→streaming, after which the consumer merges the buffer, so
        # what it must not replay goes first. A concurrent capture tick is the one other writer, and the
        # consumer's position guard covers what it leaves.
        if schema.is_cdc and not schema.initial_sync_complete and schema.cdc_mode == "snapshot":
            purge_buffer_before_handover(schema, logger)
        mark_initial_sync_complete(schema_id=schema_id, team_id=team_id)


async def set_initial_sync_complete(schema_id: str, team_id: int, logger: FilteringBoundLogger) -> None:
    await database_sync_to_async_pool(_purge_stale_buffer_then_mark_initial_sync_complete)(
        schema_id=schema_id, team_id=team_id, logger=logger
    )


def _refresh_cumulative_row_count(
    table: DataWarehouseTable, logger: FilteringBoundLogger, context: str, live_row_count: Optional[int] = None
) -> None:
    # The Delta log gives the same number as a count of the published files, without the chdb
    # subprocess or the ClickHouse cluster read of every file that get_count() needs.
    if live_row_count is not None:
        table.row_count = live_row_count
        return

    # Counting the full S3 dataset can exceed both the chdb and ClickHouse-cluster timeouts on a
    # large table (get_count() then raises). That's only a display stat, not the synced data itself
    # (already written successfully by this point) — keep the previous row_count rather than let it
    # fail the whole table registration.
    try:
        table.row_count = table.get_count()
    except Exception:
        logger.warning(f"Could not refresh cumulative row count for {context}, keeping previous value", exc_info=True)


def _storage_delta_mib(table: DataWarehouseTable | None, live_size_mib: Optional[float]) -> Optional[float]:
    if live_size_mib is None:
        return None
    previous_size_mib = (table.size_in_s3_mib or 0) if table is not None else 0
    return live_size_mib - previous_size_mib


def _record_storage_delta(job: ExternalDataJob, storage_delta_mib: Optional[float]) -> None:
    if storage_delta_mib is None:
        return
    # One job can register more than once: a redelivered final batch runs post-load again, and a CDC
    # snapshot also seeds its companion table. Each registration adds its own change, so a second
    # pass that changes nothing does not erase the first.
    job.storage_delta_mib = (job.storage_delta_mib or 0) + storage_delta_mib
    # A queryset update does not raise when the job row was deleted during post-load.
    retry_on_db_connection_drop(
        lambda: ExternalDataJob.objects.filter(pk=job.pk).update(
            storage_delta_mib=job.storage_delta_mib, updated_at=timezone.now()
        )
    )


def own_linked_table(schema: ExternalDataSchema, pipeline: ExternalDataSource) -> DataWarehouseTable | None:
    """The schema's linked table, unless the link is its history table.

    cdc_only links the schema to its history table. Reusing that link after a switch to a mode that
    writes the consolidated table would publish the consolidated data under the history table's record,
    and the consolidated table would never get a record of its own. A pinned folder can give the
    schema's own table the legacy history name, and then the link is right.
    """
    table = schema.table
    if table is None:
        return None
    names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
    if table.name == build_table_name(pipeline, names.table_storage_name):
        return table
    if table.is_history_table:
        return None
    # A history table registered before the marker existed carries only its legacy name.
    legacy_name = build_table_name(pipeline, companion_resource_name(schema.name, LEGACY_HISTORY_NAMING))
    return None if table.name == legacy_name else table


def find_orphan_table(schema: ExternalDataSchema, source: ExternalDataSource) -> DataWarehouseTable | None:
    """A live table with the schema's table name that no schema owns.

    Two schema names can resolve to one table name, so the table must have no owning schema.
    """
    names = resolve_table_and_folder_names(schema.name, schema.resolved_s3_folder_name)
    return DataWarehouseTable.objects.filter(
        team_id=schema.team_id,
        name=build_table_name(source, names.table_storage_name),
        external_data_source_id=source.id,
        deleted=False,
        externaldataschema__isnull=True,
    ).first()


def find_replaced_self_managed_table(
    schema: ExternalDataSchema, source: ExternalDataSource
) -> DataWarehouseTable | None:
    """The self-managed table the schema's first sync replaces, when it still reads the files the schema copies.

    A table the user edited after the migration reads other files now, so the sync must not replace it,
    and gets a table of its own. A table this source already took over but that no schema owns is
    the result of a publish that stopped before the link, so the next publish finishes it.
    """
    ref = self_managed_table_ref(schema)
    if ref is None:
        return None
    return (
        DataWarehouseTable.objects.filter(team_id=schema.team_id, id=ref.table_id, deleted=False)
        .filter(externaldataschema__isnull=True)
        .filter(
            Q(external_data_source__isnull=True, url_pattern=ref.url_pattern, format=ref.format)
            | Q(external_data_source_id=source.id)
        )
        .first()
    )


def find_adopted_self_managed_table(
    schema: ExternalDataSchema, source: ExternalDataSource
) -> DataWarehouseTable | None:
    """The self-managed table an earlier publish of the schema already moved into the source, but didn't link.

    The table keeps its own name, so the name lookup in `find_orphan_table` can't find it.
    """
    ref = self_managed_table_ref(schema)
    if ref is None:
        return None
    return DataWarehouseTable.objects.filter(
        team_id=schema.team_id,
        id=ref.table_id,
        external_data_source_id=source.id,
        deleted=False,
        externaldataschema__isnull=True,
    ).first()


def relink_orphan_table(
    schema: ExternalDataSchema, source: ExternalDataSource, logger: FilteringBoundLogger
) -> DataWarehouseTable | None:
    """Link an unlinked schema to its orphan table before extraction. Returns the schema's table.

    The extract side treats a schema with no table as a first sync, and the loader then rebuilds
    the table from empty. An orphan holds the rows of earlier runs, so the run must merge into it.
    """
    # A cdc_only schema links to its `_cdc` companion, so a table with the consolidated name is not its own.
    if schema.table_id is not None or (schema.is_cdc and schema.cdc_table_mode == "cdc_only"):
        return schema.table

    orphan = find_orphan_table(schema, source) or find_adopted_self_managed_table(schema, source)
    if orphan is None:
        return None

    schema.table = orphan
    schema.save(update_fields=["table", "updated_at"])
    logger.warning(
        "Relinked an orphaned table to its schema before extraction",
        table_id=str(orphan.id),
        schema_id=str(schema.id),
    )
    return orphan


async def validate_schema_and_update_table(
    run_id: str,
    team_id: int,
    schema_id: uuid.UUID,
    row_count: int,
    table_format: DataWarehouseTableFormat,
    queryable_folder: str,
    table_schema_dict: Optional[dict[str, str]] = None,
    primary_keys: Optional[list[str]] = None,
    delta_schema_json: Optional[str] = None,
    live_row_count: Optional[int] = None,
    live_size_mib: Optional[float] = None,
) -> None:
    """
    Async version of validate_schema_and_update_table_sync.

    Validates the schemas of data that has been synced by external data job.
    If the schemas are valid, it creates or updates the DataWarehouseTable model with the new url pattern.

    Arguments:
        run_id: The id of the external data job
        team_id: The id of the team
        schema_id: The schema for which the data job relates to
        row_count: The count of synced rows
        table_format: The format of the table
        table_schema_dict: The schema of the table
        delta_schema_json: The Delta table's schema. When given and unchanged since the columns were
            last registered (together with the projection inputs), the ClickHouse introspection and
            the column write are skipped; the pointer flip and the row count still happen.
        live_row_count: The row count of the published files, read from the Delta log. When given,
            it is the table size. `row_count` is the fallback, and can be only the last attempt's rows.
        live_size_mib: The size of the published files, read from the Delta log. When given, it is
            recorded as the table's size and the change is added to the job's `storage_delta_mib`.
            When None, the recorded size stays as it is.
    """
    logger = LOGGER.bind(team_id=team_id)

    @database_sync_to_async_pool
    def _validate_and_update():
        job = ExternalDataJob.objects.prefetch_related(
            "pipeline", Prefetch("schema", queryset=ExternalDataSchema.objects.prefetch_related("source"))
        ).get(pk=run_id)

        external_data_schema = (
            ExternalDataSchema.objects.prefetch_related("source")
            .exclude(deleted=True)
            .get(id=schema_id, team_id=team_id)
        )

        _schema_id = external_data_schema.id
        _schema_name: str = external_data_schema.name

        # The HogQL table name derives from the raw schema name (only lower-cased); the S3 folder is
        # the snake_cased `s3_folder_name`. They differ on purpose — see `resolve_table_and_folder_names`.
        names = resolve_table_and_folder_names(_schema_name, external_data_schema.resolved_s3_folder_name)
        table_name = build_table_name(job.pipeline, names.table_storage_name)
        new_url_pattern = job.url_pattern_by_schema(names.folder_name)

        try:
            logger.info(
                f"Run row count for {_schema_name} ({_schema_id}) is {row_count}, "
                f"Delta log row count is {live_row_count}"
            )

            table_params = {
                "name": table_name,
                "format": table_format,
                "url_pattern": new_url_pattern,
                "team_id": team_id,
                "row_count": live_row_count if live_row_count is not None else row_count,
                "queryable_folder": queryable_folder,
            }

            # Resolve (or create) the target table and introspect its ClickHouse schema BEFORE
            # opening a transaction. get_count()/get_columns() hit ClickHouse and retry with
            # backoff when the cluster is degraded — running them inside transaction.atomic()
            # held the Postgres transaction (and the select_for_update row lock below) open for
            # minutes, surfacing as "idle in transaction" connections that stalled vacuum and
            # exhausted the connection pool.
            table_created: DataWarehouseTable | None = own_linked_table(external_data_schema, job.pipeline)

            if table_created is None:
                # The ServerException handler below can leave a created table unlinked, so look for
                # that orphan before the skip decides no table exists.
                table_created = find_orphan_table(external_data_schema, job.pipeline)
                if table_created is not None:
                    logger.debug(f"Found existing table {table_created.id} - reusing it for schema {_schema_id}")

            if table_created is None:
                table_created = find_replaced_self_managed_table(external_data_schema, job.pipeline)

            # A reported row_count of 0 does not always mean the run wrote nothing: the v3 consumer
            # can read 0 on a redelivered final batch, and a resumed run counts only its own attempt.
            # A publish step with nothing to make queryable is what an empty first sync looks like.
            if row_count == 0 and table_created is None:
                logger.warning("Skipping table creation: row_count is 0 and no table exists yet")
                return

            if table_created:
                table = table_created
                previous_queryable_folder = table.queryable_folder
                storage_delta_mib = _storage_delta_mib(table, live_size_mib)
                table.format = table_params["format"]
                table.url_pattern = new_url_pattern
                table.queryable_folder = queryable_folder
                if live_row_count is not None:
                    table.row_count = live_row_count
                elif external_data_schema.table_row_count_is_cumulative or row_count == 0:
                    # A reported 0 can under-count a real write (see above), so read the true count
                    # from the just-published files rather than zero a table we are republishing.
                    _refresh_cumulative_row_count(table, logger, f"{_schema_name} ({_schema_id})")
                else:
                    # A count of the files on each full refresh costs more than this statistic is
                    # worth, so a run that resumed stores only the rows of its last attempt here.
                    table.row_count = row_count
                # get_count() above can retry against a degraded ClickHouse cluster for minutes, long
                # enough for the pooled Postgres connection to be recycled underneath us. Retry once
                # on a fresh connection rather than let this escape as error-tracking noise.
                # new_url_pattern above is derived from the job's own destination folder, not from
                # request input, so this sync is a trusted writer of a credential-less table's URL.
                update_fields = ["format", "url_pattern", "queryable_folder", "row_count"]
                if table.external_data_source_id is None:
                    # A self-managed table this schema replaces reads its own bucket until now.
                    # Adoption makes the table resolve through the source's rules. Checked here, after
                    # the row count that can block for minutes, so a rule change has the least time
                    # to land between the check and the save.
                    assert_adoption_keeps_access(table, job.pipeline)
                    update_fields.extend(table.adopt_into_source(job.pipeline))
                    logger.info(f"Adopted self-managed table {table.id} into source {job.pipeline.id}")
                if live_size_mib is not None:
                    table.size_in_s3_mib = live_size_mib
                    update_fields.append("size_in_s3_mib")

                def _publish_pointer_and_mapping() -> None:
                    with transaction.atomic():
                        DataWarehouseTable.raw_objects.select_for_update().get(id=table.id)
                        locked_schema = ExternalDataSchema.objects.select_for_update(of=("self",)).get(
                            id=_schema_id, team_id=team_id
                        )
                        config = dict(locked_schema.sync_type_config or {})
                        if promote_pending_column_source_names(
                            config,
                            table.id,
                            run_id,
                            queryable_folder=queryable_folder,
                            previous_queryable_folder=previous_queryable_folder,
                            update_schema_config=True,
                        ):
                            locked_schema.sync_type_config = config
                            locked_schema.save(update_fields=["sync_type_config", "updated_at"], skip_activity_log=True)
                            external_data_schema.sync_type_config = config
                        table.save(update_fields=update_fields, internally_computed_url_pattern=True)

                retry_on_db_connection_drop(_publish_pointer_and_mapping)
                _record_storage_delta(job, storage_delta_mib)
                _record_query_folder_pointer(
                    _schema_id, team_id, previous_queryable_folder, queryable_folder, run_id, logger
                )

            else:
                logger.debug(f"Creating table for schema: {str(schema_id)}")

                def _create_table_and_promote_mapping() -> DataWarehouseTable:
                    with transaction.atomic():
                        locked_schema = ExternalDataSchema.objects.select_for_update(of=("self",)).get(
                            id=_schema_id, team_id=team_id
                        )
                        created = DataWarehouseTable.objects.create(
                            external_data_source_id=job.pipeline.id,
                            created_via=DataWarehouseTableCreatedVia.SOURCE,
                            size_in_s3_mib=live_size_mib,
                            **table_params,
                        )
                        config = dict(locked_schema.sync_type_config or {})
                        if promote_pending_column_source_names(
                            config,
                            created.id,
                            run_id,
                            queryable_folder=queryable_folder,
                            update_schema_config=True,
                        ):
                            locked_schema.sync_type_config = config
                            locked_schema.save(update_fields=["sync_type_config", "updated_at"], skip_activity_log=True)
                            external_data_schema.sync_type_config = config
                        return created

                table = retry_on_db_connection_drop(_create_table_and_promote_mapping)
                _record_storage_delta(job, _storage_delta_mib(None, live_size_mib))
                _record_query_folder_pointer(_schema_id, team_id, None, queryable_folder, run_id, logger)
                table_created = table

            assert isinstance(table_created, DataWarehouseTable) and table_created is not None

            # Prefer source-detected PKs (always present) over the schema model's PKs (only set
            # for CDC and user-picked incremental keys) so non-CDC schemas don't drop their PKs.
            effective_primary_keys = primary_keys or external_data_schema.primary_key_columns

            fingerprint: Optional[str] = None
            if delta_schema_json is not None:
                fingerprint = registered_schema_fingerprint(
                    delta_schema_json,
                    table_schema_dict or {},
                    external_data_schema.enabled_columns,
                    effective_primary_keys,
                    external_data_schema.incremental_field,
                )
                if (
                    fingerprint == (external_data_schema.sync_type_config or {}).get(REGISTERED_SCHEMA_FINGERPRINT_KEY)
                    and table_created.columns
                    and external_data_schema.table_id == table_created.id
                ):
                    logger.debug(
                        f"Registered schema unchanged for {_schema_name} ({_schema_id}), skipping introspection"
                    )
                    return

            # safe_expose_ch_error=False keeps failures as ServerException (see except clause below)
            # instead of the generic, user-facing Exception get_columns() raises by default.
            raw_db_columns = table_created.get_columns(safe_expose_ch_error=False)
            db_columns = {key: str(column.get("clickhouse", "")) for key, column in raw_db_columns.items()}

            selection_changed = False

            def _persist_columns() -> None:
                nonlocal selection_changed
                with transaction.atomic():
                    # select_for_update prevents two concurrent sync operations from
                    # causing a lost-update: both would read the current columns,
                    # merge independently, and one write would overwrite the other.
                    # Use raw_objects to skip the default manager's select_related —
                    # its nullable LEFT JOINs are rejected by Postgres under FOR UPDATE.
                    table_for_update = DataWarehouseTable.raw_objects.select_for_update().get(id=table_created.id)
                    # schema could have been deleted or had its column selection edited while get_columns() ran
                    schema_model = (
                        ExternalDataSchema.objects.select_for_update(of=("self",))
                        .prefetch_related("source")
                        .exclude(deleted=True)
                        .get(id=_schema_id, team_id=team_id)
                    )
                    selection_changed = schema_model.enabled_columns != external_data_schema.enabled_columns
                    current_primary_keys = primary_keys or schema_model.primary_key_columns
                    existing_columns = table_for_update.columns or {}
                    columns = merge_columns(db_columns, table_schema_dict or {}, existing_columns)
                    # Project to the latest enabled_columns so disabled columns the user already deselected
                    # don't creep back into HogQL via the Delta schema or a stale pre-edit snapshot.
                    raw_meta_cols = (schema_model.schema_metadata or {}).get("columns")
                    known_source_columns = (
                        [
                            col["name"]
                            for col in raw_meta_cols
                            if isinstance(col, dict) and isinstance(col.get("name"), str)
                        ]
                        if isinstance(raw_meta_cols, list)
                        else None
                    )
                    column_source_names, ambiguous_storage_columns = _schema_column_mapping_for_table(
                        schema_model.sync_type_config, table_for_update.id
                    )
                    columns = filter_dwh_columns_by_enabled_columns(
                        columns,
                        schema_model.enabled_columns,
                        current_primary_keys,
                        schema_model.incremental_field,
                        fall_back_to_all_columns=False,
                        known_source_columns=known_source_columns,
                        column_source_names=column_source_names,
                        ambiguous_storage_columns=ambiguous_storage_columns,
                    )
                    table_for_update.set_columns(columns)
                    table_for_update.save(update_fields=["columns", "column_order"])
                    # Keep local reference in sync
                    table_created.set_columns(columns)

                    config = dict(schema_model.sync_type_config or {})
                    config_changed = False
                    if schema_model.table_id is not None and schema_model.table_id != table_created.id:
                        raw_retained = config.get("retained_table_ids")
                        retained = (
                            [r for r in raw_retained if isinstance(r, str)] if isinstance(raw_retained, list) else []
                        )
                        if str(schema_model.table_id) not in retained:
                            config["retained_table_ids"] = [*retained, str(schema_model.table_id)]
                            config_changed = True
                    raw_retained = config.get("retained_table_ids")
                    if isinstance(raw_retained, list) and str(table_created.id) in raw_retained:
                        updated_retained = [
                            r for r in raw_retained if isinstance(r, str) and r != str(table_created.id)
                        ]
                        if updated_retained:
                            config["retained_table_ids"] = updated_retained
                        else:
                            config.pop("retained_table_ids", None)
                        config_changed = True
                    if config_changed:
                        schema_model.sync_type_config = config
                    schema_model.table = table_created
                    schema_model.save()

            # get_columns() above retries against ClickHouse the same way and can also block for
            # minutes, long enough for the pooled connection used by select_for_update() below to go
            # stale. A dropped connection mid-atomic-block rolls the block back, so retrying it whole
            # is safe.
            retry_on_db_connection_drop(_persist_columns)
            if fingerprint is not None and not selection_changed:
                _record_registered_schema_fingerprint(_schema_id, team_id, fingerprint, logger)

        except ServerException as err:
            # 636 (CANNOT_EXTRACT_TABLE_STRUCTURE) and 742 (DELTA_KERNEL_ERROR, "No files in log
            # segment") both mean the Delta table has no committed files yet - expected before a
            # schema's first successful sync, or when a run wrote zero new rows.
            if err.code in (636, 742):
                logger.exception(
                    f"Data Warehouse: No data for schema {_schema_name} for external data job {job.pk}",
                    exc_info=err,
                )
            else:
                logger.exception(
                    f"Data Warehouse: Unknown ServerException {job.pk}",
                    exc_info=err,
                )
        except Exception as e:
            # TODO: handle other exceptions here
            logger.exception(
                f"Data Warehouse: Could not validate schema for external data job {job.pk}",
                exc_info=e,
            )
            raise

    await _validate_and_update()


async def register_cdc_companion_table(
    run_id: str,
    team_id: int,
    schema_id: uuid.UUID,
    resource_name: str,
    row_count: int,
    table_format: DataWarehouseTableFormat,
    queryable_folder: str,
    table_schema_dict: Optional[dict[str, str]] = None,
    set_as_schema_table: bool = False,
    live_row_count: Optional[int] = None,
    live_size_mib: Optional[float] = None,
    project_columns: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
) -> None:
    """Create or update a standalone DataWarehouseTable for a CDC companion resource (e.g. `{schema_name}_cdc`).

    Unlike `validate_schema_and_update_table`, this does NOT update `schema.table` — the companion table is
    independent of the main schema table so that writing CDC history never overwrites the snapshot queryable folder.

    When ``set_as_schema_table`` is True (used for cdc_only mode), the companion table is also linked as the
    schema's primary table so the UI shows row counts and query links.
    """
    logger = LOGGER.bind(team_id=team_id)

    if row_count == 0:
        await logger.awarning("Skipping `register_cdc_companion_table` due to `row_count` being 0")
        return

    @database_sync_to_async_pool
    def _register():
        job = ExternalDataJob.objects.prefetch_related("pipeline").get(pk=run_id)

        normalized_resource_name = NamingConvention.normalize_identifier(resource_name)
        companion_table_name = build_table_name(job.pipeline, resource_name)
        new_url_pattern = job.url_pattern_by_schema(normalized_resource_name)

        table_params = {
            "name": companion_table_name,
            "format": table_format,
            "url_pattern": new_url_pattern,
            "team_id": team_id,
            "row_count": row_count,
            "queryable_folder": queryable_folder,
        }

        try:
            # Resolve (or create) the companion table and introspect its ClickHouse schema BEFORE
            # opening a transaction — get_count()/get_columns() hit ClickHouse and can take minutes
            # when the cluster is degraded, so holding a Postgres transaction open across them is
            # what produced minutes-long "idle in transaction" connections.
            # Find existing companion table (not schema.table) by name
            same_name = DataWarehouseTable.objects.filter(
                team_id=team_id,
                name=companion_table_name,
                external_data_source_id=job.pipeline.id,
                deleted=False,
            )
            companion_table: DataWarehouseTable | None = not_another_schemas_table(same_name, schema_id).first()
            if companion_table is None and same_name.exists():
                # Another schema's table has this name. Taking its record would point it at this history,
                # and a second record of the same name would hide one of them.
                raise HistoryTableNameTakenError(
                    f"{companion_table_name} is already the name of another table of this source"
                )

            previous_queryable_folder = companion_table.queryable_folder if companion_table else None
            storage_delta_mib = _storage_delta_mib(companion_table, live_size_mib)
            if companion_table:
                table = companion_table
                table.format = table_format
                table.url_pattern = new_url_pattern
                table.queryable_folder = queryable_folder
                table.mark_as_history_table()
                _refresh_cumulative_row_count(table, logger, companion_table_name, live_row_count)
                # Scope to the fields changed here so this out-of-transaction save doesn't rewrite
                # `columns` with its pre-merge value before the column save below.
                # get_count() above can retry against a degraded ClickHouse cluster for minutes, long
                # enough for the pooled Postgres connection to be recycled underneath us. Retry once
                # on a fresh connection rather than let this escape as error-tracking noise.
                # new_url_pattern above is derived from the job's own destination folder, not from
                # request input, so this sync is a trusted writer of a credential-less table's URL.
                update_fields = ["format", "url_pattern", "queryable_folder", "options", "row_count"]
                if live_size_mib is not None:
                    table.size_in_s3_mib = live_size_mib
                    update_fields.append("size_in_s3_mib")

                def _publish_companion_pointer_and_mapping() -> None:
                    with transaction.atomic():
                        DataWarehouseTable.raw_objects.select_for_update().get(id=table.id)
                        locked_schema = (
                            ExternalDataSchema.objects.select_for_update(of=("self",))
                            .filter(id=schema_id, team_id=team_id)
                            .first()
                        )
                        if locked_schema is not None:
                            config = dict(locked_schema.sync_type_config or {})
                            if promote_pending_column_source_names(
                                config,
                                table.id,
                                run_id,
                                queryable_folder=queryable_folder,
                                previous_queryable_folder=previous_queryable_folder,
                                update_schema_config=set_as_schema_table,
                            ):
                                locked_schema.sync_type_config = config
                                locked_schema.save(
                                    update_fields=["sync_type_config", "updated_at"], skip_activity_log=True
                                )
                        table.save(update_fields=update_fields, internally_computed_url_pattern=True)

                retry_on_db_connection_drop(_publish_companion_pointer_and_mapping)
                run_pending_access_rules_copy(schema_id, team_id, table)
            else:
                # The table and the access rules it waits for commit together, so it is never readable without them.
                with transaction.atomic():
                    lock_schema_for_history_registration(schema_id, team_id)
                    locked_schema = ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).first()
                    # A registration that overlapped this one may have created the table while this one waited.
                    registered = not_another_schemas_table(
                        DataWarehouseTable.objects.filter(
                            team_id=team_id,
                            name=companion_table_name,
                            external_data_source_id=job.pipeline.id,
                            deleted=False,
                        ),
                        schema_id,
                    ).first()
                    if registered is None:
                        logger.debug(f"Creating CDC companion table: {companion_table_name}")
                        companion_table = DataWarehouseTable(
                            external_data_source_id=job.pipeline.id,
                            created_via=DataWarehouseTableCreatedVia.SOURCE,
                            size_in_s3_mib=live_size_mib,
                            **table_params,
                        )
                        # The batches carry the validity columns of the naming this run chose for the table.
                        companion_table.mark_as_history_table(
                            ph_naming=history_naming_of(table_schema_dict or {}) == HISTORY_NAMING
                        )
                        companion_table.save()
                    else:
                        previous_queryable_folder = registered.queryable_folder
                        storage_delta_mib = _storage_delta_mib(registered, live_size_mib)
                        companion_table = registered
                        companion_table.format = table_format
                        companion_table.url_pattern = new_url_pattern
                        companion_table.queryable_folder = queryable_folder
                        companion_table.mark_as_history_table()
                        companion_table.save(
                            update_fields=["format", "url_pattern", "queryable_folder", "options"],
                            internally_computed_url_pattern=True,
                        )
                    if locked_schema is not None:
                        config = dict(locked_schema.sync_type_config or {})
                        if promote_pending_column_source_names(
                            config,
                            companion_table.id,
                            run_id,
                            queryable_folder=queryable_folder,
                            previous_queryable_folder=previous_queryable_folder,
                            update_schema_config=set_as_schema_table,
                        ):
                            locked_schema.sync_type_config = config
                            locked_schema.save(update_fields=["sync_type_config", "updated_at"], skip_activity_log=True)
                    run_pending_access_rules_copy(schema_id, team_id, companion_table)
            _record_storage_delta(job, storage_delta_mib)
            _record_query_folder_pointer(
                schema_id, team_id, previous_queryable_folder, queryable_folder, run_id, logger
            )

            raw_db_columns = companion_table.get_columns()
            db_columns = {key: str(column.get("clickhouse", "")) for key, column in raw_db_columns.items()}

            def _persist_columns() -> None:
                from products.warehouse_sources.backend.temporal.data_imports.incremental_history import (
                    registered_history_columns,
                )

                with transaction.atomic():
                    table_for_update = DataWarehouseTable.raw_objects.select_for_update().get(id=companion_table.id)
                    schema_model = (
                        ExternalDataSchema.objects.select_for_update(of=("self",))
                        .exclude(deleted=True)
                        .filter(id=schema_id, team_id=team_id)
                        .first()
                    )
                    existing_columns = table_for_update.columns or {}
                    columns = merge_columns(db_columns, table_schema_dict or {}, existing_columns)
                    if project_columns is not None:
                        columns = project_columns(columns)
                    if schema_model is not None and schema_model.enabled_columns is not None:
                        raw_meta_cols = (schema_model.schema_metadata or {}).get("columns")
                        known_source_columns = (
                            [
                                col["name"]
                                for col in raw_meta_cols
                                if isinstance(col, dict) and isinstance(col.get("name"), str)
                            ]
                            if isinstance(raw_meta_cols, list)
                            else None
                        )
                        column_source_names, ambiguous_storage_columns = _schema_column_mapping_for_table(
                            schema_model.sync_type_config, table_for_update.id
                        )
                        columns = registered_history_columns(
                            columns,
                            schema_model.enabled_columns,
                            schema_model.primary_key_columns,
                            schema_model.incremental_field,
                            ph_naming=table_for_update.has_ph_history_naming,
                            fall_back_to_all_columns=False,
                            known_source_columns=known_source_columns,
                            column_source_names=column_source_names,
                            ambiguous_storage_columns=ambiguous_storage_columns,
                        )
                    table_for_update.set_columns(columns)
                    table_for_update.save(update_fields=["columns", "column_order"])
                    companion_table.set_columns(columns)

                    if schema_model is not None:
                        schema_update_fields: list[str] = []
                        config = dict(schema_model.sync_type_config or {})
                        config_changed = False
                        if config.get("history_table_id") != str(table_for_update.id):
                            config["history_table_id"] = str(table_for_update.id)
                            config_changed = True
                        if set_as_schema_table and schema_model.table_id != table_for_update.id:
                            if schema_model.table_id is not None:
                                raw_retained = config.get("retained_table_ids")
                                retained = (
                                    [r for r in raw_retained if isinstance(r, str)]
                                    if isinstance(raw_retained, list)
                                    else []
                                )
                                if str(schema_model.table_id) not in retained:
                                    config["retained_table_ids"] = [*retained, str(schema_model.table_id)]
                                    config_changed = True
                            schema_model.table = table_for_update
                            schema_update_fields.append("table")
                        if config_changed:
                            schema_model.sync_type_config = config
                            schema_update_fields.append("sync_type_config")
                        if schema_update_fields:
                            schema_model.save(update_fields=[*schema_update_fields, "updated_at"])

            # get_columns() above retries against ClickHouse the same way and can also block for
            # minutes, long enough for the pooled connection to go stale. A dropped connection rolls
            # the atomic block back, so retrying it whole is safe.
            retry_on_db_connection_drop(_persist_columns)

        except Exception as e:
            logger.exception(
                f"Data Warehouse: Could not register CDC companion table {companion_table_name}",
                exc_info=e,
            )
            raise

    await _register()
