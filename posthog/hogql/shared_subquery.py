from collections.abc import Sequence
from dataclasses import replace

from posthog.hogql import ast
from posthog.hogql.base_scan_fusion import (
    MAX_GROUP_SIZE,
    FusedMember,
    _conjuncts,
    _has_bounded_result,
    _only_checks_never_null_columns,
    _Shape,
    _shape,
    fused_group,
)
from posthog.hogql.multi_query import ExecutionGroup, RuleProposals, RuleRejection, SharingQuery
from posthog.hogql.visitor import TraversingVisitor, clone_expr

from posthog.dataclasses import frozen

SUBQUERY_CTE = "__sharing_subquery"


def _chain(node: ast.SelectQuery) -> list[ast.SelectQuery]:
    """The query and the subqueries it reads through FROM, for as long as each level has one source."""
    levels = [node]
    while True:
        source = levels[-1].select_from
        if (
            source is None
            or source.next_join is not None
            or source.sample is not None
            or source.table_final
            or source.table_args
            or source.column_aliases
            or not isinstance(source.table, ast.SelectQuery)
        ):
            return levels
        levels.append(source.table)


def _output_names(node: ast.SelectQuery) -> tuple[str, ...] | None:
    names: list[str] = []
    for expr in node.select:
        if isinstance(expr, ast.Alias):
            names.append(expr.alias)
        elif isinstance(expr, ast.Field) and expr.chain and isinstance(expr.chain[-1], str) and expr.chain[-1] != "*":
            names.append(expr.chain[-1])
        else:
            return None
    return tuple(names) if len(set(names)) == len(names) else None


class _FieldChains(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.chains: list[list[str | int]] = []

    def visit_field(self, node: ast.Field) -> None:
        self.chains.append(node.chain)

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # A nested query has its own scope and cannot read the consumer's source.
        return None

    def visit_select_set_query(self, node: ast.SelectSetQuery) -> None:
        return None


class _LocalShape(_Shape):
    def visit_select_query(self, node: ast.SelectQuery) -> None:
        # Aggregates in scalar subqueries do not aggregate this SELECT's rows.
        return None


def _field_chains(nodes: Sequence[ast.AST | None]) -> list[list[str | int]]:
    visitor = _FieldChains()
    for node in nodes:
        if node is not None:
            visitor.visit(node)
    return visitor.chains


def _consumer_expressions(consumer: ast.SelectQuery) -> list[ast.AST | None]:
    return [
        *consumer.select,
        consumer.where,
        *(consumer.group_by or []),
        *(consumer.order_by or []),
        *(consumer.array_join_list or []),
        consumer.limit_by,
        *(consumer.window_exprs or {}).values(),
    ]


@frozen
class _Option:
    query_id: str
    query: ast.SelectQuery
    columns: tuple[str, ...]
    default_limit: int | None
    depth: int
    used: frozenset[str]
    key: str


class SharedSubqueryRule:
    """Compute one subquery once for queries that read the same subquery through FROM.

    The queries may select, group and order its rows differently. The subquery becomes a materialized CTE, and
    each query reads the CTE where it read the subquery. A materialized CTE stops ClickHouse from pushing an outer
    filter into the subquery, so the filter directly over the subquery must be the same in every query and moves
    into the CTE, and no SELECT further out may filter at all.
    """

    name = "shared_subquery"

    @classmethod
    def _options(cls, query: SharingQuery) -> list[_Option] | str:
        node = query.query
        if not isinstance(node, ast.SelectQuery) or query.output_columns is None:
            return "only a single SELECT with known output columns can share a subquery"
        if not _has_bounded_result(node, query.default_limit):
            return "only a query with a LIMIT, or a single aggregate row, can share a subquery"
        if _output_names(node) != query.output_columns:
            return "every output column needs a name to share a subquery"
        if _shape(node).unsupported:
            return "set queries, placeholders and random functions run separately"
        levels = _chain(node)
        if len(levels) < 2:
            return "the query reads no subquery through a single FROM"
        options: list[_Option] = []
        reason = "no subquery in FROM can be shared"
        for depth in range(1, len(levels)):
            consumer, shared = levels[depth - 1], levels[depth]
            refusal = cls._path_refusal(levels, depth)
            if refusal is not None:
                reason = refusal
                break
            used = cls._used_columns(consumer, shared)
            if isinstance(used, str):
                reason = used
                continue
            assert consumer.select_from is not None
            options.append(
                _Option(
                    query_id=query.query_id,
                    query=node,
                    columns=query.output_columns,
                    default_limit=query.default_limit,
                    depth=depth,
                    used=used,
                    key=repr((shared, consumer.select_from.alias, consumer.where)),
                )
            )
        return options or reason

    @staticmethod
    def _path_refusal(levels: Sequence[ast.SelectQuery], depth: int) -> str | None:
        """Why nothing at `depth` or deeper can be shared, judged by the SELECTs above it."""
        above = levels[:depth]
        if any(level.ctes for level in above):
            return "a subquery under a WITH clause may read its CTEs, so it runs separately"
        # Materializing the subquery prevents predicates further out from being pushed into it.
        if any(level.prewhere is not None or level.having is not None or level.qualify for level in above):
            return "outer PREWHERE, HAVING and QUALIFY clauses run separately to preserve predicate pushdown"
        if not all(
            _only_checks_never_null_columns(conjunct, levels, index)
            for index, level in enumerate(levels[: depth - 1])
            for conjunct in _conjuncts(level.where)
        ):
            return "outer WHERE clauses run separately to preserve predicate pushdown"
        return None

    @classmethod
    def _used_columns(cls, consumer: ast.SelectQuery, shared: ast.SelectQuery) -> frozenset[str] | str:
        """The subquery columns the consumer reads, or why this subquery cannot be shared."""
        outputs = _output_names(shared)
        if outputs is None:
            return "the subquery needs a distinct name on every column"
        # A subquery that returns raw rows can be far larger than what any one query keeps in memory.
        local_shape = _LocalShape()
        for expr in shared.select:
            local_shape.visit(expr)
        if not shared.group_by and not local_shape.aggregates:
            return "only a subquery that aggregates its rows is kept in memory for sharing"
        assert consumer.select_from is not None
        alias = consumer.select_from.alias
        # ARRAY JOIN introduces bindings in the consumer's scope, unavailable inside the CTE.
        if consumer.where is not None and consumer.array_join_list:
            return "filters alongside ARRAY JOIN run separately"
        own_aliases = {expr.alias for expr in consumer.select if isinstance(expr, ast.Alias)}
        if not all(
            cls._reads_only_the_subquery(chain, outputs, alias, own_aliases)
            for chain in _field_chains([consumer.where])
        ):
            return "the filter over the subquery reads something other than the subquery's columns"
        chains = _field_chains(_consumer_expressions(consumer))
        if any(chain[-1] == "*" for chain in chains):
            return frozenset(outputs)
        used = {
            str(chain[position])
            for chain in chains
            for position in ((1,) if len(chain) > 1 and chain[0] == alias else (0,))
            if chain[position] in outputs
        }
        return frozenset(used or outputs[:1])

    @staticmethod
    def _reads_only_the_subquery(
        chain: Sequence[str | int], outputs: Sequence[str], alias: str | None, own_aliases: set[str]
    ) -> bool:
        if len(chain) > 1 and chain[0] == alias:
            return chain[1] in outputs
        # A name that is also an alias of the consuming SELECT may mean that alias, which the CTE cannot see.
        return chain[0] in outputs and chain[0] not in own_aliases

    @classmethod
    def _combine(cls, options: Sequence[_Option]) -> ExecutionGroup:
        first = _chain(options[0].query)
        consumer, shared = first[options[0].depth - 1], first[options[0].depth]
        outputs = _output_names(shared)
        assert outputs is not None and consumer.select_from is not None
        used = frozenset().union(*(option.used for option in options))
        cte = ast.SelectQuery(
            select=[ast.Field(chain=[name]) for name in outputs if name in used],
            select_from=ast.JoinExpr(table=clone_expr(shared), alias=consumer.select_from.alias),
            where=clone_expr(consumer.where) if consumer.where is not None else None,
        )
        members: list[FusedMember] = []
        for option in options:
            branch = clone_expr(option.query)
            reader = _chain(branch)[option.depth - 1]
            assert reader.select_from is not None
            reader.select_from = replace(reader.select_from, table=ast.Field(chain=[SUBQUERY_CTE]))
            reader.where = None
            members.append(
                FusedMember(
                    query_id=option.query_id,
                    columns=option.columns,
                    query=branch,
                    default_limit=option.default_limit,
                )
            )
        return fused_group(cls.name, SUBQUERY_CTE, cte, members)

    def propose(self, queries: Sequence[SharingQuery]) -> RuleProposals:
        rejections: list[RuleRejection] = []
        by_key: dict[str, list[_Option]] = {}
        candidates: set[str] = set()
        for query in queries:
            options = self._options(query)
            if isinstance(options, str):
                rejections.append(RuleRejection(query_id=query.query_id, rule=self.name, reason=options))
                continue
            candidates.add(query.query_id)
            for option in options:
                by_key.setdefault(option.key, []).append(option)
        groups: list[ExecutionGroup] = []
        taken: set[str] = set()
        # The largest shared subquery saves the most work, so it claims its queries first.
        for key in sorted(by_key, key=len, reverse=True):
            free = [option for option in by_key[key] if option.query_id not in taken]
            for start in range(0, len(free), MAX_GROUP_SIZE):
                members = free[start : start + MAX_GROUP_SIZE]
                if len(members) > 1:
                    groups.append(self._combine(members))
                    taken.update(option.query_id for option in members)
        rejections.extend(
            RuleRejection(query_id=query_id, rule=self.name, reason="no other query reads the same subquery")
            for query_id in sorted(candidates - taken)
        )
        return RuleProposals(groups=tuple(groups), rejections=tuple(rejections))
