from collections.abc import Sequence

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
_RANDOM_FUNCTIONS = frozenset({"rand", "rand32", "rand64", "randcanonical", "generateuuidv4", "generateuuidv7"})


class _Shape(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.selects = 0
        self.aggregates = 0
        self.unfilterable = False
        self.unsupported = False
        self.aggregate_depth = 0

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        self.selects += 1
        super().visit_select_query(node)

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        self.unsupported = True

    def visit_placeholder(self, node: ast.Placeholder) -> None:
        self.unsupported = True

    def visit_call(self, node: ast.Call) -> None:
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


def _returns_one_row(node: ast.SelectQuery) -> bool:
    # An aggregate without GROUP BY returns exactly one row, also when its input is empty.
    if node.group_by or not _has_only_plain_clauses(node):
        return False
    if node.offset is not None and not (isinstance(node.offset, ast.Constant) and node.offset.value == 0):
        return False
    if node.limit is not None and not (
        isinstance(node.limit, ast.Constant) and type(node.limit.value) is int and node.limit.value >= 1
    ):
        return False
    return any(_shape(expr).aggregates for expr in node.select)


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


@frozen
class _Candidate:
    query_id: str
    query: ast.SelectQuery
    depth: int
    columns: tuple[str, ...]
    base_columns: tuple[str, ...]
    aggregate_position: int
    aggregate: ast.Expr
    conjuncts: tuple[ast.Expr, ...]
    key: str

    @property
    def base(self) -> ast.SelectQuery:
        levels = _levels(self.query)
        assert levels is not None
        return levels[self.depth]


@frozen
class FusedScanRouter:
    query_ids: tuple[str, ...]
    columns: tuple[tuple[str, ...], ...]

    def split(self, result: BatchQueryResult) -> dict[str, BatchQueryResult]:
        width = sum(len(columns) for columns in self.columns)
        if len(result.rows) != 1 or len(result.rows[0]) != width or len(result.types) != width:
            raise ValueError("Unexpected fused scan result shape")
        [row] = result.rows
        output: dict[str, BatchQueryResult] = {}
        start = 0
        for query_id, columns in zip(self.query_ids, self.columns):
            end = start + len(columns)
            output[query_id] = BatchQueryResult(columns=columns, types=result.types[start:end], rows=(row[start:end],))
            start = end
        return output


class BaseScanFusionRule:
    """Scan events once for queries whose innermost SELECT reads the same rows with different filters or aggregates.

    Each query keeps its outer SELECTs. Its innermost SELECT is replaced by a read of one materialized CTE, which
    computes every query's aggregate in the same pass. A materialized CTE is computed once only where every
    reference sits in one SELECT, so the queries are cross joined, and each must return exactly one row.
    """

    name = "base_scan_fusion"

    @classmethod
    def _candidate(cls, query: SharingQuery) -> _Candidate | str:
        node = query.query
        if not isinstance(node, ast.SelectQuery) or query.output_columns is None:
            return "only a single SELECT with known output columns can share a base scan"
        if not _returns_one_row(node):
            return "only a query that returns exactly one row can share a base scan"
        if len(node.select) != len(query.output_columns) or not all(
            isinstance(expr, ast.Alias) and expr.alias == column
            for expr, column in zip(node.select, query.output_columns)
        ):
            return "every output column needs an alias to share a base scan"
        levels = _levels(node)
        if levels is None or len(levels) < 2:
            return "only nested SELECTs over one unsampled events source can share a base scan"
        shape = _shape(node)
        if shape.unsupported or shape.selects != len(levels):
            return "subqueries outside FROM, set queries and random functions run separately"
        if not all(_has_only_plain_clauses(level) for level in levels):
            return "CTEs, settings and other SELECT clauses run separately"
        base = levels[-1]
        # Materializing the base prevents outer predicates from being pushed into its scan.
        if any(level.where is not None for level in levels[:-1]):
            return "outer WHERE clauses run separately to preserve predicate pushdown"
        if not base.group_by or base.order_by or base.limit is not None or base.offset is not None:
            return "the innermost SELECT must group its rows, without ordering or limits"
        aggregates: dict[int, ast.Expr] = {}
        base_columns: list[str] = []
        keys: dict[str, str] = {}
        for position, expr in enumerate(base.select):
            if not isinstance(expr, ast.Alias):
                return "the innermost SELECT needs an alias on every column"
            base_columns.append(expr.alias)
            column_shape = _shape(expr.expr)
            if column_shape.aggregates == 0:
                keys[expr.alias] = repr(expr.expr)
            elif column_shape.unfilterable:
                return "the innermost SELECT has an aggregate that cannot take a filter"
            else:
                aggregates[position] = expr.expr
        if len(aggregates) != 1:
            return "the innermost SELECT must compute exactly one aggregate column"
        grouped: set[str] = set()
        for expr in base.group_by:
            if isinstance(expr, ast.Field) and len(expr.chain) == 1 and expr.chain[0] in keys:
                grouped.add(str(expr.chain[0]))
                continue
            matches = [alias for alias, key in keys.items() if key == repr(expr)]
            if not matches:
                return "the innermost SELECT must select every expression it groups by"
            grouped.update(matches)
        if grouped != keys.keys():
            return "the innermost SELECT must group by every column that is not an aggregate"
        signature = read_signature(node)
        if signature is None:
            return "the rows this query reads could not be identified"
        return _Candidate(
            query_id=query.query_id,
            query=node,
            depth=len(levels) - 1,
            columns=query.output_columns,
            base_columns=tuple(base_columns),
            aggregate_position=next(iter(aggregates)),
            aggregate=next(iter(aggregates.values())),
            conjuncts=tuple(_conjuncts(base.where)),
            key=repr((signature, base.select_from, sorted(keys.items()), base.group_by)),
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
            if residual is not None:
                # A separate query returns no row for a group where nothing passes its own filter.
                presence = column("presence", ast.Call(name="countIf", args=[clone_expr(residual)]))
                replacement.where = ast.CompareOperation(
                    op=ast.CompareOperationOp.Gt, left=ast.Field(chain=[presence]), right=ast.Constant(value=0)
                )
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
            group_by=[clone_expr(expr) for expr in first.group_by or []],
        )

        outputs: list[ast.Expr] = []
        source: ast.JoinExpr | None = None
        for index, (candidate, branch) in reversed(list(enumerate(zip(candidates, branches)))):
            alias = f"__sharing_query_{index}"
            source = ast.JoinExpr(
                table=branch, alias=alias, join_type="CROSS JOIN" if index else None, next_join=source
            )
            outputs[:0] = [
                ast.Alias(alias=f"__sharing_{index}_{position}", expr=ast.Field(chain=[alias, name]))
                for position, name in enumerate(candidate.columns)
            ]
        return ExecutionGroup(
            query_ids=tuple(candidate.query_id for candidate in candidates),
            query=ast.SelectQuery(
                ctes={BASE_CTE: ast.CTE(name=BASE_CTE, expr=fused, cte_type="subquery", materialized=True)},
                select=outputs,
                select_from=source,
            ),
            rule=cls.name,
            router=FusedScanRouter(
                query_ids=tuple(candidate.query_id for candidate in candidates),
                columns=tuple(candidate.columns for candidate in candidates),
            ),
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
