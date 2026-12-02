"""MySQL source helpers shared between warehouse and direct-query modes.

Direct-query-only utilities (DataWarehouseTable upserts, the `direct://mysql`
url_pattern, the option keys that encode source location on a direct table) live
in `direct_mysql.py`. Generic projection / `schema_metadata` builders live in
`products/warehouse_sources/backend/temporal/data_imports/sources/common/sql/{projection,metadata}.py`.

Unlike Postgres there is no catalog level — a MySQL "schema" and "database" are
the same namespace, so a source location is just `(schema, table_name)`.
"""

from __future__ import annotations

from typing import Any

from products.data_warehouse.backend.direct_mysql import (
    DIRECT_MYSQL_SCHEMA_OPTION,
    DIRECT_MYSQL_TABLE_OPTION,
    hide_direct_mysql_table,
    upsert_direct_mysql_table,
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
    mysql_column_to_dwh_column,
    mysql_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    normalize_namespace,
    sql_schema_metadata,
)

type MySQLDwhColumns = dict[str, dict[str, Any]]
type MySQLSourceLocation = tuple[str, str]


def get_default_mysql_schema(source: ExternalDataSource) -> str | None:
    """The configured MySQL namespace, preserving old rows that predate the explicit `schema` key."""
    job_inputs = SourceInputsStore.load(source)
    if "schema" in job_inputs:
        return normalize_namespace(job_inputs.get("schema"))
    return normalize_namespace(job_inputs.get("database"))


def mysql_schema_metadata_to_dwh_columns(schema_metadata: dict[str, Any] | None) -> MySQLDwhColumns:
    return schema_metadata_to_dwh_columns(schema_metadata, mysql_column_to_dwh_column)


def get_mysql_source_location(
    *,
    schema_name: str,
    schema_metadata: dict[str, Any] | None = None,
    default_schema: str | None = None,
) -> MySQLSourceLocation:
    """Resolve `(source_schema, source_table_name)` for a MySQL row.

    Priority: explicit metadata → dot-split when no default schema → default schema fallback.
    """
    source_schema = schema_metadata.get("source_schema") if isinstance(schema_metadata, dict) else None
    source_table_name = schema_metadata.get("source_table_name") if isinstance(schema_metadata, dict) else None
    normalized_default = normalize_namespace(default_schema)

    if isinstance(source_schema, str) and isinstance(source_table_name, str):
        return source_schema, source_table_name

    if normalized_default is None and "." in schema_name:
        inferred_schema, inferred_table = schema_name.split(".", 1)
        return inferred_schema, inferred_table

    return normalized_default or "", schema_name


def get_mysql_source_location_for_schema_model(
    *,
    schema_name: str,
    sync_type_config: dict[str, Any] | None = None,
    table_options: dict[str, Any] | None = None,
    default_schema: str | None = None,
) -> MySQLSourceLocation:
    schema_metadata = (
        sync_type_config.get("schema_metadata")
        if isinstance(sync_type_config, dict) and isinstance(sync_type_config.get("schema_metadata"), dict)
        else None
    )
    if schema_metadata is not None:
        return get_mysql_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_schema=default_schema,
        )

    table_source_schema = table_options.get(DIRECT_MYSQL_SCHEMA_OPTION) if isinstance(table_options, dict) else None
    table_source_table_name = table_options.get(DIRECT_MYSQL_TABLE_OPTION) if isinstance(table_options, dict) else None
    if isinstance(table_source_schema, str) and isinstance(table_source_table_name, str):
        return table_source_schema, table_source_table_name

    return get_mysql_source_location(
        schema_name=schema_name,
        schema_metadata=None,
        default_schema=default_schema,
    )


class _MySQLReconcileHooks(SqlReconcileHooks[MySQLSourceLocation]):
    engine = "mysql"
    keeps_location_matched_rows = True

    def __init__(self, source: ExternalDataSource) -> None:
        super().__init__(source)
        self.default_schema = get_default_mysql_schema(source)

    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> MySQLSourceLocation:
        return get_mysql_source_location(
            schema_name=schema_name, schema_metadata=schema_metadata, default_schema=self.default_schema
        )

    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> MySQLSourceLocation:
        return get_mysql_source_location_for_schema_model(
            schema_name=schema_name,
            sync_type_config=sync_type_config,
            table_options=table_options,
            default_schema=self.default_schema,
        )

    def schema_metadata(self, source_schema: SourceSchema, location: MySQLSourceLocation) -> dict[str, Any]:
        source_schema_name, source_table_name = location
        return sql_schema_metadata(
            source_schema.columns,
            source_schema.foreign_keys,
            source_schema=source_schema_name,
            source_table_name=source_table_name,
        )

    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]:
        return mysql_column_to_dwh_column(column_name, data_type, nullable)

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return mysql_columns_to_dwh_columns(columns)

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: MySQLSourceLocation
    ) -> Any:
        source_schema, source_table_name = location
        return upsert_direct_mysql_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_schema=source_schema,
            source_table_name=source_table_name,
        )

    def hide_table(self, table: Any) -> None:
        hide_direct_mysql_table(table)


def reconcile_mysql_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    return reconcile_sql_schemas(_MySQLReconcileHooks(source), source_schemas=source_schemas, team_id=team_id)


def reproject_direct_mysql_table(
    schema_row: Any,
    *,
    source: ExternalDataSource,
    enabled_columns: list[str] | None,
) -> Any:
    return reproject_direct_sql_table(_MySQLReconcileHooks(source), schema_row, enabled_columns=enabled_columns)
