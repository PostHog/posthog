"""Keep a bot classification filter out of PREWHERE on an events read.

``$virt_is_bot``, ``$virt_traffic_type`` and the related fields and functions expand to an expression that carries the
whole bot list as constants. ClickHouse moves the WHERE of a MergeTree read to PREWHERE, and it prepares a PREWHERE
expression again for every part it reads. For an expression this large that preparation costs more than the read
itself on a small project, and it grows with the number of parts in the date range.

ClickHouse moves nothing when the query has a PREWHERE of its own. So this transform writes the other filters of the
read as an explicit PREWHERE and leaves the classification in WHERE. A row has to pass both, as before, so the result
does not change. Only the place where the classification is evaluated does.

ClickHouse orders the conditions it moves itself by the size of the columns they read. It evaluates a written PREWHERE
in the written order, and reads the columns of each condition only where the conditions before it kept rows. So the
moved filters are ordered here: first those that read only plain columns, then those on a property with a backing
column, then those that read a whole properties column. Within a group they keep their written order.

A filter stays in WHERE when it is a classification, when it reads anything but a column of the events table that the
query reads from (a joined table, a SELECT alias, a lambda argument), when it holds a subquery, or when it calls
``arrayJoin``. A classification is a filter that calls ``multiMatchAnyIndex``: every expansion in
``posthog/hogql/functions/traffic_type.py`` matches the user agent against the built-in patterns with it.

A read keeps its WHERE as written when it has a PREWHERE already, when its first table is not the events table, when
it reads the table with FINAL or has an ARRAY JOIN, when no filter can move, or when a function such as
``rowNumberInBlock()`` can run in its WHERE or SELECT, because that function numbers the rows that reach it.

The cost of the change is in a read that keeps only bots. ClickHouse reads the columns the rest of the query needs for
the rows that pass PREWHERE. With the classification in WHERE, those are all the rows the other filters keep, not only
the bots among them.
"""

from posthog.hogql import ast
from posthog.hogql.base import _T_AST
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.util.where_clause_extractor import is_nondeterministic_function, top_level_conjuncts
from posthog.hogql.visitor import TraversingVisitor

_PLAIN_COLUMNS, _BACKED_PROPERTY, _WHOLE_PROPERTIES_COLUMN = range(3)


class _FilterReads(TraversingVisitor):
    """What one filter reads and calls."""

    def __init__(self, context: HogQLContext) -> None:
        super().__init__()
        self.context = context
        self.fields: list[ast.Field] = []
        self.cost = _PLAIN_COLUMNS
        self.is_classification = False
        self.has_subquery = False
        self.calls_array_join = False
        self.is_order_sensitive = False

    def visit_field(self, node: ast.Field) -> None:
        self.fields.append(node)

    def visit_property_access(self, node: ast.PropertyAccess) -> None:
        # Deferred: clickhouse_property_resolution imports the printer package, which imports this module.
        from posthog.hogql.transforms.clickhouse_property_resolution import (  # noqa: PLC0415
            resolve_materialized_property_source,
        )

        blob_type = node.expr.type
        is_backed = (
            isinstance(blob_type, ast.FieldType)
            and resolve_materialized_property_source(blob_type, str(node.keys[0]), self.context) is not None
        )
        self.cost = max(self.cost, _BACKED_PROPERTY if is_backed else _WHOLE_PROPERTIES_COLUMN)
        super().visit_property_access(node)

    def visit_call(self, node: ast.Call) -> None:
        if node.name == "multiMatchAnyIndex":
            self.is_classification = True
        elif node.name == "arrayJoin":
            self.calls_array_join = True
        elif is_nondeterministic_function(node.name):
            self.is_order_sensitive = True
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.has_subquery = True

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.has_subquery = True


def _reads(expr: ast.Expr, context: HogQLContext) -> _FilterReads:
    reads = _FilterReads(context)
    reads.visit(expr)
    return reads


def _table_alias(table_type: ast.Type | None) -> str | None:
    return table_type.alias if isinstance(table_type, ast.TableAliasType) else None


def _is_events_table(table_type: ast.Type | None) -> bool:
    if isinstance(table_type, ast.TableAliasType):
        table_type = table_type.table_type
    return isinstance(table_type, ast.TableType) and isinstance(table_type.table, EventsTable)


def _is_column_of(field: ast.Field, events_type: ast.Type | None) -> bool:
    if not isinstance(field.type, ast.FieldType):
        return False
    table_type: ast.Type = field.type.table_type
    # `person.properties` on an events table that stores person properties is a column of that table.
    while isinstance(table_type, ast.VirtualTableType):
        table_type = table_type.table_type
    return _is_events_table(table_type) and _table_alias(table_type) == _table_alias(events_type)


class _BotClassificationOutOfPrewhere(TraversingVisitor):
    def __init__(self, context: HogQLContext) -> None:
        super().__init__()
        self.context = context

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        super().visit_select_query(node)

        if node.where is None or node.prewhere is not None or node.select_from is None:
            return
        # FINAL merges the rows of a key before it filters them, and ARRAY JOIN can give an array column's name to its
        # elements. A PREWHERE runs before both, on the stored rows and the stored column.
        if node.select_from.table_final or node.array_join_op is not None:
            return
        events_type = node.select_from.type
        if not _is_events_table(events_type):
            return

        filters = [(term, _reads(term, self.context)) for term in top_level_conjuncts(node.where)]
        if not any(reads.is_classification for _, reads in filters):
            return
        if any(reads.is_order_sensitive for _, reads in filters) or any(
            _reads(column, self.context).is_order_sensitive for column in node.select
        ):
            return

        moved: list[tuple[ast.Expr, _FilterReads]] = []
        kept: list[ast.Expr] = []
        for term, reads in filters:
            if (
                reads.is_classification
                or reads.has_subquery
                or reads.calls_array_join
                or not reads.fields
                or not all(_is_column_of(field, events_type) for field in reads.fields)
            ):
                kept.append(term)
            else:
                moved.append((term, reads))
        if not moved:
            return

        moved.sort(key=lambda item: item[1].cost)
        node.prewhere = ast.And(exprs=[term for term, _ in moved]) if len(moved) > 1 else moved[0][0]
        node.where = ast.And(exprs=kept) if len(kept) > 1 else kept[0]


def keep_bot_classification_out_of_prewhere(node: _T_AST, context: HogQLContext) -> _T_AST:
    """Split the WHERE of every eligible events read in the tree. Mutates in place and returns the node.

    Does nothing unless the `keepBotClassificationOutOfPrewhere` modifier is set.
    """
    if context.modifiers.keepBotClassificationOutOfPrewhere:
        _BotClassificationOutOfPrewhere(context).visit(node)
    return node
