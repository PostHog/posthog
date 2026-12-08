"""The schema reconcile and reproject steps that every direct-query SQL engine shares.

Each `<engine>_helpers.py` supplies a `SqlReconcileHooks` subclass for what differs per engine: how a
row's upstream location resolves, how its `schema_metadata` is built, how its column types map to DWH
columns, and how its live-query `DataWarehouseTable` is upserted and hidden.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable
from typing import TYPE_CHECKING, Any, ClassVar

import structlog

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.facade.models import (
    ExternalDataSource,
    get_schemas_for_direct_reconciliation,
    persist_schema_metadata,
)
from products.warehouse_sources.backend.facade.source_management import (
    SourceSchema,
    filter_columns_by_enabled_columns,
    filter_dwh_columns_by_enabled_columns,
    sql_schema_metadata,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.facade.models import ExternalDataSchema

log = structlog.get_logger(__name__)

type DwhColumns = dict[str, dict[str, Any]]


class SqlReconcileHooks[Location: Hashable](ABC):
    """One engine's pieces of the shared reconcile. Built per call, so `__init__` can load source defaults."""

    # Prefix of this engine's log events.
    engine: str

    def __init__(self, source: ExternalDataSource) -> None:
        self.source = source

    @abstractmethod
    def location(self, *, schema_name: str, schema_metadata: dict[str, Any] | None) -> Location:
        """Resolve a discovered schema or a stored `schema_metadata` to the engine's upstream location."""

    @abstractmethod
    def row_location(
        self, *, schema_name: str, sync_type_config: dict[str, Any] | None, table_options: dict[str, Any] | None
    ) -> Location:
        """Resolve an existing row's location, including legacy rows without `schema_metadata`."""

    @abstractmethod
    def schema_metadata(self, source_schema: SourceSchema, location: Location) -> dict[str, Any]: ...

    @abstractmethod
    def column_to_dwh_column(self, column_name: str, data_type: str, nullable: bool) -> dict[str, Any]: ...

    def columns_to_dwh_columns(self, columns: list[tuple[str, str, bool]]) -> DwhColumns:
        return {name: self.column_to_dwh_column(name, data_type, nullable) for name, data_type, nullable in columns}

    @abstractmethod
    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: Location
    ) -> Any: ...

    # The engine's `hide_direct_<engine>_table`, wrapped in `staticmethod`.
    hide_table: ClassVar[Callable[..., None]]

    def direct_table_columns(self, source_schema: SourceSchema, schema_model: ExternalDataSchema) -> DwhColumns:
        projected_columns = filter_columns_by_enabled_columns(
            source_schema.columns,
            schema_model.enabled_columns,
            source_schema.detected_primary_keys,
            schema_model.incremental_field,
        )
        return self.columns_to_dwh_columns(projected_columns)


type CatalogLocation = tuple[str | None, str, str]


class CatalogSqlReconcileHooks(SqlReconcileHooks[CatalogLocation]):
    """Hooks for engines that locate a table by `(catalog, schema, table)`."""

    # The engine's `upsert_direct_<engine>_table`, wrapped in `staticmethod`.
    upsert_direct_table: ClassVar[Callable[..., Any]]

    def schema_metadata(self, source_schema: SourceSchema, location: CatalogLocation) -> dict[str, Any]:
        source_catalog, source_schema_name, source_table_name = location
        return sql_schema_metadata(
            source_schema.columns,
            source_schema.foreign_keys,
            source_catalog=source_catalog,
            source_schema=source_schema_name,
            source_table_name=source_table_name,
        )

    def upsert_table(
        self, existing_table: Any, *, schema_name: str, columns: DwhColumns, location: CatalogLocation
    ) -> Any:
        source_catalog, source_schema, source_table_name = location
        return self.upsert_direct_table(
            existing_table,
            schema_name=schema_name,
            source=self.source,
            columns=columns,
            source_catalog=source_catalog,
            source_schema=source_schema,
            source_table_name=source_table_name,
        )


def project_columns_by_raw_name(
    hooks: SqlReconcileHooks[Any], source_schema: SourceSchema, schema_model: ExternalDataSchema
) -> DwhColumns:
    """`direct_table_columns` for engines whose direct columns are keyed by raw, case-sensitive source names."""
    return filter_dwh_columns_by_enabled_columns(
        hooks.columns_to_dwh_columns(source_schema.columns),
        schema_model.enabled_columns,
        source_schema.detected_primary_keys,
        schema_model.incremental_field,
        normalize=False,
        fall_back_to_all_columns=False,
    )


def schema_metadata_to_dwh_columns(
    schema_metadata: dict[str, Any] | None,
    column_to_dwh_column: Callable[[str, str, bool], dict[str, Any]],
) -> DwhColumns:
    resolved: DwhColumns = {}
    if not schema_metadata:
        return resolved
    columns = schema_metadata.get("columns")
    if not isinstance(columns, list):
        return resolved
    for column in columns:
        if not isinstance(column, dict):
            continue
        column_name = column.get("name")
        data_type = column.get("data_type")
        nullable = bool(column.get("is_nullable"))
        if not isinstance(column_name, str) or not isinstance(data_type, str):
            continue
        resolved[column_name] = column_to_dwh_column(column_name, data_type, nullable)
    return resolved


def _discovered_location_metadata(source_schema: SourceSchema) -> dict[str, Any]:
    return {
        "source_catalog": source_schema.source_catalog,
        "source_schema": source_schema.source_schema,
        "source_table_name": source_schema.source_table_name,
    }


@frozen
class _MatchedSchema[Location: Hashable]:
    discovered: SourceSchema
    row: ExternalDataSchema
    location: Location


def _match_rows[Location: Hashable](
    hooks: SqlReconcileHooks[Location],
    active_schemas: list[ExternalDataSchema],
    source_schemas: list[SourceSchema],
) -> list[_MatchedSchema[Location]]:
    schema_models = {s.name: s for s in active_schemas}

    # Location-indexed fallback so unqualified legacy rows still resolve to their qualified
    # discovered counterparts on every refresh.
    schema_models_by_location: dict[Location, ExternalDataSchema] = {}
    for schema_model in active_schemas:
        location = hooks.row_location(
            schema_name=schema_model.name,
            sync_type_config=schema_model.sync_type_config,
            table_options=schema_model.table.options if schema_model.table is not None else None,
        )
        schema_models_by_location.setdefault(location, schema_model)

    resolved: list[_MatchedSchema[Location]] = []
    for source_schema in source_schemas:
        location = hooks.location(
            schema_name=source_schema.name, schema_metadata=_discovered_location_metadata(source_schema)
        )
        matched = schema_models.get(source_schema.name) or schema_models_by_location.get(location)
        if matched is not None:
            resolved.append(_MatchedSchema(discovered=source_schema, row=matched, location=location))

    # Process in a stable row-id order rather than `source_schemas`' order, which follows the
    # source database's own (unordered) catalog query. Two concurrent refreshes updating an
    # overlapping set of these rows could otherwise take their row locks in different sequences
    # and deadlock; a consistent order makes one call simply wait behind the other.
    resolved.sort(key=lambda match: match.row.id)
    return resolved


def _reconcile_row[Location: Hashable](hooks: SqlReconcileHooks[Location], match: _MatchedSchema[Location]) -> None:
    source = hooks.source
    matched = match.row
    # Metadata holds the full column list (column-picker UI); projection lives on `enabled_columns`.
    schema_metadata = hooks.schema_metadata(match.discovered, match.location)
    matched.source = source
    # Drop dead columns so next sync doesn't emit `SELECT … missing_col`.
    removed_columns = persist_schema_metadata(
        matched, schema_metadata=schema_metadata, detected_primary_keys=match.discovered.detected_primary_keys
    )
    if removed_columns:
        log.info(
            f"{hooks.engine}.reconcile_schemas.pruned_enabled_columns",
            source_id=str(source.id),
            schema_id=str(matched.id),
            schema_name=matched.name,
            removed_columns=removed_columns,
        )

    if not source.is_direct_query:
        # Warehouse mode: the ingestion workflow manages `DataWarehouseTable` itself.
        return

    if not matched.should_sync:
        hooks.hide_table(matched.table)
        return

    table_model = hooks.upsert_table(
        matched.table,
        # The row's own name, as `reproject_direct_sql_table` uses, so a row matched by location
        # keeps one table name instead of switching on each refresh and column-picker save.
        schema_name=matched.name,
        columns=hooks.direct_table_columns(match.discovered, matched),
        location=match.location,
    )
    if matched.table_id != table_model.id:
        matched.table = table_model
        matched.save(update_fields=["table"])


def reconcile_sql_schemas[Location: Hashable](
    hooks: SqlReconcileHooks[Location],
    *,
    source_schemas: list[SourceSchema],
    team_id: int,
) -> list[str]:
    """Persist `schema_metadata` on every row + (direct mode only) upsert its live-query
    `DataWarehouseTable`. Returns stale schema names that got soft-deleted (direct only)."""
    source = hooks.source
    current_schema_names = [s.name for s in source_schemas]
    active_schemas = get_schemas_for_direct_reconciliation(
        source_id=source.id, team_id=team_id, current_schema_names=current_schema_names
    ).active_schemas
    resolved = _match_rows(hooks, active_schemas, source_schemas)
    for match in resolved:
        _reconcile_row(hooks, match)

    if not source.is_direct_query:
        # Warehouse mode delegates add/delete to `sync_old_schemas_with_new_schemas`.
        return []

    # A row matched by location keeps its old name (e.g. bare `users` for discovered `db.users`),
    # so a name-only check would hide a table that this refresh just updated.
    matched_ids = {match.row.id for match in resolved}
    # Read the stale rows only now: the loop above can run long, and `soft_delete()` saves every
    # field, so a copy read before it would overwrite what a concurrent refresh changed meanwhile.
    stale_schemas = get_schemas_for_direct_reconciliation(
        source_id=source.id, team_id=team_id, current_schema_names=current_schema_names
    ).stale_schemas
    stale_names: list[str] = []
    for s in stale_schemas:
        if s.id in matched_ids:
            continue
        hooks.hide_table(s.table)
        if not s.deleted:
            s.soft_delete()
        stale_names.append(s.name)
    return stale_names


def reproject_direct_sql_table(
    hooks: SqlReconcileHooks[Any],
    schema_row: Any,
    *,
    enabled_columns: list[str] | None,
) -> Any:
    """Rebuild the direct-query `DataWarehouseTable` with a fresh column projection — used on
    column-picker save and on `should_sync` False → True. No re-sync needed in direct mode.
    """
    return hooks.upsert_table(
        schema_row.table,
        schema_name=schema_row.name,
        columns=filter_dwh_columns_by_enabled_columns(
            schema_metadata_to_dwh_columns(schema_row.schema_metadata, hooks.column_to_dwh_column),
            enabled_columns,
            schema_row.primary_key_columns,
            schema_row.incremental_field,
            # Direct columns are keyed by raw, case-sensitive source names.
            normalize=False,
            fall_back_to_all_columns=False,
        ),
        location=hooks.location(schema_name=schema_row.name, schema_metadata=schema_row.schema_metadata),
    )
