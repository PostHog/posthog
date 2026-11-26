import math
from functools import cached_property
from typing import Optional, Union

import structlog

from posthog.schema import (
    CachedWebOverviewQueryResponse,
    EventPropertyFilter,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    SessionTableVersion,
    WebAnalyticsPreComputeStrategy,
    WebOverviewQuery,
    WebOverviewQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY, HogQLGlobalSettings
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query

from products.web_analytics.backend.hogql_queries.query_constants.sessionless_queries import SESSIONLESS_OVERVIEW_QUERY
from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import (
    WEB_ANALYTICS_NO_JOIN_SERVED,
    WebAnalyticsQueryRunner,
)
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import (
    WEB_BOUNCES_DIMENSIONAL_READ_TABLE,
    WEB_STATS_DIMENSIONAL_READ_TABLE,
    DimensionalJobIds,
)
from products.web_analytics.backend.hogql_queries.web_dimensional_read import (
    DimensionalReadFailure,
    DimensionalWebOverviewQueryBuilder,
    classify_dimensional_read_failure,
    dimensional_precompute_stale,
    dimensional_precomputed_at,
    reads_dimensional,
    ready_dimensional_job_ids,
)
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import lazy_precompute_ineligible_reason
from products.web_analytics.backend.hogql_queries.web_overview_lazy_precompute import (
    can_use_lazy_precompute,
    execute_lazy_precomputed_read,
)
from products.web_analytics.backend.hogql_queries.web_overview_pre_aggregated import (
    WebOverviewPreAggregatedQueryBuilder,
)
from products.web_analytics.backend.hogql_queries.web_sessionless import build_sessionless_sessions_query

logger = structlog.get_logger(__name__)


class WebOverviewQueryRunner(WebAnalyticsQueryRunner[WebOverviewQueryResponse]):
    query: WebOverviewQuery
    cached_response: CachedWebOverviewQueryResponse
    preaggregated_query_builder: WebOverviewPreAggregatedQueryBuilder

    def __init__(self, *args, use_v2_tables: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        # Determine table version from team property, fallback to parameter for compatibility
        team_version = getattr(self.team, "web_analytics_pre_aggregated_tables_version", "v2")
        self.use_v2_tables = team_version == "v2" if team_version else use_v2_tables
        self.preaggregated_query_builder = WebOverviewPreAggregatedQueryBuilder(self)
        # None = not yet checked (e.g. EXPLAIN paths); set by `_calculate` before execution.
        self._session_id_set_selectivity_ok: Optional[bool] = None

    def to_query(self) -> ast.SelectQuery:
        if self.should_use_sessionless_shape:
            WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="overview_sessionless").inc()
            return self.sessionless_select
        if self.should_skip_session_join:
            WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="overview").inc()
            return self.no_join_select
        if self.should_use_session_id_set and self._session_id_set_selectivity_ok is not False:
            # Count only executions whose preflight passed — `to_query` also runs for
            # EXPLAIN/debug paths where selectivity was never checked (None).
            if self._session_id_set_selectivity_ok:
                WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="overview_session_id_set").inc()
            return self.session_id_set_select
        return self.outer_select

    def _check_session_id_set_selectivity(self) -> bool:
        return self._run_session_id_set_preflight(
            filters=property_to_expr(list(self.query.properties) + self._test_account_filters, team=self.team),
            query_type="web_overview_session_id_set_preflight",
        )

    @cached_property
    def should_use_session_id_set(self) -> bool:
        """Whether a filtered query can run as two independent scans linked by an id set.

        Applies when every filter is evaluable events-side (see
        `_session_id_set_common_eligibility`): the events side evaluates the
        filters directly, and the sessions side aggregates only the sessions
        whose ids appear in a `SELECT DISTINCT $session_id` subquery over the
        filtered events (rewritten below the per-session GROUP BY by
        `build_direct_session_id_in_pushdown`, executing once via GLOBAL IN).
        """
        return self._session_id_set_common_eligibility()

    @cached_property
    def session_id_set_select(self) -> ast.SelectQuery:
        """Filtered overview as two scans linked by the set of matching session ids.

        Instead of joining events to sessions (which re-executes the sessions
        subquery on every shard), run the filtered events scan first and collect
        the distinct session ids it matches, then aggregate the sessions side
        only over that id set. `build_direct_session_id_in_pushdown` rewrites the
        `IN` into a GLOBAL IN on `raw_sessions.session_id_v7` below the
        per-session GROUP BY, so the id collection executes once on the initiator
        and the set is broadcast to shards. `_check_session_id_set_selectivity`
        bounds the set size beforehand so we never ship a set too large to hold
        in memory.
        """
        filters = property_to_expr(list(self.query.properties) + self._test_account_filters, team=self.team)
        # The id set flows as the nullable-UUID materialized column: malformed
        # `$session_id` strings become NULL and drop out of the set (the join path
        # left such events unmatched; a string set would hit toUUID() and abort the
        # whole query). Matching on `session_id_v7` keeps the flow UInt128 end to
        # end — no string↔UUID conversion anywhere, in either join mode.
        matching_session_ids = parse_select(
            """
SELECT DISTINCT events.$session_id_uuid AS session_id_uuid
FROM events
WHERE and(
    events.$session_id_uuid IS NOT NULL,
    {event_type_expr},
    {inside_timestamp_period},
    {filters},
)
            """,
            placeholders={
                "event_type_expr": self.event_type_expr,
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "filters": filters,
            },
        )
        sessions_id_filter = ast.CompareOperation(
            op=ast.CompareOperationOp.In,
            left=ast.Field(chain=["sessions", "session_id_v7"]),
            right=matching_session_ids,
        )
        return self._two_scan_select(events_extra_where=filters, sessions_extra_where=sessions_id_filter)

    @cached_property
    def no_join_select(self) -> ast.SelectQuery:
        return self._two_scan_select()

    @cached_property
    def sessionless_select(self) -> ast.SelectQuery:
        """Overview metrics from one events scan grouped by session; see SESSIONLESS_SESSIONS_QUERY."""
        has_comparison = bool(self.query_compare_to_date_range)
        current = self._current_period_expression("start_timestamp")
        previous = self._previous_period_expression("start_timestamp")

        def previous_aggregate(expression: str) -> ast.Expr:
            if not has_comparison:
                return ast.Constant(value=None)
            return parse_expr(expression, placeholders={"previous_period": previous})

        query = parse_select(
            SESSIONLESS_OVERVIEW_QUERY,
            placeholders={
                "sessions": build_sessionless_sessions_query(self),
                "current_period": current,
                "previous_unique_users": previous_aggregate("uniqIf(s.person_id, {previous_period})"),
                "previous_total_filtered_pageview_count": previous_aggregate(
                    "sumIf(s.page_screen_count, {previous_period})"
                ),
                "previous_unique_sessions": previous_aggregate("countIf({previous_period})"),
                "previous_avg_duration_s": previous_aggregate("avgIf(s.session_duration, {previous_period})"),
                "previous_bounce_rate": previous_aggregate("avgIf(s.is_bounce, {previous_period})"),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _two_scan_select(
        self,
        events_extra_where: Optional[ast.Expr] = None,
        sessions_extra_where: Optional[ast.Expr] = None,
    ) -> ast.SelectQuery:
        """Overview metrics from two independent scans, no events↔sessions join.

        Column order must match ``outer_select`` — ``_calculate`` indexes rows
        positionally. Semantics differ from the join path only at range boundaries:
        sessions are bucketed by their own start timestamp here, while the join path
        keeps sessions that had a matching event in range AND started in range; the
        drift measured on team 2 over 30d is ≤0.15% on sessions and ~0 on
        bounce/duration.
        """
        has_comparison = bool(self.query_compare_to_date_range)

        events_agg = parse_select(
            """
SELECT
    uniqIf(events.person_id, {current_users}) AS unique_users,
    {previous_users} AS previous_unique_users,
    countIf({current_views}) AS total_filtered_pageview_count,
    {previous_views} AS previous_total_filtered_pageview_count
FROM events
WHERE and(
    {events_session_id_present},
    {event_type_expr},
    {inside_timestamp_period},
    {events_extra_where},
)
            """,
            placeholders={
                "events_extra_where": events_extra_where or ast.Constant(value=True),
                "events_session_id_present": self.events_session_id_present,
                "event_type_expr": self.event_type_expr,
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "current_users": self._current_period_expression("timestamp"),
                "previous_users": (
                    parse_expr(
                        "uniqIf(events.person_id, {previous_period})",
                        placeholders={"previous_period": self._previous_period_expression("timestamp")},
                    )
                    if has_comparison
                    else ast.Constant(value=None)
                ),
                "current_views": self._current_period_expression("timestamp"),
                "previous_views": (
                    parse_expr(
                        "countIf({previous_period})",
                        placeholders={"previous_period": self._previous_period_expression("timestamp")},
                    )
                    if has_comparison
                    else ast.Constant(value=None)
                ),
            },
        )

        sessions_agg = parse_select(
            """
SELECT
    uniqIf(sessions.session_id, {current_period}) AS unique_sessions,
    {previous_sessions} AS previous_unique_sessions,
    avgIf(sessions.$session_duration, {current_period}) AS avg_duration_s,
    {previous_duration} AS previous_avg_duration_s,
    avgIf(sessions.$is_bounce, {current_period}) AS bounce_rate,
    {previous_bounce} AS previous_bounce_rate
FROM sessions
WHERE and(
    {inside_start_timestamp_period},
    or(sessions.$pageview_count > 0, sessions.$screen_count > 0),
    {sessions_extra_where},
)
            """,
            placeholders={
                "sessions_extra_where": sessions_extra_where or ast.Constant(value=True),
                "inside_start_timestamp_period": self._periods_expression("$start_timestamp"),
                "current_period": self._current_period_expression("$start_timestamp"),
                "previous_sessions": (
                    parse_expr(
                        "uniqIf(sessions.session_id, {previous_period})",
                        placeholders={"previous_period": self._previous_period_expression("$start_timestamp")},
                    )
                    if has_comparison
                    else ast.Constant(value=None)
                ),
                "previous_duration": (
                    parse_expr(
                        "avgIf(sessions.$session_duration, {previous_period})",
                        placeholders={"previous_period": self._previous_period_expression("$start_timestamp")},
                    )
                    if has_comparison
                    else ast.Constant(value=None)
                ),
                "previous_bounce": (
                    parse_expr(
                        "avgIf(sessions.$is_bounce, {previous_period})",
                        placeholders={"previous_period": self._previous_period_expression("$start_timestamp")},
                    )
                    if has_comparison
                    else ast.Constant(value=None)
                ),
            },
        )

        combined = parse_select(
            """
SELECT
    events_agg.unique_users AS unique_users,
    events_agg.previous_unique_users AS previous_unique_users,
    events_agg.total_filtered_pageview_count AS total_filtered_pageview_count,
    events_agg.previous_total_filtered_pageview_count AS previous_total_filtered_pageview_count,
    sessions_agg.unique_sessions AS unique_sessions,
    sessions_agg.previous_unique_sessions AS previous_unique_sessions,
    sessions_agg.avg_duration_s AS avg_duration_s,
    sessions_agg.previous_avg_duration_s AS previous_avg_duration_s,
    sessions_agg.bounce_rate AS bounce_rate,
    sessions_agg.previous_bounce_rate AS previous_bounce_rate
FROM {events_agg} AS events_agg
CROSS JOIN {sessions_agg} AS sessions_agg
            """,
            placeholders={"events_agg": events_agg, "sessions_agg": sessions_agg},
        )
        assert isinstance(combined, ast.SelectQuery)
        return combined

    def get_cache_key_variant(self) -> str:
        variant = super().get_cache_key_variant()
        return f"{variant}_dim" if reads_dimensional(self) else variant

    def get_dimensional_response(self) -> tuple[Optional[HogQLQueryResponse], Optional[DimensionalJobIds]]:
        if self.query.conversionGoal or not self.preaggregated_query_builder.can_use_preaggregated_tables():
            return None, None
        # Live counts every session with a pageview on the page, but the bounces table holds only the session's
        # entry page, so a page filter would count only the sessions that entered on it.
        if any(getattr(prop, "key", None) == "$pathname" for prop in self.query.properties):
            return None, None
        job_ids = ready_dimensional_job_ids(
            self, tables=(WEB_STATS_DIMENSIONAL_READ_TABLE, WEB_BOUNCES_DIMENSIONAL_READ_TABLE)
        )
        if job_ids is None:
            return None, None
        response = self._execute_pre_aggregated(
            DimensionalWebOverviewQueryBuilder(self, job_ids),
            query_type="web_overview_dimensional_query",
            raise_errors=True,
        )
        return response, job_ids if response else None

    def get_pre_aggregated_response(self):
        should_use_preaggregated = (
            self.modifiers
            and self.modifiers.useWebAnalyticsPreAggregatedTables
            and self.preaggregated_query_builder.can_use_preaggregated_tables()
            and not self.query.conversionGoal
        )

        if not should_use_preaggregated:
            return None

        return self._execute_pre_aggregated(
            self.preaggregated_query_builder, query_type="web_overview_preaggregated_query"
        )

    def _execute_pre_aggregated(
        self, builder: WebOverviewPreAggregatedQueryBuilder, query_type: str, raise_errors: bool = False
    ):
        try:
            # Pre-aggregated tables store data in UTC **buckets**, so we need to disable timezone conversion
            # to prevent HogQL from automatically converting DateTime fields to team timezone.
            # We don't plot or show the actual bucket dates anywhere, so since this is just filtering,
            # we can rely on the bucket aggregation to get the correct results for the time window.
            pre_agg_modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            pre_agg_modifiers.convertToProjectTimezone = False

            response = execute_hogql_query(
                query_type=query_type,
                query=builder.get_query(),
                team=self.team,
                user=self.user,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
                timings=self.timings,
                modifiers=pre_agg_modifiers,
                limit_context=self.limit_context,
                **self._hogql_context_kwargs(),
            )

            # We could have an empty result in normal conditions but also when we're recreating the tables.
            # While we're testing, if it is an empty result, let's fall back on using the
            # regular queries to be extra careful.
            if not response.results:
                return None

            return response
        except Exception as e:
            if raise_errors:
                raise
            logger.exception("Error getting pre-aggregated web_overview", query_type=query_type, error=e)
            return None

    def get_lazy_precomputed_row(self) -> Optional[list]:
        if not can_use_lazy_precompute(self):
            return None
        return execute_lazy_precomputed_read(self)

    def _build_response_from_row(self, row: list) -> WebOverviewQueryResponse:
        # Only called from the lazy precompute short-circuit; that path's gate
        # already rejects conversionGoal, so we don't need a separate branch
        # here. The v2/raw path builds its response inline in `_calculate`.
        assert not self.query.conversionGoal, "lazy precompute does not support conversionGoal"

        include_previous = bool(self.query.compareFilter and self.query.compareFilter.compare)

        def get_prev_val(idx):
            return row[idx] if include_previous else None

        results = [
            to_data("visitors", "unit", row[0], get_prev_val(1)),
            to_data("views", "unit", row[2], get_prev_val(3)),
            to_data("sessions", "unit", row[4], get_prev_val(5)),
            to_data("session duration", "duration_s", row[6], get_prev_val(7)),
            to_data("bounce rate", "percentage", row[8], get_prev_val(9), is_increase_bad=True),
        ]

        return WebOverviewQueryResponse(
            results=results,
            modifiers=self.modifiers,
            dateFrom=self.query_date_range.date_from_str,
            dateTo=self.query_date_range.date_to_str,
            preComputeStrategy=WebAnalyticsPreComputeStrategy.LAZY_PRECOMPUTE,
            preComputeStale=self.lazy_precompute_stale(),
            preComputedAt=self.lazy_precompute_computed_at_iso(),
        )

    @cached_property
    def should_split_conversion_goal(self) -> bool:
        """Whether a conversion-goal overview can run as visitors + a goal-only scan.

        The joined shape groups every pageview session in range to count a handful
        of conversions, so its memory scales with total traffic rather than with the
        goal. Splitting keeps visitors on the goal-less path (precompute,
        pre-aggregated or two-scan) and reads only goal events for conversions.
        Filters must be events-evaluable for the goal scan; session and cohort
        filters keep the joined shape.
        """
        if not self.query.conversionGoal:
            return False
        if self.modifiers.sessionTableVersion == SessionTableVersion.V1:
            return False
        if not all(isinstance(p, EventPropertyFilter | PersonPropertyFilter) for p in self.effective_query_properties):
            return False
        return all(f.get("type") in ("event", "person") for f in self._test_account_filters)

    def _conversion_goal_select(self) -> ast.SelectQuery:
        has_comparison = bool(self.query_compare_to_date_range)
        current = self._current_period_expression("timestamp")
        previous = self._previous_period_expression("timestamp")
        query = parse_select(
            """
SELECT
    countIf({current}) AS total_conversion_count,
    {previous_total} AS previous_total_conversion_count,
    uniqIf(events.person_id, {current}) AS unique_conversions,
    {previous_unique} AS previous_unique_conversions
FROM events
WHERE and(
    {events_session_id_present},
    {conversion_goal},
    {inside_timestamp_period},
    {all_properties},
)
            """,
            placeholders={
                "current": current,
                "previous_total": (
                    parse_expr("countIf({previous})", placeholders={"previous": previous})
                    if has_comparison
                    else ast.Constant(value=None)
                ),
                "previous_unique": (
                    parse_expr("uniqIf(events.person_id, {previous})", placeholders={"previous": previous})
                    if has_comparison
                    else ast.Constant(value=None)
                ),
                "events_session_id_present": self.events_session_id_present,
                "conversion_goal": self.conversion_goal_expr or ast.Constant(value=False),
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "all_properties": self.all_properties(),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _calculate_split_conversion_goal(self) -> WebOverviewQueryResponse:
        visitors_runner = WebOverviewQueryRunner(
            query=self.query.model_copy(update={"conversionGoal": None}),
            team=self.team,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
            user=self.user,
            bypass_warehouse_access_control=self.bypass_warehouse_access_control,
        )
        visitors_response = visitors_runner._calculate()
        visitors = next(item for item in visitors_response.results if item.key == "visitors")

        conversions_response = execute_hogql_query(
            query_type="web_overview_conversion_goal_query",
            query=self._conversion_goal_select(),
            team=self.team,
            user=self.user,
            bypass_warehouse_access_control=self.bypass_warehouse_access_control,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
            **self._hogql_context_kwargs(),
        )
        row = conversions_response.results[0] if conversions_response.results else [None] * 4
        include_previous = bool(self.query.compareFilter and self.query.compareFilter.compare)

        def rate(unique_conversions: Optional[float], unique_visitors: Optional[float]) -> Optional[float]:
            if unique_conversions is None or not unique_visitors:
                return None
            return unique_conversions / unique_visitors

        results = [
            to_data("visitors", "unit", visitors.value, visitors.previous if include_previous else None),
            to_data("total conversions", "unit", row[0], row[1] if include_previous else None),
            to_data("unique conversions", "unit", row[2], row[3] if include_previous else None),
            to_data(
                "conversion rate",
                "percentage",
                rate(row[2], visitors.value),
                rate(row[3], visitors.previous) if include_previous else None,
            ),
        ]
        return WebOverviewQueryResponse(
            results=results,
            modifiers=self.modifiers,
            dateFrom=self.query_date_range.date_from_str,
            dateTo=self.query_date_range.date_to_str,
            preComputeStrategy=visitors_response.preComputeStrategy,
            preComputeIneligibleReason=visitors_response.preComputeIneligibleReason,
            preComputeStale=visitors_response.preComputeStale,
            preComputedAt=visitors_response.preComputedAt,
        )

    def _calculate(self) -> WebOverviewQueryResponse:
        if self.should_split_conversion_goal:
            return self._calculate_split_conversion_goal()

        live_blocking_error: Exception | None = None
        try:
            pre_aggregated_response, dimensional_job_ids = self.get_dimensional_response()
        except Exception as error:
            failure = classify_dimensional_read_failure(error)
            if failure is DimensionalReadFailure.RERAISE:
                raise
            logger.exception("web_overview_dimensional_read_failed", team_id=self.team.pk)
            pre_aggregated_response, dimensional_job_ids = None, None
            if failure is DimensionalReadFailure.SKIP_LIVE:
                live_blocking_error = error
        if not pre_aggregated_response:
            lazy_row = self.get_lazy_precomputed_row()
            if lazy_row is not None:
                return self._build_response_from_row(lazy_row)

            pre_aggregated_response = self.get_pre_aggregated_response()
            if live_blocking_error is not None and not pre_aggregated_response:
                raise live_blocking_error

        # Preflight only when the main query will actually run — if the
        # pre-aggregated builder already served the response, spending a
        # filtered-events scan on selectivity would be pure waste (and would emit
        # orphan preflight tags into query_log).
        if (
            self.should_use_session_id_set
            and not self.should_skip_session_join
            and not self.should_use_sessionless_shape
            and not pre_aggregated_response
        ):
            self._session_id_set_selectivity_ok = self._check_session_id_set_selectivity()

        execution_modifiers = self.modifiers
        if self.should_use_sessionless_shape:
            # Visitors come from the event's own person_id, so the shape leaves out the person
            # overrides join the way it leaves out the sessions join.
            execution_modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            execution_modifiers.personsOnEventsMode = PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
        elif (
            self.should_use_session_id_set
            and self._session_id_set_selectivity_ok is not False
            and not self.should_skip_session_join
        ):
            # The session-id-set shape relies on `build_direct_session_id_in_pushdown`
            # rewriting the id-set filter below the sessions GROUP BY; that rewrite
            # is gated on the sessionIdPushdown modifier.
            execution_modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            execution_modifiers.sessionIdPushdown = True
        elif (
            not self.should_skip_session_join
            and not pre_aggregated_response
            and self.restricts_sessions_to_event_sessions
        ):
            # The join query reads each session only for its matching events, so the lazy join may read only those
            # sessions. The join pushes the session id set below the sessions GROUP BY only with this modifier on.
            execution_modifiers = self.modifiers.model_copy() if self.modifiers else HogQLQueryModifiers()
            execution_modifiers.sessionIdPushdown = True

        response = (
            execute_hogql_query(
                # Distinct tags per strategy so query_log analysis doesn't need to
                # text-match the SQL shape (see /evaluating-web-analytics-performance).
                # Cache warming prefix-matches web_overview_, so new tags stay warmed.
                query_type=(
                    "web_overview_sessionless_query"
                    if self.should_use_sessionless_shape
                    else "web_overview_no_join_query"
                    if self.should_skip_session_join
                    else "web_overview_session_id_set_query"
                    if self.should_use_session_id_set and self._session_id_set_selectivity_ok is not False
                    else "web_overview_query"
                ),
                query=self.to_query(),
                team=self.team,
                user=self.user,
                bypass_warehouse_access_control=self.bypass_warehouse_access_control,
                timings=self.timings,
                modifiers=execution_modifiers,
                limit_context=self.limit_context,
                settings=HogQLGlobalSettings(max_bytes_before_external_group_by=MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY),
                **self._hogql_context_kwargs(),
            )
            if not pre_aggregated_response
            else pre_aggregated_response
        )

        # The underlying events query can legitimately return zero rows (a team and time
        # window with no matching events), so fall back to an all-empty row rather than
        # crashing with a bare AssertionError. `to_data` renders None values as an empty overview.
        row = response.results[0] if response.results else [None] * 10
        include_previous = bool(self.query.compareFilter and self.query.compareFilter.compare)

        def get_prev_val(idx):
            return row[idx] if include_previous else None

        if self.query.conversionGoal:
            results = [
                to_data("visitors", "unit", row[0], get_prev_val(1)),
                to_data("total conversions", "unit", row[2], get_prev_val(3)),
                to_data("unique conversions", "unit", row[4], get_prev_val(5)),
                to_data("conversion rate", "percentage", row[6], get_prev_val(7)),
            ]
        else:
            results = [
                to_data("visitors", "unit", row[0], get_prev_val(1)),
                to_data("views", "unit", row[2], get_prev_val(3)),
                to_data("sessions", "unit", row[4], get_prev_val(5)),
                to_data("session duration", "duration_s", row[6], get_prev_val(7)),
                to_data("bounce rate", "percentage", row[8], get_prev_val(9), is_increase_bad=True),
            ]

        strategy = (
            WebAnalyticsPreComputeStrategy.PRE_AGGREGATED
            if response == pre_aggregated_response
            else WebAnalyticsPreComputeStrategy.LIVE
        )

        return WebOverviewQueryResponse(
            results=results,
            modifiers=self.modifiers,
            dateFrom=self.query_date_range.date_from_str,
            dateTo=self.query_date_range.date_to_str,
            preComputeStrategy=strategy,
            preComputeIneligibleReason=lazy_precompute_ineligible_reason(strategy),
            preComputeStale=dimensional_precompute_stale(dimensional_job_ids),
            preComputedAt=dimensional_precomputed_at(dimensional_job_ids),
        )

    @cached_property
    def pageview_count_expression(self) -> ast.Expr:
        return ast.Call(
            name="countIf",
            args=[
                ast.Or(
                    exprs=[
                        ast.CompareOperation(
                            left=ast.Field(chain=["event"]),
                            op=ast.CompareOperationOp.Eq,
                            right=ast.Constant(value="$pageview"),
                        ),
                        ast.CompareOperation(
                            left=ast.Field(chain=["event"]),
                            op=ast.CompareOperationOp.Eq,
                            right=ast.Constant(value="$screen"),
                        ),
                    ]
                )
            ],
        )

    @cached_property
    def inner_select(self) -> ast.SelectQuery:
        parsed_select = parse_select(
            """
SELECT
    any(events.person_id) as session_person_id,
    session.session_id as session_id,
    min(session.$start_timestamp) as start_timestamp
FROM events
WHERE and(
    {events_session_id} IS NOT NULL,
    {event_type_expr},
    {inside_timestamp_period},
    {all_properties},
)
GROUP BY session_id
HAVING {inside_start_timestamp_period}
        """,
            placeholders={
                "all_properties": self.all_properties(),
                "event_type_expr": self.event_type_expr,
                "inside_timestamp_period": self._periods_expression("timestamp"),
                "inside_start_timestamp_period": self._periods_expression("start_timestamp"),
                "events_session_id": self.events_session_property,
            },
        )
        assert isinstance(parsed_select, ast.SelectQuery)

        if self.conversion_count_expr and self.conversion_person_id_expr:
            parsed_select.select.append(ast.Alias(alias="conversion_count", expr=self.conversion_count_expr))
            parsed_select.select.append(ast.Alias(alias="conversion_person_id", expr=self.conversion_person_id_expr))
        else:
            parsed_select.select.append(
                ast.Alias(
                    alias="session_duration",
                    expr=ast.Call(name="any", args=[ast.Field(chain=["session", "$session_duration"])]),
                )
            )
            parsed_select.select.append(ast.Alias(alias="filtered_pageview_count", expr=self.pageview_count_expression))
            parsed_select.select.append(
                ast.Alias(
                    alias="is_bounce", expr=ast.Call(name="any", args=[ast.Field(chain=["session", "$is_bounce"])])
                )
            )

        return parsed_select

    @cached_property
    def outer_select(self) -> ast.SelectQuery:
        has_comparison = bool(self.query_compare_to_date_range)

        def current_period_aggregate(
            function_name: str,
            column_name: str,
            alias: str,
            params: Optional[list[ast.Expr]] = None,
        ):
            if not has_comparison:
                return ast.Alias(
                    alias=alias, expr=ast.Call(name=function_name, params=params, args=[ast.Field(chain=[column_name])])
                )

            return self.period_aggregate(
                function_name,
                column_name,
                self.query_date_range.date_from_as_hogql(),
                self.query_date_range.date_to_as_hogql(),
                alias=alias,
                params=params,
            )

        def previous_period_aggregate(
            function_name: str,
            column_name: str,
            alias: str,
            params: Optional[list[ast.Expr]] = None,
        ):
            if not has_comparison:
                return ast.Alias(alias=alias, expr=ast.Constant(value=None))

            return self.period_aggregate(
                function_name,
                column_name,
                self.query_compare_to_date_range.date_from_as_hogql(),
                self.query_compare_to_date_range.date_to_as_hogql(),
                alias=alias,
                params=params,
            )

        def metric_pair(
            function_name: str,
            column_name: str,
            current_alias: str,
            previous_alias: Optional[str] = None,
            params: Optional[list[ast.Expr]] = None,
        ) -> list[ast.Expr]:
            # This could also be done using tuples like the stats_table but I will keep the protocol as close as possible: https://github.com/PostHog/posthog/blob/26588f3689aa505fbf857afcae4e8bd18cf75606/posthog/hogql_queries/web_analytics/stats_table.py#L390-L399
            previous_alias = previous_alias or f"previous_{current_alias}"
            return [
                current_period_aggregate(function_name, column_name, current_alias, params),
                previous_period_aggregate(function_name, column_name, previous_alias, params),
            ]

        select: list[ast.Expr] = []

        if self.query.conversionGoal:
            # Add standard conversion goal metrics
            select.extend(metric_pair("uniq", "session_person_id", "unique_users"))
            select.extend(metric_pair("sum", "conversion_count", "total_conversion_count"))
            select.extend(metric_pair("uniq", "conversion_person_id", "unique_conversions"))

            conversion_rate = ast.Alias(
                alias="conversion_rate",
                expr=ast.Call(
                    name="divide",
                    args=[
                        ast.Field(chain=["unique_conversions"]),
                        ast.Field(chain=["unique_users"]),
                    ],
                ),
            )

            previous_conversion_rate = ast.Alias(
                alias="previous_conversion_rate",
                expr=(
                    ast.Constant(value=None)
                    if not has_comparison
                    else ast.Call(
                        name="divide",
                        args=[
                            ast.Field(chain=["previous_unique_conversions"]),
                            ast.Field(chain=["previous_unique_users"]),
                        ],
                    )
                ),
            )

            select.extend([conversion_rate, previous_conversion_rate])
        else:
            select.extend(metric_pair("uniq", "session_person_id", "unique_users"))
            select.extend(metric_pair("sum", "filtered_pageview_count", "total_filtered_pageview_count"))
            select.extend(metric_pair("uniq", "session_id", "unique_sessions"))
            select.extend(metric_pair("avg", "session_duration", "avg_duration_s"))
            select.extend(metric_pair("avg", "is_bounce", "bounce_rate"))

        return ast.SelectQuery(select=select, select_from=ast.JoinExpr(table=self.inner_select))


def to_data(
    key: str,
    kind: str,
    value: Optional[Union[float, list[float]]],
    previous: Optional[Union[float, list[float]]],
    is_increase_bad: Optional[bool] = None,
) -> dict:
    if isinstance(value, list):
        value = value[0]
    if isinstance(previous, list):
        previous = previous[0]
    if value is not None and math.isnan(value):
        value = None
    if previous is not None and math.isnan(previous):
        previous = None
    if kind == "percentage":
        if value is not None:
            value = value * 100
        if previous is not None:
            previous = previous * 100
    if kind == "duration_ms":
        kind = "duration_s"
        if value is not None:
            value = value / 1000
        if previous is not None:
            previous = previous / 1000

    change_from_previous_pct = None
    if value is not None and previous is not None and previous != 0:
        try:
            change_from_previous_pct = round(100 * (value - previous) / previous)
        except ValueError:
            pass

    return {
        "key": key,
        "kind": kind,
        "isIncreaseBad": is_increase_bad,
        "value": value,
        "previous": previous,
        "changeFromPreviousPct": change_from_previous_pct,
    }
