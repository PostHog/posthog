import dataclasses
from collections.abc import Sequence
from concurrent.futures import CancelledError
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from zoneinfo import ZoneInfo

from posthog.schema import HogQLQueryResponse

from posthog.hogql import ast
from posthog.hogql.base_scan_fusion import BaseScanFusionRule
from posthog.hogql.batch import BatchQueryResult
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext, get_max_limit_for_context
from posthog.hogql.multi_query import (
    ExecutionGroup,
    MultiQueryPlanner,
    SharingPlan,
    SharingQuery,
    SharingRule,
    uses_materialized_cte,
)
from posthog.hogql.query import HogQLQueryExecutor
from posthog.hogql.shared_subquery import SharedSubqueryRule
from posthog.hogql.sharing_rules import CountFusionRule, SameAggregationTopNRule
from posthog.hogql.visitor import CloningVisitor, clone_expr

from posthog.dataclasses import frozen

UNSUPPORTED_EXECUTOR_REASON = "This query type or connection does not support sharing."
NO_SHARING_RULE_REASON = "No sharing rule supports this query shape or context."
SHARED_EXECUTION_FAILED_REASON = "The shared query failed or returned an incomplete result."

SHAREABLE_QUERY_TYPES = frozenset({"HogQLQuery", "TrendsQuery"})


@frozen
class SharedOutcome:
    query_id: str
    rule: str
    # Holds only this query's rows. The shared SQL and metadata stay out because they contain every member's predicates.
    response: HogQLQueryResponse


@frozen
class SeparateOutcome:
    query_id: str
    reason: str


@frozen
class FallbackOutcome:
    query_id: str
    rule: str
    reason: str


QueryOutcome = SharedOutcome | SeparateOutcome | FallbackOutcome

# ClickHouse adds hours, minutes and seconds as elapsed time, but adds days and weeks to the wall-clock time in the
# timezone of the value, keeping the time of day across a DST change.
_ELAPSED_INTERVALS = {
    "toIntervalSecond": timedelta(seconds=1),
    "toIntervalMinute": timedelta(minutes=1),
    "toIntervalHour": timedelta(hours=1),
}
_WALL_CLOCK_INTERVALS = {"toIntervalDay": timedelta(days=1), "toIntervalWeek": timedelta(weeks=1)}
# Values outside the 32-bit DateTime range can clamp or wrap in ClickHouse, so they stay unfolded.
_FOLDABLE_RANGE = (datetime(1970, 1, 2, tzinfo=UTC), datetime(2105, 12, 31, tzinfo=UTC))


def _plain_call_args(expr: ast.Expr, name: str) -> list[ast.Expr] | None:
    if (
        isinstance(expr, ast.Call)
        and expr.name == name
        and expr.params is None
        and not expr.distinct
        and expr.within_group is None
        and expr.order_by is None
        and expr.filter_expr is None
    ):
        return expr.args
    return None


def _has_one_wall_time(wall_time: datetime, zone: ZoneInfo) -> bool:
    # A wall time in a DST gap or overlap maps to zero or two instants, and ClickHouse resolves those differently from
    # Python, so no folded value may land on one.
    return wall_time.replace(tzinfo=zone, fold=0).utcoffset() == wall_time.replace(tzinfo=zone, fold=1).utcoffset()


class _PinNow(CloningVisitor):
    """Replace now() with one instant and fold now() plus or minus a fixed interval into a datetime constant.

    The result must equal what ClickHouse computes when it evaluates now() at that instant. Any expression where that
    is not certain stays as it is, so its query keeps refusing to share instead of returning different rows.
    """

    def __init__(self, instant: datetime, timezone: str) -> None:
        super().__init__(clear_types=True, clear_locations=True)
        self._instant = instant.astimezone(UTC)
        self._zone = ZoneInfo(timezone)

    def _interval(self, expr: ast.Expr) -> tuple[str, int] | None:
        for name in (*_ELAPSED_INTERVALS, *_WALL_CLOCK_INTERVALS):
            args = _plain_call_args(expr, name)
            if args is not None:
                if len(args) == 1 and isinstance(args[0], ast.Constant) and type(args[0].value) is int:
                    return name, args[0].value
                return None
        return None

    def _shift(self, value: datetime, interval: tuple[str, int]) -> datetime | None:
        name, amount = interval
        try:
            if name in _ELAPSED_INTERVALS:
                return value + _ELAPSED_INTERVALS[name] * amount
            wall_time = value.astimezone(self._zone).replace(tzinfo=None) + _WALL_CLOCK_INTERVALS[name] * amount
            if not _has_one_wall_time(wall_time, self._zone):
                return None
            return wall_time.replace(tzinfo=self._zone).astimezone(UTC)
        except OverflowError:
            return None

    def _evaluate(self, expr: ast.Expr) -> datetime | None:
        value: datetime | None = None
        if _plain_call_args(expr, "now") == []:
            value = self._instant
        else:
            operands: tuple[ast.Expr, ast.Expr] | None = None
            sign = 1
            if isinstance(expr, ast.ArithmeticOperation) and expr.op in (
                ast.ArithmeticOperationOp.Add,
                ast.ArithmeticOperationOp.Sub,
            ):
                operands = (expr.left, expr.right)
                sign = -1 if expr.op == ast.ArithmeticOperationOp.Sub else 1
            else:
                for name, name_sign in (("plus", 1), ("minus", -1)):
                    args = _plain_call_args(expr, name)
                    if args is not None and len(args) == 2:
                        operands = (args[0], args[1])
                        sign = name_sign
            if operands is None:
                return None
            left, right = operands
            if sign == 1 and self._interval(right) is None:
                left, right = right, left
            interval = self._interval(right)
            base = self._evaluate(left) if interval is not None else None
            if base is None or interval is None:
                return None
            value = self._shift(base, (interval[0], sign * interval[1]))
        if value is None or not _FOLDABLE_RANGE[0] <= value <= _FOLDABLE_RANGE[1]:
            return None
        # The printer writes a datetime constant as wall-clock text in the query timezone, which loses the instant when
        # that text is ambiguous.
        if not _has_one_wall_time(value.astimezone(self._zone).replace(tzinfo=None), self._zone):
            return None
        return value

    def visit_call(self, node: ast.Call) -> ast.Expr:
        value = self._evaluate(node)
        return ast.Constant(value=value) if value is not None else super().visit_call(node)

    def visit_arithmetic_operation(self, node: ast.ArithmeticOperation) -> ast.Expr:
        value = self._evaluate(node)
        return ast.Constant(value=value) if value is not None else super().visit_arithmetic_operation(node)


@dataclasses.dataclass(frozen=False, kw_only=True)
class _CancellableExecutor(HogQLQueryExecutor):
    cancelled: Event | None = None

    def _execute_clickhouse_query(self) -> None:
        # Compiling takes long enough that a disconnect can arrive before ClickHouse knows the query ID to kill.
        if self.cancelled is not None and self.cancelled.is_set():
            raise CancelledError()
        super()._execute_clickhouse_query()


class MultiQueryExecutor:
    """Run several HogQL queries together, sharing one ClickHouse query wherever a sharing rule allows it.

    Planning only groups queries whose `SharingQuery.context_key` matches, so any member's executor
    can run its group. Callers stay responsible for authorizing each query before they prepare it.

    Prepared queries read `now()` as one instant, the `now` argument or else the time the executor was created, so
    members of a shared group agree on it. A query that runs separately or falls back runs its original SQL, where
    `now()` is the time ClickHouse runs it.
    """

    def __init__(
        self,
        *,
        rules: Sequence[SharingRule] | None = None,
        cancelled: Event | None = None,
        now: datetime | None = None,
    ) -> None:
        if now is not None and now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        self.now = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
        self.cancelled = cancelled if cancelled is not None else Event()
        self._planner = MultiQueryPlanner(
            rules
            if rules is not None
            else [SameAggregationTopNRule(), CountFusionRule(), BaseScanFusionRule(), SharedSubqueryRule()]
        )

    @staticmethod
    def _lift_pagination_limit(query: SharingQuery) -> SharingQuery:
        node = query.query
        if (
            isinstance(node, ast.SelectQuery)
            and (node.offset is None or (isinstance(node.offset, ast.Constant) and node.offset.value == 0))
            and not node.limit_percent
            and not node.limit_with_ties
            and isinstance(node.limit, ast.Constant)
            and type(node.limit.value) is int
            and node.limit.value > 0
        ):
            unbounded = clone_expr(node)
            unbounded.limit = None
            unbounded.offset = None
            # A scalar count returns one row, so only grouped counts need the runner's page size applied after routing.
            candidate = replace(query, query=unbounded, default_limit=node.limit.value if node.group_by else None)
            probe = MultiQueryPlanner([CountFusionRule()]).plan(
                [candidate, replace(candidate, query_id=f"{query.query_id}-probe")]
            )
            if len(probe.groups) == 1:
                return candidate
        return query

    def prepare(self, executor: HogQLQueryExecutor, *, query_id: str, scope_key: str) -> SharingQuery | SeparateOutcome:
        if executor.query_type not in SHAREABLE_QUERY_TYPES or executor.connection_id or executor.send_raw_query:
            return SeparateOutcome(query_id=query_id, reason=UNSUPPORTED_EXECUTOR_REASON)
        original_query = clone_expr(executor.query) if isinstance(executor.query, ast.AST) else executor.query
        try:
            query = executor.prepare_for_sharing(query_id=query_id, scope_key=scope_key)
            if query.timezone is not None:
                query = replace(query, query=_PinNow(self.now, query.timezone).visit(query.query))
            query = self._lift_pagination_limit(query)
            # An identical partner probes eligibility without waiting on unsupported queries.
            probe = self._planner.plan([query, replace(query, query_id=f"{query_id}-probe")])
            eligible = len(probe.groups) == 1
        except Exception:
            eligible = False
        finally:
            executor.query = original_query
        if not eligible:
            return SeparateOutcome(query_id=query_id, reason=NO_SHARING_RULE_REASON)
        return query

    def plan(self, queries: Sequence[SharingQuery]) -> SharingPlan:
        return self._planner.plan(queries)

    def _run_group(self, executor: HogQLQueryExecutor, group: ExecutionGroup) -> dict[str, BatchQueryResult]:
        settings = executor.clickhouse_settings.model_copy() if executor.clickhouse_settings else None
        if settings is not None:
            settings.read_overflow_mode = "throw"
            settings.timeout_overflow_mode = "throw"
        query = clone_expr(group.query)
        if uses_materialized_cte(query):
            # ClickHouse ignores MATERIALIZED without this setting and computes the CTE once per reference.
            settings = settings if settings is not None else HogQLGlobalSettings()
            settings.enable_materialized_cte = True
        row_cap = get_max_limit_for_context(executor.limit_context or LimitContext.QUERY)
        # Without its own LIMIT the shared query would get the default page size and drop rows a member needs.
        if isinstance(query, ast.SelectQuery) and query.limit is None:
            query.limit = ast.Constant(value=row_cap)
        shared = _CancellableExecutor(
            cancelled=self.cancelled,
            query=query,
            team=executor.team,
            user=executor.user,
            user_access_control=executor.context.user_access_control,
            modifiers=executor.query_modifiers,
            settings=settings,
            workload=executor.workload,
            ch_user=executor.ch_user,
            limit_context=executor.limit_context,
        ).execute()
        if (
            shared.error
            or shared.hasMore
            or shared.results is None
            or shared.types is None
            or len(shared.results) >= row_cap
        ):
            raise ValueError("Incomplete shared query result")
        return group.split(
            BatchQueryResult(
                columns=tuple(shared.columns or []),
                types=tuple(column[1] for column in shared.types),
                rows=tuple(tuple(row) for row in shared.results),
            )
        )

    def execute_group(self, executor: HogQLQueryExecutor, group: ExecutionGroup) -> dict[str, QueryOutcome]:
        """Run a group once. Every member is either shared, or falls back together if the shared result is unusable."""
        if self.cancelled.is_set():
            raise CancelledError()
        try:
            split = self._run_group(executor, group)
            if split.keys() != set(group.query_ids):
                raise ValueError("Missing shared query consumer result")
        except CancelledError:
            raise
        except Exception:
            return {
                query_id: FallbackOutcome(query_id=query_id, rule=group.rule, reason=SHARED_EXECUTION_FAILED_REASON)
                for query_id in group.query_ids
            }
        return {
            query_id: SharedOutcome(
                query_id=query_id,
                rule=group.rule,
                response=HogQLQueryResponse(
                    results=list(result.rows),
                    columns=list(result.columns),
                    types=list(zip(result.columns, result.types)),
                    hasMore=False,
                ),
            )
            for query_id, result in split.items()
        }
