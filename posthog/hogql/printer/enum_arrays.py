"""Provenance tracking and ClickHouse wrapping for Array(Enum) expressions.

ClickHouse rejects or mis-types default-element reads on Array(Enum) columns when the enum has no 0 value.
Tracking provenance across aliases, CTEs, subqueries, and array-preserving functions lets the ClickHouse
printer wrap those arrays with ``arrayMap(enum_item -> toString(enum_item), ...)`` before indexing.
"""

from collections.abc import Callable, Iterable
from typing import Any

from posthog.hogql import ast
from posthog.hogql.base import AST
from posthog.hogql.compilation import compilation_budget
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import EnumArrayDatabaseField
from posthog.hogql.visitor import TraversingVisitor

from posthog.dataclasses import frozen

# Functions that return the default array item when they find none, and the position of the array they return it from.
DEFAULT_ITEM_ARRAY_POSITION: dict[str, int] = {"arrayElement": 0, "arrayFirst": 1, "arrayLast": 1}

_ENUM_ARRAY_PRESERVING_FIRST_ARG = frozenset(
    {
        "arrayslice",
        "arrayreverse",
        "reverse",
        "arraydistinct",
        "arraypopback",
        "arraypopfront",
        "arraycompact",
        "arrayresize",
        "arrayrotateleft",
        "arrayrotateright",
        "any",
        "anylast",
        "argmin",
        "argmax",
    }
)
_ENUM_ARRAY_PRESERVING_HIGHER_ORDER = frozenset(
    {"arraysort", "arrayreversesort", "arrayfilter", "arrayfill", "arrayreversefill"}
)
_ENUM_ARRAY_PRESERVING_ALL_ARGS = frozenset(
    {"arrayconcat", "arrayintersect", "coalesce", "ifnull", "nullif", "assumenotnull"}
)


@frozen
class _ProvenanceResult:
    is_enum_array: bool
    min_cycle_depth: int | None = None


_IS_ENUM_ARRAY = _ProvenanceResult(is_enum_array=True)
_NOT_ENUM_ARRAY = _ProvenanceResult(is_enum_array=False)


@frozen
class _AliasEntry:
    expr: ast.Expr
    ctes: dict[str, ast.CTE]


@frozen
class _SelectExprMatch:
    index: int
    expr: ast.Expr


@frozen
class _CacheEntry:
    ref: Any
    is_enum_array: bool


def wrap_enum_array_as_strings(array: ast.Expr, stack: Iterable[AST]) -> ast.Call:
    """Wrap an Array(Enum) expression with arrayMap(enum_item -> toString(enum_item), array)."""
    used = {arg for node in stack if isinstance(node, ast.Lambda) for arg in node.args}
    name = "enum_item"
    suffix = 1
    while name in used:
        name = f"enum_item_{suffix}"
        suffix += 1
    item = ast.Field(chain=[name], type=ast.LambdaArgumentType(name=name))
    return ast.Call(
        name="arrayMap",
        args=[ast.Lambda(args=[name], expr=ast.Call(name="toString", args=[item])), array],
    )


def _check_compilation_budget() -> None:
    budget = compilation_budget.get()
    if budget is not None:
        budget.check_time()


def _conditional_branch_args(args: list[ast.Expr], start: int) -> list[ast.Expr]:
    value_args = list(args[start::2])
    if (len(args) - start) % 2 == 0:
        value_args.append(args[-1])
    return value_args


def _any_provenance(outcomes: Iterable[_ProvenanceResult]) -> _ProvenanceResult:
    min_cycle_depth: int | None = None
    for outcome in outcomes:
        if outcome.is_enum_array:
            return _IS_ENUM_ARRAY
        if outcome.min_cycle_depth is not None and (
            min_cycle_depth is None or outcome.min_cycle_depth < min_cycle_depth
        ):
            min_cycle_depth = outcome.min_cycle_depth
    return (
        _NOT_ENUM_ARRAY
        if min_cycle_depth is None
        else _ProvenanceResult(is_enum_array=False, min_cycle_depth=min_cycle_depth)
    )


def _select_expr_alias(expr: ast.Expr, target_type: ast.Type | None, name: str) -> str | None:
    if target_type is not None and expr.type is target_type:
        return name
    if isinstance(expr.type, ast.FieldAliasType):
        return expr.type.alias
    if isinstance(expr.type, ast.FieldType | ast.ExpressionFieldType):
        return expr.type.name
    if isinstance(expr, ast.Alias):
        return expr.alias
    return None


def _leftmost_select_query(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery:
    while isinstance(node, ast.SelectSetQuery):
        node = node.initial_select_query
    return node


class _ScopeRegistrar(TraversingVisitor):
    """Collects non-hidden aliases in one SelectQuery scope and delegates nested queries."""

    def __init__(self, tracker: "EnumArrayTracker", ctes: dict[str, ast.CTE]) -> None:
        super().__init__()
        self.tracker = tracker
        self.ctes = ctes

    def visit_query_children(self, node: ast.SelectQuery) -> None:
        super().visit_select_query(node)

    def visit_cte(self, node: ast.CTE) -> None:
        return

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.tracker.register_query_node(node, self.ctes)

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.tracker.register_query_node(node, self.ctes)

    def visit_alias(self, node: ast.Alias) -> None:
        if not node.hidden and node.type is not None and not isinstance(node.type, ast.ArrayJoinAliasType):
            self.tracker.record_alias(node.type, node.expr, self.ctes)
        super().visit_alias(node)


class EnumArrayTracker:
    """Tracks whether printed HogQL expressions originate from an Array(Enum) database column."""

    def __init__(self, context: HogQLContext, stack: Iterable[AST] = ()) -> None:
        self.context = context
        self._query_nodes_by_type: dict[int, ast.SelectQuery | ast.SelectSetQuery] = {}
        self._query_ctes: dict[int, dict[str, ast.CTE]] = {}
        self._cte_outer_ctes: dict[int, dict[str, ast.CTE]] = {}
        self._alias_exprs_by_type: dict[int, _AliasEntry] = {}
        self._cache: dict[Any, _CacheEntry] = {}
        self._registered_query_nodes: set[int] = set()
        for stack_node in stack:
            if isinstance(stack_node, ast.SelectQuery | ast.SelectSetQuery):
                self.register_query_node(stack_node)

    def record_alias(self, alias_type: ast.Type, expr: ast.Expr, ctes: dict[str, ast.CTE]) -> None:
        self._alias_exprs_by_type[id(alias_type)] = _AliasEntry(expr=expr, ctes=ctes)

    def register_query_node(
        self,
        node: ast.SelectQuery | ast.SelectSetQuery,
        outer_ctes: dict[str, ast.CTE] | None = None,
    ) -> None:
        """Index aliases, CTEs, and nested queries reachable from ``node`` with static lexical CTE scopes."""
        node_id = id(node)
        if node_id in self._registered_query_nodes:
            return
        self._registered_query_nodes.add(node_id)
        if node.type is not None:
            self._query_nodes_by_type.setdefault(id(node.type), node)
        base_ctes = dict(outer_ctes) if outer_ctes is not None else {}
        if isinstance(node, ast.SelectQuery):
            self._register_select_query(node, base_ctes)
        else:
            self._register_select_set_query(node, base_ctes)

    def _register_select_query(self, node: ast.SelectQuery, outer_ctes: dict[str, ast.CTE]) -> None:
        current_ctes = dict(outer_ctes)
        for cte_name, cte in (node.ctes or {}).items():
            cte_env = dict(current_ctes)
            self._cte_outer_ctes[id(cte)] = cte_env
            self._register_cte_expr(cte, cte_env)
            current_ctes[cte_name] = cte
        self._query_ctes[id(node)] = current_ctes
        _ScopeRegistrar(self, current_ctes).visit_query_children(node)

    def _register_cte_expr(self, cte: ast.CTE, cte_env: dict[str, ast.CTE]) -> None:
        if cte.cte_type == "column":
            _ScopeRegistrar(self, cte_env).visit(cte.expr)
        elif cte.recursive and isinstance(cte.expr, ast.SelectSetQuery):
            self._register_select_set_query(cte.expr, cte_env, recursive_cte=cte)
        elif isinstance(cte.expr, ast.SelectQuery | ast.SelectSetQuery):
            self.register_query_node(cte.expr, cte_env)

    def _register_select_set_query(
        self,
        node: ast.SelectSetQuery,
        outer_ctes: dict[str, ast.CTE],
        recursive_cte: ast.CTE | None = None,
    ) -> None:
        self._registered_query_nodes.add(id(node))
        if node.type is not None:
            self._query_nodes_by_type.setdefault(id(node.type), node)
        self._query_ctes[id(node)] = outer_ctes
        self.register_query_node(node.initial_select_query, outer_ctes)
        if isinstance(node.initial_select_query, ast.SelectQuery):
            subsequent_ctes = dict(self._query_ctes.get(id(node.initial_select_query), outer_ctes))
        else:
            subsequent_ctes = dict(outer_ctes)
        if recursive_cte is not None:
            subsequent_ctes[recursive_cte.name] = recursive_cte
        for sub in node.subsequent_select_queries:
            self.register_query_node(sub.select_query, subsequent_ctes)
        registrar = _ScopeRegistrar(self, outer_ctes)
        if node.limit is not None:
            registrar.visit(node.limit)
        if node.offset is not None:
            registrar.visit(node.offset)

    def _ctes_for_stack(self, stack: Iterable[AST]) -> dict[str, ast.CTE]:
        stack_list = list(stack)
        for node in reversed(stack_list):
            if isinstance(node, ast.CTE):
                return self._cte_outer_ctes.get(id(node), {})
            if isinstance(node, ast.SelectQuery | ast.SelectSetQuery):
                return self._query_ctes.get(id(node), {})
        return {}

    def is_enum_array_expr(self, expr: ast.Expr, stack: Iterable[AST] = ()) -> bool:
        """Return whether ``expr`` may evaluate to an Array(Enum) column value."""
        return self._check_expr(expr, {}, self._ctes_for_stack(stack)).is_enum_array

    def _memoized_check(
        self,
        key: Any,
        strong_ref: Any,
        active_depth: dict[Any, int],
        compute: Callable[[], _ProvenanceResult],
    ) -> _ProvenanceResult:
        cached = self._cache.get(key)
        if cached is not None:
            return _IS_ENUM_ARRAY if cached.is_enum_array else _NOT_ENUM_ARRAY
        depth = active_depth.get(key)
        if depth is not None:
            return _ProvenanceResult(is_enum_array=False, min_cycle_depth=depth)
        my_depth = len(active_depth)
        active_depth[key] = my_depth
        try:
            outcome = compute()
        finally:
            active_depth.pop(key, None)
        if outcome.is_enum_array:
            self._cache[key] = _CacheEntry(ref=strong_ref, is_enum_array=True)
            return _IS_ENUM_ARRAY
        if outcome.min_cycle_depth is None or outcome.min_cycle_depth >= my_depth:
            self._cache[key] = _CacheEntry(ref=strong_ref, is_enum_array=False)
            return _NOT_ENUM_ARRAY
        return outcome

    def _check_expr(
        self,
        expr: ast.Expr,
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        return self._memoized_check(
            ("e", id(expr)),
            expr,
            active_depth,
            lambda: self._eval_expr(expr, active_depth, ctes),
        )

    def _eval_expr(
        self,
        expr: ast.Expr,
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        if isinstance(expr, ast.ArraySlice):
            return self._check_expr(expr.array, active_depth, ctes)
        if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
            self.register_query_node(expr, ctes)
            return self._check_query_node_at_position(expr, 0, active_depth)
        if isinstance(expr, ast.Call):
            return self._eval_call(expr, active_depth, ctes)
        return self._check_type(expr.type, active_depth, ctes)

    def _eval_call(
        self,
        expr: ast.Call,
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        name = expr.name.lower()
        if name in _ENUM_ARRAY_PRESERVING_FIRST_ARG and expr.args:
            return self._check_expr(expr.args[0], active_depth, ctes)
        if name in _ENUM_ARRAY_PRESERVING_HIGHER_ORDER and expr.args:
            arg_index = 1 if isinstance(expr.args[0], ast.Lambda) else 0
            if arg_index < len(expr.args):
                return self._check_expr(expr.args[arg_index], active_depth, ctes)
            return _NOT_ENUM_ARRAY
        if name in _ENUM_ARRAY_PRESERVING_ALL_ARGS:
            return self._any_exprs(expr.args, active_depth, ctes)
        if name == "if" and len(expr.args) >= 3:
            return self._any_exprs(expr.args[1:3], active_depth, ctes)
        if name == "multiif" and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=1), active_depth, ctes)
        if name in {"_casewithexpression", "casewithexpression"} and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=2), active_depth, ctes)
        return _NOT_ENUM_ARRAY

    def _any_exprs(
        self,
        exprs: Iterable[ast.Expr],
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        return _any_provenance(self._check_expr(expr, active_depth, ctes) for expr in exprs)

    def _check_query_node_at_position(
        self,
        node: ast.SelectQuery | ast.SelectSetQuery,
        position: int,
        active_depth: dict[Any, int],
    ) -> _ProvenanceResult:
        if isinstance(node, ast.SelectQuery):
            if position >= len(node.select):
                return _NOT_ENUM_ARRAY
            return self._check_expr(node.select[position], active_depth, self._query_ctes.get(id(node), {}))
        return _any_provenance(
            self._check_query_node_at_position(branch, position, active_depth) for branch in node.select_queries()
        )

    def _check_type(
        self,
        type: ast.Type | None,
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        # An array join alias holds one item, not the array.
        if isinstance(type, ast.FieldAliasType) and not isinstance(type, ast.ArrayJoinAliasType):
            return self._check_field_alias_type(type, active_depth, ctes)
        if not isinstance(type, ast.FieldType):
            return _NOT_ENUM_ARRAY
        table_type = type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if isinstance(table_type, ast.CTETableType | ast.SelectQueryAliasType | ast.SelectViewType):
            table_type = table_type.select_query_type
        if isinstance(table_type, ast.BaseTableType):
            return (
                _IS_ENUM_ARRAY
                if isinstance(type.resolve_database_field(self.context), EnumArrayDatabaseField)
                else _NOT_ENUM_ARRAY
            )
        return self._check_subquery_column(table_type, type.name, active_depth)

    def _check_field_alias_type(
        self,
        field_alias: ast.FieldAliasType,
        active_depth: dict[Any, int],
        ctes: dict[str, ast.CTE],
    ) -> _ProvenanceResult:
        alias_entry = self._alias_exprs_by_type.get(id(field_alias))
        if alias_entry is not None:
            return self._memoized_check(
                ("a", id(field_alias)),
                field_alias,
                active_depth,
                lambda: self._check_expr(alias_entry.expr, active_depth, alias_entry.ctes),
            )
        if not isinstance(field_alias.type, ast.LambdaArgumentType):
            cte = ctes.get(field_alias.alias)
            if cte is not None and cte.cte_type == "column":
                cte_env = self._cte_outer_ctes.get(id(cte), {})
                return self._memoized_check(
                    ("cte", id(cte)),
                    cte,
                    active_depth,
                    lambda: self._check_expr(cte.expr, active_depth, cte_env),
                )
        return self._check_type(field_alias.type, active_depth, ctes)

    @staticmethod
    def _find_select_expr_and_index(
        select_query: ast.SelectQuery, query_type: ast.SelectQueryType, name: str
    ) -> _SelectExprMatch | None:
        target_type = query_type.columns.get(name)
        match: _SelectExprMatch | None = None
        match_visible = False
        match_is_alias = False
        for index, expr in enumerate(select_query.select):
            if _select_expr_alias(expr, target_type, name) != name:
                continue
            is_hidden = isinstance(expr, ast.Alias) and expr.hidden
            is_defining_alias = isinstance(expr, ast.Alias) and not expr.hidden
            if (not is_hidden and (not match_is_alias or is_defining_alias)) or (is_hidden and not match_visible):
                match = _SelectExprMatch(index=index, expr=expr)
                match_visible = not is_hidden
                match_is_alias = is_defining_alias
        return match

    def _check_subquery_column(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        active_depth: dict[Any, int],
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        return self._memoized_check(
            ("q", id(query), name),
            query,
            active_depth,
            lambda: self._eval_subquery_column(query, name, active_depth),
        )

    def _eval_subquery_column(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        active_depth: dict[Any, int],
    ) -> _ProvenanceResult:
        query_node = self._query_nodes_by_type.get(id(query))
        if isinstance(query, ast.SelectQueryType):
            if isinstance(query_node, ast.SelectQuery):
                query_ctes = self._query_ctes.get(id(query_node), {})
                match = self._find_select_expr_and_index(query_node, query, name)
                if match is not None:
                    return self._check_expr(match.expr, active_depth, query_ctes)
                return self._check_type(query.columns.get(name), active_depth, query_ctes)
            return self._check_type(query.columns.get(name), active_depth, {})
        return self._check_set_query_column(
            query,
            query_node if isinstance(query_node, ast.SelectSetQuery) else None,
            name,
            active_depth,
        )

    def _check_set_query_column(
        self,
        query: ast.SelectSetQueryType,
        query_node: ast.SelectSetQuery | None,
        name: str,
        active_depth: dict[Any, int],
    ) -> _ProvenanceResult:
        if query_node is not None:
            first_query = _leftmost_select_query(query_node)
            if isinstance(first_query.type, ast.SelectQueryType):
                match = self._find_select_expr_and_index(first_query, first_query.type, name)
                if match is not None:
                    return self._check_query_node_at_position(query_node, match.index, active_depth)

        # UNION takes names from the first branch and matches subsequent columns by position.
        for names in zip(*(branch.columns for branch in query.types)):
            if names[0] == name:
                return _any_provenance(
                    self._check_subquery_column(branch, column, active_depth)
                    for branch, column in zip(query.types, names)
                )
        return _NOT_ENUM_ARRAY
