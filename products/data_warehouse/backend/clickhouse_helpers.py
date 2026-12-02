"""ClickHouse source helpers shared between warehouse and direct-query modes.

Direct-query-only utilities (DataWarehouseTable upserts, the `direct://clickhouse` url_pattern, the
option keys that encode source location on a direct table) live in `direct_clickhouse.py`. ClickHouse
namespaces a table as database.table — there is no separate catalog level, and no foreign keys.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from products.data_warehouse.backend.direct_clickhouse import (
    DIRECT_CLICKHOUSE_DATABASE_OPTION,
    DIRECT_CLICKHOUSE_TABLE_OPTION,
    hide_direct_clickhouse_table,
    upsert_direct_clickhouse_table,
)
from products.data_warehouse.backend.sql_schema_reconcile import (
    DwhColumns,
    SqlReconcileHooks,
    reconcile_sql_schemas,
    reproject_direct_sql_table,
    schema_metadata_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.models import (
    ExternalDataSource,
    clickhouse_column_to_dwh_column,
    clickhouse_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    normalize_namespace,
    sql_schema_metadata,
)

if TYPE_CHECKING:
    pass

type ClickHouseDwhColumns = dict[str, dict[str, Any]]
# (database, table). ClickHouse has no separate catalog level.
type ClickHouseSourceLocation = tuple[str, str]

# ClickHouse's implicit default database when a source config leaves it unset.
_DEFAULT_CLICKHOUSE_DATABASE = "default"


def clickhouse_schema_metadata_to_dwh_columns(schema_metadata: dict[str, Any] | None) -> ClickHouseDwhColumns:
    return schema_metadata_to_dwh_columns(schema_metadata, clickhouse_column_to_dwh_column)


def get_clickhouse_source_location(
    *,
    schema_name: str,
    schema_metadata: dict[str, Any] | None = None,
    default_database: str | None = None,
) -> ClickHouseSourceLocation:
    """Resolve `(source_database, source_table_name)` for a ClickHouse row.

    Priority: explicit metadata → dot-split when no default database → default database fallback.
    """
    source_schema = schema_metadata.get("source_schema") if isinstance(schema_metadata, dict) else None
    source_table_name = schema_metadata.get("source_table_name") if isinstance(schema_metadata, dict) else None
    normalized_default = normalize_namespace(default_database)

    if isinstance(source_schema, str) and isinstance(source_table_name, str):
        return source_schema, source_table_name

    if normalized_default is None and "." in schema_name:
        inferred_database, inferred_table = schema_name.split(".", 1)
        return inferred_database, inferred_table

    return normalized_default or _DEFAULT_CLICKHOUSE_DATABASE, schema_name


def get_clickhouse_source_location_for_schema_model(
    *,
    schema_name: str,
    sync_type_config: dict[str, Any] | None = None,
    table_options: dict[str, Any] | None = None,
    default_database: str | None = None,
) -> ClickHouseSourceLocation:
    schema_metadata = (
        sync_type_config.get("schema_metadata")
        if isinstance(sync_type_config, dict) and isinstance(sync_type_config.get("schema_metadata"), dict)
        else None
    )
    if schema_metadata is not None:
        return get_clickhouse_source_location(
            schema_name=schema_name, schema_metadata=schema_metadata, default_database=default_database
        )

    table_source_database = (
        table_options.get(DIRECT_CLICKHOUSE_DATABASE_OPTION) if isinstance(table_options, dict) else None
    )
    table_source_table_name = (
        table_options.get(DIRECT_CLICKHOUSE_TABLE_OPTION) if isinstance(table_options, dict) else None
    )
    if isinstance(table_source_database, str) and isinstance(table_source_table_name, str):
        return table_source_database, table_source_table_name

    if "." in schema_name:
        inferred_database, inferred_table = schema_name.split(".", 1)
        return inferred_database, inferred_table

    return get_clickhouse_source_location(
        schema_name=schema_name, schema_metadata=None, default_database=default_database
    )


class _ClickHouseReconcileHooks(SqlReconcileHooks[ClickHouseSourceLocation]):
    engine = "clickhouse"

    def __init__(self, source: ExternalDataSource) -> None:
        super().__init__(source)
        self.default_database = SourceInputsStore.load(source).get("database")

    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> ClickHouseSourceLocation:
        return get_clickhouse_source_location(
            schema_name=schema_name, schema_metadata=schema_metadata, default_database=self.default_database
        )

    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> ClickHouseSourceLocation:
        return get_clickhouse_source_location_for_schema_model(
            schema_name=schema_name,
            sync_type_config=sync_type_config,
            table_options=table_options,
            default_database=self.default_database,
        )

    def schema_metadata(self, source_schema: SourceSchema, location: ClickHouseSourceLocation) -> dict[str, Any]:
        source_database, source_table_name = location
        return sql_schema_metadata(
            source_schema.columns,
            [],
            source_catalog=None,
            source_schema=source_database,
            source_table_name=source_table_name,
        )

    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]:
        return clickhouse_column_to_dwh_column(column_name, data_type, nullable)

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return clickhouse_columns_to_dwh_columns(columns)

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: ClickHouseSourceLocation
    ) -> Any:
        source_database, source_table_name = location
        return upsert_direct_clickhouse_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_database=source_database,
            source_table_name=source_table_name,
        )

    def hide_table(self, table: Any) -> None:
        hide_direct_clickhouse_table(table)


def reconcile_clickhouse_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    return reconcile_sql_schemas(_ClickHouseReconcileHooks(source), source_schemas=source_schemas, team_id=team_id)


def reproject_direct_clickhouse_table(
    schema_row: Any,
    *,
    source: ExternalDataSource,
    enabled_columns: list[str] | None,
) -> Any:
    return reproject_direct_sql_table(_ClickHouseReconcileHooks(source), schema_row, enabled_columns=enabled_columns)
