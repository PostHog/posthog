"""ClickHouse pass: read each property from a faster precomputed column when one exists.

Lowering has already turned every `properties.x` read into a `PropertyAccess` node — "pull these keys out of this JSON
blob". This pass looks each one up. If the property is backed by a precomputed column (a materialized column, a dmat
column, or a property-group map), it rewrites the node to read that column instead: the same value, far cheaper than
parsing JSON. Reads with no backing column are left alone, and the printer prints them as the raw JSON extract.

It also rewrites comparisons over a backed property (`=`, `IN`, ranges, `LIKE`, is-null) to compare against the bare
column. ClickHouse can use a skip index on a plain column, but not on a value buried inside a JSON extract or an
`ifNull(...)`, so this is what keeps those queries fast.

Doing this here keeps the printer mechanical — it just prints the node it is given. What matters is identical results and
identical index usage, not identical SQL text, so verify by running the query and checking the skip-index `EXPLAIN`,
never by diffing SQL.

ClickHouse only: it runs after lowering (`prepare_ast_for_printing`) and emits ClickHouse-specific nodes, so it must
never run for the warehouse (Postgres / DuckDB) dialects.

One quirk is deliberate: an is-set check (`x IS NULL` / `x = NULL`) over a materialized property reads the column value,
so it treats both an empty string and the literal text `"null"` as "not set". This over-matches a true "does this key
exist in the blob" test, but tightening it would change query results.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, cast

from posthog.hogql import ast
from posthog.hogql.base import _T_AST
from posthog.hogql.constants import (
    FEATURE_FLAG_PROPERTY_PREFIX,
    FEATURE_FLAG_VARIANT_SENTINELS,
    INACTIVE_FEATURE_FLAG_VALUES,
    HogQLGlobalSettings,
    is_virtual_feature_flag_key,
)
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import DatabaseField, MapStringDatabaseField, StringJSONDatabaseField
from posthog.hogql.database.schema.ai_events import AiEventsTable
from posthog.hogql.database.schema.flag_evaluations import FLAG_EVALUATIONS_PROPERTY_COLUMNS, FlagEvaluationsTable
from posthog.hogql.database.schema.util.json_text import is_json_container_text
from posthog.hogql.database.schema.util.null_sentinels import MAT_COL_NULL_SENTINELS, null_if_sentinels
from posthog.hogql.errors import QueryError
from posthog.hogql.functions.clickhouse.json import JSON_KEY_PATH_FUNCTIONS, JSON_TYPED_PATH_FUNCTIONS
from posthog.hogql.functions.mapping import HOGQL_COMPARISON_MAPPING
from posthog.hogql.printer.base import resolve_field_type
from posthog.hogql.printer.clickhouse import AI_BLOOM_FILTER_COLUMNS, AI_BLOOM_FILTER_PROPERTIES
from posthog.hogql.restricted_properties import (
    key_read_overlaps_restriction,
    mirrored_properties_for_column,
    property_path_overlaps_restriction,
    restricted_feature_flag_names,
    restricted_key_path,
    restricted_property_keys_for_table_type,
)
from posthog.hogql.transforms.grouped_clauses import (
    GroupedClauseTracker,
    before_grouping,
    is_grouped,
    needs_stored_json,
    visit_after_grouping,
)
from posthog.hogql.transforms.property_types import key_json_document_read
from posthog.hogql.type_system import (
    ComparisonCompatibility,
    comparison_compatibility,
    constant_type_from_runtime_type,
    convert_literal_to_runtime_type,
    parse_sql_runtime_type,
    runtime_type_from_constant_type,
)
from posthog.hogql.utils import ilike_matches, is_json_verbatim, like_matches
from posthog.hogql.visitor import CloningVisitor, clone_expr

from posthog.clickhouse.events_json import (
    DISTRIBUTED_EVENTS_JSON_TABLE,
    EVENTS_PROPERTIES_JSON_SUBCOLUMNS,
    PERMANENT_SDK_DEBUG_PROPERTIES,
    PERSON_PROPERTIES_JSON_SUBCOLUMNS,
    TEMPORARY_EVENT_PROPERTY_ROOT_PREFIX,
    TEMPORARY_EVENT_PROPERTY_ROOTS,
    TEMPORARY_PROPERTIES_COLUMN,
    is_temporary_event_property,
)
from posthog.clickhouse.property_groups import property_groups
from posthog.clickhouse.workload import Workload
from posthog.schema_enums import MaterializationMode, PropertyGroupsMode

MAX_MATERIALIZED_LIKE_PATTERN_LENGTH = 16 * 1024

_RANGE_OP_TO_CH_NAME: dict[ast.CompareOperationOp, str] = {
    ast.CompareOperationOp.Lt: "less",
    ast.CompareOperationOp.LtEq: "lessOrEquals",
    ast.CompareOperationOp.Gt: "greater",
    ast.CompareOperationOp.GtEq: "greaterOrEquals",
}


@dataclass(frozen=True)
class MaterializedPropertySource:
    """The one physical column that backs an events/persons `properties.$x` read — which column, and how to read it.

    Either a materialized column, a dmat column, or a property-group map. Carries the index metadata the comparison
    rewrites need to keep that column usable by a skip index.
    """

    kind: Literal["materialized_column", "dmat", "property_group", "json_subcolumn"]
    column: str
    is_nullable: bool
    # The column's physical ClickHouse type (e.g. "Nullable(Float64)"); None means the string default. Typed columns
    # skip the string sentinel scrubbing and can be compared bare when the value side is type-compatible.
    column_type: str | None = None
    # Index metadata the comparison optimizations consult to keep the column index-eligible.
    has_minmax_index: bool = False
    has_ngram_lower_index: bool = False
    has_bloom_filter_index: bool = False
    has_bloom_filter_lower_index: bool = False
    json_column: str | None = None
    # Set from the group definition. When true, a value read from the map prints its `key_<key>` subcolumn.
    reads_key_subcolumn: bool = False


def _unwrap_to_table_type(field_type: ast.FieldType) -> ast.TableType | None:
    """The plain table type behind a field's table type, unwrapping alias and virtual-table layers."""
    table_type: ast.Type | None = field_type.table_type
    while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType, ast.VirtualTableType)):
        table_type = table_type.table_type
    return table_type if isinstance(table_type, ast.TableType) else None


def resolve_materialized_property_source(
    field_type: ast.FieldType, property_name: str, context: HogQLContext
) -> MaterializedPropertySource | None:
    """The physical column that backs `<events/persons>.<field>.<property_name>`, or None if nothing does.

    Tries the backing columns in priority order — a static materialized column first, then a dmat column, then the first
    property-group map column — using the same registries the old printer used. Returns None when the property has no
    backing column (so it stays a JSON read), when materialization is turned off, or when the property is access-
    restricted.
    """
    # Property-level access control: a restricted property must never resolve to a backing column, on any path (value
    # read, comparison, key-existence). The column holds the raw value, so a comparison like `WHERE properties.x = 'y'`
    # could otherwise read it and probe the value. Declining here makes the comparison optimizers fall back; the read
    # itself becomes a constant NULL in `_substitute_value_read`.
    if property_path_overlaps_restriction(property_name, field_type.table_type, context):
        return None

    table_type = _unwrap_to_table_type(field_type)
    if table_type is None:
        return None

    # The materialized-column registry is keyed by the ClickHouse table name, which isn't always the HogQL name
    # (RawPersonsTable is "raw_persons" in HogQL but "person" in ClickHouse). Use the ClickHouse name, or person
    # properties would miss their materialized column and fall back to a slower JSON read.
    table_name = table_type.table.to_printed_clickhouse(context)

    field = field_type.resolve_database_field(context)
    if not isinstance(field, DatabaseField):
        # A field on a resolved table that doesn't resolve to a real column is a malformed AST. Fail loud, as the old
        # printer did here, rather than silently degrading to a raw JSON read.
        raise QueryError(f"Can't resolve field {field_type.name} on table {table_name}")
    field_name = field.name

    if json_source := resolve_json_subcolumn_source(field_type, table_name, field_name, property_name, context):
        return json_source

    # The registries below list columns of the legacy events table. The native table has no materialized, dmat or
    # property-group columns, so the reads that reach this point on it (`groupN_properties` keys, and paths that
    # overlap a restriction) stay JSON reads.
    if context.uses_new_events_schema() and table_name in ("events", DISTRIBUTED_EVENTS_JSON_TABLE):
        return None

    if context.modifiers.materializationMode == "disabled":
        return None

    # ai_events is a Distributed table, so ClickHouse runs a SELECT that reads it, with its joins and subqueries, on the
    # ai-events cluster. There, `person` is a Distributed shim built from the base DDL
    # (posthog/models/ai_events/person_shims.py), and it has none of the pmat_* columns that the materialized-column
    # registry lists for the main cluster.
    if table_name == "person" and context.reads_ai_events:
        return None

    # The flag_evaluations typed columns are fixed DDL, so they are declared on the table, not read from the registry.
    if isinstance(table_type.table, FlagEvaluationsTable) and field_name == "properties":
        if typed_column := FLAG_EVALUATIONS_PROPERTY_COLUMNS.get(property_name):
            return MaterializedPropertySource(kind="materialized_column", column=typed_column, is_nullable=False)

    # 1) static materialized column (mat_* / pmat_*)
    materialized_column = (
        context.property_metadata.materialized_column(table_name, field_name, property_name)
        if context.property_metadata is not None
        else None
    )
    if materialized_column is not None:
        return MaterializedPropertySource(
            kind="materialized_column",
            column=materialized_column.name,
            is_nullable=materialized_column.is_nullable,
            column_type=materialized_column.type,
            has_minmax_index=materialized_column.has_minmax_index,
            has_ngram_lower_index=materialized_column.has_ngram_lower_index,
            has_bloom_filter_index=materialized_column.has_bloom_filter_index,
            has_bloom_filter_lower_index=materialized_column.has_bloom_filter_lower_index,
        )

    # 2) dmat (dynamic materialized) slot — events.properties only, resolved from the property metadata
    if context.property_metadata is not None and table_name == "events" and field_name == "properties":
        property_info = context.property_metadata.event_properties.get(property_name)
        if property_info and (dmat_column := property_info.get("dmat")):
            return MaterializedPropertySource(kind="dmat", column=dmat_column, is_nullable=True)

    # 3) first property-group Map column for the key
    return resolve_property_group_source(field_type, property_name, context)


def resolve_json_subcolumn_source(
    field_type: ast.FieldType, table_name: str, field_name: str, property_name: str, context: HogQLContext
) -> MaterializedPropertySource | None:
    if property_path_overlaps_restriction(property_name, field_type.table_type, context):
        return None
    if not context.uses_new_events_schema():
        return None
    if table_name not in ("events", DISTRIBUTED_EVENTS_JSON_TABLE):
        return None
    if field_name not in ("properties", "person_properties"):
        return None
    return MaterializedPropertySource(
        kind="json_subcolumn",
        column=property_name,
        is_nullable=True,
        column_type="Dynamic",
        json_column=(
            TEMPORARY_PROPERTIES_COLUMN
            if field_name == "properties" and is_temporary_event_property(property_name)
            else None
        ),
    )


def stored_key_json_text(field_type: ast.FieldType, key: str, context: HogQLContext) -> ast.Expr | None:
    """The JSON text of `<blob>.<key>` on the JSON events table, read from the key's own stored column and serialized as
    `JSONExtractRaw(document, key)` returns it from the rebuilt document. None when no single column holds what the
    document shows: the document leaves `$feature_flags` out in favour of its `$feature/<key>` pairs, and a key that a
    restriction touches reads the masked document as text. The read is the `PropertyAccess` that lowering builds, so
    it gets no property type and the value pass resolves it like any other key read.
    """
    if key == "$feature_flags" or property_path_overlaps_restriction(key, field_type.table_type, context):
        return None
    read = ast.PropertyAccess(
        expr=ast.Field(chain=[field_type.name], type=field_type), keys=[key], type=ast.StringType(nullable=True)
    )
    return ast.Call(name="toJSONString", args=[read], type=ast.StringType(nullable=True))


def resolve_property_group_source(
    field_type: ast.FieldType, property_name: str, context: HogQLContext
) -> MaterializedPropertySource | None:
    """The first property-group map column for `<events/persons>.<field>.<property_name>`, ignoring materialized columns.

    Used for key-existence (`JSONHas`), which is answered from the property group's keys bloom-filter index even when an
    individually materialized column also exists — that column can't answer key-existence, since it stores '' for both
    "absent" and "empty". `resolve_materialized_property_source` would pick the materialized column first, so JSONHas
    resolves the group directly instead.
    """
    if context.modifiers.propertyGroupsMode not in (PropertyGroupsMode.ENABLED, PropertyGroupsMode.OPTIMIZED):
        return None

    # Same access-control rule as resolve_materialized_property_source: a restricted property never resolves to a group
    # column. This guards the direct callers (JSONHas, property-group comparisons), which bypass that function.
    if property_name in restricted_property_keys_for_table_type(field_type.table_type, context):
        return None

    table_type = _unwrap_to_table_type(field_type)
    if table_type is None:
        return None

    field = field_type.resolve_database_field(context)
    if not isinstance(field, DatabaseField):
        return None

    table_name = table_type.table.to_printed_clickhouse(context)
    if context.uses_new_events_schema() and table_name in ("events", DISTRIBUTED_EVENTS_JSON_TABLE):
        return None
    for group_column, definition in property_groups.get_property_group_definitions(
        table_name, field.name, property_name
    ):
        return MaterializedPropertySource(
            kind="property_group",
            column=group_column,
            is_nullable=True,
            reads_key_subcolumn=definition.reads_key_subcolumn,
        )
    return None


# --- helpers to read a PropertyAccess's source column + key path -----------------------------------------------------
#
# A `PropertyAccess`'s own type is just its value type (a nullable String), so everything this pass needs comes from the
# node's structure instead: `node.expr` is the blob `Field` (its `.type` points at the table and column), and
# `node.keys` is the key path (keys[0] is the property name; deeper keys index into the extracted value).


def _blob_field_type_of(node: ast.PropertyAccess) -> ast.FieldType | None:
    """The source blob column's `FieldType` (`node.expr.type`), the input to `resolve_materialized_property_source`."""
    expr_type = node.expr.type
    return expr_type if isinstance(expr_type, ast.FieldType) else None


def _exported_json_text_read(expr: ast.Expr) -> ast.Field | None:
    """The field behind `expr` if it reads a column the wrapper around a joined table filled with a property's JSON text."""
    while isinstance(expr, ast.Alias):
        expr = expr.expr
    if isinstance(expr, ast.Field) and isinstance(expr.type, ast.PropertyType) and expr.type.joined_subquery_json_text:
        return expr
    return None


# --- value substitution: rebuild the printer's materialized-column read as AST ----------------------------------------


def _sentinel(value: str) -> ast.Constant:
    """A fixed scrubbing constant ('' / 'null' / the quote-trim regex / 'true' / 'false'), rendered inline not parameterized.

    `inline_sentinel` makes the printer emit the value inline (escaped), so this AST-built scrub renders identically to the
    `json_extract_trim_quotes` helper's inline string. The printer only honors it for the fixed `INLINE_SENTINEL_LITERALS`
    set. Inlining doesn't affect skip-index eligibility (that depends on the column being bare).
    """
    return ast.Constant(value=value, inline_sentinel=True)


def _augment_plain_table_type(
    table_type: ast.TableType, column_name: str, is_nullable: bool, database_field: type[DatabaseField]
) -> ast.TableType:
    table = table_type.table
    if table.has_field(column_name):
        return table_type
    synthetic = database_field(name=column_name, nullable=is_nullable)
    augmented = table.model_copy(update={"fields": {**table.fields, column_name: synthetic}})
    return ast.TableType(table=augmented)


def _augment_table_type(
    table_type: ast.Type, column_name: str, *, is_nullable: bool, database_field: type[DatabaseField]
) -> ast.TableType | ast.TableAliasType | None:
    if isinstance(table_type, ast.VirtualTableType):
        # PoE person properties: the physical mat/group columns live on the underlying events table.
        return _augment_table_type(
            table_type.table_type, column_name, is_nullable=is_nullable, database_field=database_field
        )
    if isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
        inner = table_type.table_type
        if not isinstance(inner, ast.TableType):
            return None
        return ast.TableAliasType(
            alias=table_type.alias,
            table_type=_augment_plain_table_type(inner, column_name, is_nullable, database_field),
        )
    if isinstance(table_type, ast.TableType):
        return _augment_plain_table_type(table_type, column_name, is_nullable, database_field)
    return None


def _synthetic_column_field(
    field_type: ast.FieldType,
    column_name: str,
    *,
    is_nullable: bool,
    database_field: type[DatabaseField] = DatabaseField,
) -> ast.Field | None:
    """A typed `Field` for a physical ClickHouse column that the HogQL schema doesn't know about.

    Materialized / dmat / property-group columns exist on the table but aren't in the HogQL schema, so a plain `Field`
    can't resolve to them. Build a fake `DatabaseField` on a copy of the table and point a fresh `FieldType` at it,
    keeping any table alias so the printed prefix (`events.` / `e.`) is unchanged.
    """
    table_type = _augment_table_type(
        field_type.table_type, column_name, is_nullable=is_nullable, database_field=database_field
    )
    if table_type is None:
        return None
    return ast.Field(
        chain=[column_name],
        type=ast.FieldType(name=column_name, table_type=table_type),
    )


def _temporary_properties_document(field_type: ast.FieldType) -> ast.Field:
    """The `temporary_properties` blob of the events table that `field_type` reads from.

    It is a JSON blob field, so the printer serializes it and drops restricted keys from it as it does for
    `properties`. Reads of a moved key use it when a restricted child hides the key's subcolumn.
    """
    document = _synthetic_column_field(
        field_type, TEMPORARY_PROPERTIES_COLUMN, is_nullable=False, database_field=StringJSONDatabaseField
    )
    assert document is not None
    return document


def _materialized_head_expr(
    source: MaterializedPropertySource,
    field_type: ast.FieldType,
    first_key: str,
    *,
    is_single: bool,
    materialization_mode: MaterializationMode | None,
) -> ast.Expr | None:
    """The read for the top-level key (chain[0]) from a backing column: a property-group map lookup, or a scrubbed column."""
    if source.kind == "property_group":
        # has(map, key) ? <value of key> : NULL. The guard makes a missing key return NULL, not the map's '' default.
        has_field = _synthetic_column_field(field_type, source.column, is_nullable=True)
        get_field = _synthetic_column_field(field_type, source.column, is_nullable=True)
        if has_field is None or get_field is None:
            return None
        return ast.Call(
            name="if",
            args=[
                ast.Call(name="has", args=[has_field, ast.Constant(value=first_key)]),
                _group_map_value(source, get_field, first_key),
                ast.Constant(value=None),
            ],
        )

    column_field = _synthetic_column_field(field_type, source.column, is_nullable=source.is_nullable)
    if column_field is None:
        return None

    # Nullable columns (dmat, nullable mat) and the index-friendly $ai single-key columns are read bare.
    if source.is_nullable or (is_single and first_key in AI_BLOOM_FILTER_PROPERTIES):
        return column_field

    # A typed (non-string) column has no string sentinels to scrub — wrapping it in nullIf(col, '') would not even
    # type-check in ClickHouse — so it is read bare as well.
    if not _is_string_column(source):
        return column_field

    # Non-nullable materialized column: scrub the '' / 'null' string sentinels back to NULL.
    if materialization_mode == MaterializationMode.LEGACY_NULL_AS_STRING:
        return null_if_sentinels(column_field, ("",))
    return null_if_sentinels(column_field)


def _json_subcolumn_access(
    field_type: ast.FieldType, key: str, *, source: MaterializedPropertySource, is_nullable: bool
) -> ast.JsonSubcolumnAccess:
    """The path of one property in its native JSON column. The cleaner stores no path below a property."""
    json_field = (
        ast.Field(chain=[field_type.name], type=field_type)
        if source.json_column is None
        else _synthetic_column_field(field_type, source.json_column, is_nullable=False)
    )
    assert json_field is not None
    return ast.JsonSubcolumnAccess(
        expr=json_field, keys=[key], type=_column_constant_type_for_read(source, is_nullable=is_nullable)
    )


def _declared_json_path_type(field_type: ast.FieldType, key: str, source: MaterializedPropertySource) -> str:
    """The type the native table declares for the property, or '' for a Dynamic path.

    A declared column cannot hold NULL, so a missing key sits there as the type's default and the read has to map
    that default back to NULL. A Dynamic path is NULL when the key is missing, so an empty value there is a value the
    customer sent and reads as legacy reads it.
    """
    if source.json_column is not None:
        return ""
    is_person = False
    table_type: ast.Type | None = field_type.table_type
    while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType, ast.VirtualTableType)):
        is_person = is_person or isinstance(table_type, ast.VirtualTableType)
        table_type = table_type.table_type
    if not isinstance(table_type, ast.TableType):
        return ""
    declared_types = PERSON_PROPERTIES_JSON_SUBCOLUMNS if is_person else EVENTS_PROPERTIES_JSON_SUBCOLUMNS
    return declared_types.get(key, "")


_DECLARED_STRING_TYPES = ("String", "LowCardinality(String)")


def _json_property_text(field_type: ast.FieldType, key: str, *, source: MaterializedPropertySource) -> ast.Expr:
    """The text of one property of a native JSON column, or NULL when the row has no such key.

    The cleaner stores every object and array as a string of its JSON text. A path therefore holds one value and has
    no sub-object, and that value as text is what the legacy table reads from the raw document.
    A path the table declares as a string stores '' for a missing key. toString does nothing to such a path. It keeps
    the read valid on a table that does not declare the path, where the path holds a Dynamic value that nullIf
    rejects. Every other path is Dynamic and NULL for a missing key, and the cast turns its string, number or Bool
    into text.
    """
    path = _json_subcolumn_access(field_type, key, source=source, is_nullable=True)
    declared_type = _declared_json_path_type(field_type, key, source)
    if declared_type not in _DECLARED_STRING_TYPES:
        return ast.TypeCast(expr=path, type_name="Nullable(String)", type=ast.StringType(nullable=True))
    text = ast.Call(
        name="nullIf",
        args=[ast.Call(name="toString", args=[path], type=ast.StringType(nullable=False)), _sentinel("")],
        type=ast.StringType(nullable=True),
    )
    if declared_type == "String":
        return text
    # nullIf keeps the LowCardinality wrapper, and the read of every other path is a plain Nullable(String).
    return ast.TypeCast(expr=text, type_name="Nullable(String)", type=ast.StringType(nullable=True))


def _json_property_json_text(field_type: ast.FieldType, key: str, *, source: MaterializedPropertySource) -> ast.Expr:
    """The JSON text the rebuilt document holds under `key`, or NULL when the row has no such key.

    A string prints quoted, and a number or a Bool prints as it is. A string that is a valid JSON object or array
    prints unquoted: nothing records whether the cleaner stored a container there or the SDK sent that text, so every
    reader treats both as the container.
    """
    path = _json_subcolumn_access(field_type, key, source=source, is_nullable=True)
    text: ast.Expr
    if _declared_json_path_type(field_type, key, source) in _DECLARED_STRING_TYPES:
        text = ast.Call(name="toString", args=[path], type=ast.StringType(nullable=False))
        missing = _call("empty", [clone_expr(text)])
        scalar_json = _call("toJSONString", [clone_expr(text)])
    else:
        text = ast.TypeCast(expr=path, type_name="Nullable(String)", type=ast.StringType(nullable=True))
        missing = _call("isNull", [clone_expr(path)])
        scalar_json = _call("toJSONString", [clone_expr(path)])
    return ast.Call(
        name="if",
        args=[
            missing,
            ast.Constant(value=None, type=ast.StringType(nullable=True)),
            _call("if", [is_json_container_text(text), text, scalar_json]),
        ],
        type=ast.StringType(nullable=True),
    )


def _json_property_presence_expr(
    field_type: ast.FieldType, key: str, *, source: MaterializedPropertySource, present: bool = True
) -> ast.Expr:
    """Whether the property is set (`present`) or missing, from the path alone, without building its text."""
    path: ast.Expr = _json_subcolumn_access(field_type, key, source=source, is_nullable=True)
    if _declared_json_path_type(field_type, key, source) in _DECLARED_STRING_TYPES:
        path = _call("nullIf", [_call("toString", [path]), _sentinel("")])
    return _call("isNotNull" if present else "isNull", [path])


def _json_subcolumn_value_expr(
    field_type: ast.FieldType,
    keys: Sequence[str | int],
    *,
    source: MaterializedPropertySource,
) -> ast.Expr:
    """The read of a key path of a native JSON column: the text of the property, or of a value inside it.

    A field of an object or an entry of an array is extracted from the property's JSON text, as the legacy table
    extracts it from the raw document. The printer renders the PropertyAccess as that extraction.
    """
    text = _json_property_text(field_type, str(keys[0]), source=source)
    if len(keys) == 1:
        return text
    return ast.PropertyAccess(expr=text, keys=list(keys[1:]), type=ast.StringType(nullable=True))


def _map_value_read(blob: ast.Expr, key: str) -> ast.Expr:
    """`has(map, key) ? map[key] : null` for a physical ClickHouse Map column — a missing key reads NULL, not ''."""
    return ast.Call(
        name="if",
        args=[
            ast.Call(name="has", args=[clone_expr(blob), ast.Constant(value=key)]),
            ast.ArrayAccess(array=clone_expr(blob), property=ast.Constant(value=key)),
            ast.Constant(value=None),
        ],
    )


def _mirrored_source_properties(field_type: ast.FieldType, context: HogQLContext) -> tuple[str, ...]:
    resolved_field = field_type.resolve_database_field(context)
    if not isinstance(resolved_field, DatabaseField):
        return ()
    return mirrored_properties_for_column(field_type.table_type, resolved_field.name, context)


def feature_flag_variant_read(value: ast.Expr) -> ast.Expr:
    """`value` with each cleaner sentinel read back as the variant name it stands for.

    The cleaner stores a variant named "false" or "true" as `$false` or `$true`, so it stays apart from a boolean flag,
    which the typed map holds as 'false' or 'true'.
    """
    branches: list[ast.Expr] = []
    for sentinel, variant in FEATURE_FLAG_VARIANT_SENTINELS.items():
        branches.append(_call("equals", [clone_expr(value), _const(sentinel)]))
        branches.append(_sentinel(variant))
    return _call("multiIf", [*branches, value])


def _map_key_subcolumn_value(map_expr: ast.Expr, key: str, keys: Sequence[str] = ()) -> ast.Call:
    """The value a map stores for `key`, read from its `key_<key>` subcolumn, or '' when the map has no such key.

    `keys` is the JSON path from `map_expr` to the map, empty when `map_expr` is the map column itself.
    """
    value = _map_subcolumn(map_expr, keys, f"key_{key}", ast.StringType(nullable=False))
    # The subcolumn is LowCardinality(String). The cast keeps the String type of `map[key]` and its UInt8 comparisons.
    return ast.Call(name="accurateCast", args=[value, _sentinel("String")], type=ast.StringType(nullable=False))


def _group_map_value(source: MaterializedPropertySource, map_field: ast.Expr, key: str) -> ast.Expr:
    """The value a property-group map stores for `key`, typed non-nullable String, or '' when the map has no such key."""
    if source.reads_key_subcolumn:
        return _map_key_subcolumn_value(map_field, key)
    return ast.ArrayAccess(array=map_field, property=_const(key), type=ast.StringType(nullable=False))


def _map_subcolumn(
    map_expr: ast.Expr, keys: Sequence[str], subcolumn: str, subcolumn_type: ast.ConstantType
) -> ast.JsonSubcolumnAccess:
    """A subcolumn of a map, for a read of one key.

    A function over the map, such as `has(map, key)` or `map[key]`, reads every key of every row. ClickHouse
    rewrites such a function to a subcolumn read only for a query on a MergeTree table, and every HogQL query reads
    the Distributed table, where neither the initiator nor the shards run that rewrite. Only a subcolumn named in the
    SQL keeps the read to one key.
    """
    return ast.JsonSubcolumnAccess(
        expr=clone_expr(map_expr),
        keys=list(keys),
        map_subcolumn=subcolumn,
        type=subcolumn_type,
    )


def _feature_flag_present(feature_flags: ast.JsonSubcolumnAccess, key: str) -> ast.Call:
    names = _map_subcolumn(
        feature_flags.expr, feature_flags.keys, "keys", ast.ArrayType(item_type=ast.StringType(nullable=False))
    )
    return _call("has", [names, _const(key)])


def _stored_feature_flag(feature_flags: ast.JsonSubcolumnAccess, key: str) -> ast.Call:
    """The value the flags map stores for `key`, or '' when the map has no such flag."""
    return _map_key_subcolumn_value(feature_flags.expr, key, feature_flags.keys)


def _feature_flag_value_read(feature_flags: ast.JsonSubcolumnAccess, key: str) -> ast.Expr:
    """`has(map, key) ? map[key] : null`, with the cleaner sentinels mapped back to their variant names."""
    return ast.Call(
        name="if",
        args=[
            _feature_flag_present(feature_flags, key),
            feature_flag_variant_read(_stored_feature_flag(feature_flags, key)),
            ast.Constant(value=None),
        ],
    )


def _feature_flag_json_read(feature_flags: ast.JsonSubcolumnAccess, key: str) -> ast.Expr:
    """The JSON text the legacy document holds for `$feature/<key>`, or NULL when the map has no such flag.

    SDKs send a boolean flag as JSON `true`/`false` and a variant as a JSON string. The map stores the booleans as 'true'
    and 'false' and a variant named "false" or "true" under its sentinel, so only the sentinels serialize back to strings.
    """
    value = _stored_feature_flag(feature_flags, key)
    return _call(
        "if",
        [
            _feature_flag_present(feature_flags, key),
            _call(
                "if",
                [
                    _call("in", [clone_expr(value), ast.Tuple(exprs=[_sentinel("true"), _sentinel("false")])]),
                    clone_expr(value),
                    _call("toJSONString", [feature_flag_variant_read(value)]),
                ],
            ),
            _const(None),
        ],
    )


def _is_events_properties(field_type: ast.FieldType, context: HogQLContext) -> bool:
    table_type = _unwrap_to_table_type(field_type)
    field = field_type.resolve_database_field(context)
    return (
        table_type is not None
        and table_type.table.to_printed_clickhouse(context) in ("events", DISTRIBUTED_EVENTS_JSON_TABLE)
        and isinstance(field, DatabaseField)
        and field.name == "properties"
    )


def _is_moved_events_property(field_type: ast.FieldType, key: str, context: HogQLContext) -> bool:
    """Whether `key` of native `events.properties` is stored in `temporary_properties` instead."""
    return (
        context.uses_new_events_schema()
        and is_temporary_event_property(key)
        and _is_events_properties(field_type, context)
    )


def _names_temporary_event_property(key: ast.Expr) -> ast.Expr:
    """The SQL form of `is_temporary_event_property`, for a key that is computed per row."""
    name = _call("toString", [key])
    return _call(
        "or",
        [
            _call("has", [ast.Array(exprs=[_const(root) for root in sorted(TEMPORARY_EVENT_PROPERTY_ROOTS)]), name]),
            _call(
                "and",
                [
                    _call("startsWith", [clone_expr(name), _const(TEMPORARY_EVENT_PROPERTY_ROOT_PREFIX)]),
                    _call(
                        "not",
                        [
                            _call(
                                "has",
                                [
                                    ast.Array(exprs=[_const(key) for key in sorted(PERMANENT_SDK_DEBUG_PROPERTIES)]),
                                    clone_expr(name),
                                ],
                            )
                        ],
                    ),
                ],
            ),
        ],
    )


RUNTIME_FEATURE_FLAG_KEY_ERROR = (
    "A feature flag property can't be read through a key computed per row. "
    "Use a constant key instead, for example properties.`$feature/my-flag`."
)


def _names_feature_flag_property(key: ast.Expr) -> ast.Expr:
    """Whether a key that is computed per row names `$feature/<key>` or `$active_feature_flags`."""
    name = _call("toString", [key])
    return _call(
        "ifNull",
        [
            _call(
                "or",
                [
                    _call("startsWith", [name, _const(FEATURE_FLAG_PROPERTY_PREFIX)]),
                    _call("equals", [clone_expr(name), _const("$active_feature_flags")]),
                ],
            ),
            _const(0),
        ],
    )


_JSON_PATH_FIRST_MEMBER = re.compile(
    r"""^\$(?:\.(?:"(?P<dot_quoted>[^"]*)"|(?P<dot>[^.\[]+))|\[(?:"(?P<bracket_double>[^"]*)"|'(?P<bracket_single>[^']*)')\])"""
)


def _json_path_first_member(path: str) -> str | None:
    match = _JSON_PATH_FIRST_MEMBER.match(path)
    if match is None:
        return None
    return next(member for member in match.groups() if member is not None)


def _feature_flags_map(field_type: ast.FieldType, context: HogQLContext) -> ast.JsonSubcolumnAccess | None:
    source = resolve_json_subcolumn_source(
        field_type, DISTRIBUTED_EVENTS_JSON_TABLE, "properties", "$feature_flags", context
    )
    return (
        _json_subcolumn_access(field_type, "$feature_flags", source=source, is_nullable=False)
        if source is not None
        else None
    )


def _restricted_feature_flag_keys(field_type: ast.FieldType, context: HogQLContext) -> list[str]:
    return restricted_feature_flag_names(restricted_property_keys_for_table_type(field_type.table_type, context))


def _not_in_lambda_values(name: str, values: list[str], *, is_sensitive: bool = False) -> ast.Call:
    """`name NOT IN (values)`; restricted flag names are sensitive so display SQL redacts them."""
    return _call(
        "notIn",
        [
            _lambda_string_arg(name),
            ast.Tuple(exprs=[ast.Constant(value=value, is_sensitive=is_sensitive or None) for value in values]),
        ],
    )


def _filter_feature_flags(feature_flags: ast.Expr, restricted_keys: list[str]) -> ast.Expr:
    if not restricted_keys:
        return feature_flags
    return _call(
        "mapFilter",
        [
            ast.Lambda(args=["key", "value"], expr=_not_in_lambda_values("key", restricted_keys, is_sensitive=True)),
            feature_flags,
        ],
    )


def _compact_feature_flags_map(
    feature_flags: ast.Expr, restricted_keys: list[str], *, map_values: bool = True
) -> ast.Expr:
    """The visible flags map, with the cleaner sentinels read back as their variant names.

    Presence checks pass `map_values=False`: the mapping cannot change the key set, so they skip the per-row `mapApply`.
    """
    filtered = _filter_feature_flags(feature_flags, restricted_keys)
    if not map_values:
        return filtered
    return ast.Call(
        name="mapApply",
        args=[
            ast.Lambda(
                args=["key", "value"],
                expr=ast.Tuple(
                    exprs=[_lambda_string_arg("key"), feature_flag_variant_read(_lambda_string_arg("value"))]
                ),
            ),
            filtered,
        ],
    )


def _nonempty_container_json(value: ast.Expr, empty_json: str) -> ast.Expr:
    return ast.Call(
        name="nullIf",
        args=[
            ast.Call(name="toJSONString", args=[value]),
            ast.Constant(value=empty_json),
        ],
        type=ast.StringType(nullable=True),
    )


def _active_flag_lambda(restricted_keys: list[str] | None, key_predicate: ast.Expr | None = None) -> ast.Lambda:
    """`(key, value) -> value is active, key is not restricted, and `key_predicate` holds.

    The cleaner stores variants named "false" and "true" as `$false` and `$true`, so both count as active here.
    """
    predicates: list[ast.Expr] = [_not_in_lambda_values("value", list(INACTIVE_FEATURE_FLAG_VALUES))]
    if restricted_keys:
        predicates.append(_not_in_lambda_values("key", restricted_keys, is_sensitive=True))
    if key_predicate is not None:
        predicates.append(key_predicate)
    predicate = predicates[0] if len(predicates) == 1 else _call("and", predicates)
    return ast.Lambda(args=["key", "value"], expr=predicate)


def _active_feature_flag_keys(feature_flags: ast.Expr, restricted_keys: list[str] | None = None) -> ast.Expr:
    # ClickHouse map storage order cannot reproduce the SDK's feature flag evaluation order.
    return _call("mapKeys", [_call("mapFilter", [_active_flag_lambda(restricted_keys), feature_flags])])


def _active_feature_flag_exists(
    feature_flags: ast.Expr, restricted_keys: list[str], key_predicate: ast.Expr
) -> ast.Expr:
    """Whether an active, visible flag satisfies `key_predicate`, in one pass over the map.

    Materializing the filtered key array first (`mapKeys(mapFilter(...))`) costs 1.5x to 3.5x more per row than testing
    the predicate inside the scan, because the map and the array are both copied for every event.
    """
    return _call("mapExists", [_active_flag_lambda(restricted_keys, key_predicate), feature_flags])


def _active_feature_flags_json(feature_flags: ast.Expr, restricted_keys: list[str]) -> ast.Expr:
    active_flags = _active_feature_flag_keys(feature_flags, restricted_keys)
    empty_json = _call(
        "if",
        [_call("empty", [_filter_feature_flags(feature_flags, restricted_keys)]), _const("[]"), _const("")],
    )
    return ast.Call(
        name="nullIf",
        args=[_call("toJSONString", [active_flags]), empty_json],
        type=ast.StringType(nullable=True),
    )


def _active_feature_flags_present(feature_flags: ast.Expr, restricted_keys: list[str]) -> ast.Expr:
    return _call("notEmpty", [_filter_feature_flags(feature_flags, restricted_keys)])


def _feature_flag_compatibility_read(
    node: ast.PropertyAccess, field_type: ast.FieldType, context: HogQLContext, *, as_json: bool = False
) -> ast.Expr | None:
    """The read of a flag property the native table rebuilds from `$feature_flags`, or None to read it as stored.

    The legacy table stores every flag property as sent, so it always reads them as stored.
    `as_json` reads `$feature/<key>` as the JSON text a JSON function parses instead of the unquoted value.
    `$active_feature_flags` and the whole `$feature_flags` map read as JSON text either way.
    """
    first_key = str(node.keys[0])
    deeper_keys = list(node.keys[1:])
    if (
        not context.uses_new_events_schema()
        or not is_virtual_feature_flag_key(first_key)
        or not _is_events_properties(field_type, context)
    ):
        return None

    restricted_properties = restricted_property_keys_for_table_type(field_type.table_type, context)
    if "$feature_flags" in restricted_properties:
        return ast.Constant(value=None, type=ast.StringType(nullable=True))

    feature_flags = _feature_flags_map(field_type, context)
    if feature_flags is None:
        return None
    restricted_keys = _restricted_feature_flag_keys(field_type, context)

    if first_key.startswith(FEATURE_FLAG_PROPERTY_PREFIX):
        flag_key = first_key.removeprefix(FEATURE_FLAG_PROPERTY_PREFIX)
        value = (
            _feature_flag_json_read(feature_flags, flag_key)
            if as_json
            else _feature_flag_value_read(feature_flags, flag_key)
        )
        return ast.PropertyAccess(expr=value, keys=deeper_keys) if deeper_keys else value

    if first_key == "$active_feature_flags":
        value = _active_feature_flags_json(feature_flags, restricted_keys)
        return ast.PropertyAccess(expr=value, keys=deeper_keys) if deeper_keys else value

    if deeper_keys:
        map_key = str(deeper_keys[0])
        if map_key in restricted_keys:
            return ast.Constant(value=None, type=ast.StringType(nullable=True))
        value = _feature_flag_value_read(feature_flags, map_key)
        return ast.PropertyAccess(expr=value, keys=deeper_keys[1:]) if len(deeper_keys) > 1 else value
    return _nonempty_container_json(_compact_feature_flags_map(feature_flags, restricted_keys), "{}")


def _single_feature_flag(
    field_type: ast.FieldType, keys: Sequence[str | int], context: HogQLContext
) -> tuple[ast.JsonSubcolumnAccess, str] | None:
    """The flags map and flag name when `_substitute_value_read` reads `keys` as `_feature_flag_value_read` of one flag.

    None for every other read, a restricted one included, because `_substitute_value_read` reads that as NULL.
    """
    if len(keys) == 1 and str(keys[0]).startswith(FEATURE_FLAG_PROPERTY_PREFIX):
        flag_key = str(keys[0]).removeprefix(FEATURE_FLAG_PROPERTY_PREFIX)
    elif len(keys) == 2 and keys[0] == "$feature_flags":
        flag_key = str(keys[1])
    else:
        return None
    if not context.uses_new_events_schema() or not _is_events_properties(field_type, context):
        return None
    restricted_properties = restricted_property_keys_for_table_type(field_type.table_type, context)
    if (
        restricted_key_path(keys, restricted_properties) is not None
        or "$feature_flags" in restricted_properties
        or flag_key in restricted_feature_flag_names(restricted_properties)
    ):
        return None
    feature_flags = _feature_flags_map(field_type, context)
    return None if feature_flags is None else (feature_flags, flag_key)


def _substitute_value_read(node: ast.PropertyAccess, context: HogQLContext) -> ast.Expr | None:
    """The backing-column read for a `PropertyAccess`, or None to leave it as the JSON extract.

    Picks the column and builds the read (the numeric/boolean cast is not handled here — it already wraps this node).
    Returns a constant NULL for an access-restricted property, or None when the property has no precomputed column
    (materialized, dmat, or property group) to read from — in which case it stays a raw JSON extract.
    """
    field_type = _blob_field_type_of(node)
    # Lowering builds every PropertyAccess with the blob FieldType on `expr` and a non-empty key path. Assert the
    # invariant rather than silently bailing, so a real violation fails loud instead of degrading to a JSON read.
    assert field_type is not None and node.keys

    first_key = str(node.keys[0])
    deeper_keys: list[str | int] = list(node.keys[1:])

    # Access control: a restricted property reads as NULL. The blob path would compute the same value — the printer's
    # JSONDropKeys strips the key, so extracting it always yields '' which scrubs to NULL — so return that constant
    # directly and skip the wasted drop-then-extract. (The column resolvers also decline, so comparisons over a
    # restricted property never read the backing column either; their operand falls through to this same NULL.)
    source_properties = _mirrored_source_properties(field_type, context)
    restricted_keys = restricted_property_keys_for_table_type(field_type.table_type, context)
    if (
        any(source_property in restricted_keys for source_property in source_properties)
        if source_properties
        else restricted_key_path(node.keys, restricted_keys) is not None
    ):
        _record_property_usage(context, None)
        return ast.Constant(value=None, type=ast.StringType(nullable=True))

    feature_flag_read = _feature_flag_compatibility_read(node, field_type, context)
    if feature_flag_read is not None:
        denied = isinstance(feature_flag_read, ast.Constant) and feature_flag_read.value is None
        _record_property_usage(context, None if denied else "json_subcolumn")
        return feature_flag_read

    source = resolve_materialized_property_source(field_type, first_key, context)
    if source is None:
        if _is_moved_events_property(field_type, first_key, context):
            _record_property_usage(context, None)
            return ast.PropertyAccess(expr=_temporary_properties_document(field_type), keys=node.keys, type=node.type)
        # A physical Map column (logs/spans/metrics attributes) reads an un-grouped key via map subscript — the JSON
        # fallback would print JSONExtract, which ClickHouse rejects on a Map. Plain JSON blobs (events.properties)
        # keep the JSON fallback.
        if isinstance(field_type.resolve_database_field(context), MapStringDatabaseField):
            _record_property_usage(context, "map_subscript")
            map_head = _map_value_read(node.expr, first_key)
            if not deeper_keys:
                return map_head
            return ast.PropertyAccess(expr=map_head, keys=deeper_keys, type=ast.StringType(nullable=True))
        _record_property_usage(context, None)
        return None

    _record_property_usage(context, source.kind)

    if source.kind == "json_subcolumn":
        return _json_subcolumn_value_expr(field_type, node.keys, source=source)

    head = _materialized_head_expr(
        source,
        field_type,
        first_key,
        is_single=not deeper_keys,
        materialization_mode=context.modifiers.materializationMode,
    )
    if head is None:
        return None
    if not deeper_keys:
        return head
    # Deeper keys read the column value as a JSON string. Emit a PropertyAccess rather than building the extract here:
    # the printer renders that node via `json_extract_trim_quotes` (kafka_engine.py), the one implementation of the
    # extract-and-trim SQL shape.
    return ast.PropertyAccess(expr=head, keys=deeper_keys, type=ast.StringType(nullable=True))


# --- comparison rewrites: keep the bare column eligible for skip indexes -----------------------------------------------
#
# By default a property comparison reads the materialized column wrapped in null-scrubbing functions
# (replaceRegexpAll(nullIf(nullIf(...)))). ClickHouse can't use the column's skip index through that wrapping, so it
# scans every row. When one side of a comparison is a property with a materialized column (or a property-group map
# entry), these rewrites rebuild the comparison against the bare column instead, restoring the empty/null handling
# inline so the rows are unchanged. The bare column is index-eligible, so ClickHouse can skip granules.


# A hint over a long IN list costs index analysis for every value and adds little pruning, since the bloom filter has
# to keep every granule that could hold any of them.
LOGS_BODY_IN_HINT_MAX_VALUES = 50

# ClickHouse caps multiSearchAny at 255 values to search for, and going over fails the whole query. Past that we drop
# the pre-check instead of splitting it up: hundreds of values match nearly every row, so it would prune nothing.
PERSON_JSON_PREFILTER_MAX_NEEDLES = 255


def _call(name: str, args: list[ast.Expr]) -> ast.Call:
    return ast.Call(name=name, args=args)


def _const(value: object) -> ast.Constant:
    return ast.Constant(value=value)


def _lambda_string_arg(name: str) -> ast.Field:
    return ast.Field(
        chain=[name],
        type=ast.LambdaArgumentType(name=name, constant_type=ast.StringType(nullable=False)),
    )


def _lower(expr: ast.Expr) -> ast.Call:
    """`lower(expr)`, typed non-nullable String so the printer doesn't ifNull-wrap a comparison against it."""
    return ast.Call(name="lower", args=[expr], type=ast.StringType(nullable=False))


def _coalesce_empty(expr: ast.Expr) -> ast.Call:
    """`coalesce(expr, '')`, typed non-nullable String — matches the lower-index expression and prints bare."""
    return ast.Call(name="coalesce", args=[expr, _sentinel("")], type=ast.StringType(nullable=False))


def _string_pattern_constant(expr: ast.Expr) -> ast.Constant | None:
    return expr if isinstance(expr, ast.Constant) and isinstance(expr.value, str) else None


def _call_form_comparison(node: ast.Call) -> ast.CompareOperation | None:
    """The comparison a call such as `equals(properties.x, v)` spells, or None. Only the plain 2-arg form counts."""
    if (
        node.name in HOGQL_COMPARISON_MAPPING
        and len(node.args) == 2
        and node.params is None
        and node.distinct is False
        and node.within_group is None
        and node.order_by is None
        and node.filter_expr is None
    ):
        return ast.CompareOperation(left=node.args[0], right=node.args[1], op=HOGQL_COMPARISON_MAPPING[node.name])
    return None


def _boolean_constant_text(expr: ast.Expr) -> ast.Constant | None:
    """The text a property holds for a boolean constant, or None for any other expression."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, bool):
        return _const("true" if expr.value else "false")
    return None


def _column_constant_type(source: MaterializedPropertySource) -> ast.ConstantType:
    """The backing column's physical ClickHouse type as a ConstantType; an untyped column is the string default."""
    return constant_type_from_runtime_type(parse_sql_runtime_type(source.column_type or "String"))


def _column_constant_type_for_read(source: MaterializedPropertySource, *, is_nullable: bool) -> ast.ConstantType:
    runtime_type = parse_sql_runtime_type(source.column_type or "String")
    if runtime_type.family in ("array", "map"):
        return constant_type_from_runtime_type(runtime_type.non_nullable())
    return constant_type_from_runtime_type(runtime_type.with_nullable(is_nullable))


def _is_string_column(source: MaterializedPropertySource) -> bool:
    if _is_dynamic_json_source(source):
        return False
    return isinstance(_column_constant_type(source), ast.StringType)


def _is_dynamic_json_source(source: MaterializedPropertySource) -> bool:
    return source.kind == "json_subcolumn" and source.column_type == "Dynamic"


# Comparison compatibilities the rewrites accept: provably comparable as-is, or via a cast ClickHouse does cheaply.
_OPTIMIZER_COMPATIBLE_COMPARISONS = {
    ComparisonCompatibility.DEFINITELY_COMPATIBLE,
    ComparisonCompatibility.CHEAP_CAST,
}


# The fired subset of the range-rewrite outcomes (`_RANGE_REWRITE_RESULTS` in observability.py). Kept explicit so a
# future outcome label opts into the usage side effect below deliberately rather than via a name prefix.
_FIRED_RANGE_REWRITE_RESULTS = frozenset({"fired_compare", "fired_if_null"})


def _record_range_rewrite(context: HogQLContext, result: str) -> None:
    if context.type_observability is None:
        return
    context.type_observability.record_materialized_range_rewrite(result)
    if result in _FIRED_RANGE_REWRITE_RESULTS:
        # A fired rewrite reads the materialized column directly, bypassing the value-substitution path that normally
        # accounts for the materialized access, so record the usage here.
        context.type_observability.record_materialized_property_usage("materialized_column")


_USAGE_BY_SOURCE_KIND = {
    "materialized_column": "materialized_column",
    "dmat": "dynamic_materialized_column",
    "property_group": "property_group",
    "json_subcolumn": "json_subcolumn",
    "map_subscript": "map_subscript",
}


def _record_property_usage(context: HogQLContext, kind: str | None) -> None:
    """Record how a property value read was served: from a backing column kind, or "json" when none backs it."""
    if context.type_observability is None:
        return
    context.type_observability.record_materialized_property_usage(_USAGE_BY_SOURCE_KIND.get(kind or "", "json"))


@dataclass(frozen=True)
class _OptimizableProperty:
    """A single-key property used in a comparison, paired with the physical column that backs it.

    `field_type` is the blob column's type, `key` is the property name, and `source` is the backing column. The methods
    build the column expressions the comparison optimizers compare against.
    """

    field_type: ast.FieldType
    key: str
    source: MaterializedPropertySource

    def bare_column(self) -> ast.Expr:
        """The backing value as a bare expression, typed non-nullable.

        Non-nullable typing stops the printer from `ifNull`-wrapping the comparison — the wrapping that hides the column
        from skip indexes. A genuinely Nullable column is guarded separately (see `is_not_null`). This doubles as the
        map column for a property group, where a missing key reads as the '' default rather than SQL NULL.
        """
        if self.source.kind == "json_subcolumn":
            return _json_subcolumn_access(self.field_type, self.key, source=self.source, is_nullable=False)

        field = _synthetic_column_field(self.field_type, self.source.column, is_nullable=False)
        assert field is not None  # the source was resolved from this same field_type
        return field

    def is_not_null(self) -> ast.Call:
        """`isNotNull(col)` over the nullable read of the column — guards a bare comparison against NULL rows."""
        if self.source.kind == "json_subcolumn":
            return _call(
                "isNotNull",
                [_json_subcolumn_access(self.field_type, self.key, source=self.source, is_nullable=True)],
            )
        field = _synthetic_column_field(self.field_type, self.source.column, is_nullable=True)
        assert field is not None
        return _call("isNotNull", [field])

    def group_has(self) -> ast.Call:
        """`has(map_column, key)` — true when the property group contains the key (uses the keys bloom-filter index)."""
        return _call("has", [self.bare_column(), _const(self.key)])

    def group_value(self) -> ast.Expr:
        """The property's value from the group map (`map_column[key]` or its subcolumn), typed non-nullable String.

        A missing key reads as the '' default, never SQL NULL; the non-nullable type keeps `equals(map[key], v)` out of
        an `ifNull` wrapper so the values bloom-filter index still applies.
        """
        return _group_map_value(self.source, self.bare_column(), self.key)


class ClickHousePropertyResolver(GroupedClauseTracker, CloningVisitor):
    """Rewrites lowered `PropertyAccess` reads (and comparisons over them) to read backing columns where they exist.

    After this pass, a backed property is an ordinary column expression; an unbacked (or restricted) one stays a
    `PropertyAccess` and prints as the raw JSON extract.
    """

    def __init__(self, context: HogQLContext, *, transform_null_in: bool = False) -> None:
        # The AST is printed directly after this pass, so keep resolved types rather than clearing them.
        super().__init__(clear_types=False)
        self.context = context
        self._transform_null_in = transform_null_in
        # Identity set of the table types in scope for the SELECT currently being visited (its FROM/JOIN chain,
        # including the layers behind alias/virtual wrappers). Guards the comparison rewrites: a rewrite reads a real
        # table column, which is only printable when that table is in the current FROM. A property read that an earlier
        # transform moved behind a subquery (events predicate pushdown) must decline instead.
        self._tables_in_scope: list[set[int]] = []
        # Depth of `indexHint(...)` calls above the node being visited. A hint is an optimizer directive only, so a
        # comparison inside one must not grow a second, nested hint.
        self._index_hint_depth = 0
        # Depth of join constraints above the node being visited. The printer leaves NULL in a comparison there.
        self._join_constraint_depth = 0

    def visit_select_query(self, node: ast.SelectQuery) -> ast.SelectQuery:
        scope: set[int] = set()
        outer_reads_ai_events = self.context.reads_ai_events
        reads_ai_events = outer_reads_ai_events
        join: ast.JoinExpr | None = node.select_from
        while join is not None:
            table_type: ast.Type | None = join.table.type if join.table is not None else None
            while table_type is not None:
                scope.add(id(table_type))
                if isinstance(table_type, ast.TableType) and isinstance(table_type.table, AiEventsTable):
                    reads_ai_events = True
                table_type = getattr(table_type, "table_type", None)
            join = join.next_join
        self._tables_in_scope.append(scope)
        self.context.reads_ai_events = reads_ai_events
        try:
            with self._grouped_clause(False):
                if not is_grouped(node):
                    return super().visit_select_query(node)
                result = super().visit_select_query(before_grouping(node))
            with self._grouped_clause(True):
                for clause, value in visit_after_grouping(node, self.visit).items():
                    setattr(result, clause, value)
            return result
        finally:
            self._tables_in_scope.pop()
            self.context.reads_ai_events = outer_reads_ai_events

    def visit_join_constraint(self, node: ast.JoinConstraint) -> ast.JoinConstraint:
        self._join_constraint_depth += 1
        try:
            return super().visit_join_constraint(node)
        finally:
            self._join_constraint_depth -= 1

    def _property_table_in_scope(self, field_type: ast.FieldType) -> bool:
        """True if the property's source table is in the current SELECT's FROM/JOIN chain (by object identity)."""
        if not self._tables_in_scope:
            # A bare fragment (within_non_hogql_query) has no SELECT scope, and no transform that could move a read
            # behind a subquery runs on fragments — treat it as in scope.
            return True
        scope = self._tables_in_scope[-1]
        table_type: ast.Type | None = field_type.table_type
        while table_type is not None:
            if id(table_type) in scope:
                return True
            table_type = getattr(table_type, "table_type", None)
        return False

    def _lowered_property_operand(self, expr: ast.Expr) -> ast.PropertyAccess | None:
        """The lowered `properties.$x` behind a comparison operand, or None.

        After lowering, such an operand is a `PropertyAccess` (often wrapped in an `Alias`).
        """
        if isinstance(expr, ast.Alias):
            expr = expr.expr
        if isinstance(expr, ast.PropertyAccess):
            return expr
        return None

    def _property_operand(self, expr: ast.Expr) -> tuple[ast.FieldType, str] | None:
        """The (blob `FieldType`, property name) of a single-key property operand, or None.

        Only a single-key access (`properties.x`, no deeper `.a.b`) maps to one backing column. A multi-key access reads
        the column and then JSON-extracts deeper, so it can't use the bare-column comparison rewrites.
        """
        node = self._lowered_property_operand(expr)
        if node is not None and len(node.keys) == 1:
            field_type = _blob_field_type_of(node)
            if field_type is not None:
                return field_type, str(node.keys[0])

        # The operand can also carry the property on its resolved type rather than as a bare `PropertyAccess`: a
        # reference to a select alias over a property read (`SELECT properties.x AS a ... WHERE a = 'v'`) resolves
        # through the alias wrapper to the original `PropertyType`, and a boolean/numeric property gets wrapped by the
        # swapper in a cast (`toBool(transform(toString(...)))`) with the `PropertyType` underneath. Read the property
        # identity off the type — that is the resolver's own binding, so a shadowing alias of the same name can never
        # be confused with it (its type points at whatever it actually aliases). Skip joined-subquery properties
        # (lowering skips them too: they print as `alias.field`) and properties whose table is not in the current
        # FROM (a transform moved the read behind a subquery; the bare column would be out of scope).
        prop_type = resolve_field_type(expr)
        if (
            isinstance(prop_type, ast.PropertyType)
            and len(prop_type.chain) == 1
            and prop_type.joined_subquery is None
            and self._property_table_in_scope(prop_type.field_type)
        ):
            return prop_type.field_type, str(prop_type.chain[0])
        return None

    def _single_key_property(
        self, expr: ast.Expr, *, virtual_feature_flags: bool = False
    ) -> tuple[ast.FieldType, str] | None:
        """`_property_operand` for a property with its own backing column; virtual feature-flag properties have none.

        `virtual_feature_flags` keeps those properties, for a caller that reads the flag from the `$feature_flags` map.
        """
        single = self._property_operand(expr)
        if single is not None and (virtual_feature_flags or not self._is_virtual_feature_flag_property(*single)):
            return single
        if isinstance(expr, ast.Call) and expr.name.lower() == "tobool" and len(expr.args) == 1:
            return self._single_key_property_from_boolean_conversion(
                expr.args[0], virtual_feature_flags=virtual_feature_flags
            )
        return None

    def _is_virtual_feature_flag_property(self, field_type: ast.FieldType, property_name: str) -> bool:
        return (
            self.context.uses_new_events_schema()
            and is_virtual_feature_flag_key(property_name)
            and _is_events_properties(field_type, self.context)
        )

    def _single_key_property_from_boolean_conversion(
        self, expr: ast.Expr, *, virtual_feature_flags: bool
    ) -> tuple[ast.FieldType, str] | None:
        expr = expr.expr if isinstance(expr, ast.Alias) else expr
        if not isinstance(expr, ast.Call) or len(expr.args) == 0:
            return self._single_key_property(expr, virtual_feature_flags=virtual_feature_flags)

        normalized_name = expr.name.lower()
        if normalized_name == "transform":
            return self._single_key_property_from_boolean_conversion(
                expr.args[0], virtual_feature_flags=virtual_feature_flags
            )
        if normalized_name == "tostring" and len(expr.args) == 1:
            return self._single_key_property(expr.args[0], virtual_feature_flags=virtual_feature_flags)
        return None

    # --- value substitution ---

    def visit_property_access(self, node: ast.PropertyAccess) -> ast.Expr:
        substituted = _substitute_value_read(node, self.context)
        if substituted is not None:
            return substituted
        return super().visit_property_access(node)

    def visit_field(self, node: ast.Field) -> ast.Expr:
        if (
            self.context.restricted_properties
            and isinstance(node.type, ast.FieldType)
            and (masked := self._masked_mirrored_column(node.type)) is not None
        ):
            return masked
        return super().visit_field(node)

    def _masked_mirrored_column(self, field_type: ast.FieldType) -> ast.Constant | None:
        """The NULL constant a restricted mirror column reads as, or None if it is unrestricted.

        Must match what `_substitute_value_read` builds for the source property, so the mirror column and
        its source property become the same AST node and agree on nullability and comparison printing.
        """
        source_properties = _mirrored_source_properties(field_type, self.context)
        if not source_properties:
            return None
        restricted_keys = restricted_property_keys_for_table_type(field_type.table_type, self.context)
        # A dotted source such as `metadata.backend` is restricted by its parent `metadata` too.
        if not any(
            key_read_overlaps_restriction(source_property, restricted_keys) for source_property in source_properties
        ):
            return None
        return ast.Constant(value=None, type=ast.StringType(nullable=True))

    # --- comparison / call rewrites ---

    def _native_property_document(self, document: ast.Expr) -> _OptimizableProperty | None:
        """The native property that `document` serializes, or None.

        The property pass writes a `key_json_document` as the document of a JSON function whose first key is constant.
        """
        key_read = key_json_document_read(document)
        return None if key_read is None else self._native_property(key_read)

    def _native_property(self, operand: ast.Expr) -> _OptimizableProperty | None:
        """The property of a native JSON column that `operand` reads by one key, or None.

        A flag key is left out, because its value comes from the `$feature_flags` map.
        """
        access = self._lowered_property_operand(operand)
        if access is None or len(access.keys) != 1 or not isinstance(access.keys[0], str):
            return None
        field_type = _blob_field_type_of(access)
        assert field_type is not None
        key = access.keys[0]
        if self._is_virtual_feature_flag_property(field_type, key):
            return None
        source = resolve_materialized_property_source(field_type, key, self.context)
        if source is None or source.kind != "json_subcolumn":
            return None
        return _OptimizableProperty(field_type=field_type, key=key, source=source)

    def _rewrite_json_function_on_property_text(self, node: ast.Call) -> ast.Expr | None:
        """`f(properties, 'key', <more path>)` on the native table, run on the text of `key`.

        The document the property pass wrote is the JSON text of the value, which costs a validity check to tell a
        stored object or array from a string. With more path to follow the function runs on the stored text instead:
        an object or array is stored as its JSON text, and no path leads into a number, a Bool or an ordinary string.
        The results differ for one input, a string that holds JSON text after leading whitespace. The function
        follows the path into it, and a whole-document read keeps it as a string.
        """
        if node.name not in JSON_KEY_PATH_FUNCTIONS or not node.args:
            return None
        path_args = node.args[1:-1] if node.name in JSON_TYPED_PATH_FUNCTIONS else node.args[1:]
        if not path_args:
            return None
        prop = self._native_property_document(node.args[0])
        if prop is None:
            return None
        _record_property_usage(self.context, prop.source.kind)
        text = _call("ifNull", [_json_property_text(prop.field_type, prop.key, source=prop.source), _sentinel("")])
        return replace(node, args=[text, *[self.visit(arg) for arg in node.args[1:]]])

    def _rewrite_scalar_json_extract(self, node: ast.Call) -> ast.Expr | None:
        """String, float or Bool extraction of one native property, or its JSON type, computed from its subcolumn.

        Covers `JSONExtractString`, `JSONExtractFloat`, `JSONExtractBool`, `JSONExtract` to String or Float64, and
        `JSONType`. The property pass has replaced the document with `ifNull(toJSONString(<subcolumn>), '')`, so the
        function would serialize one value and parse it back. This reads the `Dynamic` value instead and reproduces
        the function's result per stored type: a string passes through, which covers an object or array stored as its
        JSON text, because the function returns that text for a string target. A number or Bool becomes its text for
        a string target, an integer becomes a number for a float target, a Bool does so only for typed `JSONExtract`,
        and a missing key gives '' or 0 unless the target is Nullable. A stored Float64 keeps the function for a string
        target, because JSON number formatting (an integer token for 2.0, exponent notation) decides the result. It
        reads as false for a Bool target and as `Double` for `JSONType`, which the integer token of an integral float
        would hide.

        Integer extraction keeps ClickHouse's JSON parser: its coercion rules (fractional and exponent strings truncate,
        Bool reads as 0, overflow reads as 0) take more SQL to emulate than the parse of one serialized value costs.
        """
        scalar_types = {
            "JSONExtractString": "String",
            "JSONExtractFloat": "Float64",
            "JSONExtractBool": "Bool",
            "JSONType": "String",
        }
        target = scalar_types.get(node.name)
        nullable = False
        path_args = node.args[1:]
        if node.name == "JSONExtract" and len(node.args) >= 2:
            type_arg = node.args[-1]
            if not isinstance(type_arg, ast.Constant) or not isinstance(type_arg.value, str):
                return None
            target = type_arg.value
            nullable = target.startswith("Nullable(") and target.endswith(")")
            if nullable:
                target = target[len("Nullable(") : -1]
            if target not in ("String", "Float64"):
                return None
            path_args = node.args[1:-1]
        if target is None or not node.args:
            return None
        document = node.args[0]
        if path_args:
            return None
        prop = self._native_property_document(document)
        if prop is None:
            return None
        field_type, key, source = prop.field_type, prop.key, prop.source
        value = _call(
            "accurateCast",
            [_json_subcolumn_access(field_type, key, source=source, is_nullable=True), _const("Dynamic")],
        )
        value_type = _call("dynamicType", [clone_expr(value)])
        if node.name == "JSONType":
            json_text = _json_property_json_text(field_type, key, source=source)
            json_type = _call(
                "if",
                [
                    _call("equals", [value_type, _const("Float64")]),
                    _const("Double"),
                    _call("JSONType", [_call("ifNull", [json_text, _const("")])]),
                ],
            )
            json_type.type = node.type
            return json_type
        if target == "String":
            result = _json_property_text(field_type, key, source=source)
        elif node.name == "JSONExtractBool":
            result = _call(
                "and",
                [
                    _call("in", [value_type, ast.Tuple(exprs=[_const(t) for t in ("Bool", "Int64", "UInt64")])]),
                    _call("notIn", [_call("toString", [value]), ast.Tuple(exprs=[_const("0"), _const("false")])]),
                ],
            )
        else:
            result = _call("toFloat64OrNull", [_call("toString", [clone_expr(value)])])
            if node.name == "JSONExtract":
                result = _call(
                    "if",
                    [
                        _call("equals", [value_type, _const("Bool")]),
                        _call("accurateCastOrNull", [value, _const(target)]),
                        result,
                    ],
                )
        if target == "String":
            # Float serialization can become an integer token or overflow JSON's integer parser. Keep its defaults.
            float_extract = replace(
                node,
                args=[
                    _call("toJSONString", [clone_expr(value)]),
                    *([node.args[-1]] if node.name == "JSONExtract" else []),
                ],
            )
            result = _call("if", [_call("equals", [value_type, _const("Float64")]), float_extract, result])
        if not nullable:
            default = _const("") if target == "String" else _call("accurateCast", [_const(0), _const(target)])
            result = _call("ifNull", [result, default])
        result.type = node.type
        return result

    def visit_call(self, node: ast.Call) -> ast.Expr:
        if node.name == "toJSONString" and len(node.args) == 1:
            exported_json_text = _exported_json_text_read(node.args[0])
            if exported_json_text is not None:
                # The column already holds the JSON text, so serializing it again would quote it. The read is a plain
                # column either way, so the drop stays safe after grouping and runs before the grouped shortcut below.
                return self.visit(exported_json_text)

        if self._in_grouped_clause:
            if needs_stored_json(node):
                with self._grouped_clause(False):
                    return self.visit_call(node)
            # Shortcuts can introduce raw columns unavailable after grouping. WindowFunction is a separate node,
            # so its inputs keep the grouped context while ordinary aggregates above read original rows.
            comparison = _call_form_comparison(node)
            if comparison is not None:
                # A boolean constant still becomes text, because that swaps a constant and reads no column.
                comparison = self._boolean_constant_as_text(comparison)
                node = replace(node, args=[comparison.left, comparison.right])
            with self._call_arguments(node):
                return super().visit_call(node)

        if node.name == "indexHint":
            self._index_hint_depth += 1
            try:
                return super().visit_call(node)
            finally:
                self._index_hint_depth -= 1

        if node.name in ("isNull", "isNotNull") and len(node.args) == 1:
            null_test = self._native_json_null_test(node.args[0], present=node.name == "isNotNull")
            if null_test is not None:
                return null_test

        if node.name in ("toFloat", "toInt") and len(node.args) == 1:
            access = self._lowered_property_operand(node.args[0])
            # A value inside an object or an array is extracted from the property's text, so the cast wraps that read.
            if access is not None and len(access.keys) == 1 and isinstance(access.keys[0], str):
                field_type = _blob_field_type_of(access)
                assert field_type is not None
                key = access.keys[0]
                source = resolve_materialized_property_source(field_type, key, self.context)
                if source is not None and source.kind == "json_subcolumn":
                    return ast.Call(
                        name="accurateCastOrNull",
                        args=[
                            _json_subcolumn_access(field_type, key, source=source, is_nullable=True),
                            _sentinel("Float64" if node.name == "toFloat" else "Int64"),
                        ],
                        type=node.type,
                    )

        boolean_conversion = self._rewrite_boolean_property_conversion(node)
        if boolean_conversion is not None:
            return boolean_conversion

        json_function_on_text = self._rewrite_json_function_on_property_text(node)
        if json_function_on_text is not None:
            return json_function_on_text

        scalar_json_extract = self._rewrite_scalar_json_extract(node)
        if scalar_json_extract is not None:
            return scalar_json_extract

        json_string_on_events_json = self._rewrite_to_json_string_on_events_json_subcolumn(node)
        if json_string_on_events_json is not None:
            return json_string_on_events_json

        runtime_key_json_function = self._rewrite_json_function_with_runtime_key(node)
        if runtime_key_json_function is not None:
            return runtime_key_json_function

        temporary_property_json_value = self._rewrite_json_value_on_temporary_property(node)
        if temporary_property_json_value is not None:
            return temporary_property_json_value

        optimized_json_has = self._rewrite_feature_flag_json_has(node)
        if optimized_json_has is None:
            optimized_json_has = self._optimize_json_has_on_events_json(node)
        if optimized_json_has is not None:
            return optimized_json_has

        feature_flag_json = self._rewrite_feature_flag_json_call(node)
        if feature_flag_json is not None:
            return feature_flag_json

        # `isNull` / `isNotNull` / `JSONHas` on a property-group property can be answered by `has(map, key)` alone,
        # without reading the values subcolumn — so it stays eligible for the keys bloom-filter index.
        optimized = self._optimize_property_group_call(node)
        if optimized is not None:
            return optimized

        # A comparison written in call form (`equals(properties.x, v)`, `ilike(toString(properties.x), p)`,
        # `in(properties.x, (...))`) is still a comparison: route it through visit_compare_operation so the same rewrites
        # fire. Otherwise we'd descend into the args and substitute the value, losing the optimization.
        comparison = _call_form_comparison(node)
        if comparison is not None:
            return self.visit_compare_operation(comparison)

        return super().visit_call(node)

    def _rewrite_boolean_property_conversion(self, node: ast.Call) -> ast.Expr | None:
        match node:
            case ast.Call(
                name="transform",
                args=[
                    ast.Call(name="toString", args=[operand]) as string_read,
                    ast.Constant(value=["true", "false"]),
                    ast.Constant(value=[1, 0]),
                    ast.Constant(value=None),
                ],
            ):
                prop = self._native_property(operand)
                if prop is None:
                    return None
                # Object and array text cannot match either Boolean spelling.
                value = _json_subcolumn_access(prop.field_type, prop.key, source=prop.source, is_nullable=True)
                return replace(node, args=[replace(string_read, args=[value]), *node.args[1:]])
        return None

    def _rewrite_feature_flag_json_call(self, node: ast.Call) -> ast.Expr | None:
        """A JSON function over a virtual flag key, rewritten on native events to parse the flag read.

        The native stored document has no `$feature/<key>` or `$active_feature_flags` key, so a JSON function that reads
        the document sees a missing key. The legacy document holds every flag key as sent, so it is read as stored.
        """
        # `JSON_VALUE` and the other SQL-standard `JSON_` functions take one JSONPath argument instead of keys, so
        # dropping their second argument would leave them without a path.
        if (
            not self.context.uses_new_events_schema()
            or not node.name.startswith("JSON")
            or node.name.startswith("JSON_")
            or len(node.args) < 2
        ):
            return None
        key_arg = node.args[1]
        if not isinstance(key_arg, ast.Constant) or not isinstance(key_arg.value, str):
            return None
        first_key = key_arg.value
        if not is_virtual_feature_flag_key(first_key):
            return None

        document = node.args[0]
        # On the legacy table `toString(properties)` is the stored document itself, so queries pass it to JSON
        # functions in place of `properties`.
        unwrapped = document.expr if isinstance(document, ast.Alias) else document
        if isinstance(unwrapped, ast.Call) and unwrapped.name == "toString" and len(unwrapped.args) == 1:
            document = unwrapped.args[0]
        field_type = resolve_field_type(document)
        if not isinstance(field_type, ast.FieldType) or not _is_events_properties(field_type, self.context):
            return None

        value: ast.Expr | None
        if first_key in restricted_property_keys_for_table_type(field_type.table_type, self.context):
            value = ast.Constant(value=None, type=ast.StringType(nullable=True))
        else:
            value = _feature_flag_compatibility_read(
                ast.PropertyAccess(expr=document, keys=[first_key]), field_type, self.context, as_json=True
            )
        if value is None:
            return None
        # Keep the function and pass it the flag read with the first key dropped, so its return type, missing-value
        # default and any deeper keys behave as they do over the legacy document.
        return ast.Call(
            start=node.start,
            end=node.end,
            name=node.name,
            type=node.type,
            args=[ast.Call(name="ifNull", args=[value, _sentinel("")]), *[self.visit(arg) for arg in node.args[2:]]],
        )

    def _rewrite_json_function_with_runtime_key(self, node: ast.Call) -> ast.Expr | None:
        """`f(properties, <key computed per row>, ...)` on native events, reading the document that holds the key.

        The serialized `properties` document has no moved keys, so a row whose key names one reads the serialized
        `temporary_properties` document instead. The printer drops restricted keys from both documents. Neither
        document holds `$feature/<key>`, so a row whose key names a flag fails the query instead of reading as missing.
        """
        if (
            not self.context.uses_new_events_schema()
            or node.name not in JSON_KEY_PATH_FUNCTIONS
            or len(node.args) < 2
            or isinstance(node.args[1], ast.Constant)
        ):
            return None
        field_type = resolve_field_type(node.args[0])
        if not isinstance(field_type, ast.FieldType) or not _is_events_properties(field_type, self.context):
            return None
        key = self.visit(node.args[1])
        document = ast.Call(
            name="multiIf",
            args=[
                _call(
                    "throwIf", [_names_feature_flag_property(clone_expr(key)), _const(RUNTIME_FEATURE_FLAG_KEY_ERROR)]
                ),
                _const(""),
                _names_temporary_event_property(clone_expr(key)),
                _temporary_properties_document(field_type),
                self.visit(node.args[0]),
            ],
            type=ast.StringType(nullable=False),
        )
        return ast.Call(
            start=node.start,
            end=node.end,
            type=node.type,
            name=node.name,
            args=[document, key, *[self.visit(arg) for arg in node.args[2:]]],
            params=node.params,
            distinct=node.distinct,
            within_group=node.within_group,
            order_by=node.order_by,
            filter_expr=node.filter_expr,
        )

    def _rewrite_json_value_on_temporary_property(self, node: ast.Call) -> ast.Expr | None:
        """`JSON_VALUE(properties, '$."$set".email')` on native events, applied to the `temporary_properties` document.

        That document has the same top-level layout as `properties`, so the path applies unchanged. The printer drops
        restricted keys from it as it does for `properties`.
        """
        if (
            not self.context.uses_new_events_schema()
            or node.name != "JSON_VALUE"
            or len(node.args) != 2
            or not isinstance(node.args[1], ast.Constant)
            or not isinstance(node.args[1].value, str)
        ):
            return None
        first_member = _json_path_first_member(node.args[1].value)
        if first_member is None or not is_temporary_event_property(first_member):
            return None
        field_type = resolve_field_type(node.args[0])
        if not isinstance(field_type, ast.FieldType) or not _is_events_properties(field_type, self.context):
            return None
        return ast.Call(
            start=node.start,
            end=node.end,
            type=node.type,
            name=node.name,
            args=[_temporary_properties_document(field_type), self.visit(node.args[1])],
        )

    def _rewrite_feature_flag_json_has(self, node: ast.Call) -> ast.Expr | None:
        if (
            not self.context.uses_new_events_schema()
            or node.name != "JSONHas"
            or len(node.args) < 2
            or not isinstance(node.args[1], ast.Constant)
        ):
            return None
        field_type = resolve_field_type(node.args[0])
        if not isinstance(field_type, ast.FieldType) or not _is_events_properties(field_type, self.context):
            return None
        first_key = node.args[1].value
        if not isinstance(first_key, str):
            return None
        if first_key in restricted_property_keys_for_table_type(field_type.table_type, self.context):
            return ast.Constant(value=False, type=ast.BooleanType(nullable=False))
        if not is_virtual_feature_flag_key(first_key):
            return None

        restricted_properties = restricted_property_keys_for_table_type(field_type.table_type, self.context)
        if "$feature_flags" in restricted_properties:
            return ast.Constant(value=False, type=ast.BooleanType(nullable=False))

        feature_flags = _feature_flags_map(field_type, self.context)
        if feature_flags is None:
            return None
        restricted_keys = _restricted_feature_flag_keys(field_type, self.context)
        if first_key.startswith(FEATURE_FLAG_PROPERTY_PREFIX):
            value_key = first_key.removeprefix(FEATURE_FLAG_PROPERTY_PREFIX)
            if len(node.args) > 2:
                return ast.Call(
                    name="JSONHas",
                    args=[
                        _stored_feature_flag(feature_flags, value_key),
                        *[self.visit(arg) for arg in node.args[2:]],
                    ],
                )
        elif first_key == "$feature_flags" and len(node.args) > 2:
            map_key = node.args[2]
            if not isinstance(map_key, ast.Constant) or not isinstance(map_key.value, str):
                compact_map = _nonempty_container_json(
                    _compact_feature_flags_map(feature_flags, restricted_keys, map_values=False), "{}"
                )
                return ast.Call(
                    name="JSONHas",
                    args=[
                        ast.Call(name="ifNull", args=[compact_map, _sentinel("")]),
                        *[self.visit(arg) for arg in node.args[2:]],
                    ],
                )
            value_key = map_key.value
            if len(node.args) > 3:
                if value_key in restricted_keys:
                    return ast.Constant(value=False, type=ast.BooleanType(nullable=False))
                return ast.Call(
                    name="JSONHas",
                    args=[
                        _stored_feature_flag(feature_flags, value_key),
                        *[self.visit(arg) for arg in node.args[3:]],
                    ],
                )
        else:
            value_key = None
        if value_key is not None:
            if value_key in restricted_keys:
                return ast.Constant(value=False, type=ast.BooleanType(nullable=False))
            return _feature_flag_present(feature_flags, value_key)
        if first_key == "$active_feature_flags":
            if len(node.args) > 2:
                return ast.Call(
                    name="JSONHas",
                    args=[
                        ast.Call(
                            name="ifNull",
                            args=[
                                _active_feature_flags_json(feature_flags, restricted_keys),
                                _sentinel(""),
                            ],
                        ),
                        *[self.visit(arg) for arg in node.args[2:]],
                    ],
                )
            return _active_feature_flags_present(feature_flags, restricted_keys)
        if first_key == "$feature_flags":
            return ast.Call(
                name="notEmpty",
                args=[_compact_feature_flags_map(feature_flags, restricted_keys, map_values=False)],
            )
        return None

    def _rewrite_to_json_string_on_events_json_subcolumn(self, node: ast.Call) -> ast.Expr | None:
        if not self.context.uses_new_events_schema() or node.name != "toJSONString" or len(node.args) != 1:
            return None

        property_access = self._lowered_property_operand(node.args[0])
        if property_access is None or len(property_access.keys) != 1:
            return None

        field_type = _blob_field_type_of(property_access)
        if field_type is None:
            return None

        property_name = str(property_access.keys[0])
        if self._is_virtual_feature_flag_property(field_type, property_name):
            if property_name in ("$feature_flags", "$active_feature_flags"):
                return self.visit_property_access(property_access)
            return None
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if source is None and _is_moved_events_property(field_type, property_name, self.context):
            # toJSONString of the extracted text would quote an object as a string, so extract the raw JSON instead.
            _record_property_usage(self.context, None)
            return ast.Call(
                name="nullIf",
                args=[
                    ast.Call(
                        name="JSONExtractRaw",
                        args=[_temporary_properties_document(field_type), ast.Constant(value=property_name)],
                    ),
                    _sentinel(""),
                ],
                type=ast.StringType(nullable=True),
            )
        if source is None or source.kind != "json_subcolumn":
            return None

        _record_property_usage(self.context, source.kind)
        return _json_property_json_text(field_type, property_name, source=source)

    def _optimize_json_has_on_events_json(self, node: ast.Call) -> ast.Expr | None:
        if not self.context.uses_new_events_schema() or node.name != "JSONHas":
            return None

        field_type = resolve_field_type(node.args[0])
        if not isinstance(field_type, ast.FieldType):
            return None
        table_type = _unwrap_to_table_type(field_type)
        if table_type is None or table_type.table.to_printed_clickhouse(self.context) not in (
            "events",
            DISTRIBUTED_EVENTS_JSON_TABLE,
        ):
            return None
        field = field_type.resolve_database_field(self.context)
        if not isinstance(field, DatabaseField) or field.name not in ("properties", "person_properties"):
            return None

        if len(node.args) < 2:
            return None

        first_key_arg = node.args[1]
        if not isinstance(first_key_arg, ast.Constant):
            # A key computed per row reads the serialized document, which the printer masks for restricted keys.
            return None
        if not isinstance(first_key_arg.value, str):
            return ast.Constant(value=False, type=ast.BooleanType(nullable=False))
        first_key = first_key_arg.value
        if first_key in restricted_property_keys_for_table_type(field_type.table_type, self.context):
            return ast.Constant(value=False, type=ast.BooleanType(nullable=False))
        if property_path_overlaps_restriction(first_key, field_type.table_type, self.context):
            # Read the masked document so nested and computed keys cannot inspect a restricted child.
            if not _is_moved_events_property(field_type, first_key, self.context):
                return None
            return ast.Call(
                start=node.start,
                end=node.end,
                type=node.type,
                name=node.name,
                args=[_temporary_properties_document(field_type), *[self.visit(arg) for arg in node.args[1:]]],
            )

        source = resolve_json_subcolumn_source(
            field_type, table_type.table.to_printed_clickhouse(self.context), field.name, first_key, self.context
        )
        # Every key on the JSON tables resolves to a declared or Dynamic subcolumn. Leaving the call on the blob
        # would serialize the whole document per row, so a missing source is a bug, not a fallback.
        assert source is not None

        if len(node.args) > 2:
            json_value = _json_property_text(field_type, first_key, source=source)
            return ast.Call(
                start=node.start,
                end=node.end,
                type=node.type,
                name=node.name,
                args=[
                    ast.Call(
                        name="ifNull",
                        args=[json_value, _sentinel("")],
                        type=ast.StringType(nullable=False),
                    ),
                    *[self.visit(arg) for arg in node.args[2:]],
                ],
                params=node.params,
                distinct=node.distinct,
                within_group=node.within_group,
                order_by=node.order_by,
                filter_expr=node.filter_expr,
            )

        return _json_property_presence_expr(field_type, first_key, source=source)

    def _native_json_null_test(self, operand: ast.Expr, *, present: bool) -> ast.Expr | None:
        """The NULL test of a native property read, as a test of its path, or None to test the value read.

        A property that reads as text qualifies. A typed property arrives here inside its cast, and the NULL test of a
        cast also depends on whether the value converts, so it qualifies only where the legacy table tests the key and
        not the converted value.
        """
        if not self.context.uses_new_events_schema():
            return None
        prop = self._native_property(operand)
        if prop is None:
            return self._typed_native_null_test_in_property_group(operand, present=present)
        _record_property_usage(self.context, prop.source.kind)
        return _json_property_presence_expr(prop.field_type, prop.key, source=prop.source, present=present)

    def _typed_native_null_test_in_property_group(self, operand: ast.Expr, *, present: bool) -> ast.Expr | None:
        """The NULL test of the native property inside the type cast `operand`, as a test of its stored path.

        None unless the legacy table keeps the property in a property group. Under OPTIMIZED the legacy table answers
        the NULL test of such a property with `has(map, key)`. That test is true for a stored value that the cast cannot
        convert, such as text in a Numeric property or a variant name in a Boolean flag property. The native table has
        no property-group maps, so it tests the stored path to return the same rows under the same modifiers.
        """
        if self.context.modifiers.propertyGroupsMode != PropertyGroupsMode.OPTIMIZED:
            return None
        if self._lowered_property_operand(operand) is not None:
            # A bare property read is text, and its NULL test already tests the stored value.
            return None
        single = self._single_key_property(operand, virtual_feature_flags=True)
        if single is None:
            return None
        field_type, key = single
        if self._is_virtual_feature_flag_property(field_type, key):
            flag = _single_feature_flag(field_type, [key], self.context)
            if flag is None or not self._legacy_table_reads_property_group(field_type, key):
                return None
            _record_property_usage(self.context, "json_subcolumn")
            flag_present = _feature_flag_present(*flag)
            return flag_present if present else _call("not", [flag_present])
        source = resolve_materialized_property_source(field_type, key, self.context)
        if (
            source is None
            or source.kind != "json_subcolumn"
            or not self._legacy_table_reads_property_group(field_type, key)
        ):
            return None
        _record_property_usage(self.context, source.kind)
        return _json_property_presence_expr(field_type, key, source=source, present=present)

    def _legacy_table_reads_property_group(self, field_type: ast.FieldType, key: str) -> bool:
        """Whether the legacy table keeps this property of the native events table in a property group that it reads.

        A materialized or dmat column on the legacy table does not count. The legacy table converts the value of such a
        column, so its NULL test differs from the property-group answer for that one key. The native table gives the
        property-group answer for every key of a group, and that key is a known difference between the tables.
        """
        if self.context.modifiers.materializationMode == MaterializationMode.DISABLED:
            # With materialization off the legacy table reads the JSON text and converts it, as the native cast does.
            return False
        # The native table has no property groups, so the lookup runs on a copy of the context that reads the legacy one.
        legacy_context = replace(self.context, use_new_events_schema=False)
        return resolve_property_group_source(field_type, key, legacy_context) is not None

    def _optimize_native_json_null_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        """`properties.x IS [NOT] NULL` on the native table."""
        if node.op not in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            return None
        operand = node.left
        null_side = node.right
        if not (isinstance(null_side, ast.Constant) and null_side.value is None):
            operand, null_side = node.right, node.left
        if not (isinstance(null_side, ast.Constant) and null_side.value is None):
            return None
        return self._native_json_null_test(operand, present=node.op == ast.CompareOperationOp.NotEq)

    def _boolean_constant_as_text(self, node: ast.CompareOperation) -> ast.CompareOperation:
        """`<text property> = true` on the JSON events table, with the constant as the text the property holds.

        ClickHouse cannot compare text with a boolean, so the query would fail. The legacy table compares the constant
        as 'true' or 'false' for the keys it keeps in a property-group map, and every later rewrite here already
        handles a text constant, so the constant becomes that text before any of them runs.
        """
        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            if (text := _boolean_constant_text(node.right)) and self._reads_json_text(node.left):
                return replace(node, right=text)
            if (text := _boolean_constant_text(node.left)) and self._reads_json_text(node.right):
                return replace(node, left=text)
        return node

    def _reads_json_text(self, expr: ast.Expr) -> bool:
        """Whether `expr` is a single-key property of the JSON events table that HogQL reads as text."""
        single = self._property_operand(expr)
        if single is None:
            return False
        field_type, property_name = single
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        property_type = ast.PropertyType(field_type=field_type, chain=[property_name])
        return (
            source is not None
            and source.kind == "json_subcolumn"
            # A Boolean or Numeric property definition converts the read, and ClickHouse compares that with a boolean.
            and isinstance(property_type.resolve_constant_type(self.context), ast.StringType)
        )

    def visit_compare_operation(self, node: ast.CompareOperation) -> ast.Expr:
        node = self._boolean_constant_as_text(node)
        if self._in_grouped_clause:
            return super().visit_compare_operation(node)

        # Try each skip-index comparison rewrite in order. Each one consumes the property operand and returns the
        # rewritten comparison, so once one matches we must NOT also substitute the value. (session_id is left to the
        # printer — it optimizes a real column, not a property.)
        optimized = (
            self._optimize_logs_body_compare(node)
            or self._optimize_property_group_compare(node)
            or self._optimize_active_feature_flags_compare(node)
            or self._optimize_active_feature_flags_ilike(node)
            or self._optimize_active_feature_flags_multisearch(node)
            or self._optimize_feature_flag_compare(node)
            or self._optimize_native_json_string_compare(node)
            or self._optimize_materialized_equals(node)
            or self._optimize_materialized_range(node)
            or self._optimize_materialized_ilike(node)
            or self._optimize_materialized_like(node)
            or self._optimize_materialized_in(node)
            or self._optimize_materialized_lower_in(node)
            or self._optimize_native_json_null_compare(node)
        )
        if optimized is not None:
            return optimized

        # Intentional gap: legacy rewrites skip `property = NULL` / `!= NULL`, so it falls through to super() and the
        # surviving PropertyAccess reads the scrubbed materialized column. An is-set check therefore treats both an empty
        # string and the literal text "null" as "not set", which over-matches a true "does this key exist in the blob"
        # test. Left this way deliberately — tightening it would change query results.
        prefilter = self._person_json_substring_prefilter(node)
        compared = super().visit_compare_operation(node)
        if prefilter is not None:
            return _call("and", [prefilter, compared])
        return compared

    # --- unbacked person JSON: a substring pre-check ahead of the JSON parse ---

    def _person_json_substring_prefilter(self, node: ast.CompareOperation) -> ast.Expr | None:
        """`multiSearchAny(properties, [values])` to run before `properties.x = 'v'` / `IN (...)` on the raw person blob.

        With no backing column the comparison parses JSON out of every person row's properties, which is CPU-bound on
        large teams. A constant substring search over the same column is several times cheaper and rejects most rows
        before the parse; the comparison still decides the row set. Only values that JSON text stores verbatim qualify,
        because an escaped quote, backslash, or non-ASCII character would not match as a substring.
        """
        if self._index_hint_depth > 0 or node.op not in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.In):
            return None
        access = self._lowered_property_operand(node.left)
        if access is None or len(access.keys) != 1:
            return None
        field_type = _blob_field_type_of(access)
        if field_type is None or field_type.name != "properties":
            return None
        table_type = _unwrap_to_table_type(field_type)
        if table_type is None or table_type.table.to_printed_clickhouse(self.context) != "person":
            return None
        key = str(access.keys[0])
        if key in restricted_property_keys_for_table_type(field_type.table_type, self.context):
            return None
        if resolve_materialized_property_source(field_type, key, self.context) is not None:
            return None
        values = self._extract_string_constants(node.right)
        if not values or len(values) > PERSON_JSON_PREFILTER_MAX_NEEDLES:
            return None
        if not all(is_json_verbatim(value) for value in values):
            return None
        return _call("multiSearchAny", [self.visit(access.expr), ast.Array(exprs=[_const(v) for v in values])])

    # --- logs body: keep a constant comparison eligible for the lower(body) ngram index ---

    def _optimize_logs_body_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        """`body = 'x'` on the logs table, plus an `indexHint` that ClickHouse can match to `idx_body_ngram3`.

        That skip index is built on `lower(body)`, so a comparison against the bare column reads every granule in the
        sort-key range. The original comparison stays and decides the row set, so the query is still case-sensitive.
        The hint is `lower(body) <op> lower(constant)`, which the original implies for `=`, `LIKE`, and `IN`, so it only
        lets ClickHouse skip granules that hold no match. Negations get no hint because the ngram index cannot prune
        them. Both `lower` calls run in ClickHouse: its `lower` is ASCII-only, and lowering the constant in Python would
        fold non-ASCII letters the column side does not, which could skip a granule that holds a match.
        """
        if self._index_hint_depth > 0 or node.op not in (
            ast.CompareOperationOp.Eq,
            ast.CompareOperationOp.Like,
            ast.CompareOperationOp.In,
        ):
            return None
        column = self._logs_body_column(node.left)
        other = node.right
        if column is None and node.op == ast.CompareOperationOp.Eq:
            # Equality is commutative, so `'x' = body` gets the same hint as `body = 'x'`.
            column = self._logs_body_column(node.right)
            other = node.left
        if column is None:
            return None

        if node.op == ast.CompareOperationOp.In:
            values = self._extract_string_constants(other)
            if not values or len(values) > LOGS_BODY_IN_HINT_MAX_VALUES:
                return None
            lowered_values = ast.Tuple(exprs=[_lower(_const(value)) for value in values])
            hint = ast.CompareOperation(op=node.op, left=_lower(column), right=lowered_values)
        else:
            constant = _string_pattern_constant(other)
            if constant is None:
                return None
            hint = ast.CompareOperation(op=node.op, left=_lower(column), right=_lower(_const(constant.value)))

        return _call("and", [super().visit_compare_operation(node), _call("indexHint", [hint])])

    def _logs_body_column(self, expr: ast.Expr) -> ast.Field | None:
        """The logs table's `body` column behind `body`, `message`, or `toString(...)` of either, or None."""
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        if isinstance(expr, ast.Call) and expr.name == "toString" and len(expr.args) == 1:
            expr = expr.args[0]
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        if not isinstance(expr, ast.Field) or not isinstance(expr.type, ast.FieldType):
            return None
        if not self._property_table_in_scope(expr.type):
            return None
        table_type = _unwrap_to_table_type(expr.type)
        # Match on the table's workload, not on `to_printed_clickhouse`. Printing a warehouse table registers its
        # credentials as query placeholders, so calling it here would shift every placeholder in the query.
        if table_type is None or table_type.table.workload != Workload.LOGS:
            return None
        field = expr.type.resolve_database_field(self.context)
        if not isinstance(field, DatabaseField) or field.name != "body":
            return None
        return cast(ast.Field, clone_expr(expr))

    # --- property operand detection ---

    def _materialized_string_property(
        self, expr: ast.Expr, *, allow_dynamic_json: bool = False
    ) -> _OptimizableProperty | None:
        """A single-key string property backed by an individually materialized column, or None.

        Unwraps a `toString(properties.x)` wrapper, requires a single key with string semantics, and requires a
        materialized column or JSON subcolumn (not a property group). The plain and `toString(...)` forms both resolve
        to the same lowered property.
        """
        single = self._single_key_property(expr)
        if single is None and isinstance(expr, ast.Call) and expr.name == "toString" and len(expr.args) == 1:
            # Only a direct lowered property read, not toString(toFloat(...)): the inner arg must itself be the property.
            single = self._single_key_property(expr.args[0])
        if single is None:
            return None
        field_type, property_name = single

        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if source is None or source.kind not in ("materialized_column", "dmat", "json_subcolumn"):
            return None

        is_dynamic_json_string_comparison = allow_dynamic_json and _is_dynamic_json_source(source)
        property_type = ast.PropertyType(field_type=field_type, chain=[property_name])
        if not isinstance(property_type.resolve_constant_type(self.context), ast.StringType):
            return None

        if not _is_string_column(source) and not is_dynamic_json_string_comparison:
            return None
        return _OptimizableProperty(
            field_type=field_type,
            key=property_name,
            source=source,
        )

    def _typed_property_to_compare_as_text(self, expr: ast.Expr, values: list[str]) -> _OptimizableProperty | None:
        """A Numeric, Boolean or DateTime JSON property compared to text it cannot be read as, read as text the way the
        legacy table compares it.

        A property definition keeps the type of the first value seen, so a Numeric key can still hold text that a
        Float64 read never matches, and a Boolean key can hold text that the Bool read turns into NULL. Comparing that
        NULL Bool to the text fails in ClickHouse ("Cannot parse a boolean"), or counts nothing inside an aggregate.
        """
        if self._is_boolean_conversion(expr) and not self._is_swapper_boolean_conversion(expr):
            return None
        single = self._single_key_property(expr)
        if single is None:
            return None
        field_type, property_name = single
        property_type = ast.PropertyType(field_type=field_type, chain=[property_name])
        semantic_type = runtime_type_from_constant_type(property_type.resolve_constant_type(self.context))
        if semantic_type.family == "datetime":
            # ClickHouse's best-effort parser accepts spellings a Python check would reject, so only a lone empty
            # string counts as unreadable. A list that also holds dates keeps its conversion, because '2024-04-06'
            # matches a stored '2024-04-06 00:00:00' only through it.
            if values != [""]:
                return None
        elif semantic_type.family not in ("float", "boolean"):
            return None
        elif all(convert_literal_to_runtime_type(value, semantic_type) is not None for value in values):
            return None
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if source is None or not _is_dynamic_json_source(source):
            return None
        return _OptimizableProperty(field_type=field_type, key=property_name, source=source)

    def _materialized_property_for_op(self, expr: ast.Expr) -> _OptimizableProperty | None:
        """A single-key materialized-column property (any resolved type), for IN comparisons that don't need a string."""
        single = self._single_key_property(expr)
        if single is None:
            return None
        field_type, property_name = single
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if (
            source is None
            or source.kind not in ("materialized_column", "dmat", "json_subcolumn")
            or not _is_string_column(source)
        ):
            return None
        return _OptimizableProperty(
            field_type=field_type,
            key=property_name,
            source=source,
        )

    def _active_feature_flags_operand(
        self, expr: ast.Expr, *, allow_to_string: bool = False
    ) -> tuple[ast.JsonSubcolumnAccess, list[str]] | None:
        unwrapped = expr.expr if isinstance(expr, ast.Alias) else expr
        if (
            allow_to_string
            and isinstance(unwrapped, ast.Call)
            and unwrapped.name == "toString"
            and len(unwrapped.args) == 1
        ):
            unwrapped = unwrapped.args[0]

        single = self._property_operand(unwrapped)
        if single is None:
            return None

        field_type, property_name = single
        if (
            property_name != "$active_feature_flags"
            or not self.context.uses_new_events_schema()
            or not _is_events_properties(field_type, self.context)
        ):
            return None
        restricted_properties = restricted_property_keys_for_table_type(field_type.table_type, self.context)
        if "$active_feature_flags" in restricted_properties or "$feature_flags" in restricted_properties:
            return None
        feature_flags = _feature_flags_map(field_type, self.context)
        if feature_flags is None:
            return None
        restricted_keys = _restricted_feature_flag_keys(field_type, self.context)
        return feature_flags, restricted_keys

    def _property_group_property(self, expr: ast.Expr) -> _OptimizableProperty | None:
        """A single-key property backed by a property group, only under OPTIMIZED mode."""
        if self.context.modifiers.propertyGroupsMode != PropertyGroupsMode.OPTIMIZED:
            return None
        single = self._single_key_property(expr)
        if single is None:
            return None
        field_type, property_name = single
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if source is None or source.kind != "property_group":
            return None
        return _OptimizableProperty(
            field_type=field_type,
            key=property_name,
            source=source,
        )

    @staticmethod
    def _is_ai_column(source: MaterializedPropertySource) -> bool:
        return source.kind == "materialized_column" and source.column in AI_BLOOM_FILTER_COLUMNS

    # --- property-group optimizers ---

    def _optimize_property_group_call(self, node: ast.Call) -> ast.Expr | None:
        if self.context.modifiers.propertyGroupsMode != PropertyGroupsMode.OPTIMIZED:
            return None

        if node.name in ("isNull", "isNotNull") and len(node.args) == 1:
            prop = self._property_group_property(node.args[0])
            if prop is None:
                return None
            has_expr = prop.group_has()
            return _call("not", [has_expr]) if node.name == "isNull" else has_expr

        if node.name == "JSONHas" and len(node.args) == 2 and isinstance(node.args[1], ast.Constant):
            # JSONHas(blob, key): the key is the literal second arg, and the first arg is the blob Field. Resolve the
            # property group for that key off the blob's FieldType.
            field_expr = node.args[0]
            field_type = resolve_field_type(field_expr)
            if not isinstance(field_type, ast.FieldType):
                return None
            key = str(node.args[1].value)
            # Key-existence is answered from the property group even when a materialized column also exists, so resolve
            # the group directly — the mat-column-first resolver would otherwise shadow it.
            source = resolve_property_group_source(field_type, key, self.context)
            if source is None or source.kind != "property_group":
                return None
            return _OptimizableProperty(
                field_type=field_type,
                key=key,
                source=source,
            ).group_has()

        return None

    def _optimize_property_group_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        if self.context.modifiers.propertyGroupsMode != PropertyGroupsMode.OPTIMIZED:
            return None

        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            return self._optimize_property_group_eq(node)
        if node.op == ast.CompareOperationOp.In:
            return self._optimize_property_group_in(node)
        return None

    def _optimize_property_group_eq(self, node: ast.CompareOperation) -> ast.Expr | None:
        prop: _OptimizableProperty | None = None
        constant_expr: ast.Constant | None = None
        if isinstance(node.right, ast.Constant):
            prop = self._property_group_property(node.left)
            constant_expr = node.right
        elif isinstance(node.left, ast.Constant):
            prop = self._property_group_property(node.right)
            constant_expr = node.left
        if prop is None or constant_expr is None:
            return None

        value = constant_expr.value
        if node.op == ast.CompareOperationOp.Eq:
            if value is None:
                # `= NULL` means the key is absent: not(has(map, key)). Avoids reading the values subcolumn.
                return _call("not", [prop.group_has()])
            if value is True:
                # Booleans are stored as the strings 'true'/'false' in the group map; compare against those so the
                # comparison stays index-eligible.
                return _call("equals", [prop.group_value(), _sentinel("true")])
            if value is False:
                return _call("equals", [prop.group_value(), _sentinel("false")])
            if isinstance(constant_expr.type, ast.StringType):
                eq = _call("equals", [prop.group_value(), _const(value)])
                if value == "":
                    # '' is also the map's default for an absent key, so also check the key is present.
                    return _call("and", [prop.group_has(), eq])
                return eq
            return None

        # NotEq
        if value is None:
            # `!= NULL` means the key is present: has(map, key). Uses the keys index, skips the values subcolumn.
            return prop.group_has()
        return None

    def _optimize_property_group_in(self, node: ast.CompareOperation) -> ast.Expr | None:
        # IN is not commutative; only the left operand can be the property.
        prop = self._property_group_property(node.left)
        if prop is None:
            return None

        if isinstance(node.right, ast.Constant):
            value = node.right.value
            if value is None:
                return None  # IN (NULL) is true if the key is absent OR the value is null — can't shortcut
            if value == "":
                return _call("and", [prop.group_has(), _call("equals", [prop.group_value(), _const("")])])
            if isinstance(node.right.type, ast.StringType):
                return _call("equals", [prop.group_value(), _const(value)])
            return None
        if isinstance(node.right, (ast.Tuple, ast.Array)):
            return self._optimize_group_in_with_values(node.right.exprs, prop)
        return None

    def _optimize_group_in_with_values(self, values: list[ast.Expr], prop: _OptimizableProperty) -> ast.Expr | None:
        # Bail on any non-string / empty / NULL value — those can't use the bare-column form.
        string_values: list[str] = []
        for v in values:
            if not isinstance(v, ast.Constant) or v.value == "" or v.value is None or not isinstance(v.value, str):
                return None
            string_values.append(v.value)
        if len(string_values) == 0:
            return _const(False)  # IN () is always false
        if len(string_values) == 1:
            return _call("equals", [prop.group_value(), _const(string_values[0])])
        # ClickHouse's transform_null_in setting makes `in(map[key], ...)` skip the keys index; the has() guard restores it.
        in_expr = _call("in", [prop.group_value(), ast.Tuple(exprs=[_const(v) for v in string_values])])
        return _call("and", [prop.group_has(), in_expr])

    # --- individually-materialized-column optimizers ---

    def _optimize_active_feature_flags_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            constant_expr: ast.Constant | None = None
            active_feature_flags: tuple[ast.JsonSubcolumnAccess, list[str]] | None = None
            if (value := self._active_feature_flags_operand(node.left)) is not None and isinstance(
                node.right, ast.Constant
            ):
                active_feature_flags, constant_expr = value, node.right
            elif (value := self._active_feature_flags_operand(node.right)) is not None and isinstance(
                node.left, ast.Constant
            ):
                active_feature_flags, constant_expr = value, node.left
            if constant_expr is None or active_feature_flags is None:
                return None

            feature_flags, restricted_keys = active_feature_flags
            if constant_expr.value is None:
                is_set = _active_feature_flags_present(feature_flags, restricted_keys)
                return is_set if node.op == ast.CompareOperationOp.NotEq else _call("not", [is_set])
            if not isinstance(constant_expr.value, str):
                return None
            map_key = constant_expr.value
            if map_key in restricted_keys:
                return _const(node.op == ast.CompareOperationOp.NotEq)
            stored = _stored_feature_flag(feature_flags, map_key)
            contains = _call("notIn", [stored, ast.Tuple(exprs=[_const(""), _const("false")])])
            return contains if node.op == ast.CompareOperationOp.Eq else _call("not", [contains])

        if node.op not in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn):
            return None
        values = self._extract_string_constants(node.right)
        if values is None:
            return None
        active = self._active_feature_flags_operand(node.left)
        if active is None:
            return None
        feature_flags, restricted_keys = active
        key_in_values = _call("in", [_lambda_string_arg("key"), ast.Tuple(exprs=[_const(v) for v in values])])
        contains_any = _active_feature_flag_exists(feature_flags, restricted_keys, key_in_values)
        return contains_any if node.op == ast.CompareOperationOp.In else _call("not", [contains_any])

    def _optimize_active_feature_flags_ilike(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.ILike, ast.CompareOperationOp.NotILike):
            return None
        pattern = _string_pattern_constant(node.right)
        if pattern is None:
            return None
        active = self._active_feature_flags_operand(node.left, allow_to_string=True)
        if active is None:
            return None
        feature_flags, restricted_keys = active
        key_matches = _call("ilike", [_lambda_string_arg("key"), _const(pattern.value)])
        contains = _active_feature_flag_exists(feature_flags, restricted_keys, key_matches)
        return contains if node.op == ast.CompareOperationOp.ILike else _call("not", [contains])

    def _optimize_active_feature_flags_multisearch(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.Gt, ast.CompareOperationOp.Eq):
            return None
        if not isinstance(node.right, ast.Constant) or node.right.value != 0:
            return None
        if not isinstance(node.left, ast.Call) or node.left.name != "multiSearchAnyCaseInsensitive":
            return None
        if len(node.left.args) != 2:
            return None

        values = self._extract_string_constants(node.left.args[1])
        if values is None:
            return None
        active = self._active_feature_flags_operand(node.left.args[0], allow_to_string=True)
        if active is None:
            return None
        feature_flags, restricted_keys = active
        key_search = _call(
            "multiSearchAnyCaseInsensitive",
            [_lambda_string_arg("key"), ast.Array(exprs=[_const(v) for v in values])],
        )
        contains = _active_feature_flag_exists(
            feature_flags, restricted_keys, _call("greater", [key_search, _const(0)])
        )
        return contains if node.op == ast.CompareOperationOp.Gt else _call("not", [contains])

    def _optimize_feature_flag_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        """A flag compared with text, as a test of the value the flags map stores for it, with no presence check.

        A missing flag stores '', which matches no text here. Outside a join constraint the printer turns the NULL that
        the value read gives a missing flag into false for `=` and true for `!=` and `NOT IN`, which is what the stored
        value gives. A join constraint keeps that NULL, so a comparison there keeps the value read.
        """
        if self._join_constraint_depth:
            return None
        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            operand, constant = node.left, _string_pattern_constant(node.right)
            if constant is None:
                operand, constant = node.right, _string_pattern_constant(node.left)
            values = [constant.value] if constant is not None else None
        # The printer leaves `IN` unwrapped, so a missing flag's NULL compares as false only under transform_null_in.
        elif node.op == ast.CompareOperationOp.NotIn or (
            node.op == ast.CompareOperationOp.In and self._transform_null_in
        ):
            operand, values = node.left, self._extract_string_constants(node.right)
        else:
            return None
        # A present flag can store '' too, and the value read never returns a sentinel.
        if not values or not all(values) or any(value in FEATURE_FLAG_VARIANT_SENTINELS for value in values):
            return None
        access = self._lowered_property_operand(operand)
        if access is None:
            return None
        field_type = _blob_field_type_of(access)
        assert field_type is not None
        flag = _single_feature_flag(field_type, access.keys, self.context)
        if flag is None:
            return None
        feature_flags, key = flag
        sentinels = {variant: sentinel for sentinel, variant in FEATURE_FLAG_VARIANT_SENTINELS.items()}
        stored_values = [*values, *(sentinels[value] for value in values if value in sentinels)]
        _record_property_usage(self.context, "json_subcolumn")
        op_name = "in" if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.In) else "notIn"
        return _call(
            op_name,
            [_stored_feature_flag(feature_flags, key), ast.Tuple(exprs=[_const(value) for value in stored_values])],
        )

    def _optimize_native_json_string_compare(self, node: ast.CompareOperation) -> ast.Expr | None:
        op_name = {
            ast.CompareOperationOp.Eq: "equals",
            ast.CompareOperationOp.NotEq: "notEquals",
            ast.CompareOperationOp.In: "in",
            ast.CompareOperationOp.NotIn: "notIn",
        }.get(node.op)
        if op_name is None:
            return None
        property_expr = node.left
        if node.op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            constant = _string_pattern_constant(node.right)
            if constant is None:
                property_expr = node.right
                constant = _string_pattern_constant(node.left)
            values = [constant.value] if constant is not None else None
        else:
            values = self._extract_string_constants(node.right)
        if not values:
            return None
        # A user-written `toBool(properties.x)` over a String property keeps its cast and is handled by
        # `_optimize_materialized_equals`. The swapper's Boolean cast over a Boolean-typed property is the one looked
        # through here, so that text the property cannot be read as compares as text.
        # A String property keeps its full read for '', because a declared String column stores '' the same as a
        # missing key. A typed property compares '' as text, because its typed read of it can only fail.
        prop = None
        if all(values) and not self._is_boolean_conversion(property_expr):
            prop = self._materialized_string_property(property_expr, allow_dynamic_json=True)
        prop = prop or self._typed_property_to_compare_as_text(property_expr, values)
        if prop is None or prop.source.kind != "json_subcolumn":
            return None

        declared_types = (
            EVENTS_PROPERTIES_JSON_SUBCOLUMNS
            if _is_events_properties(prop.field_type, self.context)
            else PERSON_PROPERTIES_JSON_SUBCOLUMNS
        )
        declared_type = declared_types.get(prop.key) if prop.source.json_column is None else None
        column = prop.bare_column()
        if declared_type not in _DECLARED_STRING_TYPES:
            # A bare Dynamic comparison converts the constant to each runtime type and can throw.
            column = ast.TypeCast(expr=column, type_name="Nullable(String)", type=ast.StringType(nullable=True))
        value: ast.Expr = (
            ast.Tuple(exprs=[_const(value) for value in values])
            if node.op in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn)
            else _const(values[0])
        )
        _record_property_usage(self.context, prop.source.kind)
        return _call(op_name, [column, value])

    def _optimize_materialized_equals(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            return None

        prop: _OptimizableProperty | None = None
        constant_expr: ast.Constant | None = None
        property_expr: ast.Expr | None = None
        if (p := self._materialized_string_property(node.left, allow_dynamic_json=True)) and (
            c := _string_pattern_constant(node.right)
        ):
            prop, constant_expr = p, c
            property_expr = node.left
        elif (p := self._materialized_string_property(node.right, allow_dynamic_json=True)) and (
            c := _string_pattern_constant(node.left)
        ):
            prop, constant_expr = p, c
            property_expr = node.right
        if prop is None or constant_expr is None:
            return None

        if (
            prop.source.kind == "json_subcolumn"
            and _is_dynamic_json_source(prop.source)
            and property_expr is not None
            and self._is_boolean_conversion(property_expr)
        ):
            column = _json_subcolumn_value_expr(
                prop.field_type,
                [prop.key],
                source=prop.source,
            )
            value = _const(constant_expr.value)
            if node.op == ast.CompareOperationOp.Eq:
                return _call("and", [_call("equals", [column, value]), prop.is_not_null()])
            return _call("ifNull", [_call("notEquals", [column, value]), _const(True)])

        if constant_expr.value in MAT_COL_NULL_SENTINELS:
            return None  # comparing against '' / 'null' itself: let the normal scrubbed read handle it
        if self._is_ai_column(prop.source):
            return None  # the printer handles the $ai columns
        if prop.source.kind == "json_subcolumn" and _is_dynamic_json_source(prop.source):
            return None

        column = prop.bare_column()
        value = _const(constant_expr.value)
        if node.op == ast.CompareOperationOp.Eq:
            eq = _call("equals", [column, value])
            if prop.source.is_nullable:
                return _call("and", [eq, prop.is_not_null()])
            return eq
        # NotEq
        neq = _call("notEquals", [column, value])
        if prop.source.is_nullable:
            return _call("ifNull", [neq, _const(True)])
        return neq

    def _optimize_materialized_range(self, node: ast.CompareOperation) -> ast.Expr | None:
        op_name = _RANGE_OP_TO_CH_NAME.get(node.op)
        if op_name is None:
            return None
        # the column is always the left operand here, so only that side is handled.
        prop = self._materialized_string_property(node.left)
        if prop is None:
            return self._optimize_typed_materialized_range(node, op_name)
        if not isinstance(node.right, ast.Constant) or node.right.value is None:
            _record_range_rewrite(self.context, "skipped")
            return None
        if self._is_ai_column(prop.source):
            _record_range_rewrite(self.context, "skipped")
            return None

        cmp = _call(op_name, [prop.bare_column(), _const(node.right.value)])
        if prop.source.is_nullable:
            _record_range_rewrite(self.context, "fired_if_null")
            return _call("and", [cmp, prop.is_not_null()])
        # Non-nullable: exclude the '' / 'null' sentinels inline so the bare comparison stays index-eligible.
        _record_range_rewrite(self.context, "fired_compare")
        clauses: list[ast.Expr] = [cmp]
        clauses.extend(_call("notEquals", [prop.bare_column(), _sentinel(s)]) for s in MAT_COL_NULL_SENTINELS)
        return _call("and", clauses)

    def _optimize_typed_materialized_range(self, node: ast.CompareOperation, op_name: str) -> ast.Expr | None:
        """Range over a property backed by a typed (non-string) materialized column: compare the bare column.

        A typed column stores the property in its real type (e.g. `Nullable(Float64)`, `Nullable(DateTime64)`), so when
        the property's semantic type matches the column and the value side is comparable, the comparison can read the
        bare column — no cast wrapper, no sentinel scrub — which keeps it eligible for the column's minmax index. A
        string value compared against a DateTime column is converted with `toDateTime64(value, 6, tz)` so the column
        side stays bare. Only nullable typed columns rewrite: a non-nullable typed column stores the ClickHouse type
        default for a missing property, and a bare comparison could not tell a real default from a missing value.
        """
        single = self._single_key_property(node.left)
        if single is None:
            return None
        field_type, property_name = single
        source = resolve_materialized_property_source(field_type, property_name, self.context)
        if source is None:
            return None  # no backing column — not a rewrite candidate, nothing to record
        if source.kind != "materialized_column" or _is_string_column(source):
            # The backing column stores the value as a string (string mat column, dmat, or property-group map), where a
            # bare range comparison would order lexicographically — unsafe, so the rewrite is skipped. This is the
            # common shape: numeric/datetime properties materialize to string columns unless a typed column was created.
            _record_range_rewrite(self.context, "skipped")
            return None

        physical = _column_constant_type(source)
        semantic = self._operand_semantic_type(node.left)
        if semantic is None or comparison_compatibility(semantic, physical) not in _OPTIMIZER_COMPATIBLE_COMPARISONS:
            _record_range_rewrite(self.context, "skipped")
            return None

        right_constant = node.right if isinstance(node.right, ast.Constant) else None
        if right_constant is not None and right_constant.value is None:
            _record_range_rewrite(self.context, "skipped")
            return None

        value_type = self._operand_semantic_type(node.right)
        converts_to_datetime = (
            right_constant is not None
            and value_type is not None
            and runtime_type_from_constant_type(physical).family == "datetime"
            and runtime_type_from_constant_type(value_type).family == "string"
        )
        if not converts_to_datetime and (
            value_type is None
            or comparison_compatibility(physical, value_type) not in _OPTIMIZER_COMPATIBLE_COMPARISONS
        ):
            _record_range_rewrite(self.context, "skipped")
            return None

        if not source.is_nullable:
            _record_range_rewrite(self.context, "skipped")
            return None

        right_expr = cast(ast.Expr, self.visit(node.right))
        if converts_to_datetime:
            right_expr = _call("toDateTime64", [right_expr, _const(6), ast.Constant(value=self._project_timezone())])

        column = _OptimizableProperty(field_type=field_type, key=property_name, source=source)
        cmp = _call(op_name, [column.bare_column(), right_expr])
        _record_range_rewrite(self.context, "fired_if_null")  # always nullable here, so the rewrite is null-guarded
        return _call("and", [cmp, column.is_not_null()])

    def _operand_semantic_type(self, expr: ast.Expr) -> ast.ConstantType | None:
        """The semantic type of a comparison operand: the property's registered type for a property read (read off the
        resolver's `PropertyType` binding, which survives the swapper's cast wrapper), or the expression's own resolved
        type. A bare lowered JSON read is semantically a string."""
        if isinstance(expr, ast.Alias):
            expr = expr.expr
        if isinstance(expr, ast.PropertyAccess):
            return expr.type if isinstance(expr.type, ast.ConstantType) else ast.StringType(nullable=True)
        expr_type = resolve_field_type(expr)
        if expr_type is None:
            return None
        try:
            return expr_type.resolve_constant_type(self.context)
        except Exception:
            return None

    def _project_timezone(self) -> str:
        if self.context.modifiers.convertToProjectTimezone is False:
            return "UTC"
        return self.context.database.get_timezone() if self.context.database else "UTC"

    @staticmethod
    def _is_boolean_conversion(expr: ast.Expr) -> bool:
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        return isinstance(expr, ast.Call) and expr.name.lower() == "tobool"

    @staticmethod
    def _is_swapper_boolean_conversion(expr: ast.Expr) -> bool:
        """True for the property swapper's own Boolean cast, `toBool(transform(toString(x), ['true', 'false'], [1, 0], NULL))`.

        A user-written `toBool(toString(properties.x))` unwraps to the same property but is the user's cast to keep.
        """
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        match expr:
            case ast.Call(
                name="toBool",
                args=[
                    ast.Call(
                        name="transform",
                        args=[
                            ast.Call(name="toString", args=[_]),
                            ast.Constant(value=["true", "false"]),
                            ast.Constant(value=[1, 0]),
                            ast.Constant(value=None),
                        ],
                    )
                ],
            ):
                return True
        return False

    def _optimize_materialized_ilike(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.ILike, ast.CompareOperationOp.NotILike):
            return None
        prop = self._materialized_string_property(node.left)
        pattern = _string_pattern_constant(node.right)
        if prop is None or pattern is None:
            return None

        is_ilike = node.op == ast.CompareOperationOp.ILike
        if prop.source.is_nullable:
            if is_ilike:
                if prop.source.has_ngram_lower_index:
                    # Match the ngram_lower index expression: like(lower(coalesce(col, '')), lower(pattern)).
                    indexed = _lower(_coalesce_empty(prop.bare_column()))
                    return _call("and", [_call("like", [indexed, _lower(_const(pattern.value))]), prop.is_not_null()])
                return _call("and", [_call("ilike", [prop.bare_column(), _const(pattern.value)]), prop.is_not_null()])
            return _call("ifNull", [_call("notILike", [prop.bare_column(), _const(pattern.value)]), _const(True)])

        # Non-nullable: bail if the pattern could match a stored sentinel.
        # Skipping this optional rewrite bounds planning work without rejecting the query.
        if len(cast(str, pattern.value)) > MAX_MATERIALIZED_LIKE_PATTERN_LENGTH:
            return None
        if any(ilike_matches(cast(str, pattern.value), s) for s in MAT_COL_NULL_SENTINELS):
            return None
        if is_ilike:
            if prop.source.has_ngram_lower_index:
                return _call("like", [_lower(prop.bare_column()), _lower(_const(pattern.value))])
            return _call("ilike", [prop.bare_column(), _const(pattern.value)])
        return _call("notILike", [prop.bare_column(), _const(pattern.value)])

    def _optimize_materialized_like(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.Like, ast.CompareOperationOp.NotLike):
            return None
        prop = self._materialized_string_property(node.left)
        pattern = _string_pattern_constant(node.right)
        if prop is None or pattern is None:
            return None

        is_like = node.op == ast.CompareOperationOp.Like
        if prop.source.is_nullable:
            if is_like:
                return _call("and", [_call("like", [prop.bare_column(), _const(pattern.value)]), prop.is_not_null()])
            return _call("ifNull", [_call("notLike", [prop.bare_column(), _const(pattern.value)]), _const(True)])

        if len(cast(str, pattern.value)) > MAX_MATERIALIZED_LIKE_PATTERN_LENGTH:
            return None
        if any(like_matches(cast(str, pattern.value), s) for s in MAT_COL_NULL_SENTINELS):
            return None
        if is_like:
            return _call("like", [prop.bare_column(), _const(pattern.value)])
        return _call("notLike", [prop.bare_column(), _const(pattern.value)])

    def _optimize_materialized_in(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn):
            return None
        prop = self._materialized_property_for_op(node.left)
        if prop is None or self._is_ai_column(prop.source):
            return None

        values = self._extract_string_constants(node.right)
        if not values:
            return None

        if prop.source.is_nullable:
            if node.op == ast.CompareOperationOp.In:
                # ClickHouse's transform_null_in makes in() hard to index; flip to has([...], col) (safe: NULL already excluded).
                array = ast.Array(exprs=[_const(v) for v in values])
                return _call("and", [_call("has", [array, prop.bare_column()]), prop.is_not_null()])
            tup = ast.Tuple(exprs=[_const(v) for v in values])
            return _call("ifNull", [_call("notIn", [prop.bare_column(), tup]), _const(True)])

        # non-nullable: bail if any value is a stored sentinel.
        if any(v in MAT_COL_NULL_SENTINELS for v in values):
            return None
        if node.op == ast.CompareOperationOp.In:
            array = ast.Array(exprs=[_const(v) for v in values])
            return _call("has", [array, prop.bare_column()])
        tup = ast.Tuple(exprs=[_const(v) for v in values])
        return _call("notIn", [prop.bare_column(), tup])

    def _optimize_materialized_lower_in(self, node: ast.CompareOperation) -> ast.Expr | None:
        if node.op not in (ast.CompareOperationOp.In, ast.CompareOperationOp.NotIn):
            return None
        # HogQL `lower` is case-insensitive on the Call name.
        if not (isinstance(node.left, ast.Call) and node.left.name.lower() == "lower" and len(node.left.args) == 1):
            return None
        prop = self._materialized_string_property(node.left.args[0])
        if prop is None or not (prop.source.has_bloom_filter_lower_index or prop.source.has_ngram_lower_index):
            return None
        if self._is_ai_column(prop.source):
            return None

        values = self._extract_lower_in_values(node.right)
        if not values:
            return None

        # Bail if a value could collide with a stored NULL sentinel.
        null_sentinels = ("",) if prop.source.is_nullable else MAT_COL_NULL_SENTINELS
        if any(v in null_sentinels for v in values):
            return None

        if prop.source.is_nullable:
            indexed: ast.Expr = _lower(_coalesce_empty(prop.bare_column()))
        else:
            indexed = _lower(prop.bare_column())

        if node.op == ast.CompareOperationOp.In:
            return _call("has", [ast.Array(exprs=[_const(v) for v in values]), indexed])
        return _call("notIn", [indexed, ast.Tuple(exprs=[_const(v) for v in values])])

    @staticmethod
    def _extract_string_constants(node: ast.Expr) -> list[str] | None:
        """A list of string values from an IN right-hand side (single constant or tuple/array of constants)."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, (ast.Tuple, ast.Array)):
            values: list[str] = []
            for value in node.exprs:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    values.append(value.value)
                else:
                    return None
            return values or None
        return None

    @staticmethod
    def _extract_lower_in_values(node: ast.Expr) -> list[str] | None:
        """Like _extract_string_constants but also accepts a constant list (from a `{placeholder}`)."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.Constant) and isinstance(node.value, (list, tuple)):
            if not all(isinstance(value, str) for value in node.value):
                return None
            return list(node.value) or None
        if isinstance(node, (ast.Tuple, ast.Array)):
            values: list[str] = []
            for value in node.exprs:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    values.append(value.value)
                else:
                    return None
            return values or None
        return None


def clickhouse_property_resolution(
    node: _T_AST, context: HogQLContext, settings: HogQLGlobalSettings | None = None
) -> _T_AST:
    """Rewrite every backed lowered `PropertyAccess` (and comparison over it) to read its backing column.

    ClickHouse only. Expects a resolved, swapped, lowered AST, and runs right after `lower_property_access` in the
    ClickHouse print pipeline (see `prepare_ast_for_printing`). `settings` are the ones the printed query runs with,
    or None when the caller runs the SQL with settings of its own, as batch exports do with a filter clause.
    """
    # Batch exports pass a `HogQLQuerySettings` subclass, which has no field for this setting.
    transform_null_in = isinstance(settings, HogQLGlobalSettings) and bool(settings.transform_null_in)
    return cast(_T_AST, ClickHousePropertyResolver(context, transform_null_in=transform_null_in).visit(node))
