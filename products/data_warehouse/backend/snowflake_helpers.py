"""Snowflake source helpers shared between warehouse and direct-query modes.

Direct-query-only utilities (DataWarehouseTable upserts, the `direct://snowflake`
url_pattern, the option keys that encode source location on a direct table) live
in `direct_snowflake.py`. Generic projection / `schema_metadata` builders live in
`posthog/temporal/data_imports/sources/common/sql/{projection,metadata}.py`.
"""

from __future__ import annotations

from typing import Any

from products.data_warehouse.backend.direct_snowflake import (
    DIRECT_SNOWFLAKE_CATALOG_OPTION,
    DIRECT_SNOWFLAKE_SCHEMA_OPTION,
    DIRECT_SNOWFLAKE_TABLE_OPTION,
    hide_direct_snowflake_table,
    upsert_direct_snowflake_table,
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
    snowflake_column_to_dwh_column,
    snowflake_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    normalize_namespace,
    sql_schema_metadata,
)

type SnowflakeSourceLocation = tuple[str | None, str, str]  # (catalog, schema, table_name)


def get_default_snowflake_schema(source: ExternalDataSource) -> str | None:
    """Get the default schema for a Snowflake source, if any."""
    job_inputs = SourceInputsStore.load_settings(source)
    if "schema" in job_inputs:
        return normalize_namespace(job_inputs.get("schema"))
    return None


def get_default_snowflake_catalog(source: ExternalDataSource) -> str | None:
    database = SourceInputsStore.load(source).get("database")
    return database if isinstance(database, str) and database.strip() else None


def snowflake_schema_metadata_to_dwh_columns(schema_metadata: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return schema_metadata_to_dwh_columns(schema_metadata, snowflake_column_to_dwh_column)


def reproject_direct_snowflake_table(
    schema_row: Any,
    *,
    source: ExternalDataSource,
    enabled_columns: list[str] | None,
) -> Any:
    return reproject_direct_sql_table(_SnowflakeReconcileHooks(source), schema_row, enabled_columns=enabled_columns)


def get_snowflake_source_location(
    *,
    schema_name: str,
    schema_metadata: dict[str, Any] | None = None,
    default_catalog: str | None = None,
    default_schema: str | None = None,
) -> SnowflakeSourceLocation:
    """Resolve (catalog, schema, table_name) for a Snowflake source."""
    source_catalog = schema_metadata.get("source_catalog") if isinstance(schema_metadata, dict) else None
    source_schema = schema_metadata.get("source_schema") if isinstance(schema_metadata, dict) else None
    source_table_name = schema_metadata.get("source_table_name") if isinstance(schema_metadata, dict) else None
    normalized_default_schema = normalize_namespace(default_schema)

    catalog = source_catalog if isinstance(source_catalog, str) and source_catalog.strip() else default_catalog
    if isinstance(source_schema, str) and isinstance(source_table_name, str):
        return catalog, source_schema, source_table_name

    if normalized_default_schema is None and "." in schema_name:
        inferred_schema, inferred_table_name = schema_name.split(".", 1)
        return catalog, inferred_schema, inferred_table_name

    return catalog, normalized_default_schema or "", schema_name


def get_snowflake_source_location_for_schema_model(
    *,
    schema_name: str,
    sync_type_config: dict[str, Any] | None = None,
    table_options: dict[str, Any] | None = None,
    default_catalog: str | None = None,
    default_schema: str | None = None,
) -> SnowflakeSourceLocation:
    schema_metadata = (
        sync_type_config.get("schema_metadata")
        if isinstance(sync_type_config, dict) and isinstance(sync_type_config.get("schema_metadata"), dict)
        else None
    )
    if schema_metadata is not None:
        return get_snowflake_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_catalog=default_catalog,
            default_schema=default_schema,
        )

    opts = table_options if isinstance(table_options, dict) else {}
    table_source_catalog = opts.get(DIRECT_SNOWFLAKE_CATALOG_OPTION)
    table_source_schema = opts.get(DIRECT_SNOWFLAKE_SCHEMA_OPTION)
    table_source_table_name = opts.get(DIRECT_SNOWFLAKE_TABLE_OPTION)

    if isinstance(table_source_schema, str) and isinstance(table_source_table_name, str):
        return (
            table_source_catalog if isinstance(table_source_catalog, str) else default_catalog,
            table_source_schema,
            table_source_table_name,
        )

    return get_snowflake_source_location(
        schema_name=schema_name,
        schema_metadata=None,
        default_catalog=default_catalog,
        default_schema=default_schema,
    )


class _SnowflakeReconcileHooks(SqlReconcileHooks[SnowflakeSourceLocation]):
    engine = "snowflake"

    def __init__(self, source: ExternalDataSource) -> None:
        super().__init__(source)
        self.default_catalog = get_default_snowflake_catalog(source)
        self.default_schema = get_default_snowflake_schema(source)

    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> SnowflakeSourceLocation:
        return get_snowflake_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_catalog=self.default_catalog,
            default_schema=self.default_schema,
        )

    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> SnowflakeSourceLocation:
        return get_snowflake_source_location_for_schema_model(
            schema_name=schema_name,
            sync_type_config=sync_type_config,
            table_options=table_options,
            default_catalog=self.default_catalog,
            default_schema=self.default_schema,
        )

    def schema_metadata(self, source_schema: SourceSchema, location: SnowflakeSourceLocation) -> dict[str, Any]:
        source_catalog, source_schema_name, source_table_name = location
        return sql_schema_metadata(
            source_schema.columns,
            source_schema.foreign_keys,
            source_catalog=source_catalog,
            source_schema=source_schema_name,
            source_table_name=source_table_name,
        )

    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]:
        return snowflake_column_to_dwh_column(column_name, data_type, nullable)

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return snowflake_columns_to_dwh_columns(columns)

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: SnowflakeSourceLocation
    ) -> Any:
        source_catalog, source_schema, source_table_name = location
        return upsert_direct_snowflake_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_catalog=source_catalog,
            source_schema=source_schema,
            source_table_name=source_table_name,
        )

    def hide_table(self, table: Any) -> None:
        hide_direct_snowflake_table(table)


def reconcile_snowflake_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    return reconcile_sql_schemas(_SnowflakeReconcileHooks(source), source_schemas=source_schemas, team_id=team_id)
