import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from typing import Literal, Optional, Union, cast

import structlog

from posthog.schema import (
    CachedWebStatsTableQueryResponse,
    EventPropertyFilter,
    HogQLQueryModifiers,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    WebAnalyticsOrderByDirection,
    WebAnalyticsOrderByFields,
    WebAnalyticsPreComputeStrategy,
    WebStatsBreakdown,
    WebStatsTableQuery,
    WebStatsTableQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY, HogQLGlobalSettings, LimitContext
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import (
    get_property_key,
    get_property_operator,
    get_property_type,
    get_property_value,
    property_to_expr,
)
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import TraversingVisitor

from posthog.clickhouse.query_tagging import clear_tag, tag_queries
from posthog.hogql_queries.paginators import HogQLHasMorePaginator

from products.web_analytics.backend.hogql_queries.first_pageview_attribution import (
    FIRST_PAGEVIEW_BREAKDOWNS,
    INITIAL_TO_FIRST_PAGEVIEW,
    first_pageview_filter_value_expr,
    first_pageview_prop,
    first_pageview_properties_expr,
)
from products.web_analytics.backend.hogql_queries.stats_table_pre_aggregated import StatsTablePreAggregatedQueryBuilder
from products.web_analytics.backend.hogql_queries.stats_table_strategies import (
    ChannelTypeStrategy,
    ChannelTypeTwoPhaseStrategy,
    FirstPageviewAttributionStrategy,
    FrustrationMetricsStrategy,
    NoJoinFirstPageviewAttributionStrategy,
    NoJoinPathBounceAvgTimeStrategy,
    NoJoinPathBounceStrategy,
    NoJoinSimpleBreakdownStrategy,
    PathBounceAvgTimeStrategy,
    PathBounceStrategy,
    SessionIdSetPathBounceAvgTimeStrategy,
    SessionIdSetPathBounceStrategy,
    SessionlessEntryExitBreakdownStrategy,
    SessionlessPathBounceAvgTimeStrategy,
    SessionlessPathBounceStrategy,
    SimpleBreakdownStrategy,
    StatsTableQueryStrategy,
)
from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import WebAnalyticsQueryRunner, map_columns
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import (
    WEB_BOUNCES_DIMENSIONAL_READ_TABLE,
    WEB_STATS_DIMENSIONAL_READ_TABLE,
)
from products.web_analytics.backend.hogql_queries.web_dimensional_read import (
    DIMENSIONAL_TOP_K_PHASE_1_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY,
    DimensionalReadFailure,
    DimensionalStatsTableQueryBuilder,
    classify_dimensional_read_failure,
    dimensional_precompute_stale,
    dimensional_precomputed_at,
    reads_dimensional,
    reads_top_k_paths,
    ready_dimensional_job_ids,
)
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import lazy_precompute_ineligible_reason
from products.web_analytics.backend.hogql_queries.web_stats_frustration_lazy_precompute import (
    can_use_lazy_precompute as can_use_frustration_lazy_precompute,
    execute_lazy_precomputed_read as execute_frustration_lazy_precomputed_read,
)
from products.web_analytics.backend.hogql_queries.web_stats_lazy_precompute import (
    LazyStatsResult,
    can_use_lazy_precompute,
    execute_lazy_precomputed_read,
)
from products.web_analytics.backend.hogql_queries.web_stats_paths_lazy_precompute import (
    can_use_lazy_precompute as can_use_paths_lazy_precompute,
    execute_lazy_precomputed_read as execute_paths_lazy_precomputed_read,
)

logger = structlog.get_logger(__name__)

BREAKDOWN_NULL_DISPLAY = "(none)"
BREAKDOWN_REFERRER_PREFIX = "referrer:"

# The two-phase channel query joins at session grain on the coordinating node, so that
# node's memory grows with the sessions in the scanned span (current plus compare
# period). Above this span the per-shard join spreads the memory better.
CHANNEL_TYPE_TWO_PHASE_MAX_SPAN_DAYS = 62


def _none_if_nan(value):
    """avgMergeIf returns NaN for empty windows; replace with None so the
    response stays valid JSON and downstream comparators handle it uniformly."""
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


@dataclass(frozen=True)
class ResolvedStatsTableStrategy:
    strategy: str
    build_query: Callable[[], ast.SelectQuery]
    uses_preaggregated_tables: bool = False


# Strategies whose sessions side is read only for the sessions of matching events: the lazy events-to-sessions
# join, and the two-phase channel query's LEFT JOIN. The no-join strategies read no sessions, or count sessions
# on their own, so restricting them would change results.
SESSION_RESTRICTABLE_STRATEGIES = frozenset(
    {
        "stats_table_channel_type",
        "stats_table_channel_type_two_phase",
        "stats_table_entry_bounce",
        "stats_table_first_pageview_attribution",
        "stats_table_frustration_metrics",
        "stats_table_path_bounce",
        "stats_table_path_bounce_and_avg_time",
        "stats_table_simple_breakdown",
    }
)


class WebStatsTableQueryRunner(WebAnalyticsQueryRunner[WebStatsTableQueryResponse]):
    query: WebStatsTableQuery
    cached_response: CachedWebStatsTableQueryResponse
    paginator: HogQLHasMorePaginator
    preaggregated_query_builder: StatsTablePreAggregatedQueryBuilder
    used_preaggregated_tables: bool

    def __init__(self, *args, use_v2_tables: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        # Determine table version from team property, fallback to parameter for compatibility
        team_version = getattr(self.team, "web_analytics_pre_aggregated_tables_version", None)
        self.use_v2_tables = team_version == "v2" if team_version is not None else use_v2_tables
        self.used_preaggregated_tables = False
        # None = not yet checked (e.g. EXPLAIN paths); set by `_calculate` before execution.
        self._session_id_set_selectivity_ok: Optional[bool] = None
        # Set by `_calculate_from_query` before the query is built, so EXPLAIN paths keep the unrestricted shape.
        self.restrict_sessions = False

        limit = self.query.limit if self.query.limit else None
        offset = self.query.offset if self.query.offset else None
        self.paginator = HogQLHasMorePaginator.from_limit_context(
            limit_context=LimitContext.QUERY,
            limit=limit,
            offset=offset,
        )

        self.preaggregated_query_builder = StatsTablePreAggregatedQueryBuilder(self)
        # Set by `_calculate` when it serves the dimensional read.
        self.dimensional_query_builder: Optional[DimensionalStatsTableQueryBuilder] = None

    def _is_preaggregated_shape(self) -> bool:
        return (
            not self.query.includeAvgTimeOnPage
            and not self.query.conversionGoal
            and self.preaggregated_query_builder.can_use_preaggregated_tables()
        )

    def _can_serve_preaggregated(self) -> bool:
        return bool(
            self.modifiers and self.modifiers.useWebAnalyticsPreAggregatedTables and self._is_preaggregated_shape()
        )

    def _preaggregated_strategy(
        self, builder: StatsTablePreAggregatedQueryBuilder, prefix: str
    ) -> ResolvedStatsTableStrategy:
        if self.query.breakdownBy == WebStatsBreakdown.PAGE:
            strategy = f"{prefix}_path_breakdown"
        elif self.query.breakdownBy == WebStatsBreakdown.INITIAL_PAGE and self.query.includeBounceRate:
            strategy = f"{prefix}_entry_bounce"
        else:
            strategy = prefix
        return ResolvedStatsTableStrategy(
            strategy=strategy,
            build_query=builder.get_query,
            uses_preaggregated_tables=True,
        )

    def _resolve_strategy(self) -> ResolvedStatsTableStrategy:
        if self.dimensional_query_builder is not None:
            return self._preaggregated_strategy(self.dimensional_query_builder, "stats_table_dimensional")
        if self._can_serve_preaggregated():
            return self._preaggregated_strategy(self.preaggregated_query_builder, "stats_table_preaggregated")

        strategy = self._get_strategy()
        return ResolvedStatsTableStrategy(
            strategy=self._strategy_name(strategy),
            build_query=strategy.build_query,
        )

    def query_strategy(self) -> str:
        return self._resolve_strategy().strategy

    def clickhouse_query_type(self) -> str:
        return f"{self.query_strategy()}_query"

    def to_query(self) -> ast.SelectQuery:
        resolved = self._resolve_strategy()
        self.used_preaggregated_tables = resolved.uses_preaggregated_tables
        return resolved.build_query()

    def _strategy_name(self, strategy: StatsTableQueryStrategy) -> str:
        if isinstance(strategy, FrustrationMetricsStrategy):
            return "stats_table_frustration_metrics"
        # Sessionless variants first: they subclass the no-join strategies.
        if isinstance(strategy, SessionlessPathBounceAvgTimeStrategy):
            return "stats_table_sessionless_path_bounce_and_avg_time"
        if isinstance(strategy, SessionlessPathBounceStrategy):
            return "stats_table_sessionless_path_bounce"
        if isinstance(strategy, SessionlessEntryExitBreakdownStrategy):
            return "stats_table_sessionless_entry_exit_breakdown"
        # Session-id-set variants next: they subclass the no-join strategies.
        if isinstance(strategy, SessionIdSetPathBounceAvgTimeStrategy):
            return "stats_table_session_id_set_path_bounce_and_avg_time"
        if isinstance(strategy, SessionIdSetPathBounceStrategy):
            return "stats_table_session_id_set_path_bounce"
        # No-join variants next: they don't subclass the join strategies.
        if isinstance(strategy, NoJoinPathBounceAvgTimeStrategy):
            return "stats_table_no_join_path_bounce_and_avg_time"
        if isinstance(strategy, NoJoinPathBounceStrategy):
            return "stats_table_no_join_path_bounce"
        if isinstance(strategy, PathBounceAvgTimeStrategy):
            return "stats_table_path_bounce_and_avg_time"
        if isinstance(strategy, PathBounceStrategy):
            return "stats_table_path_bounce"
        # ChannelTypeTwoPhaseStrategy subclasses ChannelTypeStrategy, which subclasses SimpleBreakdownStrategy.
        if isinstance(strategy, ChannelTypeTwoPhaseStrategy):
            return "stats_table_channel_type_two_phase"
        if isinstance(strategy, ChannelTypeStrategy):
            return "stats_table_channel_type"
        if isinstance(strategy, NoJoinFirstPageviewAttributionStrategy):
            return "stats_table_no_join_first_pageview_attribution"
        if isinstance(strategy, FirstPageviewAttributionStrategy):
            return "stats_table_first_pageview_attribution"
        # NoJoinSimpleBreakdownStrategy is also a SimpleBreakdownStrategy subclass.
        if isinstance(strategy, NoJoinSimpleBreakdownStrategy):
            return "stats_table_no_join_simple_breakdown"

        if (
            isinstance(strategy, SimpleBreakdownStrategy)
            and self.query.breakdownBy == WebStatsBreakdown.INITIAL_PAGE
            and self.query.includeBounceRate
        ):
            return "stats_table_entry_bounce"

        return "stats_table_simple_breakdown"

    def _effective_breakdown(self) -> WebStatsBreakdown:
        remapped = INITIAL_TO_FIRST_PAGEVIEW.get(self.query.breakdownBy)
        if remapped is not None and self._first_pageview_attribution_enabled:
            return remapped
        return self.query.breakdownBy

    def get_cache_key_variant(self) -> str:
        # The remap changes results for the same query, so remapped and
        # entry-attributed runs must not share cache entries — and rolling the
        # flag back to 0% must instantly serve the old key again.
        variant = super().get_cache_key_variant()
        if reads_dimensional(self):
            variant = f"{variant}_dim"
        if reads_top_k_paths(self):
            variant = f"{variant}_topk"
        effective_breakdown = self._effective_breakdown()
        if effective_breakdown != self.query.breakdownBy:
            return f"{variant}_{effective_breakdown.value}"
        return variant

    def _get_strategy(self) -> StatsTableQueryStrategy:
        breakdown = self._effective_breakdown()

        if breakdown == WebStatsBreakdown.FRUSTRATION_METRICS:
            return FrustrationMetricsStrategy(self)

        if self.should_use_sessionless_shape:
            if breakdown == WebStatsBreakdown.PAGE and self.query.includeAvgTimeOnPage:
                return SessionlessPathBounceAvgTimeStrategy(self)
            if breakdown == WebStatsBreakdown.PAGE and self.query.includeBounceRate:
                return SessionlessPathBounceStrategy(self)
            if breakdown == WebStatsBreakdown.INITIAL_PAGE:
                return SessionlessEntryExitBreakdownStrategy(
                    self, breakdown_override=self._sessionless_entry_pathname_breakdown()
                )
            if breakdown == WebStatsBreakdown.EXIT_PAGE:
                return SessionlessEntryExitBreakdownStrategy(
                    self, breakdown_override=self._sessionless_exit_pathname_breakdown()
                )

        if breakdown == WebStatsBreakdown.PAGE:
            if self.query.conversionGoal:
                return SimpleBreakdownStrategy(self)
            if self.query.includeAvgTimeOnPage:
                if self.should_skip_session_join:
                    return NoJoinPathBounceAvgTimeStrategy(self)
                if self.should_use_session_id_set and self._session_id_set_selectivity_ok is not False:
                    return SessionIdSetPathBounceAvgTimeStrategy(self)
                return PathBounceAvgTimeStrategy(self)
            if self.query.includeBounceRate:
                if self.should_skip_session_join:
                    return NoJoinPathBounceStrategy(self)
                if self.should_use_session_id_set and self._session_id_set_selectivity_ok is not False:
                    return SessionIdSetPathBounceStrategy(self)
                return PathBounceStrategy(self)

        if breakdown == WebStatsBreakdown.INITIAL_PAGE and self.query.includeBounceRate:
            return SimpleBreakdownStrategy(self, breakdown_override=self._bounce_entry_pathname_breakdown())

        if breakdown == WebStatsBreakdown.INITIAL_CHANNEL_TYPE:
            if self._can_use_channel_type_two_phase():
                return ChannelTypeTwoPhaseStrategy(self)
            return ChannelTypeStrategy(self)

        # Breakdowns whose displayed columns are all event-derived don't need
        # the events↔sessions join at all — the join only supplies the session
        # grouping key and start timestamp, both recoverable from the UUIDv7
        # session id. Conversion-goal columns are event-derived too.
        # Session-entry breakdowns (Initial*), session-property filters, and
        # bounce variants keep the join.
        no_join = not self.query.includeBounceRate and not self._uses_session_fields()

        if breakdown in FIRST_PAGEVIEW_BREAKDOWNS:
            return NoJoinFirstPageviewAttributionStrategy(self) if no_join else FirstPageviewAttributionStrategy(self)

        if no_join:
            return NoJoinSimpleBreakdownStrategy(self)

        return SimpleBreakdownStrategy(self)

    def _owning_lazy_precompute_family(self) -> Literal["paths", "frustration", "simple"]:
        """Which precompute family is the only one that could serve this query shape.

        Mirrors the family-level branches of `_get_strategy` above, deliberately not its join
        variants: those pick how a family runs the query, not which family owns it. The two
        taxonomies diverge where the live path treats a pathname breakdown as simple: INITIAL_PAGE
        (with or without bounce) and bounce-less PAGE run as simple breakdowns live, but the paths
        family is what precomputes every pathname shape — its buckets store bounce state either
        way, and the response just omits the column when the query didn't ask for it.

        The families are disjoint, so asking only the owner loses no precompute hit: PAGE,
        INITIAL_PAGE and FRUSTRATION_METRICS are all absent from the simple family's
        SUPPORTED_BREAKDOWNS.
        """
        breakdown = self._effective_breakdown()

        if breakdown == WebStatsBreakdown.FRUSTRATION_METRICS:
            return "frustration"

        if breakdown in (WebStatsBreakdown.PAGE, WebStatsBreakdown.INITIAL_PAGE) and not self.query.conversionGoal:
            return "paths"

        return "simple"

    def _order_by(self, columns: list[str]) -> list[ast.OrderExpr] | None:
        column = None
        direction: Literal["ASC", "DESC"] = "DESC"
        if self.query.orderBy:
            field = cast(WebAnalyticsOrderByFields, self.query.orderBy[0])
            # The schema does not bound orderBy's length, so an API caller can send
            # just the field; a missing direction defaults to DESC everywhere.
            if len(self.query.orderBy) > 1:
                direction = cast(WebAnalyticsOrderByDirection, self.query.orderBy[1]).value

            if field == WebAnalyticsOrderByFields.VISITORS:
                column = "context.columns.visitors"
            elif field == WebAnalyticsOrderByFields.VIEWS:
                column = "context.columns.views"
            elif field == WebAnalyticsOrderByFields.CLICKS:
                column = "context.columns.clicks"
            elif field == WebAnalyticsOrderByFields.BOUNCE_RATE:
                column = "context.columns.bounce_rate"
            elif field == WebAnalyticsOrderByFields.AVERAGE_SCROLL_PERCENTAGE:
                column = "context.columns.average_scroll_percentage"
            elif field == WebAnalyticsOrderByFields.SCROLL_GT80_PERCENTAGE:
                column = "context.columns.scroll_gt80_percentage"
            elif field == WebAnalyticsOrderByFields.TOTAL_CONVERSIONS:
                column = "context.columns.total_conversions"
            elif field == WebAnalyticsOrderByFields.UNIQUE_CONVERSIONS:
                column = "context.columns.unique_conversions"
            elif field == WebAnalyticsOrderByFields.CONVERSION_RATE:
                column = "context.columns.conversion_rate"
            elif field == WebAnalyticsOrderByFields.RAGE_CLICKS:
                column = "context.columns.rage_clicks"
            elif field == WebAnalyticsOrderByFields.DEAD_CLICKS:
                column = "context.columns.dead_clicks"
            elif field == WebAnalyticsOrderByFields.ERRORS:
                column = "context.columns.errors"

        def f(c: str) -> Optional[ast.OrderExpr]:
            return ast.OrderExpr(expr=ast.Field(chain=[c]), order=direction) if column != c and c in columns else None

        return [
            expr
            for expr in [
                # use order from query
                (
                    ast.OrderExpr(expr=ast.Field(chain=[column]), order=direction)
                    if column is not None and column in columns
                    else None
                ),
                f("context.columns.unique_conversions"),
                f("context.columns.total_conversions"),
                f("context.columns.visitors"),
                f("context.columns.views"),
                ast.OrderExpr(expr=ast.Field(chain=["context.columns.breakdown_value"]), order="ASC"),
            ]
            if expr is not None
        ]

    def _fill_fraction(self, order: Optional[list[ast.OrderExpr]]):
        # use whatever column we are sorting by to also visually fill the row by some fraction
        col_name = (
            order[0].expr.chain[0]
            if order and isinstance(order[0].expr, ast.Field) and len(order[0].expr.chain) == 1
            else None
        )

        if col_name:
            # for these columns, use the fraction of the overall total belonging to this row
            if col_name in [
                "context.columns.visitors",
                "context.columns.views",
                "context.columns.clicks",
                "context.columns.total_conversions",
                "context.columns.unique_conversions",
                "context.columns.rage_clicks",
                "context.columns.dead_clicks",
                "context.columns.errors",
            ]:
                return ast.Alias(
                    alias="context.columns.ui_fill_fraction",
                    expr=parse_expr(
                        "{col}.1 / sum({col}.1) OVER ()",
                        placeholders={"col": ast.Field(chain=[col_name])},
                    ),
                )
            # these columns are fractions already, use them directly
            if col_name in [
                "context.columns.bounce_rate",
                "context.columns.average_scroll_percentage",
                "context.columns.scroll_gt80_percentage",
                "context.columns.conversion_rate",
            ]:
                return ast.Alias(
                    alias="context.columns.ui_fill_fraction",
                    expr=parse_expr(
                        "{col}.1",
                        placeholders={"col": ast.Field(chain=[col_name])},
                    ),
                )
        # use visitors as a fallback
        return ast.Alias(
            alias="context.columns.ui_fill_fraction",
            expr=parse_expr(""" "context.columns.visitors".1 / sum("context.columns.visitors".1) OVER ()"""),
        )

    def _can_use_channel_type_two_phase(self) -> bool:
        # The two-phase shape carries only visitors and views, and it filters the events
        # scan alone, so a filter or goal that reads a session field needs the join back.
        if not self._team_in_no_join_rollout():
            return False
        if self.query.includeBounceRate or self.query.includeTrafficMetrics or self.query.conversionGoal:
            return False
        if self._scanned_span_days() > CHANNEL_TYPE_TWO_PHASE_MAX_SPAN_DAYS:
            return False
        return not self._expr_reads_session_fields(self.all_properties())

    def _scanned_span_days(self) -> int:
        date_from = self.query_date_range.date_from()
        compare = self.query_compare_to_date_range
        if compare is not None:
            date_from = min(date_from, compare.date_from())
        return (self.query_date_range.date_to() - date_from).days

    def _expr_reads_session_fields(self, expr: ast.Expr) -> bool:
        found = False

        class Visitor(TraversingVisitor):
            def visit_field(self, node: ast.Field) -> None:
                nonlocal found
                if node.chain and node.chain[0] == "session":
                    found = True

        Visitor().visit(expr)
        return found

    def _uses_session_fields(self) -> bool:
        """True when the breakdown value or any filter reads a `session.*`
        field. Those queries need the events↔sessions join — Initial* entry
        breakdowns for the value itself, session-property filters for the
        predicate. Routing them to the no-join strategy would make HogQL
        silently re-add the lazy join, mislabeling the query tag."""
        exprs = [self._counts_breakdown_value(), self.all_properties()]
        if self.conversion_goal_expr is not None:
            exprs.append(self.conversion_goal_expr)
        return any(self._expr_reads_session_fields(expr) for expr in exprs)

    def _period_comparison_tuple(self, column, alias, function_name):
        return ast.Alias(
            alias=alias,
            expr=ast.Tuple(
                exprs=[
                    self._current_period_aggregate(function_name, column),
                    self._previous_period_aggregate(function_name, column),
                ]
            ),
        )

    def _current_period_aggregate(self, function_name, column_name):
        if not self.query_compare_to_date_range:
            return ast.Call(name=function_name, args=[ast.Field(chain=[column_name])])

        return self.period_aggregate(
            function_name,
            column_name,
            self.query_date_range.date_from_as_hogql(),
            self.query_date_range.date_to_as_hogql(),
        )

    def _previous_period_aggregate(self, function_name, column_name):
        if not self.query_compare_to_date_range:
            return ast.Constant(value=None)

        return self.period_aggregate(
            function_name,
            column_name,
            self.query_compare_to_date_range.date_from_as_hogql(),
            self.query_compare_to_date_range.date_to_as_hogql(),
        )

    def _event_properties(self) -> ast.Expr:
        # Each path-bounce events scan gets its own WHERE, so the rewritten
        # predicates repeat across the bounce and scroll variants below.
        properties: list = [
            p
            for p in self.effective_query_properties + self._test_account_filters
            if get_property_type(p) in ["event", "person", "cohort"]
        ]
        return property_to_expr([*properties, *self.first_pageview_filter_exprs], team=self.team, scope="event")

    def _event_properties_for_scroll(self) -> ast.Expr:
        def map_scroll_property(property: Union[EventPropertyFilter, PersonPropertyFilter]):
            if get_property_type(property) == "event" and get_property_key(property) == "$pathname":
                return EventPropertyFilter(
                    key="$prev_pageview_pathname",
                    operator=get_property_operator(property),
                    value=get_property_value(property),
                )
            return property

        properties: list = [
            map_scroll_property(p)
            for p in self.effective_query_properties + self._test_account_filters
            if get_property_type(p) in ["event", "person", "cohort"]
        ]
        return property_to_expr([*properties, *self.first_pageview_filter_exprs], team=self.team, scope="event")

    def _event_properties_for_bounce_rate(self) -> ast.Expr:
        # Exclude pathname filters for bounce rate calculation
        #
        # This provides consistent bounce rates when filtering by multiple pathnames.
        # Without this, pathname filters would affect which sessions are considered for the
        # bounce rates calculations but since we group them by entry_pathname, the results could be misleading
        # as the events would be filtered by a IN(pathname) and the bounce shown would be for the first pathname
        # which users are not necessarily expecting to see.
        properties: list = [
            p
            for p in self.effective_query_properties + self._test_account_filters
            if not (get_property_type(p) == "event" and get_property_key(p) == "$pathname")
        ]
        return property_to_expr([*properties, *self.first_pageview_filter_exprs], team=self.team, scope="event")

    @cached_property
    def should_use_session_id_set(self) -> bool:
        """Whether a filtered paths query can run as the two-scan no-join shape
        linked by a session-id set (see `_session_id_set_common_eligibility`).
        Only the PAGE bounce strategies support the shape; anything else keeps
        the join path.
        """
        if self.query.breakdownBy != WebStatsBreakdown.PAGE:
            return False
        if not (self.query.includeBounceRate or self.query.includeAvgTimeOnPage):
            return False
        if self.should_skip_session_join:
            return False
        return self._session_id_set_common_eligibility()

    @cached_property
    def _session_id_set_bounce_properties(
        self,
    ) -> list[Union[EventPropertyFilter, PersonPropertyFilter, dict, ast.Expr]]:
        # The bounce side mirrors the join path's `_event_properties_for_bounce_rate`
        # semantics: pathname filters are excluded, because bounce is attributed to
        # the session's ENTRY path — restricting the id collection by the viewed
        # pathname would compute each entry path's bounce rate over the wrong
        # session population.
        return [
            *(
                p
                for p in self.effective_query_properties + self._test_account_filters
                if not (get_property_type(p) == "event" and get_property_key(p) == "$pathname")
            ),
            *self.first_pageview_filter_exprs,
        ]

    def _session_id_set_bounce_filter(self) -> ast.Expr:
        if not self._session_id_set_bounce_properties:
            # Only-`$pathname` filters: nothing constrains session membership on
            # the bounce side, so it stays a plain unfiltered sessions scan.
            return ast.Constant(value=True)
        matching_session_ids = parse_select(
            """
SELECT DISTINCT events.$session_id_uuid AS session_id_uuid
FROM events
WHERE and(
    events.$session_id_uuid IS NOT NULL,
    or(events.event = '$pageview', events.event = '$screen'),
    {inside_timestamp_periods},
    {filters},
)
            """,
            placeholders={
                "inside_timestamp_periods": self._periods_expression("timestamp"),
                "filters": property_to_expr(self._session_id_set_bounce_properties, team=self.team, scope="event"),
            },
        )
        return ast.CompareOperation(
            op=ast.CompareOperationOp.In,
            left=ast.Field(chain=["sessions", "session_id_v7"]),
            right=matching_session_ids,
        )

    def _check_session_id_set_selectivity(self) -> bool:
        if not self._session_id_set_bounce_properties:
            # No id set will be built (only-`$pathname` filters) — nothing to bound.
            return True
        return self._run_session_id_set_preflight(
            filters=property_to_expr(self._session_id_set_bounce_properties, team=self.team, scope="event"),
            query_type="stats_table_session_id_set_preflight",
        )

    def get_lazy_precomputed_result(self) -> Optional[LazyStatsResult]:
        if self.query.includeTrafficMetrics or not can_use_lazy_precompute(self):
            return None
        return execute_lazy_precomputed_read(self)

    def _build_response_from_lazy(self, result: LazyStatsResult) -> WebStatsTableQueryResponse:
        """Shape the precompute read into a `WebStatsTableQueryResponse` identical
        to the raw `SimpleBreakdownStrategy` path: breakdown value, visitors and
        views tuples, the `ui_fill_fraction` bar value and a `cross_sell` column.

        Ordering, filtering, and pagination already happened in ClickHouse — see
        `execute_read_query`. This function just shapes the rows."""
        include_previous = self.query_compare_to_date_range is not None

        results: list = []
        for r in result.rows:
            visitors = (r.visitors_current, r.visitors_previous if include_previous else None)
            views = (r.views_current, r.views_previous if include_previous else None)
            current_metric = r.views_current if result.sort_metric == "views" else r.visitors_current
            fill_fraction = current_metric / r.fill_total if r.fill_total else 0
            results.append([r.breakdown_value, visitors, views, fill_fraction, ""])

        return WebStatsTableQueryResponse(
            columns=[
                "context.columns.breakdown_value",
                "context.columns.visitors",
                "context.columns.views",
                "context.columns.ui_fill_fraction",
                "context.columns.cross_sell",
            ],
            results=results,
            modifiers=self.modifiers,
            preComputeStrategy=WebAnalyticsPreComputeStrategy.LAZY_PRECOMPUTE,
            preComputeStale=self.lazy_precompute_stale(),
            preComputedAt=self.lazy_precompute_computed_at_iso(),
            hasMore=result.has_more,
            limit=self.paginator.limit,
            offset=self.paginator.offset,
        )

    def _maybe_calculate_via_lazy_precompute(self) -> Optional[WebStatsTableQueryResponse]:
        """Short-circuit through the PATHS lazy precompute table when eligible.

        Returns None when ineligible or on any failure, in which case the caller
        falls through to the v2/raw HogQL path.
        """
        if self.query.includeTrafficMetrics or not can_use_paths_lazy_precompute(self):
            return None
        sort_column, sort_direction = self._resolve_sort_field()
        limit = self.paginator.limit
        offset = self.paginator.offset or 0
        # `limit + 1` lookahead lets us detect `hasMore` without a separate count
        # query — same trick the paginator uses on the raw path.
        rows = execute_paths_lazy_precomputed_read(
            self,
            sort_column=sort_column,
            sort_direction=sort_direction,
            limit=limit + 1,
            offset=offset,
        )
        if rows is None:
            # The lazy module may have tagged precompute_stale before its read failed;
            # clear it so the fallback response (and its query_log rows) are not
            # mislabeled as stale-served.
            clear_tag("precompute_stale")
            return None
        return self._build_response_from_lazy_rows(rows, limit=limit, offset=offset)

    def _maybe_calculate_via_frustration_lazy_precompute(self) -> Optional[WebStatsTableQueryResponse]:
        """Short-circuit through the FRUSTRATION lazy precompute table when eligible.

        Returns None when ineligible or on any failure, in which case the caller
        falls through to the live HogQL path.
        """
        if not can_use_frustration_lazy_precompute(self):
            return None
        limit = self.paginator.limit
        offset = self.paginator.offset or 0
        rows = execute_frustration_lazy_precomputed_read(self, limit=limit + 1, offset=offset)
        if rows is None:
            return None
        return self._build_frustration_response_from_lazy_rows(rows, limit=limit, offset=offset)

    def _build_frustration_response_from_lazy_rows(
        self, rows: list[tuple], *, limit: int, offset: int
    ) -> WebStatsTableQueryResponse:
        """Materialise the SQL-paginated frustration rows into the wire shape.
        Pivots the flat columns (breakdown, rage_c, rage_p, dead_c, dead_p,
        errors_c, errors_p) back into the runner's tuple-of-(current, previous)
        shape, matching the live `FrustrationMetricsStrategy.build_query()`
        response."""
        include_previous = bool(self.query_compare_to_date_range)
        has_more = len(rows) > limit
        page = rows[:limit]

        results = []
        for row in page:
            (
                breakdown_value,
                rage_clicks,
                prev_rage_clicks,
                dead_clicks,
                prev_dead_clicks,
                errors,
                prev_errors,
            ) = row
            results.append(
                [
                    breakdown_value,
                    (rage_clicks, prev_rage_clicks if include_previous else None),
                    (dead_clicks, prev_dead_clicks if include_previous else None),
                    (errors, prev_errors if include_previous else None),
                    "",  # cross_sell placeholder
                ]
            )

        return WebStatsTableQueryResponse(
            columns=[
                "context.columns.breakdown_value",
                "context.columns.rage_clicks",
                "context.columns.dead_clicks",
                "context.columns.errors",
                "context.columns.cross_sell",
            ],
            results=results,
            modifiers=self.modifiers,
            preComputeStrategy=WebAnalyticsPreComputeStrategy.LAZY_PRECOMPUTE,
            preComputeStale=self.lazy_precompute_stale(),
            preComputedAt=self.lazy_precompute_computed_at_iso(),
            hasMore=has_more,
            limit=limit,
            offset=offset,
        )

    def _build_response_from_lazy_rows(
        self, rows: list[tuple], *, limit: int, offset: int
    ) -> WebStatsTableQueryResponse:
        """Materialise the SQL-paginated rows into the wire shape. Sort,
        pagination, and fill-fraction are all already applied in SQL —
        this just renames fields and applies the `limit + 1` → `hasMore`
        truncation."""
        include_previous = bool(self.query_compare_to_date_range)
        # The SQL always computes bounce (the stored buckets carry it either way);
        # the response only carries it when the query asked, so a bounce-less read
        # (weekly digest, API callers) keeps the same column set as the live path.
        include_bounce = bool(self.query.includeBounceRate)
        has_more = len(rows) > limit
        page = rows[:limit]

        results = []
        for row in page:
            (
                breakdown_value,
                visitors,
                prev_visitors,
                views,
                prev_views,
                bounce_rate,
                prev_bounce_rate,
                fill_fraction,
            ) = row
            # `bounce_rate` already comes back as `NULL` from `if(isNaN(...), NULL, ...)`
            # so it surfaces as Python `None` for JSON. Belt-and-braces NaN guard
            # in case a future schema change reintroduces a NaN path.
            bounce_rate = _none_if_nan(bounce_rate)
            prev_bounce_rate = _none_if_nan(prev_bounce_rate)
            result_row = [
                breakdown_value,
                (visitors, prev_visitors if include_previous else None),
                (views, prev_views if include_previous else None),
            ]
            if include_bounce:
                result_row.append((bounce_rate, prev_bounce_rate if include_previous else None))
            result_row.append(float(fill_fraction) if fill_fraction is not None else 0.0)
            result_row.append("")  # cross_sell placeholder
            results.append(result_row)

        columns = [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.views",
            *(["context.columns.bounce_rate"] if include_bounce else []),
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ]

        return WebStatsTableQueryResponse(
            columns=columns,
            results=results,
            modifiers=self.modifiers,
            preComputeStrategy=WebAnalyticsPreComputeStrategy.LAZY_PRECOMPUTE,
            preComputeStale=self.lazy_precompute_stale(),
            preComputedAt=self.lazy_precompute_computed_at_iso(),
            hasMore=has_more,
            limit=limit,
            offset=offset,
        )

    def _resolve_sort_field(self) -> tuple[str, Literal["ASC", "DESC"]]:
        """Map `query.orderBy` onto the lazy read's SQL column + direction.

        Defaults to `visitors DESC` (matching the v2 raw path's fallthrough).
        Unsupported sort fields are gated out by `_check_eligible` before we
        get here, so the fallback is defence-in-depth."""
        direction: Literal["ASC", "DESC"] = "DESC"
        field = "visitors"
        if self.query.orderBy:
            order_field = cast(WebAnalyticsOrderByFields, self.query.orderBy[0])
            if len(self.query.orderBy) > 1:
                order_dir = cast(WebAnalyticsOrderByDirection, self.query.orderBy[1])
                direction = cast(Literal["ASC", "DESC"], order_dir.value)
            if order_field == WebAnalyticsOrderByFields.VISITORS:
                field = "visitors"
            elif order_field == WebAnalyticsOrderByFields.VIEWS:
                field = "views"
            elif order_field == WebAnalyticsOrderByFields.BOUNCE_RATE:
                field = "bounce_rate"
        return field, direction

    def _calculate(self):
        self.dimensional_query_builder = None
        live_blocking_error: Exception | None = None
        if self._is_preaggregated_shape():
            job_ids = ready_dimensional_job_ids(
                self, tables=(WEB_STATS_DIMENSIONAL_READ_TABLE, WEB_BOUNCES_DIMENSIONAL_READ_TABLE)
            )
            if job_ids is not None:
                self.dimensional_query_builder = DimensionalStatsTableQueryBuilder(self, job_ids)
                try:
                    return self._calculate_from_query()
                except Exception as error:
                    failure = classify_dimensional_read_failure(error)
                    if failure is DimensionalReadFailure.RERAISE:
                        raise
                    logger.exception("web_stats_dimensional_read_failed", team_id=self.team.pk)
                    self.dimensional_query_builder = None
                    if failure is DimensionalReadFailure.SKIP_LIVE:
                        live_blocking_error = error

        # Ask only the family that owns this shape. Trying all three in turn made the other two
        # refuse a query they could never have served, and each refusal recorded its own rejection
        # reason, so the last gate to run decided what the read reported.
        family = self._owning_lazy_precompute_family()

        if family == "paths":
            lazy_response = self._maybe_calculate_via_lazy_precompute()
            if lazy_response is not None:
                return lazy_response
        elif family == "frustration":
            lazy_response = self._maybe_calculate_via_frustration_lazy_precompute()
            if lazy_response is not None:
                return lazy_response
        else:
            lazy_result = self.get_lazy_precomputed_result()
            if lazy_result is not None:
                return self._build_response_from_lazy(lazy_result)

        if live_blocking_error is not None and not self._can_serve_preaggregated():
            raise live_blocking_error
        return self._calculate_from_query()

    def _calculate_from_query(self) -> WebStatsTableQueryResponse:
        # Preflight only when the live query will actually run as the id-set
        # shape — pre-aggregated serving must not pay a discarded events scan.
        if (
            self.should_use_session_id_set
            and self.dimensional_query_builder is None
            and not self._can_serve_preaggregated()
        ):
            self._session_id_set_selectivity_ok = self._check_session_id_set_selectivity()

        builder = self.dimensional_query_builder
        if builder is not None and builder.wants_top_k_paths():
            self._run_top_k_candidates(builder)

        if self.query_strategy() in SESSION_RESTRICTABLE_STRATEGIES and self.dimensional_query_builder is None:
            self.restrict_sessions = self.restricts_sessions_to_event_sessions

        query = self.to_query()

        # Pre-aggregated tables store data in UTC **buckets**, so we need to disable timezone conversion
        # to prevent HogQL from automatically converting DateTime fields to team timezone
        modifiers = self.modifiers
        if self.used_preaggregated_tables:
            modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            modifiers.convertToProjectTimezone = False
        elif self.query_strategy().startswith("stats_table_sessionless"):
            # Visitors come from the event's own person_id, so the shape leaves out the person
            # overrides join the way it leaves out the sessions join.
            modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            modifiers.personsOnEventsMode = PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
        elif self.query_strategy().startswith("stats_table_session_id_set"):
            # The id-set shape relies on `build_direct_session_id_in_pushdown`
            # rewriting the bounce side's id filter below the sessions GROUP BY;
            # that rewrite is gated on the sessionIdPushdown modifier.
            modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            modifiers.sessionIdPushdown = True
        elif self.restrict_sessions:
            # The lazy events-to-sessions join and the two-phase channel query push the session id set below the
            # sessions GROUP BY only with this modifier on.
            modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            modifiers.sessionIdPushdown = True

        response = self.paginator.execute_hogql_query(
            query_type=self.clickhouse_query_type(),
            query=query,
            team=self.team,
            user=self.user,
            bypass_warehouse_access_control=self.bypass_warehouse_access_control,
            timings=self.timings,
            modifiers=modifiers,
            settings=HogQLGlobalSettings(max_bytes_before_external_group_by=MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY),
            **self._hogql_context_kwargs(),
        )

        results = self.paginator.results

        assert results is not None

        if builder is not None and builder.top_k_active and not builder.top_k_bound_holds(results, response.columns):
            builder.top_k_disabled = True
            tag_queries(web_analytics_dimensional_top_k="bound_failed")
            return self._calculate_from_query()

        results_mapped = map_columns(
            results,
            {
                0: self._join_with_aggregation_value,  # breakdown_value
            },
        )

        columns = response.columns

        if self.query.breakdownBy == WebStatsBreakdown.LANGUAGE:
            # Keep only first 3 columns, we don't need the aggregation value in the frontend
            # Remove both the value and the column (used to generate table headers)
            results_mapped = [row[:3] for row in results_mapped]

            columns = (
                [column for column in response.columns if column != "context.columns.aggregation_value"]
                if response.columns is not None
                else response.columns
            )

        # Add cross-sell opportunity column so that the frontend can render it properly
        if columns is not None:
            if "context.columns.cross_sell" not in columns:
                columns = [*list(columns), "context.columns.cross_sell"]
                results_mapped = [[*row, ""] for row in (results_mapped or [])]

        strategy = (
            WebAnalyticsPreComputeStrategy.PRE_AGGREGATED
            if self.used_preaggregated_tables
            else WebAnalyticsPreComputeStrategy.LIVE
        )

        dimensional_job_ids = self.dimensional_query_builder.job_ids if self.dimensional_query_builder else None
        # The two-phase read's HogQL lists every candidate path, including paths outside this page, and shared
        # insights return the HogQL to their viewers.
        hogql = None if builder is not None and builder.top_k_active else response.hogql
        return WebStatsTableQueryResponse(
            columns=columns,
            results=results_mapped,
            timings=response.timings,
            types=response.types,
            hogql=hogql,
            modifiers=self.modifiers,
            preComputeStrategy=strategy,
            preComputeIneligibleReason=lazy_precompute_ineligible_reason(strategy),
            preComputeStale=dimensional_precompute_stale(dimensional_job_ids),
            preComputedAt=dimensional_precomputed_at(dimensional_job_ids),
            **self.paginator.response_params(),
        )

    def _run_top_k_candidates(self, builder: DimensionalStatsTableQueryBuilder) -> None:
        modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
        modifiers.convertToProjectTimezone = False
        response = execute_hogql_query(
            query_type="web_stats_dimensional_top_k_candidates",
            query=builder.top_k_candidates_query(),
            team=self.team,
            user=self.user,
            timings=self.timings,
            modifiers=modifiers,
            limit_context=self.limit_context,
            settings=HogQLGlobalSettings(
                max_bytes_before_external_group_by=DIMENSIONAL_TOP_K_PHASE_1_MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY
            ),
            **self._hogql_context_kwargs(),
        )
        builder.set_top_k_candidates(response.results or [])
        tag_queries(web_analytics_dimensional_top_k="candidates")

    def _join_with_aggregation_value(self, breakdown_value: str, row: list):
        if self.query.breakdownBy != WebStatsBreakdown.LANGUAGE:
            return breakdown_value

        return f"{breakdown_value}-{row[3]}"  # Fourth value is the aggregation value

    def _prepend_host(self, host_expr: ast.Expr, path_expr: ast.Expr) -> ast.Expr:
        return ast.Call(
            name="nullIf",
            args=[
                ast.Call(
                    name="concat",
                    args=[host_expr, path_expr],
                ),
                ast.Constant(value=""),
            ],
        )

    def _source_medium_campaign_expr(
        self, source: ast.Expr, referring_domain: ast.Expr, medium: ast.Expr, campaign: ast.Expr
    ) -> ast.Expr:
        # The source part uses a prefix so the frontend can distinguish
        # whether the value came from utm_source or the referring domain.
        source_expr = ast.Call(
            name="if",
            args=[
                ast.Call(name="isNotNull", args=[source]),
                source,
                ast.Call(
                    name="if",
                    args=[
                        ast.Call(name="isNotNull", args=[referring_domain]),
                        ast.Call(name="concat", args=[ast.Constant(value=BREAKDOWN_REFERRER_PREFIX), referring_domain]),
                        ast.Constant(value=BREAKDOWN_NULL_DISPLAY),
                    ],
                ),
            ],
        )
        return ast.Call(
            name="concatWithSeparator",
            args=[
                ast.Constant(value=" / "),
                source_expr,
                coalesce_with_null_display(medium),
                coalesce_with_null_display(campaign),
            ],
        )

    def _first_pageview_properties_expr(self) -> ast.Expr:
        return first_pageview_properties_expr(self._effective_breakdown())

    def _first_pageview_prop(self, key: str) -> ast.Expr:
        return first_pageview_prop(self._effective_breakdown(), key)

    def _first_pageview_utm_source_medium_campaign(self) -> ast.Expr:
        return self._source_medium_campaign_expr(
            source=self._first_pageview_prop("utm_source"),
            referring_domain=self._first_pageview_prop("$referring_domain"),
            medium=self._first_pageview_prop("utm_medium"),
            campaign=self._first_pageview_prop("utm_campaign"),
        )

    def _counts_breakdown_value(self):
        match self._effective_breakdown():
            case WebStatsBreakdown.PAGE:
                path = self._apply_path_cleaning(ast.Field(chain=["events", "properties", "$pathname"]))
                if self.query.includeHost:
                    return self._prepend_host(ast.Field(chain=["events", "properties", "$host"]), path)
                return path
            case WebStatsBreakdown.INITIAL_PAGE:
                path = self._apply_path_cleaning(ast.Field(chain=["session", "$entry_pathname"]))
                if self.query.includeHost:
                    return self._prepend_host(ast.Field(chain=["session", "$entry_hostname"]), path)
                return path
            case WebStatsBreakdown.EXIT_PAGE:
                path = self._apply_path_cleaning(ast.Field(chain=["session", "$end_pathname"]))
                if self.query.includeHost:
                    return self._prepend_host(ast.Field(chain=["session", "$end_hostname"]), path)
                return path
            case WebStatsBreakdown.EXIT_CLICK:
                return ast.Field(chain=["session", "$last_external_click_url"])
            case WebStatsBreakdown.PREVIOUS_PAGE:
                return ast.Call(
                    name="multiIf",
                    args=[
                        # if it's internal navigation within a SPA, use the previous pageview's pathname
                        ast.Call(
                            name="isNotNull",
                            args=[ast.Field(chain=["events", "properties", "$prev_pageview_pathname"])],
                        ),
                        self._apply_path_cleaning(ast.Field(chain=["events", "properties", "$prev_pageview_pathname"])),
                        # if it's internal navigation but not within a SPA, the referrer will be on the same domain, and path cleaning should still be applied
                        ast.Call(
                            name="equals",
                            args=[
                                ast.Call(
                                    name="domain", args=[ast.Field(chain=["events", "properties", "$current_url"])]
                                ),
                                ast.Call(name="domain", args=[ast.Field(chain=["events", "properties", "$referrer"])]),
                            ],
                        ),
                        self._apply_path_cleaning(
                            ast.Call(name="path", args=[ast.Field(chain=["events", "properties", "$referrer"])])
                        ),
                        # a visit from an external domain
                        ast.Field(chain=["events", "properties", "$referrer"]),
                    ],
                )
            case WebStatsBreakdown.SCREEN_NAME:
                return ast.Field(chain=["events", "properties", "$screen_name"])
            case WebStatsBreakdown.INITIAL_REFERRING_DOMAIN:
                return ast.Field(chain=["session", "$entry_referring_domain"])
            case WebStatsBreakdown.INITIAL_REFERRING_URL:
                return ast.Call(
                    name="cutQueryStringAndFragment",
                    args=[ast.Field(chain=["events", "properties", "$session_entry_referrer"])],
                )
            case WebStatsBreakdown.INITIAL_UTM_SOURCE:
                return ast.Field(chain=["session", "$entry_utm_source"])
            case WebStatsBreakdown.INITIAL_UTM_CAMPAIGN:
                return ast.Field(chain=["session", "$entry_utm_campaign"])
            case WebStatsBreakdown.INITIAL_UTM_MEDIUM:
                return ast.Field(chain=["session", "$entry_utm_medium"])
            case WebStatsBreakdown.INITIAL_UTM_TERM:
                return ast.Field(chain=["session", "$entry_utm_term"])
            case WebStatsBreakdown.INITIAL_UTM_CONTENT:
                return ast.Field(chain=["session", "$entry_utm_content"])
            case WebStatsBreakdown.INITIAL_CHANNEL_TYPE:
                return ast.Field(chain=["session", "$channel_type"])
            case WebStatsBreakdown.INITIAL_UTM_SOURCE_MEDIUM_CAMPAIGN:
                return self._source_medium_campaign_expr(
                    source=ast.Field(chain=["session", "$entry_utm_source"]),
                    referring_domain=ast.Field(chain=["session", "$entry_referring_domain"]),
                    medium=ast.Field(chain=["session", "$entry_utm_medium"]),
                    campaign=ast.Field(chain=["session", "$entry_utm_campaign"]),
                )
            case WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE_MEDIUM_CAMPAIGN:
                return self._first_pageview_utm_source_medium_campaign()
            case breakdown if breakdown in FIRST_PAGEVIEW_BREAKDOWNS:
                # Same expression the rewritten filter compares against, by construction.
                return first_pageview_filter_value_expr(breakdown, modifiers=self.modifiers, timings=self.timings)
            case WebStatsBreakdown.BROWSER:
                return ast.Field(chain=["properties", "$browser"])
            case WebStatsBreakdown.IN_APP_BROWSER:
                # Non-in-app traffic has no $webview_app, so it drops out via the default
                # outer_where_breakdown branch (IS NOT NULL). That is intentional: this tile lists
                # the host apps, not a dominant "(not set)" row for everyone else, so its total does
                # not reconcile with the overview. Do not add it to the "(not set)" list below.
                return ast.Field(chain=["properties", "$webview_app"])
            case WebStatsBreakdown.OS:
                return ast.Field(chain=["properties", "$os"])
            case WebStatsBreakdown.VIEWPORT:
                return ast.Tuple(
                    exprs=[
                        ast.Field(chain=["properties", "$viewport_width"]),
                        ast.Field(chain=["properties", "$viewport_height"]),
                    ]
                )
            case WebStatsBreakdown.DEVICE_TYPE:
                return ast.Field(chain=["properties", "$device_type"])
            case WebStatsBreakdown.COUNTRY:
                return ast.Field(chain=["properties", "$geoip_country_code"])
            case WebStatsBreakdown.REGION:
                return parse_expr(
                    "tuple(properties.$geoip_country_code, properties.$geoip_subdivision_1_code, properties.$geoip_subdivision_1_name)"
                )
            case WebStatsBreakdown.CITY:
                return parse_expr("tuple(properties.$geoip_country_code, properties.$geoip_city_name)")
            case WebStatsBreakdown.LANGUAGE:
                return ast.Field(chain=["properties", "$browser_language"])
            case WebStatsBreakdown.TIMEZONE:
                # Value is in minutes, turn it to hours, works even for fractional timezone offsets (I'm looking at you, Australia)
                # see the docs here for why this the negative is necessary
                # https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Date/getTimezoneOffset#negative_values_and_positive_values
                # the example given is that for UTC+10, -600 will be returned.
                return parse_expr("-toFloat(properties.$timezone_offset) / 60")
            case WebStatsBreakdown.FRUSTRATION_METRICS:
                return self._apply_path_cleaning(ast.Field(chain=["events", "properties", "$pathname"]))
            case _:
                raise NotImplementedError("Breakdown not implemented")

    def _processed_breakdown_value(self):
        if self.query.breakdownBy == WebStatsBreakdown.LANGUAGE:
            return parse_expr("arrayElement(splitByChar('-', assumeNotNull(breakdown_value), 2), 1)")

        return ast.Field(chain=["breakdown_value"])

    def _include_extra_aggregation_value(self):
        return self.query.breakdownBy == WebStatsBreakdown.LANGUAGE

    def _extra_aggregation_value(self):
        match self.query.breakdownBy:
            case WebStatsBreakdown.LANGUAGE:
                return parse_expr(
                    "arrayElement(topK(1)(arrayElement(splitByChar('-', assumeNotNull(breakdown_value), 2), 2)), 1) AS `context.columns.aggregation_value`"
                )
            case _:
                raise NotImplementedError("Aggregation value not exists")

    def outer_where_breakdown(self) -> ast.Expr | None:
        match self._effective_breakdown():
            case WebStatsBreakdown.REGION | WebStatsBreakdown.CITY:
                # Country (element 1) must be present; region/city (element 2) may be NULL when
                # GeoIP can't resolve the subdivision/city — those rows surface in the UI as
                # "(not set)" so totals stay consistent with the parent Country view.
                return parse_expr("tupleElement(`context.columns.breakdown_value`, 1) IS NOT NULL")
            case WebStatsBreakdown.VIEWPORT:
                return parse_expr(
                    "tupleElement(`context.columns.breakdown_value`, 1) IS NOT NULL AND tupleElement(`context.columns.breakdown_value`, 2) IS NOT NULL AND "
                    "tupleElement(`context.columns.breakdown_value`, 1) != 0 AND tupleElement(`context.columns.breakdown_value`, 2) != 0"
                )
            case (
                # Breakdowns where missing data is real and worth surfacing as "(not set)"
                # rather than silently dropped — keeps totals consistent with the overview tile
                # and parent breakdowns. Path-like breakdowns (PAGE/INITIAL_PAGE/EXIT_*/...) still
                # drop NULLs via the default branch since a pageview without a path is junk.
                WebStatsBreakdown.COUNTRY
                | WebStatsBreakdown.BROWSER
                | WebStatsBreakdown.OS
                | WebStatsBreakdown.DEVICE_TYPE
                | WebStatsBreakdown.LANGUAGE
                | WebStatsBreakdown.TIMEZONE
                | WebStatsBreakdown.INITIAL_REFERRING_DOMAIN
                | WebStatsBreakdown.INITIAL_UTM_SOURCE
                | WebStatsBreakdown.INITIAL_UTM_CAMPAIGN
                | WebStatsBreakdown.INITIAL_UTM_MEDIUM
                | WebStatsBreakdown.INITIAL_UTM_TERM
                | WebStatsBreakdown.INITIAL_UTM_CONTENT
                | WebStatsBreakdown.FIRST_PAGEVIEW_REFERRING_DOMAIN
                | WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE
                | WebStatsBreakdown.FIRST_PAGEVIEW_UTM_CAMPAIGN
                | WebStatsBreakdown.FIRST_PAGEVIEW_UTM_MEDIUM
                | WebStatsBreakdown.FIRST_PAGEVIEW_UTM_TERM
                | WebStatsBreakdown.FIRST_PAGEVIEW_UTM_CONTENT
            ):
                return None
            case WebStatsBreakdown.INITIAL_CHANNEL_TYPE | WebStatsBreakdown.FIRST_PAGEVIEW_CHANNEL_TYPE:
                return parse_expr(
                    "`context.columns.breakdown_value` IS NOT NULL AND `context.columns.breakdown_value` != ''"
                )  # we need to check for empty strings as well due to how the left join works
            case _:
                return parse_expr("`context.columns.breakdown_value` IS NOT NULL")

    def _scroll_prev_pathname_breakdown(self):
        path = self._apply_path_cleaning(ast.Field(chain=["events", "properties", "$prev_pageview_pathname"]))
        if self.query.includeHost:
            return self._prepend_host(ast.Field(chain=["events", "properties", "$host"]), path)
        return path

    def _bounce_entry_pathname_breakdown_sessions(self):
        """Same as `_bounce_entry_pathname_breakdown`, but with field chains resolving
        against the sessions table directly (no-join strategies query FROM sessions)."""
        path = self._apply_path_cleaning(ast.Field(chain=["$entry_pathname"]))
        if self.query.includeHost:
            return self._prepend_host(ast.Field(chain=["$entry_hostname"]), path)
        return path

    def _sessionless_entry_pathname_breakdown(self) -> ast.Expr:
        """Entry page from the per-session rows of SESSIONLESS_SESSIONS_QUERY."""
        path = self._apply_path_cleaning(ast.Field(chain=["s", "entry_pathname"]))
        if self.query.includeHost:
            return self._prepend_host(ast.Field(chain=["s", "entry_host"]), path)
        return path

    def _sessionless_exit_pathname_breakdown(self) -> ast.Expr:
        path = self._apply_path_cleaning(ast.Field(chain=["s", "exit_pathname"]))
        if self.query.includeHost:
            return self._prepend_host(ast.Field(chain=["s", "exit_host"]), path)
        return path

    def _bounce_entry_pathname_breakdown(self):
        path = self._apply_path_cleaning(ast.Field(chain=["session", "$entry_pathname"]))
        if self.query.includeHost:
            return self._prepend_host(ast.Field(chain=["session", "$entry_hostname"]), path)
        return path


def coalesce_with_null_display(*exprs: ast.Expr) -> ast.Expr:
    return ast.Call(name="coalesce", args=[*exprs, ast.Constant(value=BREAKDOWN_NULL_DISPLAY)])
