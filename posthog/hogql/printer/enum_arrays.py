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
from posthog.hogql.resolver_utils import extract_select_queries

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
    hit_cycle: bool = False


_IS_ENUM_ARRAY = _ProvenanceResult(is_enum_array=True)
_NOT_ENUM_ARRAY = _ProvenanceResult(is_enum_array=False)
_CYCLE_HIT = _ProvenanceResult(is_enum_array=False, hit_cycle=True)


@frozen
class _AliasEntry:
    expr: ast.Expr
    owner_query: ast.SelectQuery


@frozen
class _SelectExprMatch:
    index: int
    expr: ast.Expr


@frozen
class _ScalarCTEMatch:
    cte: ast.CTE
    owner_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...]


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


def _ctes_from_query_node(node: AST) -> dict[str, ast.CTE] | None:
    while isinstance(node, ast.SelectSetQuery):
        node = node.initial_select_query
    if isinstance(node, ast.SelectQuery):
        return node.ctes
    return None


def _conditional_branch_args(args: list[ast.Expr], start: int) -> list[ast.Expr]:
    value_args = list(args[start::2])
    if (len(args) - start) % 2 == 0:
        value_args.append(args[-1])
    return value_args


def _any_provenance(outcomes: Iterable[_ProvenanceResult]) -> _ProvenanceResult:
    any_hit_cycle = False
    for outcome in outcomes:
        if outcome.is_enum_array:
            return _IS_ENUM_ARRAY
        any_hit_cycle = any_hit_cycle or outcome.hit_cycle
    return _CYCLE_HIT if any_hit_cycle else _NOT_ENUM_ARRAY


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


class EnumArrayTracker:
    """Tracks whether printed HogQL expressions originate from an Array(Enum) database column."""

    def __init__(self, context: HogQLContext, stack: Iterable[AST] = ()) -> None:
        self.context = context
        self._query_nodes_by_type: dict[int, ast.SelectQuery | ast.SelectSetQuery] = {}
        self._alias_exprs_by_type: dict[int, _AliasEntry] = {}
        self._cache: dict[Any, _CacheEntry] = {}
        self._registered_query_nodes: set[int] = set()
        for stack_node in stack:
            if isinstance(stack_node, ast.SelectQuery | ast.SelectSetQuery):
                self.register_query_node(stack_node)

    def register_query_node(self, node: ast.SelectQuery | ast.SelectSetQuery) -> None:
        """Index select aliases, CTEs, and subquery nodes reachable from ``node``."""
        node_id = id(node)
        if node_id in self._registered_query_nodes:
            return
        self._registered_query_nodes.add(node_id)
        if node.type is not None:
            self._query_nodes_by_type.setdefault(id(node.type), node)
        if isinstance(node, ast.SelectQuery):
            self._register_select_query(node)
        else:
            for branch in node.select_queries():
                self.register_query_node(branch)

    def _register_select_query(self, node: ast.SelectQuery) -> None:
        for expr in node.select:
            if isinstance(expr, ast.Alias) and not expr.hidden and expr.type is not None:
                self._alias_exprs_by_type[id(expr.type)] = _AliasEntry(expr=expr.expr, owner_query=node)
        for cte in (node.ctes or {}).values():
            if isinstance(cte.expr, ast.SelectQuery | ast.SelectSetQuery):
                self.register_query_node(cte.expr)
        join = node.select_from
        while isinstance(join, ast.JoinExpr):
            if isinstance(join.table, ast.SelectQuery | ast.SelectSetQuery):
                self.register_query_node(join.table)
            join = join.next_join

    def is_enum_array_expr(self, expr: ast.Expr, stack: Iterable[AST] = ()) -> bool:
        """Return whether ``expr`` may evaluate to an Array(Enum) column value."""
        initial_scopes = tuple(node for node in stack if isinstance(node, ast.SelectQuery | ast.SelectSetQuery))
        return self._check_expr(expr, frozenset(), initial_scopes).is_enum_array

    def _memoized_check(
        self,
        key: Any,
        strong_ref: Any,
        seen: frozenset[Any],
        compute: Callable[[frozenset[Any]], _ProvenanceResult],
    ) -> _ProvenanceResult:
        cached = self._cache.get(key)
        if cached is not None:
            return _IS_ENUM_ARRAY if cached.is_enum_array else _NOT_ENUM_ARRAY
        if key in seen:
            return _CYCLE_HIT
        outcome = compute(seen | {key})
        if outcome.is_enum_array or not outcome.hit_cycle:
            self._cache[key] = _CacheEntry(ref=strong_ref, is_enum_array=outcome.is_enum_array)
        return _IS_ENUM_ARRAY if outcome.is_enum_array else outcome

    @staticmethod
    def _find_scalar_cte(
        name: str,
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ScalarCTEMatch | None:
        for idx in range(len(cte_scopes) - 1, -1, -1):
            ctes = _ctes_from_query_node(cte_scopes[idx])
            if ctes and name in ctes:
                cte = ctes[name]
                if cte.cte_type == "column":
                    return _ScalarCTEMatch(cte=cte, owner_scopes=cte_scopes[: idx + 1])
                return None
        return None

    def _check_expr(
        self,
        expr: ast.Expr,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        return self._memoized_check(
            ("e", id(expr)),
            expr,
            seen,
            lambda next_seen: self._eval_expr(expr, next_seen, cte_scopes),
        )

    def _eval_expr(
        self,
        expr: ast.Expr,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        if isinstance(expr, ast.ArraySlice):
            return self._check_expr(expr.array, seen, cte_scopes)
        if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
            self.register_query_node(expr)
            return self._any_in_branches(list(extract_select_queries(expr)), 0, seen, cte_scopes)
        if isinstance(expr, ast.Call):
            return self._eval_call(expr, seen, cte_scopes)
        return self._check_type(expr.type, seen, cte_scopes)

    def _eval_call(
        self,
        expr: ast.Call,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        name = expr.name.lower()
        if name in _ENUM_ARRAY_PRESERVING_FIRST_ARG and expr.args:
            return self._check_expr(expr.args[0], seen, cte_scopes)
        if name in _ENUM_ARRAY_PRESERVING_HIGHER_ORDER and expr.args:
            arg_index = 1 if isinstance(expr.args[0], ast.Lambda) else 0
            if arg_index < len(expr.args):
                return self._check_expr(expr.args[arg_index], seen, cte_scopes)
            return _NOT_ENUM_ARRAY
        if name in _ENUM_ARRAY_PRESERVING_ALL_ARGS:
            return self._any_exprs(expr.args, seen, cte_scopes)
        if name == "if" and len(expr.args) >= 3:
            return self._any_exprs(expr.args[1:3], seen, cte_scopes)
        if name == "multiif" and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=1), seen, cte_scopes)
        if name in {"_casewithexpression", "casewithexpression"} and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=2), seen, cte_scopes)
        return _NOT_ENUM_ARRAY

    def _any_exprs(
        self,
        exprs: Iterable[ast.Expr],
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        return _any_provenance(self._check_expr(expr, seen, cte_scopes) for expr in exprs)

    def _any_in_branches(
        self,
        branches: list[ast.SelectQuery],
        position: int,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        if not branches:
            return _NOT_ENUM_ARRAY
        initial_query = branches[0]
        return _any_provenance(
            self._check_expr(
                branch.select[position],
                seen,
                (*cte_scopes, branch) if branch is initial_query else (*cte_scopes, initial_query, branch),
            )
            for branch in branches
            if position < len(branch.select)
        )

    def _check_type(
        self,
        type: ast.Type | None,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        # An array join alias holds one item, not the array.
        if isinstance(type, ast.FieldAliasType) and not isinstance(type, ast.ArrayJoinAliasType):
            return self._check_field_alias_type(type, seen, cte_scopes)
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
        return self._check_subquery_column(table_type, type.name, seen, cte_scopes)

    def _check_field_alias_type(
        self,
        field_alias: ast.FieldAliasType,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        alias_entry = self._alias_exprs_by_type.get(id(field_alias))
        if alias_entry is not None:
            owner_query = alias_entry.owner_query
            if owner_query in cte_scopes:
                alias_scopes = cte_scopes[: cte_scopes.index(owner_query) + 1]
            else:
                alias_scopes = (*cte_scopes, owner_query)
            return self._memoized_check(
                ("a", id(field_alias)),
                field_alias,
                seen,
                lambda next_seen: self._check_expr(alias_entry.expr, next_seen, alias_scopes),
            )
        if not isinstance(field_alias.type, ast.LambdaArgumentType):
            cte_match = self._find_scalar_cte(field_alias.alias, cte_scopes)
            if cte_match is not None:
                return self._memoized_check(
                    ("cte", id(cte_match.cte)),
                    cte_match.cte,
                    seen,
                    lambda next_seen: self._check_expr(cte_match.cte.expr, next_seen, cte_match.owner_scopes),
                )
        return self._check_type(field_alias.type, seen, cte_scopes)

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
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        return self._memoized_check(
            ("q", id(query), name),
            query,
            seen,
            lambda next_seen: self._eval_subquery_column(query, name, next_seen, cte_scopes),
        )

    def _eval_subquery_column(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        query_node = self._query_nodes_by_type.get(id(query))
        if isinstance(query, ast.SelectQueryType):
            if isinstance(query_node, ast.SelectQuery):
                sub_scopes = (*cte_scopes, query_node)
                match = self._find_select_expr_and_index(query_node, query, name)
                if match is not None:
                    return self._check_expr(match.expr, seen, sub_scopes)
                return self._check_type(query.columns.get(name), seen, sub_scopes)
            return self._check_type(query.columns.get(name), seen, cte_scopes)
        return self._check_set_query_column(
            query,
            query_node if isinstance(query_node, ast.SelectSetQuery) else None,
            name,
            seen,
            cte_scopes,
        )

    def _check_set_query_column(
        self,
        query: ast.SelectSetQueryType,
        query_node: ast.SelectSetQuery | None,
        name: str,
        seen: frozenset[Any],
        cte_scopes: tuple[ast.SelectQuery | ast.SelectSetQuery, ...],
    ) -> _ProvenanceResult:
        if query_node is not None:
            branches = list(extract_select_queries(query_node))
            if branches and isinstance(branches[0].type, ast.SelectQueryType):
                match = self._find_select_expr_and_index(branches[0], branches[0].type, name)
                if match is not None:
                    return self._any_in_branches(branches, match.index, seen, cte_scopes)

        # UNION takes names from the first branch and matches subsequent columns by position.
        for names in zip(*(branch.columns for branch in query.types)):
            if names[0] == name:
                return _any_provenance(
                    self._check_subquery_column(branch, column, seen, cte_scopes)
                    for branch, column in zip(query.types, names)
                )
        return _NOT_ENUM_ARRAY
