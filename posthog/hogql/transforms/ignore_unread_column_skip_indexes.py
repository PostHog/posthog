"""Ignore the minmax skip indexes that a query with a bot classification filter cannot use.

The legacy events table has a minmax skip index on most materialized property columns. When ClickHouse plans a read,
it builds a condition for each skip index from the whole filter of the read, also for an index on a column that the
filter never names. ``$virt_is_bot``, ``$virt_traffic_type`` and the related fields and functions expand to an
expression that carries the whole bot list as constants. With such a filter, those conditions cost more than the read
itself on a small project.

An index on a column can skip data only for a filter that reads the column. So this pass names, in the ClickHouse
setting ``ignore_data_skipping_indices``, the minmax index of every materialized column that the query never reads.
ClickHouse selects the same parts and granules as before, and returns the same rows.

The names come from the registry of materialized columns, which holds the property names of every project. So the
setting goes to ``HogQLContext.execution_only_settings``, which the query executor sends to ClickHouse with the query.
It is never printed into the SQL, because the API returns the SQL to the caller.

The setting applies to the whole query, so a column keeps its index when any part of the query reads it. The list of
names has a cost of its own, so the pass sets it only when a WHERE or PREWHERE in the query holds a classification. A
classification is a filter that calls ``multiMatchAnyIndex``: every expansion in
``posthog/hogql/functions/traffic_type.py`` matches the user agent against the built-in patterns with it. ClickHouse
accepts the name of an index that the table no longer has, so a stale list of columns cannot fail a query.
"""

import re

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.visitor import TraversingVisitor

_SETTING = "ignore_data_skipping_indices"
# ClickHouse reads these names without quotes. A column with any other character keeps its index.
_UNQUOTED_NAME = re.compile(r"^[A-Za-z0-9_$]+$")


class _QueryReads(TraversingVisitor):
    """The filters of every SELECT in the query, the names of the columns it reads, and whether it reads events."""

    def __init__(self) -> None:
        super().__init__()
        self.filters: list[ast.Expr] = []
        self.column_names: set[str] = set()
        self.reads_events = False

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        table_type = node.type
        while isinstance(table_type, (ast.TableAliasType, ast.ColumnAliasedTableType)):
            table_type = table_type.table_type
        if isinstance(table_type, ast.TableType) and isinstance(table_type.table, EventsTable):
            self.reads_events = True
        super().visit_join_expr(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.filters.extend(clause for clause in (node.where, node.prewhere) if clause is not None)
        super().visit_select_query(node)

    def visit_field(self, node: ast.Field) -> None:
        self.column_names.add(str(node.chain[-1]))


class _ClassificationFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_call(self, node: ast.Call) -> None:
        if node.name == "multiMatchAnyIndex":
            self.found = True
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # The filters of a nested SELECT are in the list of their own.
        pass


def ignore_unread_column_skip_indexes(node: ast.AST, context: HogQLContext) -> None:
    """Set `ignore_data_skipping_indices` for execution when the query filters on a bot classification.

    Runs after property resolution, when a read of a materialized property is a field named after its column. Does
    nothing unless the `ignoreUnreadColumnSkipIndexes` modifier is set.
    """
    if not context.modifiers.ignoreUnreadColumnSkipIndexes:
        return
    # A copy of a context shares its settings with the original, and each can compile another query. So the settings
    # of this context are replaced, never changed in place, and a value from an earlier query is dropped first.
    settings = {key: value for key, value in context.execution_only_settings.items() if key != _SETTING}
    unread = _unread_column_indexes(node, context)
    if unread:
        settings[_SETTING] = ", ".join(unread)
    context.execution_only_settings = settings


def _unread_column_indexes(node: ast.AST, context: HogQLContext) -> list[str]:
    # The native events table has no materialized columns, so the registry describes a table the query does not read.
    if context.property_metadata is None or context.uses_new_events_schema():
        return []

    reads = _QueryReads()
    reads.visit(node)
    # The registry is loaded on its first use, so a query that reads no events must not ask for it.
    if not reads.reads_events:
        return []
    finder = _ClassificationFinder()
    for clause in reads.filters:
        finder.visit(clause)
    if not finder.found:
        return []

    return sorted(
        f"minmax_{column.name}"
        for column in context.property_metadata.materialized_columns().get("events", {}).values()
        if column.has_minmax_index and column.name not in reads.column_names and _UNQUOTED_NAME.match(column.name)
    )
