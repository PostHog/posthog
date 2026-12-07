"""Inject an incremental window filter into a saved query's AST.

The user picks an output column; we do the rest. Two filters go in, and they do different jobs:

1. A predicate on the key's **defining expression**, ANDed into the outermost ``WHERE``. Because
   ``WHERE`` runs before ``GROUP BY``, this prunes source rows, which is what makes an incremental
   run cheaper than a full one. Filtering on the expression rather than on a raw timestamp is also
   what guarantees a grouped bucket is recomputed whole: ``toStartOfDay(timestamp) >= <watermark>``
   pulls in every row of every touched day, not just the rows after the watermark instant.

2. An outer guard on the key's output column. It costs one pass over an already-narrowed result and
   guarantees no row outside the window reaches the table, even for a query shape where (1) lands
   somewhere the planner cannot fully honour.
"""

import dataclasses
from typing import Any, Optional, Union

from posthog.hogql import ast
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_select
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor, clone_expr

from products.data_modeling.backend.facade.contracts import IncrementalFilterError, IncrementalKeyValue

SelectLike = Union[ast.SelectQuery, ast.SelectSetQuery]

# The alias the outer guard binds the user's query to. Leading underscores keep it clear of
# anything a user would plausibly name a column.
GUARD_ALIAS = "__ph_incremental"

# A query may name the run's window start as ``{incremental_window_start}`` to bound a scan the
# injected filter cannot reach, such as the right side of a join. Everywhere but an incremental
# run it is bound to NULL, so a query guards it with ``ifNull`` and a floor that keeps every row.
WINDOW_START_PLACEHOLDER = "incremental_window_start"


def inject_incremental_filter(
    query: str,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
    include_null_keys: bool = False,
) -> SelectLike:
    """Parse ``query`` and return it filtered to rows at or after ``since``, and before ``until`` when given."""
    return apply_incremental_filter(
        parse_select(query),
        incremental_key=incremental_key,
        since=since,
        until=until,
        include_null_keys=include_null_keys,
    )


def apply_incremental_filter(
    node: SelectLike,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
    include_null_keys: bool = False,
) -> SelectLike:
    """Filter an already-parsed query to the window, which also binds the window start."""
    filtered = narrow_to_incremental_window(
        node, incremental_key=incremental_key, since=since, until=until, include_null_keys=include_null_keys
    )
    return wrap_with_incremental_guard(
        filtered, incremental_key=incremental_key, since=since, until=until, include_null_keys=include_null_keys
    )


def narrow_to_incremental_window(
    node: SelectLike,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
    include_null_keys: bool = False,
) -> SelectLike:
    """Bind the window start and AND the key predicate into the query, without the outer guard.

    ``until`` is exclusive. ``include_null_keys`` also keeps rows whose key is NULL, which only the
    first window of a first build should ask for, so those rows are written exactly once.
    """
    return _push_predicate(
        bind_window_start(node, since),
        incremental_key=incremental_key,
        since=since,
        until=until,
        include_null_keys=include_null_keys,
    )


def parse_model_query(sql: str) -> SelectLike:
    """Parse a saved query's SQL as every reader outside an incremental run sees it: the window
    start bound to NULL. Only SQL that names the placeholder pays for the binding clone."""
    node = parse_select(sql)
    return bind_window_start(node, None) if WINDOW_START_PLACEHOLDER in sql else node


def ungrouped_key_rows(
    query: str,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
) -> SelectLike:
    """``query`` with its grouping removed, so a probe for key values reads source rows and a
    ``LIMIT 1`` over it can stop at the first one instead of aggregating all of history."""
    node = _ungroup(parse_model_query(query))
    if since is None and until is None:
        return node
    return apply_incremental_filter(node, incremental_key=incremental_key, since=since, until=until)


_ROW_SHAPING_CLAUSES: dict[str, None] = dict.fromkeys(
    (
        "distinct",
        "having",
        "qualify",
        "group_by",
        "group_by_mode",
        "order_by",
        "interpolate",
        "limit",
        "limit_by",
        "limit_with_ties",
        "limit_percent",
        "offset",
    )
)


def _ungroup(node: SelectLike) -> SelectLike:
    if isinstance(node, ast.SelectSetQuery):
        node.initial_select_query = _ungroup(node.initial_select_query)
        for set_node in node.subsequent_select_queries:
            set_node.select_query = _ungroup(set_node.select_query)
        return node
    return dataclasses.replace(node, select=[_without_aggregate(item) for item in node.select], **_ROW_SHAPING_CLAUSES)


def _without_aggregate(item: ast.Expr) -> ast.Expr:
    # Deferred: posthog.hogql.property pulls in posthog.schema, which must stay off the django.setup() path.
    from posthog.hogql.property import has_aggregation  # noqa: PLC0415

    if not has_aggregation(item):
        return item
    null = ast.Constant(value=None)
    return ast.Alias(alias=item.alias, expr=null) if isinstance(item, ast.Alias) else null


def bind_window_start(node: SelectLike, since: Any) -> SelectLike:
    """Bind ``{incremental_window_start}`` to ``since``, which is None outside an incremental run.

    An unbound placeholder resolves as a column and fails the query, so every reader binds it:
    ``DataWarehouseSavedQuery.sql`` carries the NULL binding to readers outside a run. The API
    refuses placeholders in a user's view, so only a managed view a product provides carries it,
    inside an expression that accepts both NULL and the key's type.

    Only that exact placeholder is replaced, with a constant. The general placeholder expander
    evaluates placeholder expressions as Hog, so a query could change its shape, and the tables it
    reads, with the bound value, after the save-time access check saw a different shape.
    """
    bound = _BindWindowStart(since).visit(node)
    assert isinstance(bound, ast.SelectQuery | ast.SelectSetQuery)
    return bound


def bind_window_start_sql(sql: str) -> str:
    """The SQL with the placeholder bound to NULL, for a reader that parses the text itself.

    The placeholder tokens come from a parse, so a string literal that spells the placeholder stays
    as it is. SQL that does not parse comes back unchanged, and the reader reports the parse error.
    """
    if WINDOW_START_PLACEHOLDER not in sql:
        return sql
    try:
        node = parse_select(sql)
    except (ExposedHogQLError, ValueError):
        return sql
    spans = _WindowStartSpans()
    spans.visit(node)
    for start, end in sorted(spans.spans, reverse=True):
        sql = f"{sql[:start]}NULL{sql[end:]}"
    return sql


class _WindowStartSpans(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.spans: list[tuple[int, int]] = []

    def visit_placeholder(self, node: ast.Placeholder) -> None:
        if node.chain == [WINDOW_START_PLACEHOLDER] and node.start is not None and node.end is not None:
            self.spans.append((node.start, node.end))


class _BindWindowStart(CloningVisitor):
    def __init__(self, since: Any) -> None:
        super().__init__()
        self.since = since

    def visit_placeholder(self, node: ast.Placeholder) -> ast.Expr:
        if node.chain == [WINDOW_START_PLACEHOLDER]:
            return ast.Constant(value=self.since, start=node.start, end=node.end)
        return super().visit_placeholder(node)


def find_key_expression(select: ast.SelectQuery, incremental_key: str) -> Optional[ast.Expr]:
    """The expression behind an output column, or None when the query does not produce it.

    ``x AS key`` yields ``x``; a bare ``events.key`` yields the field itself.
    """
    for item in select.select:
        if isinstance(item, ast.Alias):
            if item.alias == incremental_key:
                return item.expr
        elif isinstance(item, ast.Field) and item.chain and str(item.chain[-1]) == incremental_key:
            return item
    # A star passes every source column through, the key included, so the key resolves by name
    # against the same sources. Without this, `SELECT *` plans incremental but the filter raises
    # on every run, and the activity's retry silently rebuilds the whole table each time. The
    # star's qualifier is kept (`e.*` filters on `e.key`): with a join in scope, a bare name can
    # be ambiguous and would fail the run at resolution.
    for item in select.select:
        if isinstance(item, ast.Field) and item.chain and str(item.chain[-1]) == "*":
            return ast.Field(chain=[*item.chain[:-1], incremental_key])
    return None


def _push_predicate(
    node: SelectLike,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None,
    until: IncrementalKeyValue | None,
    include_null_keys: bool,
) -> SelectLike:
    if isinstance(node, ast.SelectSetQuery):
        # Every branch of a union contributes rows to the same table, so every branch has to
        # produce the key and carry the filter, or the unfiltered branch rescans all of history.
        node.initial_select_query = _push_predicate(
            node.initial_select_query,
            incremental_key=incremental_key,
            since=since,
            until=until,
            include_null_keys=include_null_keys,
        )
        for set_node in node.subsequent_select_queries:
            set_node.select_query = _push_predicate(
                set_node.select_query,
                incremental_key=incremental_key,
                since=since,
                until=until,
                include_null_keys=include_null_keys,
            )
        return node

    key_expr = find_key_expression(node, incremental_key)
    if key_expr is None:
        raise IncrementalFilterError(f'Incremental key "{incremental_key}" is not one of this query\'s output columns.')

    node.where = _and(node.where, _window_predicate(key_expr, since, until, include_null_keys))
    return node


def _window_predicate(
    key: ast.Expr, since: IncrementalKeyValue | None, until: IncrementalKeyValue | None, include_null_keys: bool
) -> ast.Expr:
    bounds: list[ast.Expr] = [
        _compare(key, op, value)
        for op, value in ((ast.CompareOperationOp.GtEq, since), (ast.CompareOperationOp.Lt, until))
        if value is not None
    ]
    if not bounds:
        raise ValueError("A window needs at least one bound")
    bounded: ast.Expr = bounds[0] if len(bounds) == 1 else ast.And(exprs=bounds)
    if not include_null_keys:
        return bounded
    # isNull() rather than a compare with NULL: the printer treats a field over events.timestamp
    # as not nullable and prints equals(expr, NULL), which never matches.
    return ast.Or(exprs=[bounded, ast.Call(name="isNull", args=[clone_expr(key)])])


def _compare(key: ast.Expr, op: ast.CompareOperationOp, value: IncrementalKeyValue) -> ast.CompareOperation:
    return ast.CompareOperation(left=clone_expr(key), right=ast.Constant(value=value), op=op)


def wrap_with_incremental_guard(
    node: SelectLike,
    *,
    incremental_key: str,
    since: IncrementalKeyValue | None = None,
    until: IncrementalKeyValue | None = None,
    include_null_keys: bool = False,
) -> ast.SelectQuery:
    """Re-select ``node`` through ``*`` and filter on the key's output column.

    HogQL expands ``*`` to one column per name, so an output that repeats a name loses a column
    here unless its items already carry distinct aliases.
    """
    return ast.SelectQuery(
        select=[ast.Field(chain=["*"])],
        select_from=ast.JoinExpr(table=node, alias=GUARD_ALIAS),
        where=_window_predicate(ast.Field(chain=[GUARD_ALIAS, incremental_key]), since, until, include_null_keys),
    )


def _and(existing: Optional[ast.Expr], predicate: ast.Expr) -> ast.Expr:
    if existing is None:
        return predicate
    # Flatten rather than nest, so a query filtered on several runs does not accumulate depth.
    if isinstance(existing, ast.And):
        return ast.And(exprs=[*existing.exprs, predicate])
    return ast.And(exprs=[existing, predicate])
