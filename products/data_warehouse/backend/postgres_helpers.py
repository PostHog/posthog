"""Postgres source helpers shared between warehouse and direct-query modes.

Direct-query-only utilities (DataWarehouseTable upserts, the `direct://postgres`
url_pattern, the option keys that encode source location on a direct table) live
in `direct_postgres.py`. Generic projection / `schema_metadata` builders live in
`products/warehouse_sources/backend/temporal/data_imports/sources/common/sql/{projection,metadata}.py`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from products.data_warehouse.backend.direct_postgres import (
    DIRECT_POSTGRES_CATALOG_OPTION,
    DIRECT_POSTGRES_SCHEMA_OPTION,
    DIRECT_POSTGRES_TABLE_OPTION,
    hide_direct_postgres_table,
    rename_direct_postgres_join_references,
    upsert_direct_postgres_table,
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
    postgres_column_to_dwh_column,
    postgres_columns_to_dwh_columns,
)
from products.warehouse_sources.backend.facade.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    filter_columns_by_enabled_columns as _filter_columns_by_enabled_columns,
    filter_dwh_columns_by_enabled_columns as _filter_dwh_columns_by_enabled_columns,
    normalize_namespace,
    sql_schema_metadata as _sql_schema_metadata,
)

if TYPE_CHECKING:
    pass

# Re-exports for back-compat. New code: import from `common/sql/projection`.
filter_columns_by_enabled_columns = _filter_columns_by_enabled_columns
filter_dwh_columns_by_enabled_columns = _filter_dwh_columns_by_enabled_columns

type PostgresDwhColumns = dict[str, dict[str, Any]]
type PostgresSourceLocation = tuple[str | None, str, str]


def postgres_schema_metadata(
    columns: list[tuple[str, str, bool]],
    foreign_keys: list[tuple[str, str, str]] | None = None,
    source_catalog: str | None = None,
    source_schema: str | None = None,
    source_table_name: str | None = None,
) -> dict[str, Any]:
    """Back-compat wrapper around `sql_schema_metadata`."""
    return _sql_schema_metadata(
        columns,
        foreign_keys,
        source_catalog=source_catalog,
        source_schema=source_schema,
        source_table_name=source_table_name,
    )


def postgres_schema_metadata_to_dwh_columns(schema_metadata: dict[str, Any] | None) -> PostgresDwhColumns:
    return schema_metadata_to_dwh_columns(schema_metadata, postgres_column_to_dwh_column)


def get_postgres_source_location(
    *,
    schema_name: str,
    schema_metadata: dict[str, Any] | None = None,
    default_schema: str | None = None,
) -> PostgresSourceLocation:
    """Resolve `(source_catalog, source_schema, source_table_name)` for a Postgres row.

    Priority: explicit metadata → dot-split when no default schema → default schema fallback.
    """
    source_catalog = schema_metadata.get("source_catalog") if isinstance(schema_metadata, dict) else None
    source_schema = schema_metadata.get("source_schema") if isinstance(schema_metadata, dict) else None
    source_table_name = schema_metadata.get("source_table_name") if isinstance(schema_metadata, dict) else None
    normalized_default = normalize_namespace(default_schema)

    if isinstance(source_schema, str) and isinstance(source_table_name, str):
        return source_catalog if isinstance(source_catalog, str) else None, source_schema, source_table_name

    if normalized_default is None and "." in schema_name:
        inferred_schema, inferred_table = schema_name.split(".", 1)
        return None, inferred_schema, inferred_table

    return None, normalized_default or "public", schema_name


def get_postgres_source_location_for_schema_model(
    *,
    schema_name: str,
    sync_type_config: dict[str, Any] | None = None,
    table_options: dict[str, Any] | None = None,
    default_schema: str | None = None,
) -> PostgresSourceLocation:
    schema_metadata = (
        sync_type_config.get("schema_metadata")
        if isinstance(sync_type_config, dict) and isinstance(sync_type_config.get("schema_metadata"), dict)
        else None
    )
    if schema_metadata is not None:
        return get_postgres_source_location(
            schema_name=schema_name,
            schema_metadata=schema_metadata,
            default_schema=default_schema,
        )

    table_source_schema = table_options.get(DIRECT_POSTGRES_SCHEMA_OPTION) if isinstance(table_options, dict) else None
    table_source_table_name = (
        table_options.get(DIRECT_POSTGRES_TABLE_OPTION) if isinstance(table_options, dict) else None
    )
    table_source_catalog = (
        table_options.get(DIRECT_POSTGRES_CATALOG_OPTION) if isinstance(table_options, dict) else None
    )
    if isinstance(table_source_schema, str) and isinstance(table_source_table_name, str):
        return (
            table_source_catalog if isinstance(table_source_catalog, str) else None,
            table_source_schema,
            table_source_table_name,
        )

    # Legacy direct-query rows may only have the schema encoded in the display name.
    if "." in schema_name:
        inferred_schema, inferred_table = schema_name.split(".", 1)
        return None, inferred_schema, inferred_table

    return get_postgres_source_location(
        schema_name=schema_name,
        schema_metadata=None,
        default_schema=default_schema,
    )


class _PostgresReconcileHooks(SqlReconcileHooks[PostgresSourceLocation]):
    engine = "postgres"
    sorts_by_row_id = True

    def __init__(self, source: ExternalDataSource) -> None:
        super().__init__(source)
        self.default_schema = SourceInputsStore.load_settings(source).get("schema")

    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> PostgresSourceLocation:
        return get_postgres_source_location(
            schema_name=schema_name, schema_metadata=schema_metadata, default_schema=self.default_schema
        )

    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> PostgresSourceLocation:
        return get_postgres_source_location_for_schema_model(
            schema_name=schema_name,
            sync_type_config=sync_type_config,
            table_options=table_options,
            default_schema=self.default_schema,
        )

    def schema_metadata(self, source_schema: SourceSchema, location: PostgresSourceLocation) -> dict[str, Any]:
        source_catalog, source_schema_name, source_table_name = location
        return postgres_schema_metadata(
            source_schema.columns,
            source_schema.foreign_keys,
            source_catalog=source_catalog,
            source_schema=source_schema_name,
            source_table_name=source_table_name,
        )

    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]:
        return postgres_column_to_dwh_column(column_name, data_type, nullable)

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return postgres_columns_to_dwh_columns(columns)

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: PostgresSourceLocation
    ) -> Any:
        source_catalog, source_schema, source_table_name = location
        return upsert_direct_postgres_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_catalog=source_catalog,
            source_schema=source_schema,
            source_table_name=source_table_name,
        )

    def hide_table(self, table: Any) -> None:
        hide_direct_postgres_table(table)


def reconcile_postgres_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    return reconcile_sql_schemas(_PostgresReconcileHooks(source), source_schemas=source_schemas, team_id=team_id)


def reproject_direct_postgres_table(
    schema_row: Any,
    *,
    source: ExternalDataSource,
    enabled_columns: list[str] | None,
) -> Any:
    return reproject_direct_sql_table(_PostgresReconcileHooks(source), schema_row, enabled_columns=enabled_columns)


def rename_postgres_schemas_to_match_source_schemas(
    *,
    source: ExternalDataSource,
    source_schemas: list[SourceSchema],
    team_id: int,
    allow_rename: bool = True,
) -> dict[str, str]:
    """Match discovered schemas to existing rows by source location.
    Direct mode (`allow_rename=True`) rewrites `name` in place; warehouse mode pins
    `schema_metadata` only — the rename happens in `postgres_warehouse_migration`.
    """
    from products.warehouse_sources.backend.facade.models import ExternalDataSchema

    default_schema = SourceInputsStore.load_settings(source).get("schema")
    schema_models = list(
        ExternalDataSchema.objects.filter(team_id=team_id, source_id=source.id, deleted=False).select_related("table")
    )
    schema_models_by_name = {s.name: s for s in schema_models}
    schema_models_by_location: dict[PostgresSourceLocation, list[ExternalDataSchema]] = {}
    for s in schema_models:
        location = get_postgres_source_location_for_schema_model(
            schema_name=s.name,
            sync_type_config=s.sync_type_config,
            table_options=s.table.options if s.table is not None else None,
            default_schema=default_schema,
        )
        schema_models_by_location.setdefault(location, []).append(s)

    renamed_ids: set[str] = set()
    name_substitutions: dict[str, str] = {}

    for source_schema in source_schemas:
        if source_schema.name in schema_models_by_name:
            continue
        location = get_postgres_source_location(
            schema_name=source_schema.name,
            schema_metadata={
                "source_catalog": source_schema.source_catalog,
                "source_schema": source_schema.source_schema,
                "source_table_name": source_schema.source_table_name,
            },
            default_schema=default_schema,
        )
        candidate = next(
            (
                s
                for s in schema_models_by_location.get(location, [])
                if str(s.id) not in renamed_ids and s.name != source_schema.name
            ),
            None,
        )
        if candidate is None:
            continue

        if not allow_rename:
            # Pin metadata so reconcile matches `candidate` to this discovered table by location.
            sync_type_config = candidate.sync_type_config or {}
            existing_metadata = sync_type_config.get("schema_metadata")
            if not isinstance(existing_metadata, dict) or not existing_metadata.get("source_table_name"):
                candidate.sync_type_config = {
                    **sync_type_config,
                    "schema_metadata": postgres_schema_metadata(
                        source_schema.columns,
                        source_schema.foreign_keys,
                        source_catalog=source_schema.source_catalog,
                        source_schema=source_schema.source_schema,
                        source_table_name=source_schema.source_table_name,
                    ),
                }
                candidate.save(update_fields=["sync_type_config", "updated_at"])
            name_substitutions[source_schema.name] = candidate.name
            schema_models_by_name[source_schema.name] = candidate
            renamed_ids.add(str(candidate.id))
            continue

        old_name = candidate.name
        candidate.name = source_schema.name
        candidate.save(update_fields=["name", "updated_at"])
        rename_direct_postgres_join_references(team_id=team_id, old_name=old_name, new_name=source_schema.name)
        schema_models_by_name.pop(old_name, None)
        schema_models_by_name[source_schema.name] = candidate
        renamed_ids.add(str(candidate.id))

    return name_substitutions
