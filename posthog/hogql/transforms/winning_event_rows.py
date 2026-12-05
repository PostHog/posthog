"""Keeps only the rows an aggregate can return, so that the native events table builds a properties document for those
rows and not for every row of a group.

The native events table stores `properties` as JSON. A query that uses the whole column gets its text built for every
row that reaches the expression. In

    SELECT distinct_id, max(timestamp), argMax(properties, timestamp) FROM events WHERE <filter> GROUP BY distinct_id

`argMax` receives the text of every row of a user and returns the text of one row. This transform adds a filter that
keeps the rows `argMax` can return:

    WHERE <filter> AND (distinct_id, timestamp) IN (
        SELECT distinct_id, max(timestamp) FROM events WHERE <filter> GROUP BY distinct_id
    )

The subquery reads no document, so the query builds a document for one row of each group and for the rows that tie
with it.

`argMax(x, e)` and `max(e)` return the same value from the rows where `e` is the maximum of the group as from all rows
of the group. `argMin` and `min` do the same for the minimum. `count()` and every other aggregate do not, so a query
qualifies only when all of its aggregates are of one of the two kinds and share `e`. When rows tie on `e`, `argMax`
picks one of them, with the filter and without it.

`argMax` and `argMin` skip a row whose first argument is NULL. Over all rows of a group, `argMax(properties.plan, e)`
returns the plan of the last row that has one, and that row need not be a winning row. A query therefore qualifies only
when every first argument is a document or a column of the events table that holds no NULL, or `toString` of one.

When the query has a LIMIT, and neither HAVING nor ORDER BY reads a document, the subquery takes HAVING, ORDER BY,
LIMIT and OFFSET. It then returns only the groups of the requested page.

ClickHouse runs the subquery first, and each of the two reads picks a replica of every shard. A row that the subquery
found on one replica can be missing on a replica that lags behind it, and the group of that row would then lose all of
its rows. The transform therefore sets `load_balancing = 'in_order'` on the query, which makes both reads pick the same
replica of each shard.

The filter, the grouping keys and `e` are evaluated twice. A query does not qualify when one of them holds a subquery
or reads through a join other than the person ID overrides, because a second run of those can cost more than the
documents.
"""

from posthog.hogql import ast
from posthog.hogql.base import _T_AST, AST
from posthog.hogql.constants import HogQLQuerySettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.lazy_join_tags import PERSON_DISTINCT_ID_OVERRIDES
from posthog.hogql.database.models import DatabaseField
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.database.schema.util.where_clause_extractor import is_nondeterministic_function
from posthog.hogql.functions.mapping import find_hogql_aggregation
from posthog.hogql.resolver import ResolverFactory, resolve_types
from posthog.hogql.transforms.grouped_clauses import (
    AliasExpressions,
    aliased_expression,
    grouping_keys,
    reads_events_json_document,
)
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor, clone_expr

# For each aggregate that returns the same value from the winning rows as from all rows, the aggregate that gives the
# value of `e` on the winning rows.
_EXTREME = {"argMax": "max", "max": "max", "argMin": "min", "min": "min"}

# With this value ClickHouse sends every read of a query to the first healthy replica of a shard, in the order of the
# cluster configuration.
_SAME_REPLICA = "in_order"


def filter_events_to_winning_rows(
    node: AST, context: HogQLContext, resolver_factory: ResolverFactory | None = None
) -> None:
    """Adds the filter to every SELECT of `node` that qualifies. `node` has resolved types, and it changes in place."""
    _WinningRowFilter(context, resolver_factory).visit(node)


class _WinningRowFilter(TraversingVisitor):
    def __init__(self, context: HogQLContext, resolver_factory: ResolverFactory | None) -> None:
        super().__init__()
        self.context = context
        self.resolver_factory = resolver_factory

    def visit_field(self, node: ast.Field) -> None:
        """A field holds no SELECT. The base visitor would walk its type."""

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # The resolver counts a table read inside the body of a saved view apart from a read by the query. The
        # subquery is resolved inside the same count as the SELECT it is added to.
        with self.context.entering_select(node.view_name):
            super().visit_select_query(node)
            self._add_filter(node)

    def _add_filter(self, node: ast.SelectQuery) -> None:
        select_from = node.select_from
        if (
            select_from is None
            or select_from.next_join is not None
            or select_from.sample is not None
            or select_from.table_final
            or not _is_events_table(select_from.type)
            or node.group_by_mode is not None
            or node.distinct
            or node.array_join_list
            or node.prewhere is not None
            or node.qualify is not None
            or node.window_exprs
            or node.limit_by is not None
            or node.limit_with_ties
            or node.limit_percent
            # The query asks for another replica choice, and the two reads would not share a replica.
            or (node.settings is not None and node.settings.load_balancing not in (None, _SAME_REPLICA))
        ):
            return

        aggregates = _Aggregates()
        for expr in (*node.select, node.having, *(order.expr for order in node.order_by or [])):
            aggregates.visit(expr)
        if aggregates.other or len(aggregates.extremes) != 1:
            return

        inline = _AliasInliner(AliasExpressions(node).by_type)
        order_key = inline.visit(aggregates.calls[0].args[-1])
        if any(_untyped(inline.visit(call.args[-1])) != _untyped(order_key) for call in aggregates.calls):
            return
        returned = [inline.visit(call.args[0]) for call in aggregates.calls if len(call.args) == 2]
        if not self._reads(*returned).document or not all(self._never_null(expr) for expr in returned):
            return

        keys = [inline.visit(key) for key in grouping_keys(node)]
        where = inline.visit(node.where)
        if self._reads(where, order_key, *keys).stops_copy:
            return

        (extreme,) = aggregates.extremes
        winners = ast.SelectQuery(
            select=[*(_untyped(key) for key in keys), ast.Call(name=extreme, args=[_untyped(order_key)])],
            select_from=_untyped(select_from),
            where=_untyped(where) if where is not None else None,
            group_by=[_untyped(key) for key in keys] or None,
        )
        if keys and node.limit is not None and not any(order.with_fill for order in node.order_by or []):
            having = inline.visit(node.having)
            order_by = [inline.visit(_sort_expression(order, node)) for order in node.order_by or []]
            if not self._reads(having, *order_by).stops_copy:
                winners.having = _untyped(having) if having is not None else None
                winners.order_by = [
                    ast.OrderExpr(expr=_untyped(expr), order=order.order)
                    for expr, order in zip(order_by, node.order_by or [], strict=True)
                ] or None
                winners.limit = _untyped(node.limit)
                winners.offset = _untyped(node.offset) if node.offset is not None else None
                node.offset = None

        in_winners = ast.CompareOperation(
            # GLOBAL IN runs the subquery once, on the node that receives the query, and sends the result to the shards.
            op=ast.CompareOperationOp.GlobalIn,
            left=ast.Tuple(exprs=[*keys, order_key]) if keys else order_key,
            right=resolve_types(winners, self.context, "clickhouse", resolver_factory=self.resolver_factory),
            type=ast.BooleanType(nullable=False),
        )
        node.where = in_winners if node.where is None else ast.And(exprs=[node.where, in_winners])
        node.settings = (node.settings or HogQLQuerySettings()).model_copy(update={"load_balancing": _SAME_REPLICA})

    def _never_null(self, expr: ast.Expr) -> bool:
        while True:
            if isinstance(expr, ast.Alias):
                expr = expr.expr
            elif isinstance(expr, ast.Call) and expr.name == "toString" and len(expr.args) == 1:
                expr = expr.args[0]
            else:
                break
        if not isinstance(expr, ast.Field):
            return False
        if reads_events_json_document(expr.type, self.context):
            return True
        if not isinstance(expr.type, ast.FieldType) or not _is_events_table(expr.type.table_type):
            return False
        database_field = expr.type.resolve_database_field(self.context)
        # A field without the flag is not known to hold no NULL.
        return isinstance(database_field, DatabaseField) and database_field.nullable is False

    def _reads(self, *exprs: ast.Expr | None) -> "_Reads":
        reads = _Reads(self.context)
        for expr in exprs:
            reads.visit(expr)
        return reads


def _untyped(node: _T_AST) -> _T_AST:
    return clone_expr(node, clear_types=True, clear_locations=True)


def _is_events_table(table_type: ast.Type | None) -> bool:
    if isinstance(table_type, ast.TableAliasType):
        table_type = table_type.table_type
    return isinstance(table_type, ast.TableType) and isinstance(table_type.table, EventsTable)


def _sort_expression(order: ast.OrderExpr, node: ast.SelectQuery) -> ast.Expr:
    """The expression ClickHouse sorts by: an ordinal names a select column."""
    expr = order.expr
    if isinstance(expr, ast.Constant) and type(expr.value) is int and 1 <= expr.value <= len(node.select):
        return node.select[expr.value - 1]
    return expr


def _reads_other_join(field_type: ast.Type | None) -> bool:
    """Whether a field is read through a lazy join other than the person ID overrides, which `person_id` reads."""
    if isinstance(field_type, ast.PropertyType):
        field_type = field_type.field_type
    table_type = field_type.table_type if isinstance(field_type, ast.FieldType) else None
    while isinstance(table_type, (ast.LazyJoinType, ast.VirtualTableType, ast.TableAliasType)):
        if isinstance(table_type, ast.LazyJoinType) and table_type.lazy_join.resolver != PERSON_DISTINCT_ID_OVERRIDES:
            return True
        table_type = table_type.table_type
    return False


class _Aggregates(TraversingVisitor):
    """Collects the aggregate calls of a SELECT that return the same value from the winning rows as from all rows, with
    the extreme of `e` that each of them follows, and records whether the SELECT holds any other aggregate or a window
    function."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[ast.Call] = []
        self.extremes: set[str] = set()
        self.other = False

    def visit_call(self, node: ast.Call) -> None:
        aggregation = find_hogql_aggregation(node.name)
        if aggregation is None:
            super().visit_call(node)
        elif aggregation.clickhouse_name in _EXTREME and not (
            node.params or node.distinct or node.filter_expr or node.order_by or node.within_group
        ):
            self.calls.append(node)
            self.extremes.add(_EXTREME[aggregation.clickhouse_name])
        else:
            self.other = True

    def visit_window_function(self, node: ast.WindowFunction) -> None:
        self.other = True

    def visit_field(self, node: ast.Field) -> None:
        """A reference to an alias adds no aggregate: the aliased expression is in the select list."""

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        """A subquery's aggregates group the subquery's rows."""

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        """A subquery's aggregates group the subquery's rows."""


class _Reads(TraversingVisitor):
    """What the visited expressions read: `document` for a whole document of the events table, and `stops_copy` for
    that or for anything else that the subquery must not evaluate a second time."""

    def __init__(self, context: HogQLContext) -> None:
        super().__init__()
        self.context = context
        self.document = False
        self.stops_copy = False

    def visit_field(self, node: ast.Field) -> None:
        if reads_events_json_document(node.type, self.context):
            self.document = self.stops_copy = True
        elif _reads_other_join(node.type):
            self.stops_copy = True

    def visit_call(self, node: ast.Call) -> None:
        # A second evaluation returns another value, so the subquery would select other rows than the query filters.
        if is_nondeterministic_function(node.name):
            self.stops_copy = True
        super().visit_call(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.stops_copy = True

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.stops_copy = True


class _AliasInliner(CloningVisitor):
    """Clones an expression with every reference to a select alias replaced by the aliased expression. The clone keeps
    its types, and it means the same in a query that does not have the select list."""

    def __init__(self, aliases: dict[int, ast.Expr]) -> None:
        super().__init__(clear_types=False)
        self.aliases = aliases

    def visit_field(self, node: ast.Field) -> ast.Expr:
        aliased = aliased_expression(node, self.aliases)
        return super().visit_field(node) if aliased is node else self.visit(aliased)

    def visit_alias(self, node: ast.Alias) -> ast.Expr:
        # A hidden alias is the expansion of an expression field such as `person_id`, and it prints as its expression.
        return super().visit_alias(node) if node.hidden else self.visit(node.expr)
