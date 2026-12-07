"""Ignore the minmax skip indexes that a query with a bot classification filter cannot use.

The legacy events table has a minmax skip index on most materialized property columns. When ClickHouse plans a read,
it builds a condition for each skip index from the whole filter of the read, also for an index on a column that the
filter never names. ``$virt_is_bot``, ``$virt_traffic_type`` and the related fields and functions expand to an
expression that carries the whole bot list as constants. With such a filter, those conditions cost more than the read
itself on a small project.

An index on a column can skip data only for a filter that reads the column. So this pass names, in
``ignore_data_skipping_indices``, the minmax index of every materialized column that the query never reads. ClickHouse
selects the same parts and granules as before, and returns the same rows.

The setting applies to the whole query, so a column keeps its index when any part of the query reads it. The list of
names makes the query text longer, which has a cost of its own, so the pass sets it only when a WHERE or PREWHERE in
the query holds a classification. A classification is a filter that calls ``multiMatchAnyIndex``: every expansion in
``posthog/hogql/functions/traffic_type.py`` matches the user agent against the built-in patterns with it. ClickHouse
accepts the name of an index that the table no longer has, so a stale list of columns cannot fail a query.
"""

from posthog.hogql import ast
from posthog.hogql.constants import HogQLQuerySettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.visitor import TraversingVisitor


class _ClassificationFilterFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False
        self._inside_filter = False

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        super().visit_select_query(node)
        outer, self._inside_filter = self._inside_filter, True
        self.visit(node.where)
        self.visit(node.prewhere)
        self._inside_filter = outer

    def visit_call(self, node: ast.Call) -> None:
        if self._inside_filter and node.name == "multiMatchAnyIndex":
            self.found = True
        super().visit_call(node)


class _ColumnsRead(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()

    def visit_field(self, node: ast.Field) -> None:
        self.names.add(str(node.chain[-1]))


def ignore_unread_column_skip_indexes(
    node: ast.AST, context: HogQLContext, settings: HogQLQuerySettings | None
) -> None:
    """Set `ignore_data_skipping_indices` on `settings` when the query filters on a bot classification.

    Runs after property resolution, when a read of a materialized property is a field named after its column. Does
    nothing unless the `ignoreUnreadColumnSkipIndexes` modifier is set.
    """
    if settings is None or not context.modifiers.ignoreUnreadColumnSkipIndexes:
        return
    # The native events table has no materialized columns, so the registry describes a table the query does not read.
    if context.property_metadata is None or context.uses_new_events_schema():
        return
    finder = _ClassificationFilterFinder()
    finder.visit(node)
    if not finder.found:
        return

    columns_read = _ColumnsRead()
    columns_read.visit(node)
    unread = sorted(
        f"minmax_{column.name}"
        for column in context.property_metadata.materialized_columns().get("events", {}).values()
        if column.has_minmax_index and column.name not in columns_read.names
    )
    if unread:
        settings.ignore_data_skipping_indices = unread
