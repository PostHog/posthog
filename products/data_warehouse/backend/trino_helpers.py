"""Trino source helpers shared between warehouse and direct-query modes.

Direct-query-only utilities (DataWarehouseTable upserts, the `direct://trino`
url_pattern, the option keys that encode source location on a direct table) live in
`direct_trino.py`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from products.data_warehouse.backend.direct_trino import (
    DIRECT_TRINO_CATALOG_OPTION,
    DIRECT_TRINO_SCHEMA_OPTION,
    DIRECT_TRINO_TABLE_OPTION,
    hide_direct_trino_table,
    upsert_direct_trino_table,
)
from products.data_warehouse.backend.sql_schema_reconcile import (
    DwhColumns,
    SqlReconcileHooks,
    project_columns_by_raw_name,
    reconcile_sql_schemas,
    reproject_direct_sql_table,
    schema_metadata_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.models import (
    ExternalDataSource,
    get_direct_external_data_source_for_connection,
    trino_column_to_dwh_column,
    trino_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    normalize_namespace,
    sql_schema_metadata,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema

type TrinoSourceLocation = tuple[str | None, str, str]  # (database, schema, table_name)


def get_default_trino_catalog(source: ExternalDataSource) -> str | None:
    catalog = SourceInputsStore.load(source).get("catalog")
    return catalog if isinstance(catalog, str) and catalog.strip() else None


def trino_schema_metadata_to_dwh_columns(schema_metadata: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return schema_metadata_to_dwh_columns(schema_metadata, trino_column_to_dwh_column)


def reproject_direct_trino_table(
    schema_row: Any,
    *,
    source: ExternalDataSource,
    enabled_columns: list[str] | None,
) -> Any:
    return reproject_direct_sql_table(_TrinoReconcileHooks(source), schema_row, enabled_columns=enabled_columns)


def get_trino_source_location(
    *,
    schema_name: str,
    schema_metadata: dict[str, Any] | None = None,
    default_catalog: str | None = None,
    default_schema: str | None = None,
) -> TrinoSourceLocation:
    """Resolve (database, schema, table_name) for a Trino source.

    Discovery always stamps the full location into `schema_metadata`; name parsing exists
    only for rows created without it (`db.schema.table` or `schema.table` display names).
    """
    source_catalog = schema_metadata.get("source_catalog") if isinstance(schema_metadata, dict) else None
    source_schema = schema_metadata.get("source_schema") if isinstance(schema_metadata, dict) else None
    source_table_name = schema_metadata.get("source_table_name") if isinstance(schema_metadata, dict) else None
    normalized_default_schema = normalize_namespace(default_schema)

    catalog = source_catalog if isinstance(source_catalog, str) and source_catalog.strip() else default_catalog
    if isinstance(source_schema, str) and isinstance(source_table_name, str):
        return catalog, source_schema, source_table_name

    parts = schema_name.split(".")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return catalog, parts[0], parts[1]

    return catalog, normalized_default_schema or "", schema_name


def get_trino_source_location_for_schema_model(
    *,
    schema_name: str,
    sync_type_config: dict[str, Any] | None = None,
    table_options: dict[str, Any] | None = None,
    default_catalog: str | None = None,
) -> TrinoSourceLocation:
    schema_metadata = (
        sync_type_config.get("schema_metadata")
        if isinstance(sync_type_config, dict) and isinstance(sync_type_config.get("schema_metadata"), dict)
        else None
    )
    if schema_metadata is not None:
        return get_trino_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_catalog=default_catalog,
        )

    opts = table_options if isinstance(table_options, dict) else {}
    table_source_catalog = opts.get(DIRECT_TRINO_CATALOG_OPTION)
    table_source_schema = opts.get(DIRECT_TRINO_SCHEMA_OPTION)
    table_source_table_name = opts.get(DIRECT_TRINO_TABLE_OPTION)

    if isinstance(table_source_schema, str) and isinstance(table_source_table_name, str):
        return (
            table_source_catalog if isinstance(table_source_catalog, str) else default_catalog,
            table_source_schema,
            table_source_table_name,
        )

    return get_trino_source_location(
        schema_name=schema_name,
        schema_metadata=None,
        default_catalog=default_catalog,
    )


def reconcile_managed_trino_schemas(*, source_id: UUID, source_schemas: list[SourceSchema], team_id: int) -> list[str]:
    source = get_direct_external_data_source_for_connection(team_id, str(source_id))
    if source is None or not source.is_dynamic_managed_warehouse:
        raise ValueError("Source is not a dynamic managed warehouse connection")
    return reconcile_trino_schemas(source=source, source_schemas=source_schemas, team_id=team_id)


class _TrinoReconcileHooks(SqlReconcileHooks[TrinoSourceLocation]):
    engine = "trino"

    def __init__(self, source: ExternalDataSource) -> None:
        super().__init__(source)
        self.default_catalog = get_default_trino_catalog(source)

    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> TrinoSourceLocation:
        return get_trino_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_catalog=self.default_catalog,
        )

    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> TrinoSourceLocation:
        return get_trino_source_location_for_schema_model(
            schema_name=schema_name,
            sync_type_config=sync_type_config,
            table_options=table_options,
            default_catalog=self.default_catalog,
        )

    def schema_metadata(self, source_schema: SourceSchema, location: TrinoSourceLocation) -> dict[str, Any]:
        source_catalog, source_schema_name, source_table_name = location
        return sql_schema_metadata(
            source_schema.columns,
            source_schema.foreign_keys,
            source_catalog=source_catalog,
            source_schema=source_schema_name,
            source_table_name=source_table_name,
        )

    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]:
        return trino_column_to_dwh_column(column_name, data_type, nullable)

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return trino_columns_to_dwh_columns(columns)

    def direct_table_columns(self, source_schema: SourceSchema, schema_model: ExternalDataSchema) -> DwhColumns:
        return project_columns_by_raw_name(self, source_schema, schema_model)

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: TrinoSourceLocation
    ) -> Any:
        source_catalog, source_schema, source_table_name = location
        return upsert_direct_trino_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_catalog=source_catalog,
            source_schema=source_schema,
            source_table_name=source_table_name,
        )

    def hide_table(self, table: Any) -> None:
        hide_direct_trino_table(table)


def reconcile_trino_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    return reconcile_sql_schemas(_TrinoReconcileHooks(source), source_schemas=source_schemas, team_id=team_id)
