"""Provenance tracking and ClickHouse wrapping for Array(Enum) expressions.

ClickHouse rejects or mis-types default-element reads on Array(Enum) columns when the enum has no 0 value.
Tracking provenance across aliases, CTEs, subqueries, and array-preserving functions lets the ClickHouse
printer wrap those arrays with ``arrayMap(enum_item -> toString(enum_item), ...)`` before indexing.
"""

from collections.abc import Callable, Iterable
from dataclasses import field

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
class _ScopeEnv:
    ctes: dict[str, ast.CTE]
    local_aliases: dict[str, ast.Expr] = field(default_factory=dict)
    local_alias_names: frozenset[str] = frozenset()


_EMPTY_ENV = _ScopeEnv(ctes={})


@frozen
class _AliasEntry:
    expr: ast.Expr
    env: _ScopeEnv


@frozen
class _SelectExprMatch:
    index: int
    expr: ast.Expr


type _CacheKey = tuple[str, int] | tuple[str, int, str]


@frozen
class _CacheEntry:
    ref: object
    is_enum_array: bool


@frozen
class _SCCFrame:
    key: _CacheKey
    ref: object


class _TraversalState:
    def __init__(self) -> None:
        self.next_index: int = 0
        self.active_index: dict[_CacheKey, int] = {}
        self.scc_stack: list[_SCCFrame] = []
        self.scc_low: dict[_CacheKey, int] = {}

    def pop_scc(self, mark: int) -> list[_SCCFrame]:
        frames = self.scc_stack[mark:]
        del self.scc_stack[mark:]
        for frame in frames:
            self.scc_low.pop(frame.key, None)
        return frames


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


def _select_expr_alias(expr: ast.Expr) -> str | None:
    if isinstance(expr, ast.Alias):
        return expr.alias
    if isinstance(expr.type, ast.FieldAliasType):
        return expr.type.alias
    if isinstance(expr.type, ast.FieldType | ast.ExpressionFieldType):
        return expr.type.name
    return None


def _fallback_select_expr_match(
    select_query: ast.SelectQuery, query_type: ast.SelectQueryType, name: str
) -> _SelectExprMatch | None:
    if name not in query_type.columns:
        return None
    if len(query_type.columns) == len(select_query.select):
        index = list(query_type.columns).index(name)
        return _SelectExprMatch(index=index, expr=select_query.select[index])
    target_type = query_type.columns[name]
    for index, expr in enumerate(select_query.select):
        if expr.type is target_type:
            return _SelectExprMatch(index=index, expr=expr)
    return None


def _leftmost_select_query(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery:
    while isinstance(node, ast.SelectSetQuery):
        node = node.initial_select_query
    return node


class _ScopeRegistrar(TraversingVisitor):
    """Collects non-hidden aliases in one SelectQuery scope and delegates nested queries."""

    def __init__(
        self,
        tracker: "EnumArrayTracker",
        ctes: dict[str, ast.CTE],
        env: _ScopeEnv | None = None,
    ) -> None:
        super().__init__()
        self.tracker = tracker
        self.ctes = ctes
        self.env = env
        self.recorded_aliases: list[tuple[ast.Type, ast.Expr]] = []
        self.local_aliases: dict[str, ast.Expr] = {}
        self._in_lambda = False

    def visit_query_children(self, node: ast.SelectQuery) -> None:
        super().visit_select_query(node)

    def visit_cte(self, node: ast.CTE) -> None:
        return

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.tracker.register_query_node(node, self.ctes)

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.tracker.register_query_node(node, self.ctes)

    def visit_lambda(self, node: ast.Lambda) -> None:
        previous = self._in_lambda
        self._in_lambda = True
        try:
            super().visit_lambda(node)
        finally:
            self._in_lambda = previous

    def visit_alias(self, node: ast.Alias) -> None:
        if (
            not node.hidden
            and isinstance(node.type, ast.FieldAliasType)
            and not isinstance(node.type, ast.ArrayJoinAliasType)
            and node.type is not node.expr.type
            and node.type.alias == node.alias
        ):
            if self.env is not None:
                self.tracker.record_alias(node.type, node.expr, self.env)
            else:
                self.recorded_aliases.append((node.type, node.expr))
                if not self._in_lambda:
                    self.local_aliases[node.alias] = node.expr
        super().visit_alias(node)


class EnumArrayTracker:
    """Tracks whether printed HogQL expressions originate from an Array(Enum) database column."""

    def __init__(self, context: HogQLContext, stack: Iterable[AST] = ()) -> None:
        self.context = context
        self._query_nodes_by_type: dict[int, ast.SelectQuery | ast.SelectSetQuery] = {}
        self._query_envs: dict[int, _ScopeEnv] = {}
        self._cte_outer_envs: dict[int, _ScopeEnv] = {}
        self._alias_exprs_by_type: dict[int, _AliasEntry] = {}
        self._cache: dict[_CacheKey, _CacheEntry] = {}
        self._registered_query_nodes: set[int] = set()
        for stack_node in stack:
            self.register_query_node(stack_node)

    def record_alias(self, alias_type: ast.Type, expr: ast.Expr, env: _ScopeEnv) -> None:
        self._alias_exprs_by_type[id(alias_type)] = _AliasEntry(expr=expr, env=env)

    def register_query_node(
        self,
        node: AST,
        outer_ctes: dict[str, ast.CTE] | None = None,
    ) -> None:
        """Index aliases, CTEs, and nested queries reachable from ``node`` with static lexical CTE scopes."""
        if not isinstance(node, ast.SelectQuery | ast.SelectSetQuery):
            return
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
            cte_env = _ScopeEnv(ctes=dict(current_ctes))
            self._cte_outer_envs[id(cte)] = cte_env
            self._register_cte_expr(cte, cte_env)
            current_ctes[cte_name] = cte
        registrar = _ScopeRegistrar(self, current_ctes)
        registrar.visit_query_children(node)
        array_join_names = {
            expr.alias
            for expr in (node.array_join_list or ())
            if isinstance(expr, ast.Alias) and isinstance(expr.type, ast.ArrayJoinAliasType)
        }
        type_alias_names = node.type.aliases.keys() if isinstance(node.type, ast.SelectQueryType) else ()
        env = _ScopeEnv(
            ctes=current_ctes,
            local_aliases=registrar.local_aliases,
            local_alias_names=frozenset(registrar.local_aliases.keys() | type_alias_names | array_join_names),
        )
        self._query_envs[id(node)] = env
        for alias_type, alias_expr in registrar.recorded_aliases:
            self.record_alias(alias_type, alias_expr, env)

    def _register_cte_expr(self, cte: ast.CTE, cte_env: _ScopeEnv) -> None:
        if cte.cte_type == "column":
            _ScopeRegistrar(self, cte_env.ctes, env=cte_env).visit(cte.expr)
        elif cte.recursive and isinstance(cte.expr, ast.SelectSetQuery):
            self._register_select_set_query(cte.expr, cte_env.ctes, recursive_cte=cte)
        elif isinstance(cte.expr, ast.SelectQuery | ast.SelectSetQuery):
            self.register_query_node(cte.expr, cte_env.ctes)

    def _register_select_set_query(
        self,
        node: ast.SelectSetQuery,
        outer_ctes: dict[str, ast.CTE],
        recursive_cte: ast.CTE | None = None,
    ) -> None:
        self._registered_query_nodes.add(id(node))
        if node.type is not None:
            self._query_nodes_by_type.setdefault(id(node.type), node)
        self.register_query_node(node.initial_select_query, outer_ctes)
        if isinstance(node.initial_select_query, ast.SelectQuery):
            limit_ctes = dict(self._query_envs.get(id(node.initial_select_query), _EMPTY_ENV).ctes)
        else:
            limit_ctes = dict(outer_ctes)
        limit_env = _ScopeEnv(ctes=limit_ctes)
        self._query_envs[id(node)] = limit_env
        subsequent_ctes = dict(limit_ctes)
        if recursive_cte is not None:
            subsequent_ctes[recursive_cte.name] = recursive_cte
        for sub in node.subsequent_select_queries:
            self.register_query_node(sub.select_query, subsequent_ctes)
        registrar = _ScopeRegistrar(self, limit_ctes, env=limit_env)
        if node.limit is not None:
            registrar.visit(node.limit)
        if node.offset is not None:
            registrar.visit(node.offset)

    def _env_for_stack(self, stack: Iterable[AST]) -> _ScopeEnv:
        stack_list = list(stack)
        for node in reversed(stack_list):
            if isinstance(node, ast.CTE):
                return self._cte_outer_envs.get(id(node), _EMPTY_ENV)
            if isinstance(node, ast.SelectQuery | ast.SelectSetQuery):
                return self._query_envs.get(id(node), _EMPTY_ENV)
        return _EMPTY_ENV

    def is_enum_array_expr(self, expr: ast.Expr, stack: Iterable[AST] = ()) -> bool:
        """Return whether ``expr`` may evaluate to an Array(Enum) column value."""
        return self._check_expr(expr, _TraversalState(), self._env_for_stack(stack)).is_enum_array

    def _memoized_check(
        self,
        key: _CacheKey,
        strong_ref: object,
        state: _TraversalState,
        compute: Callable[[], _ProvenanceResult],
    ) -> _ProvenanceResult:
        cached = self._cache.get(key)
        if cached is not None:
            return _IS_ENUM_ARRAY if cached.is_enum_array else _NOT_ENUM_ARRAY
        active_idx = state.active_index.get(key)
        if active_idx is not None:
            return _ProvenanceResult(is_enum_array=False, min_cycle_depth=active_idx)
        low_idx = state.scc_low.get(key)
        if low_idx is not None:
            return _ProvenanceResult(is_enum_array=False, min_cycle_depth=low_idx)
        my_index = state.next_index
        state.next_index += 1
        scc_mark = len(state.scc_stack)
        state.active_index[key] = my_index
        state.scc_stack.append(_SCCFrame(key=key, ref=strong_ref))
        try:
            outcome = compute()
        finally:
            state.active_index.pop(key, None)
        if outcome.is_enum_array:
            state.pop_scc(scc_mark)
            self._cache[key] = _CacheEntry(ref=strong_ref, is_enum_array=True)
            return _IS_ENUM_ARRAY
        if outcome.min_cycle_depth is None or outcome.min_cycle_depth >= my_index:
            for frame in state.pop_scc(scc_mark):
                self._cache[frame.key] = _CacheEntry(ref=frame.ref, is_enum_array=False)
            return _NOT_ENUM_ARRAY
        state.scc_low[key] = outcome.min_cycle_depth
        return outcome

    def _check_expr(
        self,
        expr: ast.Expr,
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        while isinstance(expr, ast.Alias):
            expr = expr.expr
        return self._memoized_check(
            ("e", id(expr)),
            expr,
            state,
            lambda: self._eval_expr(expr, state, env),
        )

    def _eval_expr(
        self,
        expr: ast.Expr,
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        if isinstance(expr, ast.ArraySlice):
            return self._check_expr(expr.array, state, env)
        if isinstance(expr, ast.SelectQuery | ast.SelectSetQuery):
            self.register_query_node(expr, env.ctes)
            return self._check_query_node_at_position(expr, 0, state)
        if isinstance(expr, ast.Call):
            return self._eval_call(expr, state, env)
        return self._check_type(expr.type, state, env)

    def _eval_call(
        self,
        expr: ast.Call,
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        name = expr.name.lower()
        if name in _ENUM_ARRAY_PRESERVING_FIRST_ARG and expr.args:
            return self._check_expr(expr.args[0], state, env)
        if name in _ENUM_ARRAY_PRESERVING_HIGHER_ORDER and expr.args:
            arg_index = 1 if isinstance(expr.args[0], ast.Lambda) else 0
            if arg_index < len(expr.args):
                return self._check_expr(expr.args[arg_index], state, env)
            return _NOT_ENUM_ARRAY
        if name in _ENUM_ARRAY_PRESERVING_ALL_ARGS:
            return self._any_exprs(expr.args, state, env)
        if name == "if" and len(expr.args) >= 3:
            return self._any_exprs(expr.args[1:3], state, env)
        if name == "multiif" and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=1), state, env)
        if name in {"_casewithexpression", "casewithexpression"} and len(expr.args) >= 3:
            return self._any_exprs(_conditional_branch_args(expr.args, start=2), state, env)
        return _NOT_ENUM_ARRAY

    def _any_exprs(
        self,
        exprs: Iterable[ast.Expr],
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        return _any_provenance(self._check_expr(expr, state, env) for expr in exprs)

    def _check_query_node_at_position(
        self,
        node: ast.SelectQuery | ast.SelectSetQuery,
        position: int,
        state: _TraversalState,
    ) -> _ProvenanceResult:
        if isinstance(node, ast.SelectQuery):
            if position >= len(node.select):
                return _NOT_ENUM_ARRAY
            return self._check_expr(node.select[position], state, self._query_envs.get(id(node), _EMPTY_ENV))
        return _any_provenance(
            self._check_query_node_at_position(branch, position, state) for branch in node.select_queries()
        )

    def _check_type(
        self,
        type: ast.Type | None,
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        # An array join alias holds one item, not the array.
        if isinstance(type, ast.FieldAliasType) and not isinstance(type, ast.ArrayJoinAliasType):
            return self._check_field_alias_type(type, state, env)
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
        return self._check_subquery_column(table_type, type.name, state)

    def _check_field_alias_type(
        self,
        field_alias: ast.FieldAliasType,
        state: _TraversalState,
        env: _ScopeEnv,
    ) -> _ProvenanceResult:
        alias_entry = self._alias_exprs_by_type.get(id(field_alias))
        if alias_entry is not None:
            return self._memoized_check(
                ("a", id(field_alias)),
                field_alias,
                state,
                lambda: self._check_expr(alias_entry.expr, state, alias_entry.env),
            )
        if not isinstance(field_alias.type, ast.LambdaArgumentType):
            local_expr = env.local_aliases.get(field_alias.alias)
            if local_expr is not None:
                return self._memoized_check(
                    ("a", id(field_alias)),
                    field_alias,
                    state,
                    lambda: self._check_expr(local_expr, state, env),
                )
            if field_alias.alias not in env.local_alias_names:
                cte = env.ctes.get(field_alias.alias)
                if cte is not None and cte.cte_type == "column":
                    cte_env = self._cte_outer_envs.get(id(cte), _EMPTY_ENV)
                    return self._memoized_check(
                        ("cte", id(cte)),
                        cte,
                        state,
                        lambda: self._check_expr(cte.expr, state, cte_env),
                    )
        return self._check_type(field_alias.type, state, env)

    @staticmethod
    def _find_select_expr_and_index(
        select_query: ast.SelectQuery, query_type: ast.SelectQueryType, name: str
    ) -> _SelectExprMatch | None:
        match: _SelectExprMatch | None = None
        match_visible = False
        match_is_alias = False
        for index, expr in enumerate(select_query.select):
            if _select_expr_alias(expr) != name:
                continue
            is_hidden = isinstance(expr, ast.Alias) and expr.hidden
            is_defining_alias = isinstance(expr, ast.Alias) and not expr.hidden
            if (not is_hidden and (not match_is_alias or is_defining_alias)) or (is_hidden and not match_visible):
                match = _SelectExprMatch(index=index, expr=expr)
                match_visible = not is_hidden
                match_is_alias = is_defining_alias
        if match is not None:
            return match
        return _fallback_select_expr_match(select_query, query_type, name)

    def _check_subquery_column(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        state: _TraversalState,
    ) -> _ProvenanceResult:
        _check_compilation_budget()
        return self._memoized_check(
            ("q", id(query), name),
            query,
            state,
            lambda: self._eval_subquery_column(query, name, state),
        )

    def _eval_subquery_column(
        self,
        query: ast.SelectQueryType | ast.SelectSetQueryType,
        name: str,
        state: _TraversalState,
    ) -> _ProvenanceResult:
        query_node = self._query_nodes_by_type.get(id(query))
        if isinstance(query, ast.SelectQueryType):
            if isinstance(query_node, ast.SelectQuery):
                query_env = self._query_envs.get(id(query_node), _EMPTY_ENV)
                match = self._find_select_expr_and_index(query_node, query, name)
                if match is not None:
                    return self._check_expr(match.expr, state, query_env)
                return self._check_type(query.columns.get(name), state, query_env)
            return self._check_type(query.columns.get(name), state, _EMPTY_ENV)
        return self._check_set_query_column(
            query,
            query_node if isinstance(query_node, ast.SelectSetQuery) else None,
            name,
            state,
        )

    def _check_set_query_column(
        self,
        query: ast.SelectSetQueryType,
        query_node: ast.SelectSetQuery | None,
        name: str,
        state: _TraversalState,
    ) -> _ProvenanceResult:
        if query_node is not None:
            first_query = _leftmost_select_query(query_node)
            if isinstance(first_query.type, ast.SelectQueryType):
                match = self._find_select_expr_and_index(first_query, first_query.type, name)
                if match is not None:
                    return self._check_query_node_at_position(query_node, match.index, state)

        # UNION takes names from the first branch and matches subsequent columns by position.
        for names in zip(*(branch.columns for branch in query.types)):
            if names[0] == name:
                return _any_provenance(
                    self._check_subquery_column(branch, column, state) for branch, column in zip(query.types, names)
                )
        return _NOT_ENUM_ARRAY
