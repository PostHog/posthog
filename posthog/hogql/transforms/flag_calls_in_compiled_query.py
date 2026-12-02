"""Refuse a compiled query that compares an event name read from `events` with `$feature_flag_called`.

On flag_evaluations mode 2, ingestion stops writing `$feature_flag_called` to `events`. The swap in
flag_calls_from_flag_evaluations.py reads the query text before type resolution, so it misses a comparison that only
the compiled query shows, such as a filter on a column of a subquery, a saved view or a CTE, a saved expression field,
a lazy join to a saved view, or a saved join key. This check reads the query after lazy tables resolve, when each of
those is part of the tree, and traces each value back to the column or constant it comes from.
"""

import dataclasses
from collections.abc import Iterable, Iterator
from enum import StrEnum

from posthog.hogql import ast
from posthog.hogql.constants import FLAG_CALLED_EVENT
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.database.schema.events import EventsTable
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.functions.mapping import find_hogql_aggregation
from posthog.hogql.resolver_utils import extract_select_queries
from posthog.hogql.transforms.flag_calls_from_flag_evaluations import (
    FlagCallsOnlyInFlagEvaluationsError,
    SyntaxVisitor,
    boolean_operands,
    comparison_of,
    filter_conjuncts,
    flag_calls_only_in_flag_evaluations_error,
    names_flag_called,
    names_flag_called_event,
    names_flag_called_to_swap,
    negated_operand,
    swap_database,
)

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

_EVENT_NAME_COMPARISON = (
    f"it compares an event name from the events table with {FLAG_CALLED_EVENT} in a way that can select those events"
)


class ValueSource(StrEnum):
    # The `event` column of an `events` scan whose own filters can let flag calls through.
    EVENTS_EVENT = "events_event"
    FLAG_CALLED = "flag_called"
    # A column that this check cannot follow back to its expression. It counts as a possible EVENTS_EVENT.
    UNTRACED = "untraced"
    FLAG_CALLS_EXCLUDED = "flag_calls_excluded"
    FLAG_CALLS_INCLUDED = "flag_calls_included"
    FLAG_CALLS_COMPARED = "flag_calls_compared"


Sources = frozenset[ValueSource]
_NONE: Sources = frozenset()

_BOOLEANS: Sources = frozenset(
    {ValueSource.FLAG_CALLS_EXCLUDED, ValueSource.FLAG_CALLS_INCLUDED, ValueSource.FLAG_CALLS_COMPARED}
)
_EXCLUDED: Sources = frozenset({ValueSource.FLAG_CALLS_EXCLUDED})
_INCLUDED: Sources = frozenset({ValueSource.FLAG_CALLS_INCLUDED})
_COMPARED: Sources = frozenset({ValueSource.FLAG_CALLS_COMPARED})
_NEGATED_BOOLEANS = {
    ValueSource.FLAG_CALLS_EXCLUDED: ValueSource.FLAG_CALLS_INCLUDED,
    ValueSource.FLAG_CALLS_INCLUDED: ValueSource.FLAG_CALLS_EXCLUDED,
    ValueSource.FLAG_CALLS_COMPARED: ValueSource.FLAG_CALLS_COMPARED,
}
# The maximum of a boolean is true when the boolean is true for one row, so a flag call cannot make it true.
_BOOLEAN_PRESERVING_AGGREGATES = frozenset({"max", "maxIf"})

_EXACT_INCLUDING_OPS = (ast.CompareOperationOp.Eq, ast.CompareOperationOp.In, ast.CompareOperationOp.GlobalIn)
_EXACT_EXCLUDING_OPS = (ast.CompareOperationOp.NotEq, ast.CompareOperationOp.NotIn, ast.CompareOperationOp.GlobalNotIn)
_NEGATIONS = {
    **dict(zip(_EXACT_INCLUDING_OPS, _EXACT_EXCLUDING_OPS)),
    **dict(zip(_EXACT_EXCLUDING_OPS, _EXACT_INCLUDING_OPS)),
}
_INCLUDING_OPS = frozenset({*_EXACT_INCLUDING_OPS, ast.CompareOperationOp.Like, ast.CompareOperationOp.ILike})
_EXCLUDING_OPS = frozenset({*_EXACT_EXCLUDING_OPS, ast.CompareOperationOp.NotLike, ast.CompareOperationOp.NotILike})
_FILTER_CLAUSES = frozenset({"where", "prewhere", "having", "qualify"})
_VALUE_CLAUSES = frozenset({"array_join_list", "window_exprs", "group_by", "order_by", "limit_by"})
# Nodes that hold parts of a query rather than compute a value from their children.
_CLAUSES = (
    ast.SelectQuery,
    ast.SelectSetQuery,
    ast.JoinConstraint,
    ast.JoinExpr,
    ast.CTE,
    ast.WindowExpr,
    ast.WindowFrameExpr,
    ast.OrderExpr,
    ast.LimitByExpr,
    ast.SampleExpr,
)


def refuse_flag_calls_read_from_events(node: ast.AST, context: HogQLContext) -> None:
    """Raises when the organization's flag calls are only in `flag_evaluations` and `node`, a query after lazy tables
    resolve, can select flag calls by comparing a value traced from the `event` column of an `events` scan with a
    value traced from the `$feature_flag_called` constant.

    Such a comparison gives a boolean. Where the query keeps the rows for which a boolean from `!=` or `NOT IN` is
    true, it keeps some of the rows that it keeps without the comparison, so the comparison selects no flag call. Those
    places are a filter, the condition of a `-If` aggregate, an AND or an OR, and `max`. A column of a subquery passes the boolean to the place that reads it.
    Any other boolean, and a boolean read any other way, such as under NOT, in a comparison, inside another function,
    in a GROUP BY or as an output of the query, can select flag calls. A function that takes the event name and the
    constant as separate arguments, such as `has`, can select flag calls too.

    A scan that `flag_evaluations` or the flag-call union stands in for is not `events`. A scan whose own filters keep
    `event` away from `$feature_flag_called` holds no flag calls, so its `event` counts as no event name. A
    materialized view counts as its saved query compiled now. A view that does not compile counts as an event name. A
    read of a view whose saved query cannot read flag calls on mode 2 raises. This check never adds flag calls to a query.
    """
    # With the union kill switch on, a query that reads flag calls with other events reads events only, as that switch
    # promises. This check cannot tell such a query from one that reads only flag calls.
    if (
        swap_database(context) is None
        or not context.flag_calls_only_in_flag_evaluations()
        or not context.reads_flag_calls_with_union()
    ):
        return
    if not names_flag_called_event(node) and not _reads_materialized_view(node):
        return
    _FlagCallReads(node, context).check()


def _reads_materialized_view(node: ast.AST) -> bool:
    finder = _MaterializedViewFinder()
    finder.visit(node)
    return finder.found


class _MaterializedViewFinder(SyntaxVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit(self, node: ast.AST | None) -> None:
        if not self.found:
            super().visit(node)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        self.found = _materialized_view(node.type) is not None
        super().visit_join_expr(node)


def _unwrap(table_type: ast.Type | None, name: str) -> tuple[ast.Type | None, str]:
    """The table type under the aliases of `table_type`, and the name its column `name` has there."""
    while True:
        if isinstance(table_type, ast.TableAliasType):
            table_type = table_type.table_type
        elif isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        elif isinstance(table_type, ast.ColumnAliasedTableType):
            name = table_type.alias_to_original.get(name, name)
            table_type = table_type.table_type
        else:
            return table_type, name


def _materialized_view(table_type: ast.Type | None) -> S3Table | None:
    table_type, _ = _unwrap(table_type, "")
    if isinstance(table_type, ast.TableType) and isinstance(table_type.table, S3Table):
        return table_type.table if table_type.table.saved_query_id is not None else None
    return None


@frozen
class ViewSources:
    """The sources of each named output column of a materialized view, and of all its columns together."""

    columns: dict[str, Sources]
    all_columns: Sources
    # The view's saved query cannot read flag calls on this organization's mode, so its stored rows are not current.
    refuses_flag_call_reads: bool = False

    def of(self, name: str) -> Sources:
        return self.columns.get(name, self.all_columns)


_UNTRACED_VIEW = ViewSources(columns={}, all_columns=frozenset({ValueSource.UNTRACED}))
_VIEW_REFUSING_FLAG_CALL_READS = ViewSources(columns={}, all_columns=_NONE, refuses_flag_call_reads=True)


@dataclasses.dataclass(frozen=True)
class _LambdaArgument:
    call: ast.Call


class _FlagCallReads:
    def __init__(self, node: ast.AST, context: HogQLContext) -> None:
        self.node = node
        self.context = context
        self._selects: dict[int, ast.SelectQuery | ast.SelectSetQuery] = {}
        # The expression or lambda argument that each field with a FieldAliasType reads, by the field's id.
        self._bindings: dict[int, ast.Expr | _LambdaArgument] = {}
        self._flag_call_free_scans: set[int] = set()
        self._sources: dict[int, Sources] = {}
        outputs = extract_select_queries(node) if isinstance(node, ast.SelectQuery | ast.SelectSetQuery) else []
        self._output_selects = {id(select) for select in outputs}
        self._index(node, [])

    def check(self) -> None:
        self._check(self.node)

    def view_sources(self, select: ast.SelectQuery | ast.SelectSetQuery) -> ViewSources:
        names = _column_names(select)
        columns = {name: self._column_at(select, index) for index, name in enumerate(names) if name is not None}
        return ViewSources(columns=columns, all_columns=self._all_columns(select))

    def _index(self, node: ast.AST, scopes: list[dict[str, ast.Expr | _LambdaArgument]]) -> None:
        if isinstance(node, ast.SelectQuery | ast.SelectSetQuery) and node.type is not None:
            self._selects[id(node.type)] = node
        if isinstance(node, ast.Field):
            if isinstance(node.type, ast.FieldAliasType):
                bound = next((scope[node.type.alias] for scope in reversed(scopes) if node.type.alias in scope), None)
                if bound is not None:
                    self._bindings[id(node)] = bound
            return
        if isinstance(node, ast.SelectQuery):
            self._flag_call_free_scans.update(
                scan for conjunct in filter_conjuncts(node) if (scan := self._flag_call_free_scan(conjunct)) is not None
            )
            scope: dict[str, ast.Expr | _LambdaArgument] = {
                column.alias: column.expr
                for column in [*node.select, *(node.array_join_list or [])]
                if isinstance(column, ast.Alias)
            }
            scope.update({name: cte.expr for name, cte in (node.ctes or {}).items() if cte.cte_type == "column"})
            scopes = [*scopes, scope]
        for child in _children(node):
            if isinstance(node, ast.Call) and isinstance(child, ast.Lambda):
                argument = _LambdaArgument(call=node)
                self._index(child, [*scopes, dict.fromkeys(child.args, argument)])
            else:
                self._index(child, scopes)

    def _flag_call_free_scan(self, conjunct: ast.Expr) -> int | None:
        """The id of the events scan whose `event` `conjunct` keeps away from `$feature_flag_called`, or None."""
        operand = negated_operand(conjunct)
        comparison = comparison_of(operand if operand is not None else conjunct)
        if comparison is None:
            return None
        op = _NEGATIONS.get(comparison.op) if operand is not None else comparison.op
        scan, values = _events_scan_of(comparison.left), comparison.right
        if scan is None and op in (ast.CompareOperationOp.Eq, ast.CompareOperationOp.NotEq):
            scan, values = _events_scan_of(comparison.right), comparison.left
        names = _constant_values(values)
        if scan is None or names is None:
            return None
        names_flag_calls = any(names_flag_called(name) for name in names)
        if op in _EXACT_INCLUDING_OPS:
            return None if names_flag_calls else scan
        if op in _EXACT_EXCLUDING_OPS:
            return scan if names_flag_calls else None
        return None

    def _check(self, node: ast.AST) -> None:
        for child, allowed in self._reads(node):
            self._refuse_unless(child, allowed)
        if _computes_a_value(node):
            if _meet([self._sources_of(child) for child in _children(node)]):
                raise flag_calls_only_in_flag_evaluations_error(_EVENT_NAME_COMPARISON)
        for child in _children(node):
            self._check(child)

    def _reads(self, node: ast.AST) -> Iterator[tuple[ast.AST, Sources]]:
        """Each child whose value `node` reads, with the booleans of the comparison of an event name with
        `$feature_flag_called` that it can read without selecting flag calls."""
        if isinstance(node, ast.SelectQuery):
            output = id(node) in self._output_selects
            for name, child in _named_children(node):
                if name in _FILTER_CLAUSES:
                    yield child, _EXCLUDED
                elif name in _VALUE_CLAUSES or (name == "select" and output):
                    yield child, _NONE
        elif isinstance(node, ast.JoinConstraint):
            yield node.expr, _EXCLUDED
        elif isinstance(node, ast.Expr) and (comparison := comparison_of(node)) is not None:
            yield comparison.left, _NONE
            yield comparison.right, _NONE
        elif not _computes_a_value(node) or isinstance(node, ast.Alias | ast.Lambda):
            return
        elif isinstance(node, ast.Call) and _is_conditional_aggregate(node):
            *values, condition = node.args
            for value in values:
                yield value, _BOOLEANS if node.name in _BOOLEAN_PRESERVING_AGGREGATES else _NONE
            for param in node.params or []:
                yield param, _NONE
            yield condition, _EXCLUDED
        else:
            allowed = _BOOLEANS if isinstance(node, ast.Call) and node.name in _BOOLEAN_PRESERVING_AGGREGATES else _NONE
            for child in _children(node):
                yield child, allowed

    def _refuse_unless(self, node: ast.AST, allowed: Sources) -> None:
        if not (self._sources_of(node) & _BOOLEANS) <= allowed:
            raise flag_calls_only_in_flag_evaluations_error(_EVENT_NAME_COMPARISON)

    def _sources_of(self, node: ast.AST) -> Sources:
        key = id(node)
        if key not in self._sources:
            # A recursive CTE reads its own columns. The placeholder ends that cycle.
            self._sources[key] = _NONE
            self._sources[key] = self._compute_sources(node)
        return self._sources[key]

    def _compute_sources(self, node: ast.AST) -> Sources:
        if isinstance(node, ast.Constant):
            return frozenset({ValueSource.FLAG_CALLED}) if names_flag_called_to_swap(node.value) else _NONE
        if isinstance(node, ast.Field):
            bound = self._bindings.get(id(node))
            if isinstance(bound, _LambdaArgument):
                return _union(self._sources_of(arg) for arg in bound.call.args if not isinstance(arg, ast.Lambda))
            if bound is not None:
                return self._sources_of(bound)
            return self._type_sources(node.type)
        if isinstance(node, ast.SelectQuery | ast.SelectSetQuery):
            return self._all_columns(node)
        if isinstance(node, ast.Expr) and _computes_a_boolean(node):
            return self._boolean_sources(node)
        if isinstance(node, ast.Call) and _is_conditional_aggregate(node):
            return _union(self._sources_of(value) for value in node.args[:-1])
        if isinstance(node, ast.Lambda):
            return self._sources_of(node.expr)
        return _union(self._sources_of(child) for child in _children(node))

    def _boolean_sources(self, node: ast.Expr) -> Sources:
        """The comparisons of an event name with `$feature_flag_called` that the boolean `node` holds, each read through
        the NOTs above it."""
        comparison = comparison_of(node)
        if comparison is not None:
            if not _meet([self._sources_of(comparison.left), self._sources_of(comparison.right)]):
                return _NONE
            if comparison.op in _EXCLUDING_OPS:
                return _EXCLUDED
            return _INCLUDED if comparison.op in _INCLUDING_OPS else _COMPARED
        negated = negated_operand(node)
        if negated is not None:
            return frozenset(_NEGATED_BOOLEANS[source] for source in self._sources_of(negated) & _BOOLEANS)
        operands = boolean_operands(node, ast.And) or boolean_operands(node, ast.Or) or []
        return _union(self._sources_of(operand) & _BOOLEANS for operand in operands)

    def _type_sources(self, field_type: ast.Type | None) -> Sources:
        while isinstance(field_type, ast.FieldAliasType):
            field_type = field_type.type
        if isinstance(field_type, ast.PropertyType):
            if field_type.joined_subquery is not None and field_type.joined_subquery_field_name is not None:
                return self._column_sources(field_type.joined_subquery, field_type.joined_subquery_field_name)
            field_type = field_type.field_type
        if isinstance(field_type, ast.FieldType):
            return self._column_sources(field_type.table_type, field_type.name)
        return _NONE

    def _column_sources(self, table_type: ast.Type | None, name: str) -> Sources:
        table_type, name = _unwrap(table_type, name)
        if isinstance(table_type, ast.TableType):
            table = table_type.table
            if isinstance(table, EventsTable):
                reads_event = name == "event" and id(table_type) not in self._flag_call_free_scans
                return frozenset({ValueSource.EVENTS_EVENT}) if reads_event else _NONE
            if isinstance(table, S3Table) and table.saved_query_id is not None:
                view = _materialized_view_sources(table, self.context)
                if view.refuses_flag_call_reads:
                    raise flag_calls_only_in_flag_evaluations_error(
                        f"it reads the materialized view {table.name}, whose saved query can't read them there"
                    )
                return view.of(name)
            return _NONE
        if isinstance(table_type, ast.SelectQueryAliasType | ast.SelectViewType | ast.CTETableType):
            table_type = table_type.select_query_type
        if isinstance(table_type, ast.SelectQueryType | ast.SelectSetQueryType):
            select = self._selects.get(id(table_type))
            if select is None:
                return frozenset({ValueSource.UNTRACED})
            index = _column_index(select, name)
            return self._column_at(select, index) if index is not None else self._all_columns(select)
        if isinstance(table_type, ast.LazyJoinType | ast.LazyTableType):
            return frozenset({ValueSource.UNTRACED})
        return _NONE

    def _column_at(self, select: ast.SelectQuery | ast.SelectSetQuery, index: int) -> Sources:
        """The sources of the column at `index`. A set operation such as UNION ALL lines up its columns by position."""
        if isinstance(select, ast.SelectSetQuery):
            return _union(self._column_at(branch, index) for branch in select.select_queries())
        if index < len(select.select):
            return self._sources_of(select.select[index])
        return self._all_columns(select)

    def _all_columns(self, select: ast.SelectQuery | ast.SelectSetQuery) -> Sources:
        if isinstance(select, ast.SelectSetQuery):
            return _union(self._all_columns(branch) for branch in select.select_queries())
        return _union(self._sources_of(column) for column in select.select)


def _materialized_view_sources(table: S3Table, context: HogQLContext) -> ViewSources:
    """The sources of the output columns of the saved query that `table` materializes, compiled now.

    The compile uses a context of its own, so the view's tables do not count as reads of the caller's query. Each view
    compiles once per query, because the cache on the context is shared with each nested compile.
    """
    assert table.saved_query_id is not None
    cache = context.flag_call_view_sources
    if table.saved_query_id in cache:
        return cache[table.saved_query_id]
    # A view whose saved query reads the view's own table reads this entry while it compiles.
    cache[table.saved_query_id] = _UNTRACED_VIEW
    sources = _UNTRACED_VIEW
    if table.saved_query_sql is not None:
        view_context = HogQLContext(
            team_id=context.team_id,
            team=context.team,
            user=context.user,
            database=context.database,
            enable_select_queries=True,
            modifiers=context.modifiers.model_copy(),
            flag_call_view_sources=cache,
            flag_call_property_metadata=context.flag_call_property_metadata,
        )
        try:
            compiled = _compile_view(table.saved_query_sql, view_context)
            if compiled is not None:
                sources = _FlagCallReads(compiled, view_context).view_sources(compiled)
        except FlagCallsOnlyInFlagEvaluationsError:
            sources = _VIEW_REFUSING_FLAG_CALL_READS
        except BaseHogQLError:
            pass
        except Exception as error:
            # This compile only feeds the check, so an unexpected failure counts the view as untraced and does not fail
            # the caller's query.
            capture_exception(error)
    cache[table.saved_query_id] = sources
    return sources


def _compile_view(sql: str, context: HogQLContext) -> ast.SelectQuery | ast.SelectSetQuery | None:
    # Deferred: the printer imports this module.
    from posthog.hogql.parser import parse_select  # noqa: PLC0415
    from posthog.hogql.printer.utils import prepare_ast_for_printing  # noqa: PLC0415

    # The view's own comparisons must reach the caller's query, so this compile does not refuse them.
    return prepare_ast_for_printing(parse_select(sql), context, "clickhouse", _checks_flag_call_reads=False)


def _meet(sources: list[Sources]) -> bool:
    """Whether an event name from events and `$feature_flag_called` come from different ones of `sources`."""
    names = [index for index, source in enumerate(sources) if _has_event_name(source)]
    constants = [index for index, source in enumerate(sources) if ValueSource.FLAG_CALLED in source]
    return any(name != constant for name in names for constant in constants)


def _has_event_name(sources: Sources) -> bool:
    return ValueSource.EVENTS_EVENT in sources or ValueSource.UNTRACED in sources


def _computes_a_value(node: ast.AST) -> bool:
    """Whether `node` computes a value from the values of its children, other than as a boolean operator."""
    return isinstance(node, ast.Expr) and not isinstance(node, _CLAUSES) and not _computes_a_boolean(node)


def _computes_a_boolean(node: ast.Expr) -> bool:
    return (
        comparison_of(node) is not None
        or negated_operand(node) is not None
        or boolean_operands(node, ast.And) is not None
        or boolean_operands(node, ast.Or) is not None
    )


def _is_conditional_aggregate(node: ast.Call) -> bool:
    return bool(node.args) and node.name.endswith("If") and find_hogql_aggregation(node.name) is not None


def _events_scan_of(expr: ast.Expr) -> int | None:
    """The id of the events TableType whose `event` column `expr` reads, or None."""
    while isinstance(expr, ast.Alias):
        expr = expr.expr
    if not isinstance(expr, ast.Field) or not isinstance(expr.type, ast.FieldType):
        return None
    table_type, name = _unwrap(expr.type.table_type, expr.type.name)
    if isinstance(table_type, ast.TableType) and isinstance(table_type.table, EventsTable) and name == "event":
        return id(table_type)
    return None


def _constant_values(expr: ast.Expr) -> list[object] | None:
    if isinstance(expr, ast.Constant):
        return list(expr.value) if isinstance(expr.value, list | tuple) else [expr.value]
    if isinstance(expr, ast.Tuple | ast.Array) and all(isinstance(item, ast.Constant) for item in expr.exprs):
        return [item.value for item in expr.exprs if isinstance(item, ast.Constant)]
    return None


def _column_name(column: ast.Expr) -> str | None:
    if isinstance(column, ast.Alias):
        return column.alias
    if isinstance(column, ast.Field) and column.chain:
        return str(column.chain[-1])
    return None


def _column_names(select: ast.SelectQuery | ast.SelectSetQuery) -> list[str | None]:
    while isinstance(select, ast.SelectSetQuery):
        select = select.initial_select_query
    return [_column_name(column) for column in select.select]


def _column_index(select: ast.SelectQuery | ast.SelectSetQuery, name: str) -> int | None:
    names = _column_names(select)
    return names.index(name) if name in names else None


def _union(sources: Iterable[Sources]) -> Sources:
    return frozenset().union(*sources)


def _named_children(node: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """Each AST node that `node` holds directly, with the name of the field that holds it. Types are not nodes."""
    for field in dataclasses.fields(node):
        value = getattr(node, field.name)
        values = value.values() if isinstance(value, dict) else value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, ast.AST) and not isinstance(item, ast.Type):
                yield field.name, item


def _children(node: ast.AST) -> Iterator[ast.AST]:
    return (child for _, child in _named_children(node))
