"""The legacy custom events schema: an events model export that selects its fields with a limited HogQL query.

The API checks the query and stores it as a schema of ClickHouse expressions. Runs recompile the
stored query when they read the native events table. New exports use the HogQL model in
`hogql_source` instead. This module must stay importable by both the API layer and the Temporal
worker, so it should not import from `products.batch_exports.backend.temporal` or any DRF code.
"""

import typing

from posthog.schema import HogQLQueryModifiers, MaterializationMode, PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.schema.util.where_clause_extractor import contains_subquery
from posthog.hogql.errors import ExposedHogQLError, QueryError
from posthog.hogql.escape_sql import escape_clickhouse_identifier
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.property_metadata import get_restricted_query_properties
from posthog.hogql.resolver import resolve_types
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor, clone_expr

from posthog.clickhouse.events_json import UNPARSEABLE_PROPERTIES_KEY

from products.batch_exports.backend.events_table import batch_exports_read_new_events_table
from products.batch_exports.backend.facade.contracts import UnsupportedHogQLQueryError
from products.batch_exports.backend.facade.enums import EXPORTABLE_EVENTS_MODEL_FIELDS

if typing.TYPE_CHECKING:
    from posthog.models import User

    from products.batch_exports.backend.service import BatchExportField, BatchExportSchema, StoredRestrictedProperty


class SerializedExportProperties(CloningVisitor):
    """Rebind event fields while preserving property access restrictions."""

    def __init__(self, table_alias: str, context: HogQLContext) -> None:
        super().__init__()
        self.table_alias = table_alias

        from products.access_control.backend.facade.api import (  # noqa: PLC0415 — keeps Django access-control imports off the batch worker import path
            split_restricted_property_names,
        )

        restrictions = context.restricted_properties or set()
        restricted_names = split_restricted_property_names(restrictions)
        self.event_restrictions = set(restricted_names.event)
        self.person_restrictions = set(restricted_names.person)
        if restrictions and context.uses_new_events_schema():
            self.event_restrictions.add(UNPARSEABLE_PROPERTIES_KEY)
            self.person_restrictions.add(UNPARSEABLE_PROPERTIES_KEY)

    def visit_field(self, node: ast.Field) -> ast.Expr:
        node = super().visit_field(node)
        if node.chain[0] == self.table_alias:
            node.chain[0] = "events"
        index = 1 if node.chain[0] == "events" else 0
        if len(node.chain) <= index:
            return node
        if node.chain[index : index + 2] == ["person", "properties"]:
            # `poe.properties` is the events table's own copy of the person properties.
            node.chain[index : index + 2] = ["poe", "properties"]
        if node.chain[index : index + 2] == ["poe", "properties"]:
            restrictions, property_chain = self.person_restrictions, node.chain[index + 2 :]
        elif str(node.chain[index]) == "properties":
            restrictions, property_chain = self.event_restrictions, node.chain[index + 1 :]
        else:
            return node
        if restrictions:
            property_path = ".".join(str(part) for part in property_chain)
            if not property_path:
                raise QueryError("Batch export queries cannot select a restricted properties object")
            if any(
                property_path == key or property_path.startswith(key + ".") or key.startswith(property_path + ".")
                for key in restrictions
            ):
                return ast.Constant(value=None)
        return node


def prepare_serialized_export_query(
    query: ast.SelectQuery, context: HogQLContext, *, for_native_table: bool = False
) -> ast.SelectQuery:
    """Resolve a HogQL query the way the export SQL reads it.

    With `for_native_table`, the fields read the typed columns of the native events table, which only the native
    export query provides. Otherwise they read the String `properties` of the legacy tables.

    The query is resolved against the `events` table itself, not against a subquery shaped like the export SQL.
    HogQL converts a property to its defined type (for example, a cast to a number for a property defined as
    numeric) only when the property is read from the events table, so this keeps those conversions in the fields.

    The stored fields of a schema are compiled for the legacy tables, because runs that read `events`,
    `events_recent` or `distributed_events_recent` use them as stored, even for a team on the new schema. Only runs
    on the native table recompile them with `for_native_table`.

    TODO: `for_native_table` is temporary. Once `events_json_recent` serves the recent export paths, every run of a
    team on the new schema reads a native table, so the caller can set the target on the context
    (`use_new_events_schema`) and this argument can go. Fields compiled for the legacy tables stay only while some
    team can still read them.
    """
    assert query.select_from is not None
    query = SerializedExportProperties(query.select_from.alias or "events", context).visit(query)
    assert query.select_from is not None
    # The export SQL names its source `events`, so a user alias must not reach the printed fields.
    query.select_from.alias = None
    context.use_new_events_schema = for_native_table
    return typing.cast(ast.SelectQuery, prepare_ast_for_printing(query, context=context, dialect="clickhouse"))


def serialize_batch_export_query(
    query: ast.SelectQuery,
    context: HogQLContext,
    *,
    for_native_table: bool = False,
    stored_aliases: list[str] | None = None,
) -> "BatchExportSchema":
    """Compile a HogQL query into stable ClickHouse expressions and aliases.

    With `stored_aliases`, the fields keep those aliases, one for each select item, and no alias comes from the query.
    A recompile needs this: the stored query text has no alias for an item that had a hidden alias, such as the
    `toTimeZone` that HogQL wraps around `timestamp`, and an alias built from such an expression fails, because the
    expression contains query parameters.
    """
    if stored_aliases is not None and len(stored_aliases) != len(query.select):
        raise ValueError(f"Expected {len(query.select)} stored aliases, got {len(stored_aliases)}")
    if for_native_table or context.uses_new_events_schema():
        hogql = print_prepared_ast(query, context=context, dialect="hogql")
        query = prepare_serialized_export_query(
            typing.cast(ast.SelectQuery, parse_select(hogql)), context, for_native_table=for_native_table
        )
        stack = [query]
    else:
        print_prepared_ast(query, context=context, dialect="clickhouse")
        context = HogQLContext(
            team_id=context.team_id,
            enable_select_queries=True,
            limit_top_select=False,
            use_new_events_schema=False,
            # The printer, not prepare, drops restricted keys from a selected properties object or container.
            restricted_properties=context.restricted_properties,
        )
        stack = []
        hogql = print_prepared_ast(query, context=context, dialect="hogql")
    fields: list[BatchExportField] = []
    for index, field in enumerate(query.select):
        expression = print_prepared_ast(
            field.expr if isinstance(field, ast.Alias) else field, context=context, dialect="clickhouse", stack=stack
        )
        if stored_aliases is not None:
            alias = stored_aliases[index]
        elif isinstance(field, ast.Alias):
            alias = escape_clickhouse_identifier(field.alias)
        else:
            # String constants get parameterized by the ClickHouse printer (e.g., 'hello' becomes
            # %(hogql_val_0)s), which escape_clickhouse_identifier rejects. Use the raw value instead.
            alias = escape_clickhouse_identifier(
                field.value if isinstance(field, ast.Constant) and isinstance(field.value, str) else expression
            )
        fields.append({"expression": expression, "alias": alias})
    return {"fields": fields, "values": context.values, "hogql_query": hogql}


def _to_stored_restricted_properties(restrictions: set[RestrictedProperty]) -> list["StoredRestrictedProperty"]:
    return [
        {
            "name": restriction.name,
            "property_type": int(restriction.property_type),
            "group_type_index": restriction.group_type_index,
        }
        for restriction in sorted(
            restrictions,
            key=lambda r: (r.property_type, -1 if r.group_type_index is None else r.group_type_index, r.name),
        )
    ]


def _from_stored_restricted_properties(stored: list["StoredRestrictedProperty"]) -> set[RestrictedProperty]:
    return {
        RestrictedProperty(
            name=restriction["name"],
            property_type=restriction["property_type"],
            group_type_index=restriction["group_type_index"],
        )
        for restriction in stored
    }


def _query_property_restrictions(team_id: int, user: "User | None") -> set[RestrictedProperty]:
    # The Temporal worker imports this module before it initializes Django.
    if user is None:
        from products.access_control.backend.facade.api import (  # noqa: PLC0415
            get_restricted_properties_with_group_type_index_for_team,
        )

        return get_restricted_properties_with_group_type_index_for_team(user=None, team_id=team_id)

    restrictions = get_restricted_query_properties(team_id=team_id, user=user)
    if restrictions is None:
        raise UnsupportedHogQLQueryError("Unsupported HogQL query")
    return restrictions


def recompile_stored_schema(
    team_id: int, schema: "BatchExportSchema", hogql_query: str
) -> tuple[list["BatchExportField"], dict[str, typing.Any]]:
    """Recompile the stored query of a schema for the native events table, keeping the stored aliases.

    `hogql_query` can name properties that the stored fields replaced with NULL because the user who saved the schema
    could not read them. We pass those restrictions back in, along with the team's current default rules, so the
    recompiled fields hide the same properties.

    A schema saved without restrictions leaves them unset, so the printer loads the team's default rules and masks
    them. Passing the defaults in would also make `SerializedExportProperties` reject a selected properties object,
    which the user never had to avoid at save time.

    Returns the fields and the query values a run sends with them.
    """
    from products.access_control.backend.facade.api import (  # noqa: PLC0415 — keeps Django access-control imports off the batch worker import path
        get_restricted_properties_with_group_type_index_for_team,
    )

    stored_restrictions = _from_stored_restricted_properties(schema.get("restricted_properties", []))
    restricted_properties = (
        stored_restrictions | get_restricted_properties_with_group_type_index_for_team(user=None, team_id=team_id)
        if stored_restrictions
        else None
    )
    context = HogQLContext(
        team_id=team_id,
        enable_select_queries=True,
        limit_top_select=False,
        use_new_events_schema=True,
        restricted_properties=restricted_properties,
        modifiers=HogQLQueryModifiers(
            materializationMode=MaterializationMode.DISABLED,
            personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
        ),
    )
    try:
        compiled = serialize_batch_export_query(
            typing.cast(ast.SelectQuery, parse_select(hogql_query)),
            context,
            for_native_table=True,
            stored_aliases=[field["alias"] for field in schema["fields"]],
        )
    except ExposedHogQLError as e:
        # The stored query passed the checks of the legacy tables when it was saved, but the native table can reject
        # it, for example when it selects the whole `properties` object and some properties are restricted.
        raise UnsupportedHogQLQueryError(
            f"This export's query can't read the new events table: {e}. Change the query and save the export again."
        )
    return compiled["fields"], compiled["values"]


def parse_events_hogql_query(
    hogql_query: str, team_id: int, user: "User | None"
) -> ast.SelectQuery | ast.SelectSetQuery:
    """Parse a HogQL SelectQuery from a string query."""
    return _parse_events_hogql_query(hogql_query, team_id, user)


def _parse_events_hogql_query(
    hogql_query: str, team_id: int, user: "User | None", *, restrictions: set[RestrictedProperty] | None = None
) -> ast.SelectQuery | ast.SelectSetQuery:
    try:
        parsed_query = parse_select(hogql_query)
    except Exception:
        raise UnsupportedHogQLQueryError("Failed to parse query")

    try:
        context = HogQLContext(
            team_id=team_id,
            user=user,
            enable_select_queries=True,
            restricted_properties=restrictions
            if restrictions is not None
            else _query_property_restrictions(team_id, user),
            # An export that opted in recompiles the stored query for events_json when it runs
            # (recompile_stored_schema), so its opt-in does not apply when the schema is saved.
            use_new_events_schema=batch_exports_read_new_events_table(team_id),
            modifiers=HogQLQueryModifiers(
                # A materialized column would replace `properties` in the prepared query, and the field check below
                # only accepts the columns an export reads. The native events table has no materialized columns.
                materializationMode=MaterializationMode.DISABLED,
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
        )
        use_native_schema = context.uses_new_events_schema()
        prepared_select_query = typing.cast(
            ast.SelectQuery,
            prepare_ast_for_printing(
                parsed_query, context=context, dialect="hogql" if use_native_schema else "clickhouse"
            ),
        )
        if use_native_schema:
            resolve_types(clone_expr(parsed_query, clear_types=True), context=context, dialect="clickhouse")
    except ExposedHogQLError as e:
        raise UnsupportedHogQLQueryError(f"Invalid HogQL query: {e}")

    return prepared_select_query


class _DatabaseFieldFinder(TraversingVisitor):
    """Walk an AST subtree and collect the names of the database fields it reads."""

    def __init__(self, context: HogQLContext):
        super().__init__()
        self.context = context
        self.names: set[str] = set()

    def visit_field(self, node: ast.Field):
        resolve = getattr(node.type, "resolve_database_field", None)
        if resolve is not None:
            database_field = resolve(self.context)
            name = getattr(database_field, "name", None)
            if name is not None:
                self.names.add(name)
        super().visit_field(node)


def _check_events_hogql_query(
    team_id: int, user: "User | None", hogql_query: str, restrictions: set[RestrictedProperty]
) -> ast.SelectQuery:
    """Validate a HogQL query being used for events batch exports.

    This function checks that a query is supported by batch exports:
    1. UNION ALL is not supported.
    2. Any JOINs are not supported.
    3. Query must SELECT FROM events, and only from events.
    4. Subqueries in SELECT expressions are not supported.
    5. Query must select only from those fields we expose from the events table.
    """
    parsed = _parse_events_hogql_query(hogql_query, team_id=team_id, user=user, restrictions=restrictions)

    if isinstance(parsed, ast.SelectSetQuery):
        raise UnsupportedHogQLQueryError("UNIONs are not supported")

    parsed = typing.cast(ast.SelectQuery, parsed)

    if parsed.select_from is None:
        raise UnsupportedHogQLQueryError("Query must SELECT FROM events")

    if parsed.ctes:
        raise UnsupportedHogQLQueryError("CTEs are not supported")

    if isinstance(parsed.select_from.table, (ast.SelectQuery, ast.SelectSetQuery)):
        raise UnsupportedHogQLQueryError("Subqueries are not supported")

    # Not sure how to make mypy understand this works, hence the ignore comment.
    # And if it doesn't, it's still okay as it could mean an unsupported query.
    # We would come back with the example to properly type this.
    if parsed.select_from.table.chain != ["events"]:  # type: ignore
        raise UnsupportedHogQLQueryError("Query must only SELECT FROM events")

    if parsed.select_from.next_join is not None:
        raise UnsupportedHogQLQueryError("JOINs are not supported")

    if any(contains_subquery(field) for field in parsed.select):
        raise UnsupportedHogQLQueryError("Subqueries in SELECT expressions are not supported")

    # Check that the query only selects from those fields we expose from the events table.
    field_finder = _DatabaseFieldFinder(HogQLContext(team_id=team_id, enable_select_queries=True))
    for field in parsed.select:
        field_finder.visit(field)

    unsupported = sorted(field_finder.names - EXPORTABLE_EVENTS_MODEL_FIELDS)
    if unsupported:
        raise UnsupportedHogQLQueryError(
            f"Batch exports cannot read these fields: {', '.join(unsupported)}. "
            f"Supported fields are: {', '.join(sorted(EXPORTABLE_EVENTS_MODEL_FIELDS))}."
        )

    return parsed


def serialize_events_query_schema(
    team_id: int, user: "User | None", hogql_query: ast.SelectQuery
) -> "BatchExportSchema":
    """Return a batch export schema from a HogQL query ast."""
    return _serialize_events_query_schema(team_id, user, hogql_query, _query_property_restrictions(team_id, user))


def _serialize_events_query_schema(
    team_id: int,
    user: "User | None",
    hogql_query: ast.SelectQuery,
    restrictions: set[RestrictedProperty],
) -> "BatchExportSchema":
    context = HogQLContext(
        team_id=team_id,
        user=user,
        enable_select_queries=True,
        limit_top_select=False,
        restricted_properties=restrictions,
        use_new_events_schema=batch_exports_read_new_events_table(team_id),
        modifiers=HogQLQueryModifiers(
            materializationMode=MaterializationMode.DISABLED,
            personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
        ),
    )
    try:
        schema = serialize_batch_export_query(hogql_query, context)
    except ExposedHogQLError:
        raise UnsupportedHogQLQueryError("Unsupported HogQL query")
    schema["restricted_properties"] = _to_stored_restricted_properties(restrictions)
    return schema


def build_events_query_schema(team_id: int, user: "User | None", hogql_query: str) -> "BatchExportSchema":
    """Check a legacy events model query, and return the schema an export stores for it."""
    restrictions = _query_property_restrictions(team_id, user)
    parsed = _check_events_hogql_query(team_id, user, hogql_query, restrictions)
    return _serialize_events_query_schema(team_id, user, parsed, restrictions)
