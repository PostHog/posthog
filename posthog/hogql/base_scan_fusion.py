from collections.abc import Sequence
from dataclasses import replace

from posthog.hogql import ast
from posthog.hogql.batch import BatchQueryResult
from posthog.hogql.cost.read_signature import read_signature
from posthog.hogql.functions.mapping import find_hogql_aggregation
from posthog.hogql.multi_query import ExecutionGroup, RuleProposals, RuleRejection, SharingQuery
from posthog.hogql.visitor import CloningVisitor, TraversingVisitor, clone_expr

from posthog.dataclasses import frozen

BASE_CTE = "__sharing_base"
MAX_GROUP_SIZE = 8

_EVENTS_CHAIN = ["events"]
_FUSABLE_AGGREGATES = frozenset({"count", "sum", "avg", "min", "max", "uniq", "uniqExact"})
_SET_OPERATORS = frozenset(
    {
        ast.CompareOperationOp.In,
        ast.CompareOperationOp.NotIn,
        ast.CompareOperationOp.GlobalIn,
        ast.CompareOperationOp.GlobalNotIn,
    }
)
_SET_FUNCTIONS = frozenset({"in", "notIn", "globalIn", "globalNotIn"})
_RANDOM_FUNCTIONS = frozenset({"rand", "rand32", "rand64", "randcanonical", "generateuuidv4", "generateuuidv7"})


class _Shape(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.selects = 0
        self.selects_outside_sets = 0
        self.aggregates = 0
        self._set_depth = 0
        self.unfilterable = False
        self.unsupported = False
        self.aggregate_depth = 0
        self.windows = 0

    def visit_window_function(self, node: ast.WindowFunction) -> None:
        self.windows += 1
        super().visit_window_function(node)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.selects += 1
        if self._set_depth == 0:
            self.selects_outside_sets += 1
        super().visit_select_query(node)

    def _visit_set_subquery(self, subquery: ast.SelectQuery) -> None:
        self._set_depth += 1
        self.visit(subquery)
        self._set_depth -= 1

    def visit_compare_operation(self, node: ast.CompareOperation) -> None:
        if node.op in _SET_OPERATORS and isinstance(node.right, ast.SelectQuery):
            self.visit(node.left)
            self._visit_set_subquery(node.right)
        else:
            super().visit_compare_operation(node)

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.unsupported = True

    def visit_placeholder(self, node: ast.Placeholder) -> None:
        self.unsupported = True

    def visit_call(self, node: ast.Call) -> None:
        if node.name in _SET_FUNCTIONS and len(node.args) == 2 and isinstance(node.args[1], ast.SelectQuery):
            self.visit(node.args[0])
            self._visit_set_subquery(node.args[1])
            return
        is_aggregate = find_hogql_aggregation(node.name) is not None
        if is_aggregate:
            self.aggregates += 1
            if self.aggregate_depth or not _takes_a_filter(node):
                self.unfilterable = True
            self.aggregate_depth += 1
        if node.name.lower() in _RANDOM_FUNCTIONS or node.name.lower() == "arrayjoin":
            self.unsupported = True
        super().visit_call(node)
        if is_aggregate:
            self.aggregate_depth -= 1


def _takes_a_filter(aggregate: ast.Call) -> bool:
    return (
        aggregate.name in _FUSABLE_AGGREGATES
        and not aggregate.params
        and not aggregate.within_group
        and aggregate.filter_expr is None
        and (not aggregate.distinct or aggregate.name == "count")
    )


class _FilterAggregates(CloningVisitor):
    """Give every aggregate the `-If` combinator, so it only sees the rows that pass one query's own filter."""

    def __init__(self, condition: ast.Expr) -> None:
        super().__init__(clear_types=True, clear_locations=True)
        self.condition = condition

    def visit_call(self, node: ast.Call) -> ast.Expr:
        if find_hogql_aggregation(node.name) is None:
            return super().visit_call(node)
        return ast.Call(
            name=f"{node.name}If",
            args=[*(clone_expr(argument) for argument in node.args), clone_expr(self.condition)],
            distinct=node.distinct,
        )


def _shape(node: ast.AST) -> _Shape:
    shape = _Shape()
    shape.visit(node)
    return shape


def _conjuncts(expr: ast.Expr | None) -> list[ast.Expr]:
    if expr is None:
        return []
    if isinstance(expr, ast.And):
        return [conjunct for part in expr.exprs for conjunct in _conjuncts(part)]
    if isinstance(expr, ast.Call) and expr.name == "and":
        return [conjunct for part in expr.args for conjunct in _conjuncts(part)]
    return [expr]


def _all_of(exprs: Sequence[ast.Expr]) -> ast.Expr | None:
    if not exprs:
        return None
    return clone_expr(exprs[0]) if len(exprs) == 1 else ast.And(exprs=[clone_expr(expr) for expr in exprs])


def _has_only_plain_clauses(node: ast.SelectQuery) -> bool:
    return not (
        node.ctes
        or node.distinct
        or node.array_join_op
        or node.array_join_list
        or node.window_exprs
        or node.prewhere is not None
        or node.having is not None
        or node.qualify is not None
        or node.group_by_mode
        or node.interpolate
        or node.limit_by is not None
        or node.limit_with_ties
        or node.limit_percent
        or node.settings is not None
    )


def _has_bounded_result(node: ast.SelectQuery, default_limit: int | None = None) -> bool:
    """The whole result travels in one array, so the row count must be bounded by a LIMIT or by the query's shape."""
    if not _has_only_plain_clauses(node):
        return False
    if node.offset is not None and not (isinstance(node.offset, ast.Constant) and node.offset.value == 0):
        return False
    if node.limit is not None:
        return isinstance(node.limit, ast.Constant) and type(node.limit.value) is int and node.limit.value >= 1
    # An aggregate without GROUP BY returns exactly one row.
    return default_limit is not None or (not node.group_by and any(_shape(expr).aggregates for expr in node.select))


def _tuple_element_types(packed_type: str) -> tuple[str, ...]:
    prefix, suffix = "Array(Tuple(", "))"
    if not packed_type.startswith(prefix) or not packed_type.endswith(suffix):
        raise ValueError("Unexpected fused scan result type")
    elements: list[str] = []
    depth = 0
    quoted = False
    start = 0
    body = packed_type[len(prefix) : -len(suffix)]
    for position, character in enumerate(body):
        if character == "'" and (position == 0 or body[position - 1] != "\\"):
            quoted = not quoted
        elif quoted:
            continue
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            elements.append(body[start:position].strip())
            start = position + 1
    elements.append(body[start:].strip())
    return tuple(elements)


def _levels(node: ast.SelectQuery) -> list[ast.SelectQuery] | None:
    """The chain of nested SELECTs from the query down to the one that reads events."""
    levels = [node]
    while True:
        source = levels[-1].select_from
        if (
            source is None
            or source.next_join is not None
            or (source.sample is not None and not source.sample.samples_all_rows())
            or source.table_final
            or source.table_args
            or source.column_aliases
        ):
            return None
        if isinstance(source.table, ast.SelectQuery):
            levels.append(source.table)
        elif isinstance(source.table, ast.Field) and source.table.chain == _EVENTS_CHAIN:
            return levels
        else:
            return None


_NULL_FALLBACKS = frozenset({"ifnull", "coalesce"})
_BRANCHES = frozenset({"if", "multiif"})


def _output(level: ast.SelectQuery, name: str) -> ast.Expr | None:
    for expr in level.select:
        if isinstance(expr, ast.Alias) and expr.alias == name:
            return expr.expr
        if isinstance(expr, ast.Field) and expr.chain == [name]:
            return expr
    return None


def _never_null(
    expr: ast.Expr, levels: Sequence[ast.SelectQuery], depth: int, known: dict[tuple[int, str], bool]
) -> bool:
    """Whether an expression in the SELECT at `depth` is provably never NULL. Its fields read the SELECT below.

    `known` holds the answer for each column of each level. Without it, an expression that names one column twice
    repeats the whole analysis underneath at every level, which doubles the work per level of nesting.
    """
    if isinstance(expr, ast.Alias):
        return _never_null(expr.expr, levels, depth, known)
    if isinstance(expr, ast.Constant):
        return expr.value is not None
    if isinstance(expr, ast.Field):
        if len(expr.chain) != 1 or depth + 1 >= len(levels):
            return False
        name = str(expr.chain[0])
        if (depth, name) not in known:
            source = _output(levels[depth + 1], name)
            known[(depth, name)] = source is not None and _never_null(source, levels, depth + 1, known)
        return known[(depth, name)]
    if isinstance(expr, ast.Call) and expr.args:
        name = expr.name.lower()
        if name in _NULL_FALLBACKS:
            return _never_null(expr.args[-1], levels, depth, known)
        if name in _BRANCHES:
            # The conditions sit at even positions before the final else branch.
            values = [arg for index, arg in enumerate(expr.args) if index % 2 == 1 or index == len(expr.args) - 1]
            return all(_never_null(value, levels, depth, known) for value in values)
    return False


def _only_checks_never_null_columns(conjunct: ast.Expr, levels: Sequence[ast.SelectQuery], depth: int) -> bool:
    if isinstance(conjunct, ast.Call) and conjunct.name == "isNotNull" and len(conjunct.args) == 1:
        column = conjunct.args[0]
    elif (
        isinstance(conjunct, ast.CompareOperation)
        and conjunct.op == ast.CompareOperationOp.NotEq
        and isinstance(conjunct.right, ast.Constant)
        and conjunct.right.value is None
    ):
        column = conjunct.left
    else:
        return False
    if not isinstance(column, ast.Field) or len(column.chain) != 1:
        return False
    known: dict[tuple[int, str], bool] = {}
    # The name can mean this SELECT's own alias or the column of the SELECT below, so both must hold.
    own = _output(levels[depth], str(column.chain[0]))
    return _never_null(column, levels, depth, known) and (own is None or _never_null(own, levels, depth, known))


@frozen
class _Candidate:
    query_id: str
    query: ast.SelectQuery
    depth: int
    columns: tuple[str, ...]
    default_limit: int | None
    base_columns: tuple[str, ...]
    aggregate_position: int
    aggregate: ast.Expr
    grouped: bool
    conjuncts: tuple[ast.Expr, ...]
    key: str

    @property
    def base(self) -> ast.SelectQuery:
        levels = _levels(self.query)
        assert levels is not None
        return levels[self.depth]


@frozen
class _BaseColumns:
    names: tuple[str, ...]
    keys: tuple[tuple[str, str], ...]
    aggregate_position: int
    aggregate: ast.Expr


@frozen
class FusedScanRouter:
    query_ids: tuple[str, ...]
    columns: tuple[tuple[str, ...], ...]

    def split(self, result: BatchQueryResult) -> dict[str, BatchQueryResult]:
        width = len(self.query_ids)
        if len(result.rows) != 1 or len(result.rows[0]) != width or len(result.types) != width:
            raise ValueError("Unexpected fused scan result shape")
        output: dict[str, BatchQueryResult] = {}
        for query_id, columns, packed_type, packed_rows in zip(
            self.query_ids, self.columns, result.types, result.rows[0]
        ):
            types = _tuple_element_types(packed_type)
            if len(types) != len(columns) or not isinstance(packed_rows, list | tuple):
                raise ValueError("Unexpected fused scan result shape")
            rows = tuple(tuple(row) for row in packed_rows)
            if any(len(row) != len(columns) for row in rows):
                raise ValueError("Unexpected fused scan row width")
            output[query_id] = BatchQueryResult(columns=columns, types=types, rows=rows)
        return output


@frozen
class FusedMember:
    query_id: str
    columns: tuple[str, ...]
    # Reads the shared CTE by name wherever the original query read the shared part.
    query: ast.SelectQuery
    # The page size the executor gives a query that has no LIMIT of its own.
    default_limit: int | None = None


def fused_group(rule: str, cte_name: str, shared: ast.SelectQuery, members: Sequence[FusedMember]) -> ExecutionGroup:
    """One statement that computes `shared` once as a materialized CTE and returns every member's rows.

    ClickHouse computes a materialized CTE once only where every reference sits in one SELECT, so the members
    are cross joined. Each member packs its rows into one array of tuples first, so that it adds exactly one row
    to the join and its column types and row order survive.
    """
    outputs: list[ast.Expr] = []
    source: ast.JoinExpr | None = None
    for index, member in reversed(list(enumerate(members))):
        alias = f"__sharing_query_{index}"
        packed = ast.Call(
            name="groupArray",
            args=[ast.Call(name="tuple", args=[ast.Field(chain=[name]) for name in member.columns])],
        )
        query = member.query
        if query.limit is None and member.default_limit is not None:
            query = replace(query, limit=ast.Constant(value=member.default_limit))
        source = ast.JoinExpr(
            table=ast.SelectQuery(select=[ast.Alias(alias="rows", expr=packed)], select_from=ast.JoinExpr(table=query)),
            alias=alias,
            join_type="CROSS JOIN" if index else None,
            next_join=source,
        )
        outputs.insert(0, ast.Alias(alias=f"__sharing_rows_{index}", expr=ast.Field(chain=[alias, "rows"])))
    return ExecutionGroup(
        query_ids=tuple(member.query_id for member in members),
        query=ast.SelectQuery(
            ctes={cte_name: ast.CTE(name=cte_name, expr=shared, cte_type="subquery", materialized=True)},
            select=outputs,
            select_from=source,
        ),
        rule=rule,
        router=FusedScanRouter(
            query_ids=tuple(member.query_id for member in members),
            columns=tuple(member.columns for member in members),
        ),
    )


class BaseScanFusionRule:
    """Scan events once for queries whose innermost SELECT reads the same rows with different filters or aggregates.

    Each query keeps its outer SELECTs. Its innermost SELECT is replaced by a read of one materialized CTE, which
    computes every query's aggregate in the same pass. A materialized CTE is computed once only where every
    reference sits in one SELECT, so the queries are cross joined. Each query packs its rows into one array of
    tuples first, so that it adds exactly one row to the join and its column types and row order survive.
    """

    name = "base_scan_fusion"

    @staticmethod
    def _levels_refusal(levels: Sequence[ast.SelectQuery]) -> str | None:
        node, base = levels[0], levels[-1]
        shape = _shape(node)
        base_filter = _shape(base.where) if base.where is not None else _Shape()
        # HogQL has no correlated subqueries, so the set on the right of IN does not depend on the scanned row.
        # It can move into the shared scan with the rest of the filter it belongs to.
        if shape.unsupported or base_filter.selects_outside_sets or shape.selects != len(levels) + base_filter.selects:
            return "subqueries other than an IN set in the innermost filter, set queries and random functions run separately"
        if not all(_has_only_plain_clauses(level) for level in levels):
            return "CTEs, settings and other SELECT clauses run separately"
        # Materializing the base prevents outer predicates from being pushed into its scan. A null check on a
        # column that is never null removes no row, so nothing is lost when it stays outside.
        if not all(
            _only_checks_never_null_columns(conjunct, levels, depth)
            for depth, level in enumerate(levels[:-1])
            for conjunct in _conjuncts(level.where)
        ):
            return "outer WHERE clauses run separately to preserve predicate pushdown"
        if len(levels) == 1:
            # Count fusion owns a flat grouped query. A flat aggregate returns one row, so its ORDER BY and LIMIT
            # change nothing and the read of the shared scan can drop them.
            if base.group_by:
                return "a query that groups events directly is left to count fusion"
        elif base.order_by or base.limit is not None or base.offset is not None:
            return "the innermost SELECT cannot order or limit its rows"
        return None

    @staticmethod
    def _grouping_refusal(base: ast.SelectQuery, keys: dict[str, str]) -> str | None:
        grouped: set[str] = set()
        for expr in base.group_by or []:
            if isinstance(expr, ast.Field) and len(expr.chain) == 1 and expr.chain[0] in keys:
                grouped.add(str(expr.chain[0]))
                continue
            matches = [alias for alias, key in keys.items() if key == repr(expr)]
            if not matches:
                return "the innermost SELECT must select every expression it groups by"
            grouped.update(matches)
        if grouped != keys.keys():
            return "the innermost SELECT must group by every column that is not an aggregate"
        return None

    @classmethod
    def _base_columns(cls, base: ast.SelectQuery) -> _BaseColumns | str:
        aggregates: dict[int, ast.Expr] = {}
        names: list[str] = []
        keys: dict[str, str] = {}
        for position, expr in enumerate(base.select):
            if not isinstance(expr, ast.Alias):
                return "the innermost SELECT needs an alias on every column"
            names.append(expr.alias)
            column_shape = _shape(expr.expr)
            # A window over the grouped rows would also see the groups that only the other queries keep.
            if column_shape.windows:
                return "the innermost SELECT uses a window function, which runs separately"
            if column_shape.aggregates == 0:
                keys[expr.alias] = repr(expr.expr)
            elif column_shape.unfilterable:
                return "the innermost SELECT has an aggregate that cannot take a filter"
            else:
                aggregates[position] = expr.expr
        if len(aggregates) != 1:
            return "the innermost SELECT must compute exactly one aggregate column"
        refusal = cls._grouping_refusal(base, keys)
        if refusal is not None:
            return refusal
        [(aggregate_position, aggregate)] = aggregates.items()
        return _BaseColumns(
            names=tuple(names),
            keys=tuple(sorted(keys.items())),
            aggregate_position=aggregate_position,
            aggregate=aggregate,
        )

    @classmethod
    def _candidate(cls, query: SharingQuery) -> _Candidate | str:
        node = query.query
        if not isinstance(node, ast.SelectQuery) or query.output_columns is None:
            return "only a single SELECT with known output columns can share a base scan"
        if not _has_bounded_result(node, query.default_limit):
            return "only a query with a LIMIT, or a single aggregate row, can share a base scan"
        if len(node.select) != len(query.output_columns) or not all(
            (isinstance(expr, ast.Alias) and expr.alias == column)
            or (isinstance(expr, ast.Field) and expr.chain[-1] == column)
            for expr, column in zip(node.select, query.output_columns)
        ):
            return "every output column needs a name to share a base scan"
        levels = _levels(node)
        if levels is None:
            return "only SELECTs over one unsampled events source, without joins, can share a base scan"
        refusal = cls._levels_refusal(levels)
        if refusal is not None:
            return refusal
        base = levels[-1]
        columns = cls._base_columns(base)
        if isinstance(columns, str):
            return columns
        signature = read_signature(node)
        if signature is None:
            return "the rows this query reads could not be identified"
        return _Candidate(
            query_id=query.query_id,
            query=node,
            depth=len(levels) - 1,
            columns=query.output_columns,
            default_limit=query.default_limit,
            base_columns=columns.names,
            aggregate_position=columns.aggregate_position,
            aggregate=columns.aggregate,
            grouped=bool(base.group_by),
            conjuncts=tuple(_conjuncts(base.where)),
            key=repr((signature, base.select_from, list(columns.keys), base.group_by)),
        )

    @staticmethod
    def _filtered(value: ast.Expr, condition: ast.Expr | None) -> ast.Expr:
        return clone_expr(value) if condition is None else _FilterAggregates(condition).visit(value)

    @classmethod
    def _combine(cls, candidates: Sequence[_Candidate]) -> ExecutionGroup:
        first = candidates[0].base
        common = [
            conjunct
            for conjunct in candidates[0].conjuncts
            if all(conjunct in candidate.conjuncts for candidate in candidates[1:])
        ]
        select: list[ast.Expr] = [
            clone_expr(expr)
            for position, expr in enumerate(first.select)
            if position != candidates[0].aggregate_position
        ]
        columns: dict[str, str] = {}

        def column(prefix: str, expr: ast.Expr) -> str:
            key = repr(expr)
            if key not in columns:
                columns[key] = f"__sharing_{prefix}_{len(columns)}"
                select.append(ast.Alias(alias=columns[key], expr=expr))
            return columns[key]

        residuals: dict[str, ast.Expr | None] = {}
        branches: list[ast.SelectQuery] = []
        for candidate in candidates:
            residual = _all_of([conjunct for conjunct in candidate.conjuncts if conjunct not in common])
            residuals[repr(residual)] = residual
            value = column("value", cls._filtered(candidate.aggregate, residual))
            replacement = ast.SelectQuery(
                select=[
                    ast.Alias(
                        alias=alias,
                        expr=ast.Field(chain=[value if position == candidate.aggregate_position else alias]),
                    )
                    for position, alias in enumerate(candidate.base_columns)
                ],
                select_from=ast.JoinExpr(table=ast.Field(chain=[BASE_CTE])),
            )
            if residual is not None and candidate.grouped:
                # A separate query returns no row for a group where nothing passes its own filter.
                presence = column("presence", ast.Call(name="countIf", args=[clone_expr(residual)]))
                replacement.where = ast.CompareOperation(
                    op=ast.CompareOperationOp.Gt, left=ast.Field(chain=[presence]), right=ast.Constant(value=0)
                )
            if candidate.depth == 0:
                branches.append(replacement)
                continue
            branch = clone_expr(candidate.query)
            levels = _levels(branch)
            assert levels is not None
            parent_source = levels[candidate.depth - 1].select_from
            assert parent_source is not None
            parent_source.table = replacement
            branches.append(branch)

        where = [clone_expr(conjunct) for conjunct in common]
        if None not in residuals.values():
            where.append(
                ast.Or(exprs=[clone_expr(residual) for residual in residuals.values() if residual is not None])
            )
        assert first.select_from is not None
        fused = ast.SelectQuery(
            select=select,
            select_from=clone_expr(first.select_from),
            where=_all_of(where),
            group_by=[clone_expr(expr) for expr in first.group_by] if first.group_by else None,
        )

        return fused_group(
            cls.name,
            BASE_CTE,
            fused,
            [
                FusedMember(
                    query_id=candidate.query_id,
                    columns=candidate.columns,
                    query=branch,
                    default_limit=candidate.default_limit,
                )
                for candidate, branch in zip(candidates, branches)
            ],
        )

    def propose(self, queries: Sequence[SharingQuery]) -> RuleProposals:
        rejections: list[RuleRejection] = []
        by_key: dict[str, list[_Candidate]] = {}
        for query in queries:
            candidate = self._candidate(query)
            if isinstance(candidate, str):
                rejections.append(RuleRejection(query_id=query.query_id, rule=self.name, reason=candidate))
            else:
                by_key.setdefault(candidate.key, []).append(candidate)
        groups: list[ExecutionGroup] = []
        for candidates in by_key.values():
            for start in range(0, len(candidates), MAX_GROUP_SIZE):
                members = candidates[start : start + MAX_GROUP_SIZE]
                if len(members) > 1:
                    groups.append(self._combine(members))
                else:
                    rejections.append(
                        RuleRejection(
                            query_id=members[0].query_id,
                            rule=self.name,
                            reason="no other query reads the same events rows with the same grouping",
                        )
                    )
        return RuleProposals(groups=tuple(groups), rejections=tuple(rejections))
