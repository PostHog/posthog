"""List what a source's filters can read: the fields its emitter selects and the columns of its synced tables."""

from collections.abc import Iterable, Mapping

from django.db.models import TextChoices

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database, serialize_fields
from posthog.hogql.errors import BaseHogQLError, TableAccessDeniedError
from posthog.hogql.resolver import resolve_types_from_table
from posthog.hogql.visitor import clone_expr

from posthog.dataclasses import frozen
from posthog.models import Team, User

from products.signals.backend.emission.registry import SignalSourceTableConfig
from products.signals.backend.source_filter_guard import emitter_fields, physical_columns
from products.signals.backend.source_filters import SourceKey, source_filters_flag_enabled
from products.signals.backend.warehouse_source_filters import (
    EmittingTable,
    emitting_schemas,
    emitting_tables,
    filterable_configs,
)


class SourceFilterFieldType(TextChoices):
    STRING = "string", "string"
    INTEGER = "integer", "integer"
    FLOAT = "float", "float"
    DECIMAL = "decimal", "decimal"
    BOOLEAN = "boolean", "boolean"
    DATETIME = "datetime", "datetime"
    DATE = "date", "date"
    ARRAY = "array", "array"
    JSON = "json", "json"
    UNKNOWN = "unknown", "unknown"


_CONSTANT_TYPES: tuple[tuple[type[ast.ConstantType], SourceFilterFieldType], ...] = (
    (ast.StringType, SourceFilterFieldType.STRING),
    (ast.BooleanType, SourceFilterFieldType.BOOLEAN),
    (ast.DateTimeType, SourceFilterFieldType.DATETIME),
    (ast.DateType, SourceFilterFieldType.DATE),
    (ast.ArrayType, SourceFilterFieldType.ARRAY),
    (ast.IntegerType, SourceFilterFieldType.INTEGER),
    (ast.FloatType, SourceFilterFieldType.FLOAT),
    (ast.DecimalType, SourceFilterFieldType.DECIMAL),
)


@frozen
class SourceFilterField:
    name: str
    type: SourceFilterFieldType
    # True for a name the source's emitter selects: it exists on every table and before the first sync.
    read_by_source: bool


@frozen
class FilterableSource:
    source_product: str
    source_type: str
    filter_fields: tuple[SourceFilterField, ...]
    example_expressions: tuple[str, ...]
    # The synced tables the listed columns come from. Empty before the first sync.
    tables: tuple[str, ...]


@frozen
class _ReadableTable:
    name: str
    column_types: Mapping[str, SourceFilterFieldType]
    emitter_exprs: Mapping[str, ast.Expr]
    context: HogQLContext

    def emitter_field_type(self, name: str) -> SourceFilterFieldType:
        expr = self.emitter_exprs.get(name)
        if expr is None:
            return SourceFilterFieldType.UNKNOWN
        if isinstance(expr, ast.Field) and len(expr.chain) == 1:
            return self.column_types.get(str(expr.chain[0]), SourceFilterFieldType.UNKNOWN)
        try:
            resolved = resolve_types_from_table(clone_expr(expr), self.name.split("."), self.context, "hogql")
            constant_type = resolved.type.resolve_constant_type(self.context) if resolved.type else None
        except BaseHogQLError:
            return SourceFilterFieldType.UNKNOWN
        for constant_class, field_type in _CONSTANT_TYPES:
            if isinstance(constant_type, constant_class):
                return field_type
        return SourceFilterFieldType.UNKNOWN


def _readable_tables(team: Team, database: Database, tables: list[EmittingTable]) -> list[_ReadableTable]:
    context = HogQLContext(team_id=team.pk, team=team, database=database, enable_select_queries=True)
    readable: list[_ReadableTable] = []
    for table in tables:
        try:
            table_fields = database.get_table(table.name).fields
        except TableAccessDeniedError:
            continue
        stored = physical_columns(table_fields)
        serialized = serialize_fields(
            {name: field for name, field in table_fields.items() if name in stored},
            context,
            table.name.split("."),
            table_type="external",
        )
        readable.append(
            _ReadableTable(
                name=table.name,
                column_types={
                    field.name: SourceFilterFieldType(field.type.value)
                    if field.type.value in SourceFilterFieldType.values
                    else SourceFilterFieldType.UNKNOWN
                    for field in serialized
                },
                emitter_exprs=emitter_fields(table.config.fields),
                context=context,
            )
        )
    return readable


def _filterable_source(
    identity: SourceKey, configs: list[SignalSourceTableConfig], readable: list[_ReadableTable]
) -> FilterableSource:
    # One identity can cover several emitters and tables. A saved filter must hold for all of them,
    # so only the names they share are listed.
    emitted = [emitter_fields(config.fields) for config in configs]
    emitted_names = [name for name in emitted[0] if all(name in fields for fields in emitted)]
    columns = [table.column_types for table in readable]
    column_names = [name for name in columns[0] if all(name in types for types in columns)] if columns else []
    return FilterableSource(
        source_product=identity.source_product,
        source_type=identity.source_type,
        filter_fields=(
            *(
                SourceFilterField(
                    name=name,
                    type=readable[0].emitter_field_type(name) if readable else SourceFilterFieldType.UNKNOWN,
                    read_by_source=True,
                )
                for name in emitted_names
            ),
            *(
                SourceFilterField(name=name, type=columns[0][name], read_by_source=False)
                for name in column_names
                if name not in emitted_names
            ),
        ),
        example_expressions=tuple(
            example
            for example in configs[0].filter_examples
            if all(example in config.filter_examples for config in configs)
        ),
        tables=tuple(table.name for table in readable),
    )


def filterable_sources(*, team: Team, user: User | None, identities: Iterable[SourceKey]) -> list[FilterableSource]:
    """What the filters of each given source can read. Leaves out a source that takes no filters.

    Columns come from the tables `user` may read, like the preview and the save check.
    """
    if not source_filters_flag_enabled(str(team.organization_id)):
        return []
    database: Database | None = None
    listed: list[FilterableSource] = []
    for identity in sorted(set(identities), key=lambda key: (key.source_product, key.source_type)):
        configs = filterable_configs(identity.source_product, identity.source_type)
        if not configs:
            continue
        tables = emitting_tables(team.pk, emitting_schemas(team.pk, identity.source_product, identity.source_type))
        if tables and database is None:
            database = Database.create_for(team=team, user=user)
        readable = _readable_tables(team, database, tables) if database is not None else []
        listed.append(_filterable_source(identity, configs, readable))
    return listed
