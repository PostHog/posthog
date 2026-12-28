import json
import hashlib
from functools import cached_property
from typing import Any, cast

from posthog.schema import (
    ActionsNode,
    BaseMathType,
    Breakdown as BreakdownSchema,
    ChartDisplayType,
    DataWarehouseNode,
    EventsNode,
    GroupNode,
    HogQLQueryModifiers,
    TrendsQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext, get_breakdown_limit_for_context
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import action_to_expr, property_to_expr
from posthog.hogql.timings import HogQLTimings

from posthog.hogql_queries.data_warehouse_mixin import DataWarehouseInsightQueryMixin
from posthog.hogql_queries.utils.breakdowns import BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_OTHER_STRING_LABEL
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.instance_setting import get_instance_setting
from posthog.models.team.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.actions.backend.facade.api import get_action
from products.actions.backend.facade.contracts import ActionNotFound
from products.product_analytics.backend.hogql_queries.trends.aggregation_operations import AggregationOperations
from products.product_analytics.backend.hogql_queries.trends.breakdown import Breakdown
from products.product_analytics.backend.hogql_queries.trends.display import TrendsDisplay
from products.product_analytics.backend.hogql_queries.trends.utils import group_node_to_expr, is_groups_math
from products.web_analytics.backend.hogql_queries.first_pageview_attribution import (
    first_pageview_aware_properties_to_expr,
)

# A series query holds one 64-bit hash per shared breakdown value as a constant. The limit bounds that query text.
MAX_SHARED_BREAKDOWN_VALUES = 10_000


class TrendsQueryBuilder(DataWarehouseInsightQueryMixin):
    query: TrendsQuery
    team: Team
    query_date_range: QueryDateRange
    series: EventsNode | ActionsNode | DataWarehouseNode | GroupNode
    timings: HogQLTimings
    modifiers: HogQLQueryModifiers
    limit_context: LimitContext
    shared_breakdown_value_hashes: list[int] | None

    def __init__(
        self,
        trends_query: TrendsQuery,
        team: Team,
        query_date_range: QueryDateRange,
        series: EventsNode | ActionsNode | DataWarehouseNode | GroupNode,
        timings: HogQLTimings,
        modifiers: HogQLQueryModifiers,
        limit_context: LimitContext = LimitContext.QUERY,
        shared_breakdown_value_hashes: list[int] | None = None,
    ):
        self.query = trends_query
        self.team = team
        self.query_date_range = query_date_range
        self.series = series
        self.timings = timings
        self.modifiers = modifiers
        self.limit_context = limit_context
        self.shared_breakdown_value_hashes = shared_breakdown_value_hashes

    def build_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        events_query = self._base_events_query()
        inner_query = self._inner_select_query(inner_query=events_query)

        if self._trends_display.is_total_value():
            if not self.breakdown.enabled:
                return events_query
            return self._total_value_by_breakdown_query(inner_query=inner_query)

        return self._outer_select_query(inner_query=inner_query)

    def _total_value_by_breakdown_query(self, inner_query: ast.SelectQuery) -> ast.SelectQuery | ast.SelectSetQuery:
        rank_query = cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT
                    count as total,
                    breakdown_value as breakdown_value,
                    row_number() OVER (ORDER BY total DESC) as row_number
                FROM {inner_query}
                ORDER BY
                    total DESC,
                    breakdown_value ASC
                """,
                placeholders={
                    "inner_query": inner_query,
                },
            ),
        )
        if self._other_is_weighted_average:
            rank_query.select.append(ast.Field(chain=["weight"]))

        return parse_select(
            """
            SELECT
                {outer_agg} AS total,
                {breakdown_select}
            FROM
                {rank_query}
            WHERE {breakdown_filter}
            GROUP BY breakdown_value
            ORDER BY
                {breakdown_order_by},
                total DESC,
                breakdown_value ASC
            """,
            placeholders={
                "outer_agg": self._other_aggregation(ast.Field(chain=["total"])),
                "breakdown_select": self._breakdown_outer_query_select(
                    self.breakdown, breakdown_limit=self._get_breakdown_limit() + 1
                ),
                "rank_query": rank_query,
                "breakdown_filter": self._breakdown_outer_query_filter(self.breakdown),
                "breakdown_order_by": self._breakdown_query_order_by(self.breakdown),
            },
        )

    def _outer_select_query(self, inner_query: ast.SelectQuery) -> ast.SelectQuery | ast.SelectSetQuery:
        if self._use_ranked_breakdown_rows:
            return self._ranked_breakdown_rows_query(inner_query)

        if self.breakdown.enabled and self._team_flag_fewer_array_ops():
            if self.breakdown.is_multiple_breakdown:
                breakdown_count = len(self.breakdown.field_exprs)
                breakdown_other_expr = parse_expr(
                    str([BREAKDOWN_OTHER_STRING_LABEL] * breakdown_count),
                )
            else:
                breakdown_other_expr = ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL)

            breakdown_limit_expr = ast.Constant(value=self._get_breakdown_limit())
            is_other_breakdown_expr = self._is_other_breakdown_expr(
                is_other_by_rank=parse_expr(
                    "breakdown_rank > {breakdown_limit}", placeholders={"breakdown_limit": breakdown_limit_expr}
                ),
                # Qualified, because the "Other" select aliases its label as `breakdown_value`
                breakdown_value=ast.Field(chain=["ranked_breakdown_values", "breakdown_value"]),
            )
            is_top_breakdown_expr = (
                parse_expr(
                    "breakdown_rank <= {breakdown_limit}", placeholders={"breakdown_limit": breakdown_limit_expr}
                )
                if self.shared_breakdown_value_hashes is None
                else ast.Not(expr=is_other_breakdown_expr)
            )
            is_cumulative = self._trends_display.display_type == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE

            return parse_select(
                f"""
                WITH
                breakdown_series AS (
                    -- Raw per-day breakdown rows
                    SELECT * FROM {{inner_query}}
                ),
                totals_per_breakdown AS (
                    -- Aggregate totals per breakdown for ranking
                    SELECT
                        breakdown_value,
                        sum(count) AS total_count_for_breakdown,
                        {{breakdown_order}} AS ordering
                    FROM breakdown_series
                    GROUP BY breakdown_value
                ),
                ranked_breakdown_totals AS (
                    -- Global rank applied to aggregated totals
                    SELECT
                        breakdown_value,
                        ordering,
                        total_count_for_breakdown,
                        row_number() OVER (
                            ORDER BY ordering ASC, total_count_for_breakdown DESC, breakdown_value ASC
                        ) AS breakdown_rank
                    FROM totals_per_breakdown
                ),
                ranked_breakdown_values AS (
                    -- Attach ranks back to per-day rows
                    SELECT
                        breakdown_series.*,
                        ranked_breakdown_totals.ordering,
                        ranked_breakdown_totals.breakdown_rank
                    FROM breakdown_series
                    JOIN ranked_breakdown_totals ON ranked_breakdown_totals.breakdown_value = breakdown_series.breakdown_value
                ),
                top_n_breakdown_values AS (
                    -- Top N breakdown values
                    SELECT
                        day_start,
                        count AS value,
                        breakdown_value
                    FROM ranked_breakdown_values
                    WHERE {{is_top_breakdown}}
                ),
                other_breakdown_values AS (
                    -- "Other" breakdown value
                    SELECT
                        day_start,
                        {{outer_agg}} as value,
                        {{breakdown_other}} as breakdown_value
                    FROM ranked_breakdown_values
                    WHERE {{is_other_breakdown}}
                    GROUP BY day_start
                ),
                top_n_and_other_breakdown_values AS (
                    -- Combine and order top N and "other" breakdown values
                    SELECT * FROM (
                        SELECT * FROM top_n_breakdown_values
                        UNION ALL
                        SELECT * FROM other_breakdown_values
                    ) ORDER BY day_start, value
                )

                -- Transpose the results into arrays for each breakdown value
                {"SELECT date, total, breakdown_value FROM (" if is_cumulative else ""}
                SELECT
                    {{all_dates}},
                    arrayMap(d ->
                        arraySum(
                            arrayMap((v, dd) -> dd = d ? v : 0, vals, days)
                        ),
                        date
                    ) AS {"values" if is_cumulative else "total"},
                    {"arrayMap(i -> arraySum(arraySlice(values, 1, i)), arrayEnumerate(values)) AS total," if is_cumulative else ""}
                    breakdown_value
                FROM (
                    SELECT
                        groupArray(day_start) AS days,
                        groupArray(value) AS vals,
                        breakdown_value
                    FROM top_n_and_other_breakdown_values
                    GROUP BY breakdown_value
                )
                ORDER BY {{breakdown_order}} ASC, arraySum(total) DESC, breakdown_value ASC
                {")" if is_cumulative else ""}
                """,
                {
                    "inner_query": inner_query,
                    "breakdown_other": breakdown_other_expr,
                    "is_top_breakdown": is_top_breakdown_expr,
                    "is_other_breakdown": is_other_breakdown_expr,
                    "breakdown_order": self._breakdown_query_order_by(self.breakdown),
                    "all_dates": self._get_date_subqueries(),
                    "outer_agg": self._other_aggregation(ast.Field(chain=["count"])),
                    **self.query_date_range.to_placeholders(),
                },
            )

        total_array = parse_expr(
            """
            arrayMap(
                _match_date ->
                    arraySum(
                        arraySlice(
                            groupArray(ifNull(count, 0)),
                            indexOf(groupArray(day_start) as _days_for_count, _match_date) as _index,
                            arrayLastIndex(x -> x = _match_date, _days_for_count) - _index + 1
                        )
                    ),
                date
            )
        """
        )

        if self._trends_display.display_type == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE:
            # fill zeros in with the previous value
            total_array = parse_expr(
                """
            arrayFill(x -> x > 0, {total_array} )
            """,
                {"total_array": total_array},
            )

        select: list[ast.Expr] = [
            self._get_date_subqueries(),
        ]

        smoothing_intervals = 1
        if (
            self.query.trendsFilter is not None
            and self.query.trendsFilter.smoothingIntervals is not None
            and self.query.trendsFilter.smoothingIntervals > 1
        ):
            smoothing_intervals = int(self.query.trendsFilter.smoothingIntervals)
            rolling_average = ast.Alias(
                alias="total", expr=self._rolling_average(ast.Field(chain=["total_array"]), smoothing_intervals)
            )
            select = [
                *select,
                ast.Alias(alias="total_array", expr=total_array),
                rolling_average,
            ]
        else:
            select.append(ast.Alias(alias="total", expr=total_array))

        query = ast.SelectQuery(
            select=select,
            select_from=ast.JoinExpr(table=inner_query),
        )

        query.order_by = []

        if self.breakdown.enabled:
            query.select.append(
                ast.Alias(
                    alias="breakdown_value",
                    expr=ast.Field(chain=["breakdown_value"]),
                )
            )

            query.select.append(ast.Alias(alias="row_number", expr=parse_expr("rowNumberInAllBlocks()")))
            query.group_by = [ast.Field(chain=["breakdown_value"])]

            query.order_by.append(ast.OrderExpr(expr=self._breakdown_query_order_by(self.breakdown), order="ASC"))
            query.order_by.append(
                ast.OrderExpr(expr=ast.Call(name="arraySum", args=[ast.Field(chain=["total"])]), order="DESC")
            )
            query.order_by.append(ast.OrderExpr(expr=ast.Field(chain=["breakdown_value"]), order="ASC"))

            if self._other_is_weighted_average:
                return self._merge_other_as_weighted_average(query, smoothing_intervals)

            # TODO: What happens with cohorts and this limit?
            # arrayFold is basically arrayReduce (but you can pass your own lambda function)
            # it takes result array from the outer query which looks like this (if they're grouped under "other" values):
            # [
            #   [0, 0, 1],
            #   [0, 1, 0]
            # ]
            # and combines them using the appropriate operation (sum for counts, max for max, etc.)
            array_merge_operation = self._aggregation_operation.get_array_fold_merge_operation()
            return parse_select(
                f"""
                SELECT
                    groupArray(1)(date)[1] as date,
                    arrayFold(
                        (acc, x) -> arrayMap(
                            i -> {array_merge_operation},
                            range(1, length(date) + 1)
                        ),
                        groupArray(ifNull(total, 0)),
                        arrayWithConstant(length(date), reinterpretAsFloat64(0))
                    ) as total,
                    {{breakdown_select}}
                FROM {{outer_query}}
                WHERE {{breakdown_filter}}
                GROUP BY breakdown_value
                ORDER BY
                    {{breakdown_order_by}},
                    arraySum(total) DESC,
                    breakdown_value ASC
            """,
                {
                    "breakdown_select": self._breakdown_outer_query_select(self.breakdown),
                    "outer_query": query,
                    "breakdown_filter": self._breakdown_outer_query_filter(self.breakdown),
                    "breakdown_order_by": self._breakdown_query_order_by(self.breakdown),
                },
            )

        query.order_by.append(
            ast.OrderExpr(expr=ast.Call(name="arraySum", args=[ast.Field(chain=["total"])]), order="DESC")
        )

        return query

    def _merge_other_as_weighted_average(
        self, query: ast.SelectQuery, smoothing_intervals: int
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        """
        Adds three lists to `query`, which has one row for each breakdown value, and returns the query that merges
        the rows under "Other" into one row, as an average weighted by `weight`. A row that is not merged keeps
        its `total`.

        The lists hold a value's days with rows, the weight of each day, and the average times that weight.
        They take the place of a second array on the date grid for every breakdown value: the lists are put on
        the grid only after the merge. "Other" adds the lists up by day and then takes the same last steps as
        `total`, so that it reads like the row of one breakdown value.
        """
        is_cumulative = self._trends_display.display_type == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE
        query.select.extend(
            [
                parse_expr("groupArray(day_start) AS weight_days"),
                parse_expr("groupArray(weight) AS weights"),
                # On a cumulative chart `count` is a running total, and `average` is the average of the row.
                parse_expr(
                    "groupArray(ifNull({average}, 0) * weight) AS weighted_sums",
                    {"average": ast.Field(chain=["average" if is_cumulative else "count"])},
                ),
            ]
        )
        other_total = parse_expr(
            """
            arrayMap(
                (_weighted_sum, _weight) -> if(_weight = 0, 0, _weighted_sum / _weight),
                {weighted_sums},
                {weights}
            )
            """,
            {
                "weighted_sums": self._summed_by_day(ast.Field(chain=["weighted_sums"])),
                "weights": self._summed_by_day(ast.Field(chain=["weights"])),
            },
        )
        if is_cumulative:
            other_total = parse_expr("arrayFill(x -> x > 0, arrayCumSum({values}))", {"values": other_total})
        if smoothing_intervals > 1:
            other_total = self._rolling_average(other_total, smoothing_intervals)

        return parse_select(
            """
            SELECT
                groupArray(1)(date)[1] as date,
                if(count() = 1, groupArray(1)(total)[1], {other_total}) as total,
                {breakdown_select}
            FROM {outer_query}
            WHERE {breakdown_filter}
            GROUP BY breakdown_value
            ORDER BY
                {breakdown_order_by},
                arraySum(total) DESC,
                breakdown_value ASC
            """,
            {
                "other_total": other_total,
                "breakdown_select": self._breakdown_outer_query_select(self.breakdown),
                "outer_query": query,
                "breakdown_filter": self._breakdown_outer_query_filter(self.breakdown),
                "breakdown_order_by": self._breakdown_query_order_by(self.breakdown),
            },
        )

    @staticmethod
    def _summed_by_day(values: ast.Expr) -> ast.Expr:
        """
        Returns the sum of `values` over the merged rows, as one number for each day of the chart.

        `sumMap` returns the days and their sums, and leaves out a day whose sum is 0. `indexOf` returns 0 for a day
        that is not there, and element 0 of a ClickHouse array is the default value, so such a day reads as 0.
        """
        return parse_expr(
            "arrayMap(_day -> sumMap(weight_days, {values}).2[indexOf(sumMap(weight_days, {values}).1, _day)], date)",
            {"values": values},
        )

    @staticmethod
    def _rolling_average(values: ast.Expr, smoothing_intervals: int) -> ast.Expr:
        return parse_expr(
            """
            arrayMap(
                i -> floor(arrayAvg(
                    arraySlice(
                        {values},
                        greatest(i-{smoothing_interval} + 1, 1),
                        least(i, {smoothing_interval})
                    )
                )),
                arrayEnumerate({values})
            )
            """,
            {"smoothing_interval": ast.Constant(value=smoothing_intervals), "values": values},
        )

    def _inner_select_query(
        self, inner_query: ast.SelectQuery | ast.SelectSetQuery, wrap_display: bool = True
    ) -> ast.SelectQuery:
        query = cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT
                    {outer_agg} AS count
                FROM {inner_query}
            """,
                placeholders={
                    "outer_agg": self._aggregation_operation.get_outer_aggregation(
                        ast.Field(chain=["total"]), is_histogram_breakdown=self.breakdown.is_histogram_breakdown
                    ),
                    "inner_query": inner_query,
                },
            ),
        )

        query.group_by = []
        query.order_by = []

        if self._other_is_weighted_average:
            self._select_average_weight(query)

        if not self._trends_display.is_total_value():
            query.select.append(ast.Field(chain=["day_start"]))
            query.group_by.append(ast.Field(chain=["day_start"]))
            query.order_by.append(ast.OrderExpr(expr=ast.Field(chain=["day_start"]), order="ASC"))

        if self.breakdown.enabled:
            query = self._inner_breakdown_subquery(query, self.breakdown)

        if (
            wrap_display
            and self._trends_display.should_wrap_inner_query()
            and (not self._team_flag_fewer_array_ops() or not self.breakdown.enabled)
        ):
            query = self._trends_display.wrap_inner_query(query, self.breakdown.enabled)
            if self.breakdown.enabled:
                query.select.append(ast.Field(chain=["breakdown_value"]))
            if self._other_is_weighted_average:
                # The cumulative query turns `count` into a running total. `intervals.count` is still the average.
                assert query.select_from is not None
                query.select_from.alias = "intervals"
                query.select.extend([ast.Field(chain=["weight"]), parse_expr("intervals.count AS average")])

        return query

    def _select_average_weight(self, query: ast.SelectQuery) -> None:
        assert query.select_from is not None and isinstance(query.select_from.table, ast.SelectQuery)
        query.select_from.table.select.append(
            ast.Alias(alias="total_weight", expr=self._aggregation_operation.select_aggregation_weight())
        )
        query.select.append(parse_expr("sum(total_weight) AS weight"))

    def _base_events_query(
        self,
    ) -> ast.SelectQuery:
        events_filter = self._events_filter(
            ignore_breakdowns=False,
            breakdown=self.breakdown,
        )

        default_query = ast.SelectQuery(
            select=[ast.Alias(alias="total", expr=self._aggregation_operation.select_aggregation())],
            select_from=ast.JoinExpr(
                table=self._table_expr,
                alias="e",
                sample=(
                    ast.SampleExpr(sample_value=self._sample_value())
                    if not isinstance(self.series, DataWarehouseNode)
                    else None
                ),
            ),
            where=events_filter,
            group_by=[],
        )
        assert default_query.group_by is not None

        day_start = ast.Alias(
            alias="day_start",
            expr=ast.Call(
                name=f"toStartOf{self.query_date_range.interval_name.title()}", args=[ast.Field(chain=["timestamp"])]
            ),
        )

        if self._trends_display.is_total_value():
            if not self.breakdown.enabled:
                default_query.order_by = [ast.OrderExpr(expr=parse_expr("1"), order="DESC")]
        else:
            # For cumulative unique users or groups, we want to count each user or group once per query, not per day
            if (
                self.query.trendsFilter
                and self.query.trendsFilter.display == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE
                and (self.series.math == "unique_group" or self.series.math == "dau")
            ):
                day_start.expr = ast.Call(name="min", args=[day_start.expr])
                default_query.group_by.append(self._aggregation_operation.actor_id())
            else:
                default_query.group_by.append(ast.Field(chain=["day_start"]))
            default_query.select.append(day_start)

        # No breakdowns and no complex series aggregation
        if (
            not self.breakdown.enabled
            and not self._aggregation_operation.requires_query_orchestration()
            and not self._aggregation_operation.aggregating_on_session_property()
        ):
            return default_query
        # Both breakdowns and complex series aggregation
        elif (
            self.breakdown.enabled
            and self._aggregation_operation.requires_query_orchestration()
            and not self._aggregation_operation.is_first_time_ever_math()
        ):
            orchestrator = self._aggregation_operation.get_actors_query_orchestrator(
                events_where_clause=events_filter,
                sample_value=self._sample_value(),
            )

            orchestrator.events_query_builder.extend_select(self.breakdown.column_exprs)
            orchestrator.events_query_builder.extend_group_by(self.breakdown.field_exprs)

            orchestrator.inner_select_query_builder.extend_select(self.breakdown.alias_exprs)
            orchestrator.inner_select_query_builder.extend_group_by(self.breakdown.field_exprs)

            orchestrator.parent_select_query_builder.extend_select(self.breakdown.alias_exprs)
            if (
                self._aggregation_operation.is_total_value
                and not self._aggregation_operation.is_count_per_actor_variant()
            ):
                orchestrator.parent_select_query_builder.extend_group_by(self.breakdown.field_exprs)

            return orchestrator.build()
        elif self.breakdown.enabled and self._aggregation_operation.requires_query_orchestration():
            orchestrator = self._aggregation_operation.get_first_time_math_query_orchestrator(
                events_where_clause=events_filter,
                sample_value=self._sample_value(),
                event_name_filter=self._event_or_action_where_expr(),
            )
            orchestrator.events_query_builder.extend_select(self.breakdown.column_exprs, aggregate=True)
            orchestrator.parent_query_builder.extend_select(self.breakdown.alias_exprs)
            orchestrator.parent_query_builder.extend_group_by(self.breakdown.field_exprs)
            return orchestrator.build()
        # Breakdowns and session property math
        elif self.breakdown.enabled and self._aggregation_operation.aggregating_on_session_property():
            default_query.select = self._get_session_property_select_expr()
            default_query.group_by.append(ast.Field(chain=["$session_id"]))

            default_query.select.extend(self.breakdown.column_exprs)
            default_query.group_by.extend(self.breakdown.field_exprs)

            wrapper = self.session_duration_math_property_wrapper(default_query, self.breakdown)
            assert wrapper.group_by is not None

            if not self._trends_display.is_total_value():
                assert wrapper.group_by is not None
                assert isinstance(wrapper.select_from, ast.JoinExpr)
                assert isinstance(wrapper.select_from.table, ast.SelectQuery)
                assert wrapper.select_from.table.group_by is not None

                # can't use "default_query" directly anymore, must use "wrapper.select_from.table"
                wrapper.select_from.table.select.append(day_start)
                wrapper.select_from.table.group_by.append(ast.Field(chain=["day_start"]))

                wrapper.select.append(ast.Field(chain=["day_start"]))
                wrapper.group_by.append(ast.Field(chain=["day_start"]))

            return wrapper

        # Just breakdowns
        elif self.breakdown.enabled:
            default_query.select.extend(self.breakdown.column_exprs)
            default_query.group_by.extend(self.breakdown.field_exprs)

        # Just session property math
        elif self._aggregation_operation.aggregating_on_session_property():
            default_query.select = self._get_session_property_select_expr()
            default_query.group_by.append(ast.Field(chain=["$session_id"]))

            wrapper = self.session_duration_math_property_wrapper(default_query, self.breakdown)

            if not self._trends_display.is_total_value():
                assert wrapper.group_by is not None
                assert isinstance(wrapper.select_from, ast.JoinExpr)
                assert isinstance(wrapper.select_from.table, ast.SelectQuery)
                assert wrapper.select_from.table.group_by is not None

                # can't use "default_query" directly anymore, must use "wrapper.select_from.table"
                wrapper.select_from.table.select.append(day_start)
                wrapper.select_from.table.group_by.append(ast.Field(chain=["day_start"]))

                wrapper.select.append(ast.Field(chain=["day_start"]))
                wrapper.group_by.append(ast.Field(chain=["day_start"]))

            return wrapper
        # Just complex series aggregation
        elif self._aggregation_operation.requires_query_orchestration() and (
            self._aggregation_operation.is_first_time_ever_math()
        ):
            return self._aggregation_operation.get_first_time_math_query_orchestrator(
                events_where_clause=events_filter,
                sample_value=self._sample_value(),
                event_name_filter=self._event_or_action_where_expr(),
            ).build()
        elif self._aggregation_operation.requires_query_orchestration():
            return self._aggregation_operation.get_actors_query_orchestrator(
                events_where_clause=events_filter,
                sample_value=self._sample_value(),
            ).build()

        return default_query

    def _get_date_subqueries(self) -> ast.Expr:
        return parse_expr(
            """
            arrayMap(
                number -> {date_from_start_of_interval} + {number_interval_period}, -- NOTE: flipped the order around to use start date
                range(
                    0,
                    coalesce(
                        dateDiff(
                            {interval},
                            {date_from_start_of_interval},
                            {date_to_start_of_interval}
                        )
                    ) + 1
                )
            ) as date
        """,
            placeholders=self.query_date_range.to_placeholders(),
        )

    def _get_session_property_select_expr(self) -> list[ast.Expr]:
        validated_property = self._aggregation_operation._validate_session_property()

        if validated_property == "$session_duration":
            # Backwards compatibility: existing queries expect "session_duration" alias
            return [
                ast.Alias(
                    alias="session_duration",
                    expr=ast.Call(name="any", args=[ast.Field(chain=["session", "$session_duration"])]),
                )
            ]
        else:
            # Other session properties use "session_property" alias
            return [
                ast.Alias(
                    alias="session_property",
                    expr=ast.Call(name="any", args=[ast.Field(chain=["session", validated_property])]),
                )
            ]

    def _get_breakdown_limit(self) -> int:
        if self._trends_display.display_type == ChartDisplayType.WORLD_MAP:
            return 250

        breakdown_filter = self.query.breakdownFilter
        breakdown_limit = breakdown_filter.breakdown_limit if breakdown_filter else None
        limit = breakdown_limit or get_breakdown_limit_for_context(self.limit_context)

        # Cohorts are a user-picked, enumerable set — a smaller limit would push declared
        # cohorts into "Other", which crashes the label lookup in `build_series_response`.
        if (
            breakdown_filter is not None
            and breakdown_filter.breakdown_type == "cohort"
            and isinstance(breakdown_filter.breakdown, list)
        ):
            limit = max(limit, len(breakdown_filter.breakdown))

        return limit

    def _inner_breakdown_subquery(self, query: ast.SelectQuery, breakdown: Breakdown) -> ast.SelectQuery:
        assert self.query.breakdownFilter is not None  # type checking

        if not query.group_by:
            query.group_by = []

        if not query.order_by:
            query.order_by = []

        if breakdown.is_histogram_breakdown:
            query.ctes = {
                "min_max": ast.CTE(
                    name="min_max",
                    expr=self._base_events_query(),
                    cte_type="subquery",
                )
            }

            if breakdown.is_multiple_breakdown:
                breakdown_aliases = [
                    {
                        "alias": alias,
                        "histogram_bin_count": breakdown_schema.histogram_bin_count,
                    }
                    for breakdown_schema, alias in zip(
                        cast(list[BreakdownSchema], self.query.breakdownFilter.breakdowns),
                        breakdown.multiple_breakdowns_aliases,
                    )
                ]
            else:
                filter_bin_count = cast(int, self.query.breakdownFilter.breakdown_histogram_bin_count)

                breakdown_aliases = [
                    {
                        "alias": breakdown.breakdown_alias,
                        "histogram_bin_count": filter_bin_count,
                    }
                ]

            breakdown_aliases_with_histograms = [
                breakdown_alias
                for breakdown_alias in breakdown_aliases
                if isinstance(breakdown_alias.get("histogram_bin_count"), int)
            ]

            assert query.select_from is not None and isinstance(query.select_from.table, ast.SelectQuery)
            query.select_from.table.select.extend(
                [
                    # Using arrays would be more efficient here, _but_ only if there's low cardinality in breakdown_values
                    # If cardinality is high it'd blow up memory
                    # Clickhouse is reasonably clever not rereading the same data
                    parse_expr(
                        "(select {max} from min_max) as max_nums",
                        placeholders={
                            "max": ast.Array(
                                exprs=[
                                    ast.Call(
                                        name="max", args=[ast.Field(chain=[cast(str, histogram_breakdown["alias"])])]
                                    )
                                    for histogram_breakdown in breakdown_aliases_with_histograms
                                ]
                            )
                        },
                    ),
                    parse_expr(
                        "(select {min} from min_max) as min_nums",
                        placeholders={
                            "min": ast.Array(
                                exprs=[
                                    ast.Call(
                                        name="min", args=[ast.Field(chain=[cast(str, histogram_breakdown["alias"])])]
                                    )
                                    for histogram_breakdown in breakdown_aliases_with_histograms
                                ]
                            )
                        },
                    ),
                    parse_expr(
                        """
                            arrayMap(
                                (max_num, min_num, bin_count) -> arrayMap(x -> [
                                        (((max_num - min_num) / bin_count) * x) + min_num,
                                        (((max_num - min_num) / bin_count) * (x + 1))
                                            + min_num
                                            + if(x + 1 = bin_count, 0.01, 0)
                                    ],
                                    range(bin_count)
                                ),
                                max_nums,
                                min_nums,
                                {bin_counts}
                            ) as buckets
                        """,
                        placeholders={
                            "bin_counts": ast.Array(
                                exprs=[
                                    ast.Constant(value=alias["histogram_bin_count"])
                                    for alias in breakdown_aliases_with_histograms
                                ]
                            ),
                        },
                    ),
                ]
            )

            bucketed_breakdowns: list[ast.Expr] = []
            for breakdown_alias in breakdown_aliases:
                if not isinstance(breakdown_alias.get("histogram_bin_count"), int):
                    bucketed_breakdowns.append(ast.Field(chain=[cast(str, breakdown_alias["alias"])]))
                else:
                    alias_to_index = {
                        breakdown_alias["alias"]: idx
                        for idx, breakdown_alias in enumerate(breakdown_aliases_with_histograms)
                    }

                    alias_str = cast(str, breakdown_alias["alias"])
                    filter_expr = parse_expr(
                        """
                            arrayFilter(
                                x -> x[1] <= {alias} and {alias} < x[2],
                                buckets[{bucket_index}]
                            )[1]
                        """,
                        placeholders={
                            "alias": ast.Field(chain=[alias_str]),
                            "bucket_index": ast.Constant(value=alias_to_index[alias_str] + 1),
                        },
                    )

                    bucketed_breakdowns.append(
                        parse_expr(
                            """
                                empty({filter}) ? {nil} : {normalized_value}
                            """,
                            placeholders={
                                "nil": ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                                "filter": filter_expr,
                                "normalized_value": breakdown.get_replace_null_values_transform(filter_expr),
                            },
                        )
                    )

            breakdown_array = ast.Array(exprs=bucketed_breakdowns)

            query.select.append(
                ast.Alias(
                    alias="breakdown_value",
                    expr=(
                        breakdown_array
                        if breakdown.is_multiple_breakdown
                        else parse_expr("{arr}[1]", placeholders={"arr": breakdown_array})
                    ),
                )
            )

            query.group_by.append(ast.Field(chain=["breakdown_value"]))
        elif breakdown.is_multiple_breakdown:
            breakdowns_list: list[ast.Expr] = []
            for alias in breakdown.multiple_breakdowns_aliases:
                breakdowns_list.append(
                    ast.Call(
                        name="ifNull",
                        args=[
                            ast.Call(name="toString", args=[ast.Field(chain=[alias])]),
                            ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                        ],
                    )
                )
                query.group_by.append(ast.Field(chain=[alias]))
            query.select.append(ast.Alias(alias="breakdown_value", expr=ast.Array(exprs=breakdowns_list)))
        else:
            query.select.append(ast.Field(chain=[breakdown.breakdown_alias]))
            query.group_by.append(ast.Field(chain=[breakdown.breakdown_alias]))

        query.order_by.append(ast.OrderExpr(expr=ast.Field(chain=["breakdown_value"]), order="ASC"))

        return query

    def _events_filter(
        self,
        breakdown: Breakdown | None,
        ignore_breakdowns: bool = False,
    ) -> ast.Expr:
        series = self.series
        filters: list[ast.Expr] = []

        # Dates
        if not self._aggregation_operation.requires_query_orchestration():
            date_range_placeholders = self.query_date_range.to_placeholders()
            filters.extend(
                [
                    parse_expr(
                        "timestamp >= {date_from_with_adjusted_start_of_interval}", placeholders=date_range_placeholders
                    ),
                    parse_expr("timestamp <= {date_to}", placeholders=date_range_placeholders),
                ]
            )

        day_of_week_filter = self.query_date_range.day_of_week_filter_expr(ast.Field(chain=["timestamp"]))
        if day_of_week_filter is not None:
            filters.append(day_of_week_filter)

        # Filter by event or action name
        if not self._aggregation_operation.is_first_time_ever_math():
            event_or_action = self._event_or_action_where_expr()
            if event_or_action is not None:
                filters.append(event_or_action)

        # Filter Test Accounts
        if (
            self.query.filterTestAccounts
            and isinstance(self.team.test_account_filters, list)
            and len(self.team.test_account_filters) > 0
        ):
            for property in self.team.test_account_filters:
                filters.append(
                    property_to_expr(property, self.team, cohort_via_distinct_id=isinstance(series, DataWarehouseNode))
                )

        # Properties
        if self.query.properties is not None and self.query.properties != []:
            filters.append(self._properties_to_expr(self.query.properties))

        # Series Filters
        if series.properties is not None and series.properties != []:
            filters.append(self._properties_to_expr(series.properties))

        # Breakdown
        if not ignore_breakdowns and breakdown is not None:
            if breakdown.enabled and not breakdown.is_histogram_breakdown:
                breakdown_filter = breakdown.get_trends_query_where_filter()
                if breakdown_filter is not None:
                    filters.append(breakdown_filter)

        # Ignore empty groups
        if is_groups_math(series=series):
            filters.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.NotEq,
                    left=ast.Field(chain=["e", f"$group_{int(cast(int, self.series.math_group_type_index))}"]),
                    right=ast.Constant(value=""),
                )
            )

        if len(filters) == 0:
            return ast.Constant(value=True)

        return ast.And(exprs=filters)

    def _properties_to_expr(self, properties: Any) -> ast.Expr:
        # Web analytics passes its drill-down filter at both query and series level.
        return first_pageview_aware_properties_to_expr(
            properties,
            team=self.team,
            modifiers=self.modifiers,
            date_range=self.query_date_range,
            timings=self.timings,
            cohort_via_distinct_id=isinstance(self.series, DataWarehouseNode),
        )

    def _event_or_action_where_expr(self) -> ast.Expr | None:
        if isinstance(self.series, EventsNode):
            return self._get_event_expr(self.series)

        if isinstance(self.series, ActionsNode):
            return self._get_action_expr(self.series)

        if isinstance(self.series, GroupNode):
            return group_node_to_expr(self.series, self.team)

        return None

    def _get_event_expr(self, series: EventsNode) -> ast.Expr | None:
        if series.event is None:
            return None
        return parse_expr(
            "event = {event}",
            placeholders={"event": ast.Constant(value=series.event)},
        )

    def _get_action_expr(self, series: ActionsNode) -> ast.Expr | None:
        try:
            action = get_action(action_id=int(series.id), project_id=self.team.project_id)
            return action_to_expr(action)
        except ActionNotFound:
            # If an action doesn't exist, we want to return no events
            return parse_expr("1 = 2")

    def _sample_value(self) -> ast.RatioExpr:
        if self.query.samplingFactor is None:
            return ast.RatioExpr(left=ast.Constant(value=1))

        return ast.RatioExpr(left=ast.Constant(value=self.query.samplingFactor))

    def session_duration_math_property_wrapper(
        self, default_query: ast.SelectQuery, breakdown: Breakdown
    ) -> ast.SelectQuery:
        query = cast(
            ast.SelectQuery,
            parse_select(
                """
                    SELECT {aggregation_operation} AS total
                    FROM {default_query}
                """,
                placeholders={
                    "aggregation_operation": self._aggregation_operation.select_aggregation(),
                    "default_query": default_query,
                },
            ),
        )

        query.group_by = []

        if breakdown.enabled:
            query.select.extend(breakdown.alias_exprs)
            query.group_by.extend(breakdown.field_exprs)

        return query

    @cached_property
    def breakdown(self):
        return Breakdown(
            team=self.team,
            query=self.query,
            series=self.series,
            query_date_range=self.query_date_range,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
        )

    @cached_property
    def _aggregation_operation(self) -> AggregationOperations:
        return AggregationOperations(
            self.team,
            self.series,
            self._trends_display.display_type,
            self.query_date_range,
            self._trends_display.is_total_value(),
            use_active_users_day_offsets=self._team_flag_active_users_day_offsets(),
        )

    @cached_property
    def _trends_display(self) -> TrendsDisplay:
        display = (
            self.query.trendsFilter.display
            if self.query.trendsFilter is not None and self.query.trendsFilter.display is not None
            else None
        )
        return TrendsDisplay(display)

    @cached_property
    def _other_is_weighted_average(self) -> bool:
        """
        Whether "Other" is the mean of the merged averages, each weighted by the number of values behind it.

        That mean is the average of the events only if each row is an average of events that count under no
        other row. A histogram bin is an average of averages, and a session counts under every breakdown value
        that it has events for, so both keep the merge of `get_outer_aggregation` and
        `get_array_fold_merge_operation`. A cohort breakdown has no "Other" row.
        """
        return (
            self.breakdown.enabled
            and self._aggregation_operation.is_property_average()
            and not self._aggregation_operation.aggregating_on_session_property()
            and not self.breakdown.is_histogram_breakdown
            and not self.breakdown.is_cohort_breakdown
        )

    def _other_aggregation(self, field: ast.Expr) -> ast.Expr:
        if self._other_is_weighted_average:
            # A row that is not merged keeps its average, because `value * weight / weight` can change the last digit.
            return parse_expr(
                """
                multiIf(
                    count() = 1, avg({field}),
                    sum(weight) = 0, 0,
                    sum({field} * weight) / sum(weight)
                )
                """,
                {"field": field},
            )
        return self._aggregation_operation.get_outer_aggregation(
            field, is_histogram_breakdown=self.breakdown.is_histogram_breakdown
        )

    def _breakdown_outer_query_select(self, breakdown: Breakdown, breakdown_limit: int | None = None) -> ast.Expr:
        is_other_breakdown_expr = self._is_other_breakdown_expr(
            is_other_by_rank=parse_expr(
                "ifNull(greaterOrEquals(row_number, {breakdown_limit}), 0)",
                placeholders={"breakdown_limit": ast.Constant(value=breakdown_limit or self._get_breakdown_limit())},
            ),
            breakdown_value=ast.Field(chain=["breakdown_value"]),
        )
        # We always add the "other" aggregation to tell if we truncated the results
        # It is then removed later
        other_label_expr = ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL)

        if breakdown.is_multiple_breakdown:
            return parse_expr(
                """
                arrayMap(i -> if({is_other_breakdown}, {other_label}, i), breakdown_value) AS breakdown_value
                """,
                placeholders={
                    "is_other_breakdown": is_other_breakdown_expr,
                    "other_label": other_label_expr,
                },
            )

        return parse_expr(
            """
            if({is_other_breakdown}, {other_label}, breakdown_value) AS breakdown_value
            """,
            placeholders={
                "is_other_breakdown": is_other_breakdown_expr,
                "other_label": other_label_expr,
            },
        )

    def _is_other_breakdown_expr(self, is_other_by_rank: ast.Expr, breakdown_value: ast.Expr) -> ast.Expr:
        if self.shared_breakdown_value_hashes is None:
            return is_other_by_rank

        # A hash has a fixed size, so the query text does not grow with the length of the values. Both queries hash
        # with `_breakdown_value_hash_expr`, and a collision of 64-bit hashes only shows one more row.
        return parse_expr(
            "{breakdown_value_hash} NOT IN {shared_breakdown_value_hashes}",
            placeholders={
                "breakdown_value_hash": self._breakdown_value_hash_expr(breakdown_value),
                "shared_breakdown_value_hashes": ast.Array(
                    exprs=[ast.Constant(value=value_hash) for value_hash in self.shared_breakdown_value_hashes]
                ),
            },
        )

    @staticmethod
    def _breakdown_value_hash_expr(breakdown_value: ast.Expr) -> ast.Expr:
        return ast.Call(name="cityHash64", args=[breakdown_value])

    @property
    def can_share_breakdown_values(self) -> bool:
        # Cohorts are a fixed set that the limit never cuts. Histogram bins come from the value range of
        # each series, so two series do not share bins.
        return (
            self.breakdown.enabled
            and not self.breakdown.is_cohort_breakdown
            and not self.breakdown.is_histogram_breakdown
            and self._get_breakdown_limit() <= MAX_SHARED_BREAKDOWN_VALUES
        )

    def breakdown_value_totals_query(self) -> ast.SelectQuery:
        inner_query = self._inner_select_query(self._base_events_query(), wrap_display=False)
        inner_query.order_by = None
        return cast(
            ast.SelectQuery,
            parse_select(
                "SELECT breakdown_value, sum(count) AS total FROM {inner_query} GROUP BY breakdown_value",
                placeholders={"inner_query": inner_query},
            ),
        )

    def top_breakdown_values_query(self, totals_queries: list[ast.SelectQuery]) -> ast.SelectQuery:
        # The order and the filter match those of the series queries. The values that a series query would cut are
        # therefore the values that this query leaves out.
        return cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT
                    breakdown_value,
                    total,
                    count() OVER () AS values_count,
                    sum(total) OVER () AS all_values_total,
                    {breakdown_value_hash} AS breakdown_value_hash
                FROM (
                    SELECT breakdown_value, sum(total) AS total
                    FROM {totals}
                    WHERE {breakdown_filter}
                    GROUP BY breakdown_value
                )
                ORDER BY {breakdown_order} ASC, total DESC, breakdown_value ASC
                LIMIT {breakdown_limit}
                """,
                placeholders={
                    "totals": ast.SelectSetQuery.create_from_queries(totals_queries, "UNION ALL"),
                    "breakdown_value_hash": self._breakdown_value_hash_expr(ast.Field(chain=["breakdown_value"])),
                    "breakdown_filter": self._breakdown_outer_query_filter(self.breakdown),
                    "breakdown_order": self._breakdown_query_order_by(self.breakdown),
                    "breakdown_limit": ast.Constant(value=self._get_breakdown_limit()),
                },
            ),
        )

    def _breakdown_query_order_by(self, breakdown: Breakdown):
        if breakdown.is_multiple_breakdown:
            return parse_expr(
                """
                if(has(breakdown_value, {other_label}), 2, if(has(breakdown_value, {nil_label}), 1, 0))
                """,
                placeholders={
                    "nil_label": ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                    "other_label": ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL),
                },
            )

        return parse_expr(
            """
            breakdown_value = {other_label} ? 2 : breakdown_value = {nil_label} ? 1 : 0
            """,
            placeholders={
                "nil_label": ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                "other_label": ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL),
            },
        )

    def _breakdown_outer_query_filter(self, breakdown: Breakdown):
        if breakdown.is_multiple_breakdown:
            return parse_expr(
                """
                arrayExists(x -> isNotNull(x), breakdown_value)
                """
            )
        return parse_expr(
            """
            breakdown_value IS NOT NULL
            """
        )

    @cached_property
    def _use_ranked_breakdown_rows(self) -> bool:
        return (
            self.breakdown.enabled
            and not self.breakdown.is_histogram_breakdown
            and not self.breakdown.is_cohort_breakdown
            and isinstance(self.series, (EventsNode, ActionsNode))
            and self.series.math in (None, "total")
            and not self._trends_display.should_wrap_inner_query()
            and (
                self.query.trendsFilter is None
                or self.query.trendsFilter.smoothingIntervals is None
                or self.query.trendsFilter.smoothingIntervals <= 1
            )
            and self._ranked_breakdown_configuration_allowed()
            and self._team_flag_enabled("trends-breakdown-rank-before-arrays")
        )

    @cached_property
    def ranked_breakdown_query_signature(self) -> str | None:
        # Actions can change their predicates without changing the saved query's action ID.
        if not isinstance(self.series, EventsNode) or (
            self.query.dateRange and self.query.dateRange.date_from == "all"
        ):
            return None

        date_from = self.query_date_range.date_from()
        date_to = self.query_date_range.date_to()
        if date_to < date_from:
            return None

        payload = {
            "version": 1,
            "team_id": self.team.pk,
            "timezone": str(date_from.tzinfo),
            "week_start_day": self.team.week_start_day,
            "query": self.query.model_dump(
                mode="json",
                exclude_none=True,
                exclude={
                    "dateRange",
                    "series",
                    "response",
                    "dataColorTheme",
                    "tags",
                    "version",
                    "modifiers",
                    "trendsFilter",
                },
            ),
            "display": self._trends_display.display_type,
            "smoothing_intervals": self.query.trendsFilter.smoothingIntervals if self.query.trendsFilter else 1,
            "series": self.series.model_dump(
                mode="json", exclude_none=True, exclude={"response", "custom_name", "name", "version"}
            ),
            "modifiers": self.modifiers.model_dump(mode="json", exclude_none=True),
            "limit_context": self.limit_context.value,
            "breakdown_limit": self._get_breakdown_limit(),
            "test_account_filters": self.team.test_account_filters if self.query.filterTestAccounts else [],
            "date_range": {
                "seconds": int(date_to.timestamp()) - int(date_from.timestamp()),
                "start_offset_seconds": int(
                    (date_from - self.query_date_range.align_with_interval(date_from)).total_seconds()
                ),
                "end_offset_seconds": int(
                    (date_to - self.query_date_range.align_with_interval(date_to)).total_seconds()
                ),
                "interval": self.query_date_range.interval_name,
                "interval_count": self.query_date_range.interval_count,
                "use_start_of_interval": self.query_date_range.use_start_of_interval(),
                "options": self.query.dateRange.model_dump(
                    mode="json", exclude_none=True, exclude={"date_from", "date_to", "explicitDate"}
                )
                if self.query.dateRange
                else {},
            },
        }
        # The allowlist is one 1,024-character instance setting, so 16 hex characters keep room for about 60 signatures.
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]

    def _ranked_breakdown_configuration_allowed(self) -> bool:
        allowed = get_instance_setting("TRENDS_RANKED_BREAKDOWN_QUERY_SIGNATURES")
        if not isinstance(allowed, str) or not allowed.strip():
            return False
        signature = self.ranked_breakdown_query_signature
        return signature is not None and signature in {value.strip() for value in allowed.split(",")}

    def _ranked_breakdown_rows_query(self, inner_query: ast.SelectQuery) -> ast.SelectQuery | ast.SelectSetQuery:
        # Rank scalar rows so discarded breakdowns never allocate a full date array.
        return parse_select(
            """
            SELECT
                {all_dates},
                arrayMap(d -> arraySum(arrayMap((v, dd) -> dd = d ? v : 0, vals, days)), date) AS total,
                breakdown_value
            FROM (
                SELECT groupArray(day_start) AS days, groupArray(value) AS vals, breakdown_value
                FROM (
                    SELECT day_start, sum(toFloat(count)) AS value, {breakdown_select}
                    FROM (
                        SELECT *, dense_rank() OVER (
                            ORDER BY {breakdown_order}, breakdown_total DESC, breakdown_value ASC
                        ) - 1 AS row_number
                        FROM (
                            SELECT *, sum(count) OVER (PARTITION BY breakdown_value) AS breakdown_total
                            FROM {inner_query}
                        )
                    )
                    WHERE {breakdown_filter}
                    GROUP BY day_start, breakdown_value
                )
                GROUP BY breakdown_value
            )
            ORDER BY {breakdown_order}, arraySum(total) DESC, breakdown_value ASC
            """,
            placeholders={
                "all_dates": self._get_date_subqueries(),
                "breakdown_select": self._breakdown_outer_query_select(self.breakdown),
                "breakdown_filter": self._breakdown_outer_query_filter(self.breakdown),
                "breakdown_order": self._breakdown_query_order_by(self.breakdown),
                "inner_query": inner_query,
            },
        )

    def _team_flag_fewer_array_ops(self) -> bool:
        return self._team_flag_enabled("trends-breakdown-fewer-array-ops")

    def _team_flag_active_users_day_offsets(self) -> bool:
        # The flag service is only asked for the series that can use the day offsets query.
        return self.series.math in (
            BaseMathType.WEEKLY_ACTIVE,
            BaseMathType.MONTHLY_ACTIVE,
        ) and self._team_flag_enabled("trends-active-users-day-offsets")

    def _team_flag_enabled(self, flag: str) -> bool:
        return feature_enabled_or_false(
            flag,
            str(self.team.uuid),
            groups={
                "organization": str(self.team.organization_id),
                "project": str(self.team.id),
            },
            group_properties={
                "organization": {
                    "id": str(self.team.organization_id),
                },
                "project": {
                    "id": str(self.team.id),
                },
            },
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
