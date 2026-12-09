from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select

from products.web_analytics.backend.hogql_queries.query_constants.sessionless_queries import (
    SESSIONLESS_ENTRY_EXIT_INNER_QUERY,
    SESSIONLESS_PATH_BOUNCE_AND_AVG_TIME_QUERY,
    SESSIONLESS_PATH_BOUNCE_QUERY,
)
from products.web_analytics.backend.hogql_queries.query_constants.stats_table_queries import (
    CHANNEL_TYPE_TWO_PHASE_INNER_QUERY,
    FIRST_PAGEVIEW_INNER_QUERY,
    FRUSTRATION_METRICS_INNER_QUERY,
    MAIN_INNER_QUERY,
    NO_JOIN_FIRST_PAGEVIEW_INNER_QUERY,
    NO_JOIN_MAIN_INNER_QUERY,
    NO_JOIN_PATH_BOUNCE_AND_AVG_TIME_QUERY,
    NO_JOIN_PATH_BOUNCE_QUERY,
    PATH_BOUNCE_AND_AVG_TIME_QUERY,
    PATH_BOUNCE_QUERY,
)
from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import WEB_ANALYTICS_NO_JOIN_SERVED
from products.web_analytics.backend.hogql_queries.web_sessionless import build_sessionless_sessions_query

if TYPE_CHECKING:
    from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner


class StatsTableQueryStrategy(ABC):
    """Each subclass represents a distinct SQL query structure.

    The runner delegates to the strategy returned by ``_get_strategy()``.
    Strategies call back into ``self.runner`` for shared helpers (breakdown
    values, property filters, period expressions, ordering, fill fractions).
    """

    def __init__(self, runner: WebStatsTableQueryRunner) -> None:
        self.runner = runner

    @abstractmethod
    def build_query(self) -> ast.SelectQuery: ...

    def _finalize_query(
        self, query: ast.SelectQuery, session_column: str = "session_id", period_column: str = "start_timestamp"
    ) -> ast.SelectQuery:
        if self.runner.query.includeTrafficMetrics:
            assert query.select_from is not None
            counts = query.select_from.table
            assert isinstance(counts, ast.SelectQuery)
            for alias, period in [
                ("sessions", self.runner._current_period_expression(period_column)),
                ("previous_sessions", self.runner._previous_period_expression(period_column)),
            ]:
                counts.select.append(
                    ast.Alias(
                        alias=alias, expr=ast.Call(name="uniqIf", args=[ast.Field(chain=[session_column]), period])
                    )
                )
            query.select.insert(
                2,
                ast.Alias(
                    alias="context.columns.sessions",
                    expr=parse_expr("tuple(counts.sessions, counts.previous_sessions)"),
                ),
            )
        columns = [select.alias for select in query.select if isinstance(select, ast.Alias)]
        query.order_by = self.runner._order_by(columns)
        fill_fraction = self.runner._fill_fraction(query.order_by)
        if fill_fraction:
            query.select.append(fill_fraction)
        return query


class SimpleBreakdownStrategy(StatsTableQueryStrategy):
    """Default query for simple-dimension breakdowns.

    Used by UTM / device / browser / OS / geo / language / timezone
    breakdowns, PAGE with conversion goals or without special metrics,
    and INITIAL_PAGE with bounce rate (via *breakdown_override*).

    INITIAL_CHANNEL_TYPE has its own ``ChannelTypeStrategy`` subclass so
    the query tag can be attributed separately even though the SQL shape
    is identical.
    """

    # Inner scan template; subclasses swap it to change only the events aggregation.
    INNER_QUERY = MAIN_INNER_QUERY

    def __init__(
        self,
        runner: WebStatsTableQueryRunner,
        breakdown_override: ast.Expr | None = None,
    ) -> None:
        super().__init__(runner)
        self.breakdown_override = breakdown_override

    def build_query(self) -> ast.SelectQuery:
        breakdown = self.breakdown_override or self.runner._counts_breakdown_value()

        with self.runner.timings.measure(self.runner.query_strategy()):
            selects: list[ast.Expr] = [
                ast.Alias(alias="context.columns.breakdown_value", expr=self.runner._processed_breakdown_value()),
                self._traffic_comparison_tuple("filtered_person_id", "context.columns.visitors"),
            ]

            if self.runner.query.includeTrafficMetrics:
                selects.extend(
                    [
                        self._traffic_comparison_tuple("session_id", "context.columns.sessions"),
                        self.runner._period_comparison_tuple("filtered_pageview_count", "context.columns.views", "sum"),
                    ]
                )

            if self.runner.query.conversionGoal is not None:
                selects.extend(
                    [
                        self.runner._period_comparison_tuple(
                            "conversion_count", "context.columns.total_conversions", "sum"
                        ),
                        self.runner._period_comparison_tuple(
                            "conversion_person_id", "context.columns.unique_conversions", "uniq"
                        ),
                        ast.Alias(
                            alias="context.columns.conversion_rate",
                            expr=ast.Tuple(
                                exprs=[
                                    parse_expr(
                                        "if(`context.columns.visitors`.1 = 0, NULL, `context.columns.unique_conversions`.1 / `context.columns.visitors`.1)"
                                    ),
                                    parse_expr(
                                        "if(`context.columns.visitors`.2 = 0, NULL, `context.columns.unique_conversions`.2 / `context.columns.visitors`.2)"
                                    ),
                                ]
                            ),
                        ),
                    ]
                )
            else:
                if not self.runner.query.includeTrafficMetrics:
                    selects.append(
                        self.runner._period_comparison_tuple("filtered_pageview_count", "context.columns.views", "sum"),
                    )

                if self.runner._include_extra_aggregation_value():
                    selects.append(self.runner._extra_aggregation_value())

                if self.runner.query.includeBounceRate:
                    selects.append(
                        self.runner._period_comparison_tuple("is_bounce", "context.columns.bounce_rate", "avg")
                    )

            order_by = self.runner._order_by(
                columns=[select.alias for select in selects if isinstance(select, ast.Alias)]
            )
            fill_fraction_expr = self.runner._fill_fraction(order_by)
            if fill_fraction_expr:
                selects.append(fill_fraction_expr)

            inner_query = self._inner_query(breakdown)
            query = ast.SelectQuery(
                select=selects,
                select_from=ast.JoinExpr(table=inner_query),
                group_by=[ast.Field(chain=["context.columns.breakdown_value"])],
                order_by=order_by,
                having=self.runner.outer_where_breakdown(),
            )

        return query

    def _traffic_comparison_tuple(self, column: str, alias: str) -> ast.Alias:
        if not self.runner.query.includeTrafficMetrics:
            return self.runner._period_comparison_tuple(column, alias, "uniq")
        traffic_filter = parse_expr("filtered_pageview_count > 0")
        return ast.Alias(
            alias=alias,
            expr=ast.Tuple(
                exprs=[
                    ast.Call(
                        name="uniqIf",
                        args=[
                            ast.Field(chain=[column]),
                            ast.And(exprs=[traffic_filter, self.runner._current_period_expression()])
                            if self.runner.query_compare_to_date_range
                            else traffic_filter,
                        ],
                    ),
                    ast.Call(
                        name="uniqIf",
                        args=[
                            ast.Field(chain=[column]),
                            ast.And(exprs=[traffic_filter, self.runner._previous_period_expression()]),
                        ],
                    )
                    if self.runner.query_compare_to_date_range
                    else ast.Constant(value=None),
                ]
            ),
        )

    def _event_aggregation_placeholders(self) -> dict[str, ast.Expr]:
        if not self.runner.query.includeTrafficMetrics:
            return {
                "filtered_person_id": parse_expr("any(person_id)"),
                "filtered_pageview_count": parse_expr("count()"),
            }
        traffic_event = parse_expr("events.event = '$pageview' OR events.event = '$screen'")
        return {
            "filtered_person_id": ast.Call(
                name="anyIf", args=[ast.Field(chain=["events", "person_id"]), traffic_event]
            ),
            "filtered_pageview_count": ast.Call(name="countIf", args=[traffic_event]),
        }

    def _inner_query(self, breakdown: ast.Expr) -> ast.SelectQuery:
        query = parse_select(
            self.INNER_QUERY,
            timings=self.runner.timings,
            placeholders={
                **self._event_aggregation_placeholders(),
                "breakdown_value": breakdown,
                "event_where": self.runner.event_type_expr,
                "all_properties": self.runner.all_properties(),
                "inside_periods": self.runner._periods_expression(),
            },
        )

        assert isinstance(query, ast.SelectQuery)

        if self.runner.conversion_count_expr and self.runner.conversion_person_id_expr:
            query.select.append(ast.Alias(alias="conversion_count", expr=self.runner.conversion_count_expr))
            query.select.append(ast.Alias(alias="conversion_person_id", expr=self.runner.conversion_person_id_expr))

        return query


class NoJoinSimpleBreakdownStrategy(SimpleBreakdownStrategy):
    """Simple breakdown without the events↔sessions join.

    Eligible when the tile displays no session-derived column (no bounce
    rate) and the breakdown value is computed from event columns — the join
    then contributes only the session grouping key and the session-start
    timestamp, both recoverable from the UUIDv7 session id. Conversion-goal
    columns aggregate event fields, so a goal keeps the query eligible.
    The outer query is inherited unchanged; only the inner scan differs.
    Filters (user + test account) apply inline to the single events scan, so
    filtered and unfiltered queries are equally eligible."""

    INNER_QUERY = NO_JOIN_MAIN_INNER_QUERY

    def build_query(self) -> ast.SelectQuery:
        WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="stats_table_simple_breakdown").inc()
        return super().build_query()


class ChannelTypeStrategy(SimpleBreakdownStrategy):
    """INITIAL_CHANNEL_TYPE breakdown.

    Shares the ``MAIN_INNER_QUERY`` skeleton with ``SimpleBreakdownStrategy``,
    but the breakdown value ``session.$channel_type`` is NOT a single field
    lookup. In ``sessions_v2.py`` it unfolds via ``create_channel_type_expr``
    into a multi-input case expression composing ten entry-level session
    fields (``$entry_utm_{campaign,medium,source}``,
    ``$entry_{current_url,hostname,pathname,referring_domain,gad_source}``,
    plus ``isNotNull`` on ``$entry_{gclid,fbclid}``) and applies any
    ``customChannelTypeRules`` from the query modifiers. That makes
    per-row work materially heavier than other simple breakdowns, which
    is why this gets its own tag for attribution even though the outer
    SQL is the same template."""


class ChannelTypeTwoPhaseStrategy(ChannelTypeStrategy):
    """INITIAL_CHANNEL_TYPE breakdown without the per-event sessions join.

    Eligible when the tile shows only visitors and views: every other
    session-derived column would need the join back. The outer query is
    inherited unchanged; only the inner scan differs.
    """

    INNER_QUERY = CHANNEL_TYPE_TWO_PHASE_INNER_QUERY

    def build_query(self) -> ast.SelectQuery:
        WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="stats_table_channel_type").inc()
        return super().build_query()

    def _inner_query(self, breakdown: ast.Expr) -> ast.SelectQuery:
        query = parse_select(
            self.INNER_QUERY,
            timings=self.runner.timings,
            placeholders={
                **self._event_aggregation_placeholders(),
                "event_where": self.runner.event_type_expr,
                "all_properties": self.runner.all_properties(),
                "inside_periods": self.runner._periods_expression(),
                "sessions_in_range": self._sessions_start_range(),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _sessions_start_range(self) -> ast.Expr:
        # Without a compare period the outer query counts every in-range event, so a
        # session that started before the range still needs its channel. The lazy
        # events↔sessions join pads its session pushdown by 3 days; pad the same way
        # so both paths see the same sessions.
        date_from = self.runner.query_date_range.date_from()
        compare = self.runner.query_compare_to_date_range
        if compare is not None:
            date_from = min(date_from, compare.date_from())
        start_range = parse_expr(
            "and(sessions.$start_timestamp >= {date_from} - toIntervalDay(3), sessions.$start_timestamp <= {date_to})",
            placeholders={
                "date_from": ast.Constant(value=date_from),
                "date_to": ast.Constant(value=self.runner.query_date_range.date_to()),
            },
        )
        if not self.runner.restrict_sessions:
            return start_range
        # The LEFT JOIN keeps only the sessions of the events side, so reading only those sessions keeps the result.
        # `build_direct_session_id_in_pushdown` moves this filter below the sessions GROUP BY.
        event_session_ids = parse_select(
            """
SELECT DISTINCT events.$session_id_uuid
FROM events
WHERE and(events.$session_id_uuid IS NOT NULL, {inside_periods}, {event_where}, {filters})
            """,
            placeholders={
                "inside_periods": self.runner._periods_expression(),
                "event_where": self.runner.event_type_expr,
                "filters": self.runner.events_evaluable_filters(),
            },
        )
        return ast.And(
            exprs=[
                start_range,
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["sessions", "session_id_v7"]),
                    right=event_session_ids,
                ),
            ]
        )


class FirstPageviewAttributionStrategy(SimpleBreakdownStrategy):
    """Breakdowns attributed to the session's first ``$pageview``/``$screen``.

    Same outer query as ``SimpleBreakdownStrategy``, but the inner scan is two
    levels: a per-session aggregate (``GROUP BY session_id`` with a single
    ``argMinIf`` tuple anchoring every property to the earliest in-range
    pageview) wrapped in a projection that computes the breakdown value from
    the aliased tuple. See ``FIRST_PAGEVIEW_INNER_QUERY`` for why the aggregate
    must be aliased. Conversion aggregates go into the per-session level, with
    pass-through columns added to the projection.
    """

    INNER_QUERY = FIRST_PAGEVIEW_INNER_QUERY

    def _inner_query(self, breakdown: ast.Expr) -> ast.SelectQuery:
        query = parse_select(
            self.INNER_QUERY,
            timings=self.runner.timings,
            placeholders={
                **self._event_aggregation_placeholders(),
                "breakdown_value": breakdown,
                "first_pageview_properties": self.runner._first_pageview_properties_expr(),
                "event_where": self.runner.event_type_expr,
                "all_properties": self.runner.all_properties(),
                "inside_periods": self.runner._periods_expression(),
                "session_id_present": self.runner.events_session_id_present,
            },
        )

        assert isinstance(query, ast.SelectQuery)

        if self.runner.conversion_count_expr and self.runner.conversion_person_id_expr:
            assert query.select_from is not None
            per_session_query = query.select_from.table
            assert isinstance(per_session_query, ast.SelectQuery)
            per_session_query.select.append(ast.Alias(alias="conversion_count", expr=self.runner.conversion_count_expr))
            per_session_query.select.append(
                ast.Alias(alias="conversion_person_id", expr=self.runner.conversion_person_id_expr)
            )
            query.select.append(ast.Field(chain=["conversion_count"]))
            query.select.append(ast.Field(chain=["conversion_person_id"]))

        return query


class NoJoinFirstPageviewAttributionStrategy(FirstPageviewAttributionStrategy):
    """First-pageview attribution without the events↔sessions join.

    The per-session level of ``FIRST_PAGEVIEW_INNER_QUERY`` reads the sessions
    side only for the grouping key and the start timestamp once bounce rate is
    off; both come from the UUIDv7 session id here. Same eligibility as
    ``NoJoinSimpleBreakdownStrategy``."""

    INNER_QUERY = NO_JOIN_FIRST_PAGEVIEW_INNER_QUERY

    def build_query(self) -> ast.SelectQuery:
        WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="stats_table_first_pageview_attribution").inc()
        return super().build_query()


class PathBounceStrategy(StatsTableQueryStrategy):
    """PAGE breakdown with bounce rate (no scroll depth or avg time)."""

    def build_query(self) -> ast.SelectQuery:
        with self.runner.timings.measure("stats_table_path_bounce"):
            query = parse_select(
                PATH_BOUNCE_QUERY,
                timings=self.runner.timings,
                placeholders={
                    "breakdown_value": self.runner._counts_breakdown_value(),
                    "session_properties": self.runner.session_properties(),
                    "event_properties": self.runner._event_properties(),
                    "bounce_event_properties": self.runner._event_properties_for_bounce_rate(),
                    "bounce_breakdown_value": self.runner._bounce_entry_pathname_breakdown(),
                    "current_period": self.runner._current_period_expression(),
                    "previous_period": self.runner._previous_period_expression(),
                    "inside_periods": self.runner._periods_expression(),
                },
            )
        assert isinstance(query, ast.SelectQuery)
        return self._finalize_query(query)


class PathBounceAvgTimeStrategy(StatsTableQueryStrategy):
    """PAGE breakdown with average time on page and bounce rate."""

    def build_query(self) -> ast.SelectQuery:
        with self.runner.timings.measure("stats_table_path_bounce_and_avg_time"):
            query = parse_select(
                PATH_BOUNCE_AND_AVG_TIME_QUERY,
                timings=self.runner.timings,
                placeholders={
                    "breakdown_value": self.runner._counts_breakdown_value(),
                    "session_properties": self.runner.session_properties(),
                    "event_properties": self.runner._event_properties(),
                    "time_on_page_event_properties": self.runner._event_properties_for_scroll(),
                    "time_on_page_breakdown_value": self.runner._scroll_prev_pathname_breakdown(),
                    "bounce_event_properties": self.runner._event_properties_for_bounce_rate(),
                    "bounce_breakdown_value": self.runner._bounce_entry_pathname_breakdown(),
                    "current_period": self.runner._current_period_expression(),
                    "previous_period": self.runner._previous_period_expression(),
                    "avg_current_period": self.runner._current_period_expression("timestamp"),
                    "avg_previous_period": self.runner._previous_period_expression("timestamp"),
                    "inside_periods": self.runner._periods_expression(),
                },
            )
        assert isinstance(query, ast.SelectQuery)
        return self._finalize_query(query)


class NoJoinPathBounceStrategy(StatsTableQueryStrategy):
    """PAGE breakdown with bounce rate, without the events↔sessions join.

    Only selected when the runner's ``should_skip_session_join`` gate holds, so
    nothing in the query constrains which sessions qualify: counts come straight
    from events (bucketed by event timestamp instead of session start) and bounce
    comes straight from the sessions table (bucketed by session start). Semantics
    shift only at range boundaries; measured drift on team 2 over 30d was ≤0.8%
    on visitors/views and ≤0.001 on bounce rate.
    """

    QUERY = NO_JOIN_PATH_BOUNCE_QUERY
    TIMING_KEY = "stats_table_no_join_path_bounce"
    COUNTER_FAMILY = "stats_table_paths"

    def build_query(self) -> ast.SelectQuery:
        WEB_ANALYTICS_NO_JOIN_SERVED.labels(family=self.COUNTER_FAMILY).inc()
        with self.runner.timings.measure(self.TIMING_KEY):
            query = parse_select(
                self.QUERY,
                timings=self.runner.timings,
                placeholders=self._placeholders(),
            )
        assert isinstance(query, ast.SelectQuery)
        return self._finalize_query(query, session_column="$session_id_uuid", period_column="timestamp")

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            "breakdown_value": self.runner._counts_breakdown_value(),
            "events_session_id_present": self.runner.events_session_id_present,
            "bounce_breakdown_value": self.runner._bounce_entry_pathname_breakdown_sessions(),
            "current_timestamp_period": self.runner._current_period_expression("timestamp"),
            "previous_timestamp_period": self.runner._previous_period_expression("timestamp"),
            "inside_timestamp_periods": self.runner._periods_expression("timestamp"),
            "current_session_period": self.runner._current_period_expression("$start_timestamp"),
            "previous_session_period": self.runner._previous_period_expression("$start_timestamp"),
            "inside_session_periods": self.runner._periods_expression("$start_timestamp"),
            "event_filters": ast.Constant(value=True),
            "bounce_sessions_filter": ast.Constant(value=True),
        }


class NoJoinPathBounceAvgTimeStrategy(NoJoinPathBounceStrategy):
    """PAGE breakdown with average time on page and bounce rate, join-free.

    The time-on-page subquery was already events-only in the join shape; it is
    carried over unchanged.
    """

    QUERY = NO_JOIN_PATH_BOUNCE_AND_AVG_TIME_QUERY
    TIMING_KEY = "stats_table_no_join_path_bounce_and_avg_time"

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            **super()._placeholders(),
            "time_on_page_breakdown_value": self.runner._scroll_prev_pathname_breakdown(),
            "time_on_page_filters": ast.Constant(value=True),
        }


class SessionIdSetPathBounceStrategy(NoJoinPathBounceStrategy):
    """PAGE breakdown with bounce rate for filtered queries, join-free.

    Same two-scan shape as the no-join strategy, linked by a session-id set:
    counts apply the events-side filters directly; the bounce side aggregates
    only sessions whose ids appear in a `SELECT DISTINCT $session_id_uuid`
    subquery over events matching the pathname-excluded filters (mirroring the
    join path's `_event_properties_for_bounce_rate` semantics — a session's
    entry-path bounce rate must not be restricted by which pathname is being
    viewed). The id filter is rewritten below the per-session GROUP BY by
    `build_direct_session_id_in_pushdown` (GLOBAL IN, executed once) when the
    runner flips the `sessionIdPushdown` modifier at execution. When the only
    filter is `$pathname`, the bounce side has nothing to filter by and stays
    unfiltered — no id set, no preflight.
    """

    TIMING_KEY = "stats_table_session_id_set_path_bounce"
    COUNTER_FAMILY = "stats_table_paths_session_id_set"

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            **super()._placeholders(),
            "event_filters": self.runner._event_properties(),
            "bounce_sessions_filter": self.runner._session_id_set_bounce_filter(),
        }


class SessionIdSetPathBounceAvgTimeStrategy(SessionIdSetPathBounceStrategy):
    """PAGE breakdown with average time on page and bounce rate, filtered, join-free."""

    QUERY = NO_JOIN_PATH_BOUNCE_AND_AVG_TIME_QUERY
    TIMING_KEY = "stats_table_session_id_set_path_bounce_and_avg_time"

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            **super()._placeholders(),
            "time_on_page_breakdown_value": self.runner._scroll_prev_pathname_breakdown(),
            "time_on_page_filters": self.runner._event_properties_for_scroll(),
        }


class SessionlessPathBounceStrategy(NoJoinPathBounceStrategy):
    """PAGE breakdown with bounce rate, with bounce computed from events grouped by session.

    Same two-scan shape as the no-join strategy, but the bounce side reads the per-session rows of
    SESSIONLESS_SESSIONS_QUERY instead of the sessions table, so the whole query runs on the events
    cluster. Opt-in through the `webAnalyticsSessionlessShape` modifier.
    """

    QUERY = SESSIONLESS_PATH_BOUNCE_QUERY
    TIMING_KEY = "stats_table_sessionless_path_bounce"
    COUNTER_FAMILY = "stats_table_paths_sessionless"

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            **super()._placeholders(),
            "sessions": build_sessionless_sessions_query(self.runner),
            "bounce_breakdown_value": self.runner._sessionless_entry_pathname_breakdown(),
            "current_session_period": self.runner._current_period_expression("start_timestamp"),
            "previous_session_period": self.runner._previous_period_expression("start_timestamp"),
        }


class SessionlessPathBounceAvgTimeStrategy(SessionlessPathBounceStrategy):
    """PAGE breakdown with average time on page and bounce rate, bounce computed from events."""

    QUERY = SESSIONLESS_PATH_BOUNCE_AND_AVG_TIME_QUERY
    TIMING_KEY = "stats_table_sessionless_path_bounce_and_avg_time"

    def _placeholders(self) -> dict[str, ast.Expr]:
        return {
            **super()._placeholders(),
            "time_on_page_breakdown_value": self.runner._scroll_prev_pathname_breakdown(),
            "time_on_page_filters": ast.Constant(value=True),
        }


class SessionlessEntryExitBreakdownStrategy(SimpleBreakdownStrategy):
    """INITIAL_PAGE and EXIT_PAGE breakdowns from events grouped by session.

    The entry and exit page of a session are the argMin and argMax pathname of its pageviews, so
    the inner scan is the per-session query of SESSIONLESS_SESSIONS_QUERY laid out like
    MAIN_INNER_QUERY, and the simple-breakdown outer query is inherited unchanged. Opt-in through
    the `webAnalyticsSessionlessShape` modifier.
    """

    def build_query(self) -> ast.SelectQuery:
        WEB_ANALYTICS_NO_JOIN_SERVED.labels(family="stats_table_entry_exit_sessionless").inc()
        return super().build_query()

    def _inner_query(self, breakdown: ast.Expr) -> ast.SelectQuery:
        query = parse_select(
            SESSIONLESS_ENTRY_EXIT_INNER_QUERY,
            timings=self.runner.timings,
            placeholders={
                "breakdown_value": breakdown,
                "sessions": build_sessionless_sessions_query(self.runner),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query


class FrustrationMetricsStrategy(StatsTableQueryStrategy):
    """FRUSTRATION_METRICS breakdown: rage clicks, dead clicks, errors."""

    def build_query(self) -> ast.SelectQuery:
        with self.runner.timings.measure("stats_table_frustration_metrics"):
            selects: list[ast.Expr] = [
                ast.Alias(alias="context.columns.breakdown_value", expr=self.runner._processed_breakdown_value()),
                self.runner._period_comparison_tuple("rage_clicks_count", "context.columns.rage_clicks", "sum"),
                self.runner._period_comparison_tuple("dead_clicks_count", "context.columns.dead_clicks", "sum"),
                self.runner._period_comparison_tuple("errors_count", "context.columns.errors", "sum"),
            ]

            having_exprs: list[ast.Expr] = [self._having()]
            outer_breakdown = self.runner.outer_where_breakdown()
            if outer_breakdown:
                having_exprs.append(outer_breakdown)

            query = ast.SelectQuery(
                select=selects,
                select_from=ast.JoinExpr(table=self._inner_query()),
                group_by=[ast.Field(chain=["context.columns.breakdown_value"])],
                having=ast.And(exprs=having_exprs),
                order_by=self._order_by(),
            )

        return query

    def _inner_query(self) -> ast.SelectQuery:
        query = parse_select(
            FRUSTRATION_METRICS_INNER_QUERY,
            timings=self.runner.timings,
            placeholders={
                "breakdown_value": self.runner._counts_breakdown_value(),
                "event_where": parse_expr(
                    "events.event IN ('$pageview', '$screen', '$rageclick', '$dead_click', '$exception')"
                ),
                "all_properties": self.runner.all_properties(),
                "inside_periods": self.runner._periods_expression(),
            },
        )

        assert isinstance(query, ast.SelectQuery)
        return query

    def _having(self) -> ast.Expr:
        zero_tuple = ast.Tuple(exprs=[ast.Constant(value=0), ast.Constant(value=0)])
        return ast.Or(
            exprs=[
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Gt,
                    left=ast.Field(chain=["context.columns.rage_clicks"]),
                    right=zero_tuple,
                ),
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Gt,
                    left=ast.Field(chain=["context.columns.dead_clicks"]),
                    right=zero_tuple,
                ),
                ast.CompareOperation(
                    op=ast.CompareOperationOp.Gt,
                    left=ast.Field(chain=["context.columns.errors"]),
                    right=zero_tuple,
                ),
            ]
        )

    def _order_by(self) -> list[ast.OrderExpr]:
        return [
            ast.OrderExpr(expr=ast.Field(chain=["context.columns.errors"]), order="DESC"),
            ast.OrderExpr(expr=ast.Field(chain=["context.columns.rage_clicks"]), order="DESC"),
            ast.OrderExpr(expr=ast.Field(chain=["context.columns.dead_clicks"]), order="DESC"),
        ]
