import typing as t

from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    effective_new_column_policy,
    schema_metadata_column_names,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource, NewColumnPolicy
from products.warehouse_sources.backend.temporal.data_imports.sources.clickhouse.source import ClickHouseSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import AnySource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.base import SQLSource


def reconciles_column_metadata(source_impl: AnySource) -> t.TypeGuard[SQLSource | ClickHouseSource]:
    """Whether discovery stores the source's introspected columns, which also applies the new-column policy."""
    return isinstance(source_impl, (SQLSource, ClickHouseSource)) and source_impl.supports_column_selection


def include_new_columns_before_sync(
    source_impl: AnySource, config: t.Any, schema: ExternalDataSchema, source: ExternalDataSource
) -> list[str] | None:
    """The table's column selection for this sync, with columns new at the source added under `include`.

    A source that projects the selection into its query never reads a column the selection lacks, so without
    this a new column waits for the next discovery pass. Only an `include` table with a selection and no CDC
    pays for the introspection. Returns the selection to sync with.
    """
    if (
        schema.enabled_columns is None
        or schema.is_cdc
        or source.is_direct_query
        or not reconciles_column_metadata(source_impl)
        or effective_new_column_policy(schema, source) != NewColumnPolicy.INCLUDE
    ):
        return schema.enabled_columns
    source_schemas = source_impl.get_schemas_for_sync(config, source, [schema.name])
    discovered = next((s for s in source_schemas if s.name == schema.name), None)
    known = set(schema_metadata_column_names(schema.schema_metadata))
    # The reconcile reads every table of the source, so it runs only when this table has a column to add.
    if discovered is not None and all(column[0] in known for column in discovered.columns):
        return schema.enabled_columns
    source_impl.reconcile_schema_metadata(source=source, source_schemas=source_schemas, team_id=schema.team_id)
    return (
        ExternalDataSchema.objects.filter(id=schema.id, team_id=schema.team_id)
        .values_list("enabled_columns", flat=True)
        .first()
    )
