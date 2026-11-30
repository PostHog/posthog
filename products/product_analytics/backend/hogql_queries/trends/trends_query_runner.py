import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta
from functools import cached_property, partial
from math import ceil
from operator import itemgetter
from typing import Any, Optional, Union, cast

from django.conf import settings
from django.db import connection

from natsort import natsorted, ns

from posthog.schema import (
    ActionsNode,
    BaseMathType,
    BreakdownFilter,
    BreakdownItem,
    BreakdownType,
    CachedTrendsQueryResponse,
    ChartDisplayType,
    Compare,
    CompareFilter,
    CompareItem,
    DataWarehouseEventsModifier,
    DataWarehouseNode,
    DateRange,
    DayItem,
    EventsNode,
    GroupMathType,
    GroupNode,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    InCohortVia,
    InsightActorsQueryOptionsResponse,
    IntervalType,
    MetricSummary,
    MultipleBreakdownOptions,
    MultipleBreakdownType,
    PropertyMathType,
    QueryTiming,
    ResolvedDateRangeResponse,
    Series,
    TrendsFilter,
    TrendsFormulaNode,
    TrendsQuery,
    TrendsQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS, HogQLGlobalSettings, LimitContext
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.timings import HogQLTimings

from posthog.caching.insights_api import (
    BASE_MINIMUM_INSIGHT_REFRESH_INTERVAL,
    REAL_TIME_INSIGHT_REFRESH_INTERVAL,
    REDUCED_MINIMUM_INSIGHT_REFRESH_INTERVAL,
)
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.dataclasses import frozen
from posthog.hogql_queries.query_runner import AnalyticsQueryRunner
from posthog.hogql_queries.utils.breakdowns import (
    BREAKDOWN_NULL_DISPLAY,
    BREAKDOWN_NULL_STRING_LABEL,
    BREAKDOWN_NUMERIC_ALL_VALUES_PLACEHOLDER,
    BREAKDOWN_OTHER_DISPLAY,
    BREAKDOWN_OTHER_STRING_LABEL,
    has_breakdown_filter,
)
from posthog.hogql_queries.utils.formula_ast import FormulaAST
from posthog.hogql_queries.utils.parallel import run_in_parallel_threads
from posthog.hogql_queries.utils.properties import has_negated_cohort_property
from posthog.hogql_queries.utils.query_compare_to_date_range import QueryCompareToDateRange
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.hogql_queries.utils.query_previous_period_date_range import QueryPreviousPeriodDateRange
from posthog.hogql_queries.utils.result_series import get_action_names, get_series_custom_name
from posthog.hogql_queries.utils.sampling import correct_result_for_sampling
from posthog.hogql_queries.utils.timestamp_utils import format_label_date, get_earliest_timestamp_from_series
from posthog.hogql_queries.utils.utils import get_response_hogql
from posthog.hogql_queries.validation.rules import (
    DisallowUnsupportedDataWarehouseSettings,
    RequireAtLeastOneSeries,
    validate_series_fan_out,
)
from posthog.hogql_queries.validation.validation import QueryValidationRule
from posthog.models import Team
from posthog.models.user import User
from posthog.ph_client import feature_enabled_or_false
from posthog.utils import multisort

from products.actions.backend.facade import api as actions_facade
from products.actions.backend.facade.contracts import ActionNotFound
from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.facade import api as event_definitions_api
from products.event_definitions.backend.facade.enums import PropertyDefinitionType
from products.product_analytics.backend.hogql_queries.trends.display import TrendsDisplay
from products.product_analytics.backend.hogql_queries.trends.series_with_extras import SeriesWithExtras
from products.product_analytics.backend.hogql_queries.trends.trend_validation_rules import (
    DisallowDaysOfWeekWithSmoothing,
    DisallowUnsupportedPropertyMathForHistogramBreakdown,
    RequirePropertyForPropertyMath,
    ValidateDataWarehouseBreakdown,
)
from products.product_analytics.backend.hogql_queries.trends.trends_actors_query_builder import (
    ActorsDateWindow,
    TrendsActorsQueryBuilder,
)
from products.product_analytics.backend.hogql_queries.trends.trends_query_builder import TrendsQueryBuilder
from products.product_analytics.backend.hogql_queries.trends.utils import is_groups_math
from products.warehouse_sources.backend.facade.hogql import get_view_or_table_by_name


def resolve_series_custom_name(
    series: Union[EventsNode, ActionsNode, DataWarehouseNode, GroupNode], series_label: str | None
) -> str | None:
    # A series' display override for legends and tooltips. `custom_name` is set by the in-app
    # "Rename graph series" modal; a `name` that differs from the series label (None for all events)
    # is a rename applied via the query editor or API. Either should win over the raw event name.
    # get_series_custom_name applies the same rule to a serialized node, for exports and cache hits.
    if series.custom_name:
        return series.custom_name
    if series.name and series.name != series_label:
        return series.name
    return None


# Daily values of these add up to the range total, so any other math needs its total counted over the whole range.
ADDITIVE_MATHS: frozenset[str | None] = frozenset(
    {
        None,
        BaseMathType.TOTAL,
        BaseMathType.FIRST_TIME_FOR_USER,
        BaseMathType.FIRST_MATCHING_EVENT_FOR_USER,
        GroupMathType.FIRST_TIME_FOR_GROUP,
        GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP,
        PropertyMathType.SUM,
    }
)


@frozen
class _ResultSeries:
    order: int | None
    compare_label: str | None


@frozen
class _ResultSeriesBreakdown:
    series: _ResultSeries
    breakdown_value_repr: str


@frozen
class _BreakdownRanking:
    value_hashes: list[int]
    event_counts: dict[str, int]
    other_values_count: int
    other_event_count: int

    def event_count(self, breakdown_value: Any) -> int:
        return self.event_counts.get(_breakdown_ranking_key(breakdown_value), 0)


@frozen
class _SharedBreakdownValues:
    current_period: _BreakdownRanking
    previous_period: _BreakdownRanking | None

    def for_series(self, series: SeriesWithExtras) -> _BreakdownRanking | None:
        return self.previous_period if series.is_previous_period_series else self.current_period


def _breakdown_ranking_key(breakdown_value: Any) -> str:
    # A multiple breakdown value comes back as a list from one query and as a tuple from another.
    if isinstance(breakdown_value, list | tuple):
        return json.dumps([str(part) for part in breakdown_value])
    return json.dumps(str(breakdown_value))


def is_multi_cohort_breakdown(breakdown_filter: BreakdownFilter | None) -> bool:
    """Whether the breakdown is a list of two or more cohorts that the conjoined cohort mode can serve."""
    return (
        breakdown_filter is not None
        and breakdown_filter.breakdown_type == "cohort"
        and isinstance(breakdown_filter.breakdown, list)
        and len(breakdown_filter.breakdown) > 1
        and not any(value == "all" for value in breakdown_filter.breakdown)
    )


def _event_count_series(
    series: EventsNode | ActionsNode | DataWarehouseNode | GroupNode,
) -> EventsNode | ActionsNode | DataWarehouseNode | GroupNode:
    # The ranking counts the events that each series matches, whatever the series computes from them. A count has
    # the same unit in every series, so the sum across series is meaningful even for revenue divided by orders.
    no_math = {"math_property", "math_property_type", "math_hogql", "math_group_type_index", "math_multiplier"}
    update: dict[str, Any] = {"math": "total"}
    update.update({field: None for field in no_math if field in type(series).model_fields})
    if is_groups_math(series) and not isinstance(series, DataWarehouseNode):
        group_filter = HogQLPropertyFilter(key=f"$group_{int(cast(int, series.math_group_type_index))} != ''")
        update["properties"] = [*(series.properties or []), group_filter]
    return series.model_copy(update=update)


# These are functions, not methods: the product facade exports the runner classes, and a method would hand the
# query builder out with them.
def _series_query_builder(
    runner: "TrendsQueryRunner", series: SeriesWithExtras, shared_breakdown_value_hashes: list[int] | None = None
) -> TrendsQueryBuilder:
    if not series.is_previous_period_series:
        query_date_range = runner.query_date_range
    else:
        query_date_range = runner.query_previous_date_range

    query_date_range._earliest_timestamp_fallback = runner._earliest_timestamp

    return TrendsQueryBuilder(
        trends_query=series.overriden_query or runner.query,
        team=runner.team,
        query_date_range=query_date_range,
        series=series.series,
        timings=runner.timings,
        modifiers=runner.modifiers,
        limit_context=runner.limit_context,
        shared_breakdown_value_hashes=shared_breakdown_value_hashes,
    )


def _event_count_query_builder(runner: "TrendsQueryRunner", series: SeriesWithExtras) -> TrendsQueryBuilder:
    # The table display totals each breakdown value over the whole date range, without a row per interval.
    query = series.overriden_query or runner.query
    trends_filter = (query.trendsFilter or TrendsFilter()).model_copy(
        update={"display": ChartDisplayType.ACTIONS_TABLE}
    )
    return TrendsQueryBuilder(
        trends_query=query.model_copy(update={"trendsFilter": trends_filter}),
        team=runner.team,
        query_date_range=runner._event_count_date_range(series),
        series=_event_count_series(series.series),
        timings=runner.timings,
        modifiers=runner.modifiers,
        limit_context=runner.limit_context,
    )


class TrendsQueryRunner(AnalyticsQueryRunner[TrendsQueryResponse]):
    query: TrendsQuery
    cached_response: CachedTrendsQueryResponse
    series: list[SeriesWithExtras]
    hogql_settings: HogQLGlobalSettings | None
    # For a caller that cannot use a partial result. When set, the first failed series query calls it once,
    # and no queued series query starts after that. The callback can cancel the series queries in flight.
    on_series_error: Callable[[Exception], None] | None = None

    def __init__(
        self,
        query: TrendsQuery | dict[str, Any],
        team: Team,
        timings: Optional[HogQLTimings] = None,
        modifiers: Optional[HogQLQueryModifiers] = None,
        limit_context: Optional[LimitContext] = None,
        user: Optional[User] = None,
        *,
        workload: Workload = Workload.DEFAULT,
        hogql_settings: Optional[HogQLGlobalSettings] = None,
        ch_user: ClickHouseUser | None = None,
    ) -> None:
        from posthog.hogql_queries.utils.utils import convert_active_user_math_based_on_interval

        if isinstance(query, dict):
            query = TrendsQuery.model_validate(query)

        assert isinstance(query, TrendsQuery)

        # For backwards compatibility
        if query.trendsFilter:
            if not query.trendsFilter.formulaNodes:
                if query.trendsFilter.formulas:
                    query.trendsFilter.formulaNodes = [
                        TrendsFormulaNode(formula=formula) for formula in query.trendsFilter.formulas
                    ]
                elif query.trendsFilter.formula:
                    query.trendsFilter.formulaNodes = [TrendsFormulaNode(formula=query.trendsFilter.formula)]
            query.trendsFilter.formula = None
            query.trendsFilter.formulas = None

        # Use the new function to handle WAU/MAU conversions
        query = convert_active_user_math_based_on_interval(query)

        # The Metric change pill compares to the previous period, but the display has no compare toggle —
        # force it when the pill needs it (shown, not "latest", and a previous period exists).
        if (
            query.trendsFilter
            and query.trendsFilter.display == ChartDisplayType.METRIC
            and query.trendsFilter.metricShowChange is not False
            and query.trendsFilter.metricSummary != MetricSummary.LATEST
            and not (query.dateRange and query.dateRange.date_from == "all")
        ):
            if query.compareFilter is None:
                query.compareFilter = CompareFilter(compare=True)
            else:
                query.compareFilter.compare = True

        self.hogql_settings = hogql_settings
        self._picks_in_cohort_via: bool | None = None
        super().__init__(
            query,
            team=team,
            timings=timings,
            modifiers=modifiers,
            limit_context=limit_context,
            workload=workload,
            user=user,
            ch_user=ch_user or ClickHouseUser.DEFAULT,
        )

    def __post_init__(self):
        self.update_hogql_modifiers()
        self.series = self.setup_series()

    def single_flight_variant(self) -> str:
        # A caller can pass its own execution time, which does not reach the cache key.
        variant = super().single_flight_variant()
        if self.hogql_settings is not None:
            variant = f"{variant}:max_execution_time={self.hogql_settings.max_execution_time}"
        return variant

    def validators(self) -> Sequence[QueryValidationRule[TrendsQuery]]:
        return (
            RequireAtLeastOneSeries(),
            DisallowUnsupportedDataWarehouseSettings(),
            ValidateDataWarehouseBreakdown(),
            DisallowUnsupportedPropertyMathForHistogramBreakdown(),
            RequirePropertyForPropertyMath(),
            DisallowDaysOfWeekWithSmoothing(),
        )

    def _refresh_frequency(self):
        date_to = self.query_date_range.date_to()
        date_from = self.query_date_range.date_from()
        interval = self.query_date_range.interval_name

        delta_days: Optional[int] = None
        if date_from and date_to:
            delta = date_to - date_from
            delta_days = ceil(delta.total_seconds() / timedelta(days=1).total_seconds())

        if interval == "minute":
            return REAL_TIME_INSIGHT_REFRESH_INTERVAL

        if interval == "hour" or (delta_days is not None and delta_days <= 7):
            # The interval is shorter for short-term insights
            return REDUCED_MINIMUM_INSIGHT_REFRESH_INTERVAL

        return BASE_MINIMUM_INSIGHT_REFRESH_INTERVAL

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        return ast.SelectSetQuery.create_from_queries(self.to_queries(), "UNION ALL")

    def to_queries(
        self, shared_breakdown_values: _SharedBreakdownValues | None = None
    ) -> list[ast.SelectQuery | ast.SelectSetQuery]:
        queries = []
        with self.timings.measure("trends_to_query"):
            for series in self.series:
                ranking = shared_breakdown_values.for_series(series) if shared_breakdown_values is not None else None
                query = _series_query_builder(self, series, ranking.value_hashes if ranking else None).build_query()

                # Get around the default 100 limit, bump to the max 10000.
                # This is useful for the world map view and other cases with a lot of breakdowns.
                if isinstance(query, ast.SelectQuery) and query.limit is None:
                    query.limit = ast.Constant(value=MAX_SELECT_RETURNED_ROWS)
                queries.append(query)

        return queries

    @cached_property
    def _shared_breakdown_values(self) -> _SharedBreakdownValues | None:
        # A formula joins the series on the breakdown value. If each series kept its own top values, a value could be
        # a row of one series and a part of "Other" in the next one, and the formula would read zero for it.
        formula_nodes = self.query.trendsFilter and self.query.trendsFilter.formulaNodes
        if not formula_nodes or len(self.query.series) < 2 or not self.breakdown_enabled:
            return None
        if not _series_query_builder(self, self.series[0]).can_share_breakdown_values:
            return None

        with self.timings.measure("shared_breakdown_values"):
            queries: list[ast.SelectQuery] = []
            for is_previous_period in (False, True):
                period_series = [
                    series for series in self.series if bool(series.is_previous_period_series) == is_previous_period
                ]
                if period_series:
                    queries.append(
                        _series_query_builder(self, period_series[0]).top_breakdown_values_query(
                            [
                                _event_count_query_builder(self, series).breakdown_value_totals_query()
                                for series in period_series
                            ]
                        )
                    )

            rankings: list[_BreakdownRanking | None] = [None, None]

            def run(index: int, is_parallel: bool) -> None:
                try:
                    response = execute_hogql_query(
                        query_type="TrendsBreakdownValuesQuery",
                        query=queries[index],
                        team=self.team,
                        user=self.user,
                        workload=self.workload,
                        ch_user=self.ch_user,
                        settings=self.hogql_settings,
                        modifiers=self.modifiers,
                        limit_context=self.limit_context,
                        context=self.build_hogql_context(),
                    )
                    rankings[index] = self._breakdown_ranking(response.results)
                finally:
                    if is_parallel:
                        connection.close()

            if len(queries) == 1 or settings.IN_UNIT_TESTING:
                for index in range(len(queries)):
                    run(index, False)
            else:
                run_in_parallel_threads(
                    [partial(run, index, True) for index in range(len(queries))],
                    thread_name_prefix="trends_breakdown_values",
                )

        assert rankings[0] is not None
        return _SharedBreakdownValues(current_period=rankings[0], previous_period=rankings[1])

    def _event_count_date_range(self, series: SeriesWithExtras) -> QueryDateRange:
        # Weekly and monthly active users also count the users of the days before each interval. The ranking counts
        # the events of the same window, so a value with events only in those days still gets its own row.
        query_date_range = _series_query_builder(self, series).query_date_range
        if series.series.math == BaseMathType.WEEKLY_ACTIVE:
            lookback_days = 7
        elif series.series.math == BaseMathType.MONTHLY_ACTIVE:
            lookback_days = 30
        else:
            return query_date_range

        date_to = query_date_range.date_to()
        window_start = date_to if self._trends_display.is_total_value() else query_date_range.date_from()
        return QueryDateRange(
            date_range=DateRange(
                date_from=(window_start - timedelta(days=lookback_days)).isoformat(),
                date_to=date_to.isoformat(),
                explicitDate=True,
            ),
            team=self.team,
            interval=query_date_range.interval_type,
            now=query_date_range.now_with_timezone,
        )

    @staticmethod
    def _breakdown_ranking(rows: list[Any]) -> _BreakdownRanking:
        event_counts = {_breakdown_ranking_key(row[0]): int(row[1]) for row in rows}
        values_count = int(rows[0][2]) if rows else 0
        all_values_event_count = int(rows[0][3]) if rows else 0
        return _BreakdownRanking(
            value_hashes=[int(row[4]) for row in rows],
            event_counts=event_counts,
            other_values_count=values_count - len(rows),
            other_event_count=all_values_event_count - sum(event_counts.values()),
        )

    def to_events_query(self, *args, **kwargs) -> ast.SelectQuery:
        with self.timings.measure("trends_to_events_query"):
            query_builder = self._get_trends_actors_query_builder(*args, **kwargs)
            query = query_builder._get_events_query()

        return query

    def to_actors_query(self, *args, **kwargs) -> ast.SelectQuery:
        with self.timings.measure("trends_to_actors_query"):
            query_builder = self._get_trends_actors_query_builder(*args, **kwargs)
            query = query_builder.build_actors_query()

        return query

    def to_actors_date_window(
        self, time_frame: Optional[str], series_index: int, compare_value: Optional[Compare] = None
    ) -> ActorsDateWindow:
        return self._get_trends_actors_query_builder(
            time_frame=time_frame, series_index=series_index, compare_value=compare_value
        ).actors_date_window()

    def _get_trends_actors_query_builder(
        self,
        time_frame: Optional[str],
        series_index: int,
        breakdown_value: Optional[str | int | list[str]] = None,
        compare_value: Optional[Compare] = None,
        include_recordings: Optional[bool] = None,
    ) -> TrendsActorsQueryBuilder:
        if self.query.breakdownFilter and self.query.breakdownFilter.breakdown_type == BreakdownType.COHORT:
            if self.query.breakdownFilter.breakdown in ("all", ["all"]) or breakdown_value == "all":
                self.query.breakdownFilter = None
            elif isinstance(self.query.breakdownFilter.breakdown, list):
                self.query.breakdownFilter.breakdown = [x for x in self.query.breakdownFilter.breakdown if x != "all"]
        query_builder = TrendsActorsQueryBuilder(
            trends_query=self.query,
            team=self.team,
            timings=self.timings,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
            # actors related args
            time_frame=time_frame,
            series_index=series_index,
            breakdown_value=breakdown_value if breakdown_value != "all" else None,
            compare_value=compare_value,
            include_recordings=include_recordings,
        )

        return query_builder

    def to_actors_query_options(self) -> InsightActorsQueryOptionsResponse:
        res_breakdown: list[BreakdownItem] | None = None
        res_breakdowns: list[MultipleBreakdownOptions] | None = None

        res_series: list[Series] = []
        res_compare: list[CompareItem] | None = None

        # Days
        res_days: Optional[list[DayItem]] = (
            None
            if self._trends_display.is_total_value()
            else [
                DayItem(
                    label=format_label_date(value, self.query_date_range, self.team.week_start_day),
                    value=value,
                )
                for value in self.query_date_range.all_values()
            ]
        )

        # Series
        for index, series in enumerate(self.query.series):
            series_label = self.series_event(series)
            res_series.append(Series(label="All events" if series_label is None else series_label, value=index))

        # Compare
        if self.query.compareFilter is not None and self.query.compareFilter.compare:
            res_compare = [
                CompareItem(label="Current", value="current"),
                CompareItem(label="Previous", value="previous"),
            ]

        # Breakdowns
        if has_breakdown_filter(self.query.breakdownFilter):
            assert self.query.breakdownFilter is not None  # type checking
            if self.query.breakdownFilter.breakdown_type == "cohort":
                assert isinstance(self.query.breakdownFilter.breakdown, list)

                res_breakdown = []
                for value in self.query.breakdownFilter.breakdown:
                    if value != "all" and str(value) != "0":
                        res_breakdown.append(
                            BreakdownItem(
                                label=Cohort.objects.get(pk=int(value), team__project_id=self.team.project_id).name,
                                value=value,
                            )
                        )
                    else:
                        res_breakdown.append(BreakdownItem(label="all users", value="all"))
            else:
                # TODO: Work out if we will have issues only getting breakdown values for
                # the "current" period and not "previous" period for when "compare" is turned on
                query_date_range = self.query_date_range

                query_builder = TrendsQueryBuilder(
                    trends_query=self.query,
                    team=self.team,
                    query_date_range=query_date_range,
                    series=series,
                    timings=self.timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                )

                query = query_builder.build_query()
                breakdown = query_builder.breakdown

                results = execute_hogql_query(
                    query_type="TrendsActorsQueryOptions",
                    query=query,
                    team=self.team,
                    user=self.user,
                    workload=self.workload,
                    ch_user=self.ch_user,
                    settings=self.hogql_settings,
                    modifiers=self.modifiers,
                    # timings=timings,
                )

                breakdown_values = [
                    row[results.columns.index("breakdown_value") if results.columns else 2] for row in results.results
                ]

                if breakdown.is_multiple_breakdown:
                    assert self.query.breakdownFilter.breakdowns is not None  # type checking

                    res_breakdowns = []

                    for breakdown_filter, zipped_values in zip(
                        self.query.breakdownFilter.breakdowns, zip(*breakdown_values)
                    ):
                        values: list[str] = list(zipped_values)
                        res_breakdowns.append(
                            MultipleBreakdownOptions(
                                values=self._get_breakdown_items(
                                    values,
                                    breakdown_filter.property,
                                    breakdown_filter.type,
                                    histogram_breakdown=isinstance(breakdown_filter.histogram_bin_count, int),
                                    group_type_index=breakdown_filter.group_type_index,
                                )
                            )
                        )
                elif self.query.breakdownFilter.breakdown is not None:
                    res_breakdown = self._get_breakdown_items(
                        breakdown_values,
                        self.query.breakdownFilter.breakdown,
                        self.query.breakdownFilter.breakdown_type,
                        histogram_breakdown=isinstance(self.query.breakdownFilter.breakdown_histogram_bin_count, int),
                        group_type_index=self.query.breakdownFilter.breakdown_group_type_index,
                        is_boolean_field=self._is_breakdown_filter_field_boolean(),
                    )

        return InsightActorsQueryOptionsResponse(
            series=res_series,
            breakdown=res_breakdown,
            breakdowns=res_breakdowns,
            day=res_days,
            compare=res_compare,
        )

    def _calculate(self):
        if self.query.marketingAnalyticsCostFallback is not None:
            from products.marketing_analytics.backend.facade.queries import (
                resolve_marketing_cost_trend,  # noqa: PLC0415 - keeps marketing adapters off the startup path
            )

            date_ranges = [self.query_date_range]
            if self.query.compareFilter and self.query.compareFilter.compare:
                date_ranges.append(self.query_previous_date_range)
            resolved = resolve_marketing_cost_trend(
                query=self.query,
                team=self.team,
                date_ranges=date_ranges,
                get_database=lambda: self.shared_database,
            )
            runner = TrendsQueryRunner(
                query=resolved.query,
                team=self.team,
                timings=self.timings,
                modifiers=self.modifiers,
                limit_context=self.limit_context,
                user=self.user,
                workload=self.workload,
                hogql_settings=self.hogql_settings,
            )
            # The live fallback reads other warehouse tables, so it needs a database built with its own modifiers.
            if runner.modifiers == self.modifiers:
                runner._shared_database = self._shared_database
            response = runner.calculate()
            if resolved.warning is not None:
                response.warnings = [*(response.warnings or []), resolved.warning]
            return response

        shared_breakdown_values = self._shared_breakdown_values
        queries = self.to_queries(shared_breakdown_values=shared_breakdown_values)

        response_hogql = get_response_hogql(
            queries, team=self.team, timings=self.timings, modifiers=self.modifiers, database=self.shared_database
        )

        res_matrix: list[list[Any] | Any | None] = [None] * len(queries)
        timings_matrix: list[list[QueryTiming] | None] = [None] * (2 + len(queries))
        errors: list[Exception] = []
        debug_errors: list[str] = []

        def run(
            index: int,
            query: ast.SelectQuery | ast.SelectSetQuery,
            timings: HogQLTimings,
            is_parallel: bool,
        ):
            if self.on_series_error is not None and errors:
                return
            try:
                series_with_extra = self.series[index]

                response = execute_hogql_query(
                    query_type="TrendsQuery",
                    query=query,
                    team=self.team,
                    user=self.user,
                    workload=self.workload,
                    ch_user=self.ch_user,
                    settings=self.hogql_settings,
                    timings=timings,
                    modifiers=self.modifiers,
                    limit_context=self.limit_context,
                    context=self.build_hogql_context(),
                )

                timings_matrix[index + 1] = response.timings
                res_matrix[index] = self.build_series_response(
                    response,
                    series_with_extra,
                    len(queries),
                    breakdown_ranking=shared_breakdown_values.for_series(series_with_extra)
                    if shared_breakdown_values is not None
                    else None,
                )
                if response.error:
                    debug_errors.append(response.error)
            except Exception as e:
                errors.append(e)
                # Only the first error calls back. A list append is atomic, so two failing threads cannot both see it first.
                if self.on_series_error is not None and errors[0] is e:
                    self.on_series_error(e)
            finally:
                if is_parallel:
                    # This will only close the DB connection for the newly spawned thread and not the whole app
                    connection.close()

        with self.timings.measure("execute_queries"):
            timings_matrix[0] = self.timings.to_list(back_out_stack=False)
            self.timings.clear_timings()

            # A count of 0 or 1 needs no thread, and an empty series expansion produces 0 queries.
            # IN_UNIT_TESTING keeps a test class on this path as well, because Django does not make
            # the test transaction visible to another thread.
            if len(queries) <= 1 or settings.IN_UNIT_TESTING:
                for index, query in enumerate(queries):
                    run(index, query, self.timings.clone_for_subquery(index), False)
            else:
                run_in_parallel_threads(
                    [
                        partial(run, index, query, self.timings.clone_for_subquery(index), True)
                        for index, query in enumerate(queries)
                    ],
                    thread_name_prefix="trends_series",
                )

        # Raise any errors raised in a separate thread
        if len(errors) > 0:
            raise errors[0]

        # Flatten res and timings
        returned_results: list[list[dict[str, Any]]] = []
        for result in res_matrix:
            if isinstance(result, list):
                returned_results.append(result)
            elif isinstance(result, dict):
                returned_results.append([result])

        final_result, has_more = self.format_results(returned_results)

        if self._metric_total_needs_range_query():
            with self.timings.measure("metric_range_totals"):
                self._apply_range_totals(final_result)

        timings_matrix[-1] = self.timings.to_list()

        timings: list[QueryTiming] = []
        for timing in timings_matrix:
            if isinstance(timing, list):
                timings.extend(timing)

        return TrendsQueryResponse(
            results=final_result,
            hasMore=has_more,
            timings=timings,
            hogql=response_hogql,
            modifiers=self.modifiers,
            error=". ".join(debug_errors),
            resolved_date_range=ResolvedDateRangeResponse(
                date_from=self.query_date_range.date_from(),
                date_to=self.query_date_range.date_to(),
            ),
            resolved_compare_date_range=ResolvedDateRangeResponse(
                date_from=self.query_previous_date_range.date_from(),
                date_to=self.query_previous_date_range.date_to(),
            )
            if self.query.compareFilter is not None and self.query.compareFilter.compare
            else None,
        )

    def _metric_total_needs_range_query(self) -> bool:
        trends_filter = self.query.trendsFilter
        if trends_filter is None or trends_filter.display != ChartDisplayType.METRIC:
            return False
        if trends_filter.metricSummary not in (None, MetricSummary.TOTAL):
            return False
        return bool(trends_filter.formulaNodes) or any(
            getattr(series, "math", None) not in ADDITIVE_MATHS for series in self.query.series
        )

    def _apply_range_totals(self, results: list[dict[str, Any]]) -> None:
        query = self.query.model_copy(deep=True)
        assert query.trendsFilter is not None
        query.trendsFilter.display = ChartDisplayType.BOLD_NUMBER
        runner = TrendsQueryRunner(
            query=query,
            team=self.team,
            modifiers=self.modifiers,
            limit_context=self.limit_context,
            user=self.user,
            workload=self.workload,
            ch_user=self.ch_user,
            hogql_settings=self.hogql_settings,
        )
        runner._shared_database = self._shared_database
        # The totals must cover the breakdown values of the sparklines. A second ranking could keep other values.
        runner._shared_breakdown_values = self._shared_breakdown_values
        # BoldNumber would resolve a daily range, so the totals would cover different days than the sparkline.
        runner.query_date_range = self.query_date_range
        runner.query_previous_date_range = self.query_previous_date_range
        range_results = runner.calculate().results or []

        totals = {self._range_total_key(item): item.get("aggregated_value") for item in range_results}
        named_breakdowns = self._named_breakdowns_by_series(results)
        range_named_breakdowns = self._named_breakdowns_by_series(range_results)
        for item in results:
            if (
                self.breakdown_enabled
                and self._is_other_breakdown(item["breakdown_value"])
                and named_breakdowns[self._range_total_series(item)]
                != range_named_breakdowns[self._range_total_series(item)]
            ):
                continue
            total = totals.get(self._range_total_key(item))
            if total is not None:
                item["count"] = total

    def _named_breakdowns_by_series(self, results: list[dict[str, Any]]) -> defaultdict[_ResultSeries, set[str]]:
        named: defaultdict[_ResultSeries, set[str]] = defaultdict(set)
        for item in results:
            breakdown_value = item.get("breakdown_value")
            if breakdown_value is not None and not self._is_other_breakdown(breakdown_value):
                named[self._range_total_series(item)].add(repr(breakdown_value))
        return named

    @staticmethod
    def _range_total_series(item: dict[str, Any]) -> _ResultSeries:
        return _ResultSeries(order=item.get("order"), compare_label=item.get("compare_label"))

    @classmethod
    def _range_total_key(cls, item: dict[str, Any]) -> _ResultSeriesBreakdown:
        return _ResultSeriesBreakdown(
            series=cls._range_total_series(item), breakdown_value_repr=repr(item.get("breakdown_value"))
        )

    def format_results(self, returned_results: list[list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], bool]:
        """Format pre-computed per-series results into a flat result list.

        Takes a list of per-series results (each a list of dicts from build_series_response),
        applies formula nodes, order assignment, weekend filtering, and breakdown handling.
        Returns (final_results, has_more).
        """
        final_result: list[dict] = []
        formula_nodes = self.query.trendsFilter and self.query.trendsFilter.formulaNodes

        if formula_nodes:
            with self.timings.measure("apply_formula"):
                has_compare = bool(self.query.compareFilter and self.query.compareFilter.compare)
                if has_compare:
                    current_results = returned_results[: len(returned_results) // 2]
                    previous_results = returned_results[len(returned_results) // 2 :]

                    final_result = []
                    for formula_idx, formula_node in enumerate(formula_nodes):
                        current_formula_results = self.apply_formula(formula_node, current_results)
                        previous_formula_results = self.apply_formula(formula_node, previous_results)
                        formula_results = []
                        formula_results.extend(current_formula_results)
                        formula_results.extend(previous_formula_results)

                        for result in formula_results:
                            result["order"] = formula_idx

                        final_result.extend(formula_results)
                else:
                    for formula_idx, formula_node in enumerate(formula_nodes):
                        formula_results = self.apply_formula(formula_node, returned_results)

                        for result in formula_results:
                            result["order"] = formula_idx

                        final_result.extend(formula_results)
        else:
            for series_results in returned_results:
                final_result.extend(series_results)

        has_more = False
        if self.breakdown_enabled and any(self._is_other_breakdown(item["breakdown_value"]) for item in final_result):
            if self.query.breakdownFilter and self.query.breakdownFilter.breakdown_hide_other_aggregation:
                final_result = [item for item in final_result if not self._is_other_breakdown(item["breakdown_value"])]
            has_more = True

        # daysOfWeek filters events at the query level; for day interval also drop the
        # deselected day buckets so the chart doesn't show a row of zeros for them.
        # Longer intervals span multiple days, so their buckets are kept.
        days_of_week = self.query_date_range.days_of_week()
        if days_of_week and self.query_date_range.interval_name == "day":
            final_result = self._filter_buckets_to_days(final_result, set(days_of_week))

        return final_result, has_more

    def build_series_response(
        self,
        response: HogQLQueryResponse,
        series: SeriesWithExtras,
        series_count: int,
        breakdown_ranking: _BreakdownRanking | None = None,
    ) -> list[dict[str, Any]]:
        def get_value(name: str, val: Any):
            if name not in ["date", "total", "breakdown_value"]:
                raise Exception("Column not found in hogql results")
            if response.columns is None:
                raise Exception("No columns returned from hogql results")
            if name not in response.columns:
                return None
            index = response.columns.index(name)
            return val[index]

        real_series_count = series_count
        if self.query.compareFilter is not None and self.query.compareFilter.compare:
            real_series_count = ceil(series_count / 2)

        res = []
        for val in response.results:
            try:
                series_label = self.series_event(series.series)
            except ActionNotFound:
                # Dont append the series if the action doesnt exist
                continue

            if series.aggregate_values:
                series_object = {
                    "data": [],
                    "days": (
                        [
                            item.strftime(
                                "%Y-%m-%d{}".format(
                                    " %H:%M:%S" if self.query_date_range.interval_name in ("hour", "minute") else ""
                                )
                            )
                            for item in get_value("date", val)
                        ]
                        if response.columns and "date" in response.columns
                        else []
                    ),
                    "count": 0,
                    "aggregated_value": get_value("total", val),
                    "label": "All events" if series_label is None else series_label,
                }
            else:
                if self._trends_display.display_type == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE:
                    count = get_value("total", val)[-1]
                else:
                    count = float(sum(get_value("total", val)))

                series_object = {
                    "data": get_value("total", val),
                    "labels": [
                        format_label_date(item, self.query_date_range, self.team.week_start_day)
                        for item in get_value("date", val)
                    ],
                    "days": [
                        item.strftime(
                            "%Y-%m-%d{}".format(
                                " %H:%M:%S" if self.query_date_range.interval_name in ("hour", "minute") else ""
                            )
                        )
                        for item in get_value("date", val)
                    ],
                    "count": count,
                    "label": "All events" if series_label is None else series_label,
                }

            # Modifications for when comparing to previous period
            if self.query.compareFilter is not None and self.query.compareFilter.compare:
                series_object["compare"] = True
                series_object["compare_label"] = "previous" if series.is_previous_period_series else "current"

            # Modifications for when breakdowns are active
            if self.breakdown_enabled:
                assert self.query.breakdownFilter is not None  # type checking

                remapped_label = None

                if self._is_breakdown_filter_field_boolean():
                    remapped_label = self._convert_boolean(get_value("breakdown_value", val))

                    if remapped_label == "" or remapped_label is None:
                        # Skip the "none" series if it doesn't have any data
                        if series_object["count"] == 0 and series_object.get("aggregated_value", 0) == 0:
                            continue
                        remapped_label = "none"

                    # Multi-breakdowns return a list — mirror the frontend's "::"-join when rendering the label,
                    # but keep `breakdown_value` as the raw list for consistency with the non-boolean path.
                    label_value = (
                        "::".join(str(item) for item in remapped_label)
                        if isinstance(remapped_label, list)
                        else remapped_label
                    )

                    # if count of series == 1, then we don't need to include the object label in the series label
                    if real_series_count > 1:
                        series_object["label"] = "{} - {}".format(series_object["label"], label_value)
                    else:
                        series_object["label"] = label_value
                    series_object["breakdown_value"] = remapped_label
                elif self.query.breakdownFilter.breakdown_type == "cohort":
                    cohort_id = get_value("breakdown_value", val)
                    cohort_name = (
                        "all users"
                        if str(cohort_id) == "0"
                        else Cohort.objects.get(pk=cohort_id, team__project_id=self.team.project_id).name
                    )

                    if real_series_count > 1:
                        series_object["label"] = "{} - {}".format(series_object["label"], cohort_name)
                    else:
                        series_object["label"] = cohort_name
                    series_object["breakdown_value"] = "all" if str(cohort_id) == "0" else int(cohort_id)
                else:
                    remapped_label = get_value("breakdown_value", val)
                    if remapped_label == "" or remapped_label is None:
                        # Skip the "none" series if it doesn't have any data
                        if series_object["count"] == 0 and series_object.get("aggregated_value", 0) == 0:
                            continue
                        remapped_label = "none"

                    formatted_breakdown_value = self._format_breakdown_label(remapped_label)

                    # If there's multiple series, include the object label in the series label
                    if real_series_count > 1:
                        series_object["label"] = "{} - {}".format(series_object["label"], formatted_breakdown_value)
                    else:
                        series_object["label"] = formatted_breakdown_value

                    series_object["breakdown_value"] = remapped_label

            if self.query.samplingFactor and self.query.samplingFactor != 1:
                factor = self.query.samplingFactor
                math = series.series.math
                if "count" in series_object:
                    series_object["count"] = correct_result_for_sampling(series_object["count"], factor, math)
                if "aggregated_value" in series_object:
                    series_object["aggregated_value"] = correct_result_for_sampling(
                        series_object["aggregated_value"], factor, math
                    )
                if "data" in series_object:
                    series_object["data"] = [
                        correct_result_for_sampling(value, factor, math) for value in series_object["data"]
                    ]

            if breakdown_ranking is not None:
                self._add_breakdown_ranking(series_object, get_value("breakdown_value", val), breakdown_ranking)

            series_object["order"] = series.series_order
            series_object["custom_name"] = resolve_series_custom_name(series.series, series_label)
            res.append(series_object)
        return res

    def _add_breakdown_ranking(
        self, series_object: dict[str, Any], breakdown_value: Any, breakdown_ranking: _BreakdownRanking
    ) -> None:
        event_count: int | float
        if self._is_other_breakdown(breakdown_value):
            event_count = breakdown_ranking.other_event_count
            series_object["breakdown_other_values_count"] = breakdown_ranking.other_values_count
        else:
            event_count = breakdown_ranking.event_count(breakdown_value)
        if self.query.samplingFactor and self.query.samplingFactor != 1:
            event_count = correct_result_for_sampling(event_count, self.query.samplingFactor, "total")
        series_object["breakdown_event_count"] = event_count

    def _filter_buckets_to_days(self, results: list[dict], allowed_iso_days: set[int]) -> list[dict]:
        # All series in a response usually share the same days axis, so cache the kept
        # indices per axis instead of re-parsing every date string for every series
        kept_indices_by_axis: dict[tuple, list[int]] = {}

        def compute_kept_indices(days: list) -> list[int]:
            kept_indices = []
            for i, day_str in enumerate(days):
                try:
                    if date.fromisoformat(day_str[:10]).isoweekday() in allowed_iso_days:
                        kept_indices.append(i)
                except (ValueError, TypeError):
                    kept_indices.append(i)  # Keep unparseable entries
            return kept_indices

        filtered = []
        for series_result in results:
            days = series_result.get("days")
            if not days:
                filtered.append(series_result)
                continue

            axis = tuple(days)
            kept_indices = kept_indices_by_axis.get(axis)
            if kept_indices is None:
                kept_indices = compute_kept_indices(days)
                kept_indices_by_axis[axis] = kept_indices

            if len(kept_indices) == len(days):
                filtered.append(series_result)
                continue

            new_result = {**series_result}
            new_result["days"] = [days[i] for i in kept_indices]

            if "data" in new_result and isinstance(new_result["data"], list):
                new_result["data"] = [new_result["data"][i] for i in kept_indices]

            if "labels" in new_result and isinstance(new_result["labels"], list):
                new_result["labels"] = [new_result["labels"][i] for i in kept_indices]

            # Recompute count from filtered data
            if "data" in new_result and new_result.get("count") is not None:
                if (
                    self._trends_display.display_type == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE
                    and new_result["data"]
                ):
                    new_result["count"] = new_result["data"][-1]
                else:
                    new_result["count"] = float(sum(new_result["data"]))

            filtered.append(new_result)
        return filtered

    @cached_property
    def _earliest_timestamp(self) -> datetime | None:
        if self.query.dateRange and self.query.dateRange.date_from == "all":
            # Get earliest timestamp across all series in this insight
            return get_earliest_timestamp_from_series(
                team=self.team, series=[series.series for series in self.series], user=self.user
            )

        return None

    @property
    def exact_timerange(self):
        return self.query.dateRange and self.query.dateRange.explicitDate

    @cached_property
    def query_date_range(self):
        interval = IntervalType.DAY if self._trends_display.is_total_value() else self.query.interval

        return QueryDateRange(
            date_range=self.query.dateRange,
            team=self.team,
            interval=interval,
            now=datetime.now(),
            exact_timerange=self.exact_timerange,
        )

    @cached_property
    def query_previous_date_range(self):
        # We set exact_timerange here because we want to compare to the previous period that has happened up to this exact time
        if self.query.compareFilter is not None and isinstance(self.query.compareFilter.compare_to, str):
            return QueryCompareToDateRange(
                date_range=self.query.dateRange,
                team=self.team,
                interval=self.query.interval,
                now=datetime.now(),
                compare_to=self.query.compareFilter.compare_to,
                exact_timerange=self.exact_timerange,
                full_comparison_period=True,
            )
        return QueryPreviousPeriodDateRange(
            date_range=self.query.dateRange,
            team=self.team,
            interval=self.query.interval,
            now=datetime.now(),
            exact_timerange=self.exact_timerange,
            full_comparison_period=True,
        )

    def series_event(self, series: Union[EventsNode, ActionsNode, DataWarehouseNode, GroupNode]) -> str | None:
        if isinstance(series, EventsNode):
            return series.event
        if isinstance(series, ActionsNode):
            # TODO: Can we load the Action in more efficiently?
            action = actions_facade.get_action(action_id=int(series.id), project_id=self.team.project_id)
            return action.name

        if isinstance(series, DataWarehouseNode):
            return series.table_name

        if isinstance(series, GroupNode):
            # Batch fetch all actions to avoid N+1 queries
            action_ids = [int(node.id) for node in series.nodes if isinstance(node, ActionsNode)]
            actions_by_id = {}
            if action_ids:
                action_names = actions_facade.get_action_names(project_id=self.team.project_id, action_ids=action_ids)
                actions_by_id = {action_id: name or "Unnamed action" for action_id, name in action_names.items()}

            events = []
            for node in series.nodes:
                if isinstance(node, EventsNode):
                    events.append(node.event if node.event is not None else "All events")
                elif isinstance(node, ActionsNode):
                    events.append(actions_by_id.get(int(node.id), "Unnamed action"))
                elif isinstance(node, DataWarehouseNode):
                    events.append(node.table_name)
            return ", ".join(events)

        return None  # type: ignore [unreachable]

    def series_custom_name(self, series: Union[EventsNode, ActionsNode, DataWarehouseNode, GroupNode]) -> str | None:
        """The `custom_name` that build_series_response writes on the rows of this series."""
        if series.custom_name:
            return series.custom_name
        if not series.name:
            return None
        # The series label costs a query for an action series, so it is resolved only when a `name` needs comparing
        try:
            series_label = self.series_event(series)
        except ActionNotFound:
            # build_series_response drops a series whose action is gone, so no row reads this name
            return None
        return resolve_series_custom_name(series, series_label)

    def _series_custom_names(self) -> list[str | None] | None:
        if super()._series_custom_names() is None:
            return None
        return self._resolved_series_custom_names

    @cached_property
    def _resolved_series_custom_names(self) -> list[str | None]:
        # A cache hit asks for the names twice: to decide whether to parse the results, then to patch them.
        # get_action_names loads every action the series reference in one query, where series_event runs one per series.
        series_query = {"series": [series.model_dump(mode="json") for series in self.query.series]}
        needs_label = any(not series.custom_name and series.name for series in self.query.series)
        action_names = get_action_names(self.team, series_query) if needs_label else {}
        return [get_series_custom_name(node, action_names) for node in series_query["series"]]

    @cached_property
    def _series_action_step_properties(self) -> list[list[dict] | None]:
        # Dashboard filters run update_hogql_modifiers again, but they never change the series, so read actions once.
        series_nodes = [
            node
            for series in self.query.series
            for node in (series.nodes if isinstance(series, GroupNode) else [series])
        ]
        action_ids = {int(node.id) for node in series_nodes if isinstance(node, ActionsNode)}
        if not action_ids:
            return []
        actions = actions_facade.get_actions(action_ids=action_ids, project_id=self.team.project_id)
        return [step.properties for action in actions for step in action.steps]

    def _in_cohort_via(self) -> InCohortVia:
        if not is_multi_cohort_breakdown(self.query.breakdownFilter):
            return InCohortVia.AUTO
        cohort_filters: list[object] = [self.query.model_dump(mode="json")]
        if self.query.filterTestAccounts:
            cohort_filters.append(self.team.test_account_filters)
        # The modifiers key the cache, so the actions read also happens when the result then comes from the cache.
        excludes_a_cohort = has_negated_cohort_property(cohort_filters) or has_negated_cohort_property(
            self._series_action_step_properties
        )
        # The conjoined resolver cannot express NOT IN COHORT and raises on it.
        return InCohortVia.AUTO if excludes_a_cohort else InCohortVia.LEFTJOIN_CONJOINED

    def update_hogql_modifiers(self) -> None:
        # Dashboard filters call this again, so remember whether the caller left the cohort mode for us to pick.
        if self._picks_in_cohort_via is None:
            self._picks_in_cohort_via = self.modifiers.inCohortVia == InCohortVia.AUTO
        if self._picks_in_cohort_via:
            self.modifiers.inCohortVia = self._in_cohort_via()

        datawarehouse_modifiers = []
        for series in self.query.series:
            if isinstance(series, DataWarehouseNode):
                datawarehouse_modifiers.append(
                    DataWarehouseEventsModifier(
                        table_name=series.table_name,
                        timestamp_field=series.timestamp_field,
                        id_field=series.id_field,
                        distinct_id_field=series.distinct_id_field,
                    )
                )

        self.modifiers.dataWarehouseEventsModifiers = datawarehouse_modifiers

        self.modifiers.sessionPropertyPreAggregation = (
            self._has_session_breakdown() and self._team_flag_session_property_pre_aggregation()
        )

    def _has_session_breakdown(self) -> bool:
        filter = self.query.breakdownFilter
        if filter is None:
            return False
        if filter.breakdown_type == "session":
            return True
        return any(breakdown.type == "session" for breakdown in (filter.breakdowns or []))

    def _team_flag_session_property_pre_aggregation(self) -> bool:
        return feature_enabled_or_false(
            "trends-session-property-pre-aggregation",
            str(self.team.uuid),
            groups={
                "organization": str(self.team.organization_id),
                "project": str(self.team.id),
            },
            group_properties={
                "organization": {"id": str(self.team.organization_id)},
                "project": {"id": str(self.team.id)},
            },
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )

    def setup_series(self) -> list[SeriesWithExtras]:
        cohort_breakdown_expands = (
            self.modifiers.inCohortVia != InCohortVia.LEFTJOIN_CONJOINED
            and self.query.breakdownFilter is not None
            and self.query.breakdownFilter.breakdown_type == "cohort"
        )
        validate_series_fan_out(self.query, cohort_breakdown_expands=cohort_breakdown_expands)

        series_with_extras = [
            SeriesWithExtras(
                series=series,
                series_order=index,
                is_previous_period_series=None,
                overriden_query=None,
                aggregate_values=self._trends_display.is_total_value(),
            )
            for index, series in enumerate(self.query.series)
        ]

        if cohort_breakdown_expands and self.query.breakdownFilter is not None:
            updated_series = []
            if isinstance(self.query.breakdownFilter.breakdown, list):
                cohort_ids = self.query.breakdownFilter.breakdown
            elif self.query.breakdownFilter.breakdown is not None:
                cohort_ids = [self.query.breakdownFilter.breakdown]
            else:
                cohort_ids = []

            for cohort_id in cohort_ids:
                for series in series_with_extras:
                    copied_query = deepcopy(self.query)
                    if copied_query.breakdownFilter is not None:
                        copied_query.breakdownFilter.breakdown = cohort_id

                    updated_series.append(
                        SeriesWithExtras(
                            series=series.series,
                            series_order=series.series_order,
                            is_previous_period_series=series.is_previous_period_series,
                            overriden_query=copied_query,
                            aggregate_values=self._trends_display.is_total_value(),
                        )
                    )
            series_with_extras = updated_series

        if self.query.compareFilter is not None and self.query.compareFilter.compare:
            updated_series = []
            for series in series_with_extras:
                updated_series.append(
                    SeriesWithExtras(
                        series=series.series,
                        series_order=series.series_order,
                        is_previous_period_series=False,
                        overriden_query=series.overriden_query,
                        aggregate_values=self._trends_display.is_total_value(),
                    )
                )
            for series in series_with_extras:
                updated_series.append(
                    SeriesWithExtras(
                        series=series.series,
                        series_order=series.series_order,
                        is_previous_period_series=True,
                        overriden_query=series.overriden_query,
                        aggregate_values=self._trends_display.is_total_value(),
                    )
                )

            series_with_extras = updated_series

        return series_with_extras

    def apply_formula(
        self, formula_node: TrendsFormulaNode, results: list[list[dict[str, Any]]], in_breakdown_clause=False
    ) -> list[dict[str, Any]]:
        has_compare = bool(self.query.compareFilter and self.query.compareFilter.compare)
        has_breakdown = self.breakdown_enabled
        is_total_value = self._trends_display.is_total_value()

        if len(results) == 0:
            return []

        # Without the conjoined mode, setup_series runs a separate query per cohort. Here we undo the damage.
        if (
            has_breakdown
            and self.query.breakdownFilter
            and self.query.breakdownFilter.breakdown_type == "cohort"
            and isinstance(self.query.breakdownFilter.breakdown, list)
            and len(self.query.breakdownFilter.breakdown) > 1
            and self.modifiers.inCohortVia != InCohortVia.LEFTJOIN_CONJOINED
            and not in_breakdown_clause
            and self.query.trendsFilter
        ):
            cohort_count = len(self.query.breakdownFilter.breakdown)

            if len(results) % cohort_count == 0:
                results_per_cohort = len(results) // cohort_count
                conjoined_results = []
                for i in range(cohort_count):
                    cohort_series = results[(i * results_per_cohort) : ((i + 1) * results_per_cohort)]
                    cohort_results = self.apply_formula(
                        formula_node,
                        cohort_series,
                        in_breakdown_clause=True,
                    )
                    conjoined_results.extend(cohort_results)
                return conjoined_results
            else:
                raise ValueError("Number of results is not divisible by breakdowns count")

        # we need to apply the formula to a group of results when we have a breakdown or the compare option is enabled
        if has_compare or has_breakdown:
            keys = ["breakdown_value"] if has_breakdown else ["compare_label"]

            all_breakdown_values = set()
            for result in results:
                if isinstance(result, list):
                    for item in result:
                        data = itemgetter(*keys)(item)
                        all_breakdown_values.add(tuple(data) if isinstance(data, list) else data)

            # sort the results so that the breakdown values are in the correct order
            sorted_breakdown_values = natsorted(list(all_breakdown_values), alg=ns.IGNORECASE)

            computed_results = []
            for single_or_multiple_breakdown_value in sorted_breakdown_values:
                breakdown_value = (
                    list(single_or_multiple_breakdown_value)
                    if isinstance(single_or_multiple_breakdown_value, tuple)
                    else single_or_multiple_breakdown_value
                )

                any_result: Optional[dict[str, Any]] = None
                for result in results:
                    matching_result = [item for item in result if itemgetter(*keys)(item) == breakdown_value]
                    if matching_result:
                        any_result = matching_result[0]
                        break
                if not any_result:
                    continue
                row_results = []
                for result in results:
                    matching_result = [item for item in result if itemgetter(*keys)(item) == breakdown_value]
                    if matching_result:
                        # Create a deep copy of the matching result to avoid modifying shared data
                        row_results.append(deepcopy(matching_result[0]))
                    else:
                        data_source = results[0][0] if results and results[0] else {}
                        data_length = len(data_source.get("data") or any_result.get("data") or [])
                        filler: dict[str, Any] = {
                            "label": f"filler for {breakdown_value}",
                            "data": [0] * data_length,
                            "count": 0,
                            "aggregated_value": 0,
                            "breakdown_value": any_result.get("breakdown_value"),
                            "compare_label": any_result.get("compare_label"),
                            "days": any_result.get("days"),
                            "labels": any_result.get("labels"),
                        }
                        # The formula row starts from the first series, so a filler must carry the ranking too
                        for ranking_key in ("breakdown_event_count", "breakdown_other_values_count"):
                            if ranking_key in any_result:
                                filler[ranking_key] = any_result[ranking_key]
                        row_results.append(filler)
                new_result = self.apply_formula_to_results_group(
                    row_results, formula_node, breakdown_value=breakdown_value, aggregate_values=is_total_value
                )
                computed_results.append(new_result)

            if has_compare:
                return multisort(computed_results, (("compare_label", False), ("count", True)))

            return sorted(
                computed_results,
                key=lambda s: (
                    (
                        0
                        if s.get("breakdown_value") not in (BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_OTHER_STRING_LABEL)
                        else -1
                        if s["breakdown_value"] == BREAKDOWN_NULL_STRING_LABEL
                        else -2
                    ),
                    s.get("aggregated_value", sum(s.get("data") or [])),
                    s.get("count"),
                    s.get("data"),
                    repr(s.get("breakdown_value")),
                ),
                reverse=True,
            )
        else:
            # Create a deep copy of the results to avoid modifying shared data
            copied_results = [[deepcopy(r[0]) for r in results]]
            return [
                self.apply_formula_to_results_group(copied_results[0], formula_node, aggregate_values=is_total_value)
            ]

    @staticmethod
    def apply_formula_to_results_group(
        results_group: list[dict[str, Any]],
        formula_node: TrendsFormulaNode,
        *,
        breakdown_value: Any = None,
        aggregate_values: Optional[bool] = False,
    ) -> dict[str, Any]:
        """
        Applies the formula to a list of results, resulting in a single, computed result.
        """
        formula = formula_node.formula
        base_result = results_group[0]
        base_result["label"] = formula_node.custom_name or f"Formula ({formula})"
        base_result["custom_name"] = formula_node.custom_name

        if aggregate_values:
            series_data = [[s["aggregated_value"]] for s in results_group]
            new_series_data = FormulaAST(series_data).call(formula)
            base_result["aggregated_value"] = float(sum(new_series_data))
            base_result["data"] = None
            base_result["count"] = 0
        else:
            series_data = [s["data"] for s in results_group]
            new_series_data = FormulaAST(series_data).call(formula)
            base_result["data"] = new_series_data
            # The total for a time-series formula is the formula applied to each series' own total
            # (ratio-of-sums), not the sum of the per-interval results. Summing per-interval ratios
            # like `A/B` overcounts and can push a total that should be <=100% well past it. Each
            # input series' total is the sum of its interval values, matching what that series'
            # own total column would show and how the aggregate_values branch above evaluates
            # formulas. This applies to every formula, not just ratios: a constant term in `B+1`
            # counts once in the total, not once per interval.
            series_totals = [[sum(value for value in (series or []) if value is not None)] for series in series_data]
            base_result["count"] = float(FormulaAST(series_totals).call(formula)[0])

        return base_result

    def _is_breakdown_filter_field_boolean(self):
        if not self.query.breakdownFilter:
            return False

        breakdown_filter = self.query.breakdownFilter
        breakdown_value: str | int | list[str | int] | None
        breakdown_type: BreakdownType | MultipleBreakdownType | None
        breakdown_group_type_index: int | None

        # `breakdowns` of length 1 is treated as the equivalent single-breakdown.
        if breakdown_filter.breakdowns is not None and len(breakdown_filter.breakdowns) == 1:
            single = breakdown_filter.breakdowns[0]
            breakdown_value = single.property
            breakdown_type = single.type
            breakdown_group_type_index = single.group_type_index
        elif breakdown_filter.breakdown_type and breakdown_filter.breakdown:
            breakdown_value = breakdown_filter.breakdown
            breakdown_type = breakdown_filter.breakdown_type
            breakdown_group_type_index = breakdown_filter.breakdown_group_type_index
        else:
            return False

        if isinstance(self.query.series[0], DataWarehouseNode) and breakdown_type == "data_warehouse":
            series = self.query.series[0]

            table_or_view = get_view_or_table_by_name(self.team, series.table_name)

            # A DataWarehouseNode may target a native HogQL table (e.g. a preaggregated table) that has
            # no warehouse-catalog entry — it's simply not a boolean breakdown field, so fall through.
            if not table_or_view or table_or_view.columns is None:
                return False

            breakdown_key = breakdown_value[0] if isinstance(breakdown_value, list) else breakdown_value

            columns = table_or_view.columns
            if not isinstance(columns, dict):
                return False

            if breakdown_key not in columns:
                return False

            field_type = self._data_warehouse_column_clickhouse_type(columns[breakdown_key])
            if field_type is None:
                return False

            if field_type.startswith("Nullable("):
                field_type = field_type.replace("Nullable(", "")[:-1]

            if field_type == "Bool":
                return True

        return self._is_breakdown_field_boolean(
            breakdown_value,
            breakdown_type,
            breakdown_group_type_index,
        )

    def _data_warehouse_column_clickhouse_type(self, column: object) -> str | None:
        if isinstance(column, str):
            return column

        if isinstance(column, dict):
            clickhouse_type = column.get("clickhouse")
            if isinstance(clickhouse_type, str):
                return clickhouse_type

        return None

    def _is_breakdown_field_boolean(
        self,
        breakdown_value: str | int | list[str | int],
        breakdown_type: BreakdownType | MultipleBreakdownType | None,
        breakdown_group_type_index: int | None = None,
    ):
        if breakdown_type in ("hogql", "cohort", "session", "element"):
            return False

        if breakdown_type == "person":
            property_type = PropertyDefinitionType.PERSON
        elif breakdown_type == "group":
            property_type = PropertyDefinitionType.GROUP
        else:
            property_type = PropertyDefinitionType.EVENT

        field_type = self._event_property(
            str(breakdown_value),
            property_type,
            breakdown_group_type_index,
        )

        return field_type == "Boolean"

    def _convert_boolean(self, value: Any):
        if isinstance(value, list):
            return [self._convert_boolean(item) for item in value]
        bool_map = {1: "true", 0: "false", "": "", "1": "true", "0": "false"}
        return bool_map.get(value) or value

    def _event_property(
        self,
        field: str,
        field_type: PropertyDefinitionType,
        group_type_index: Optional[int],
    ) -> str:
        property_type = event_definitions_api.get_property_type(
            project_id=self.team.project_id, name=field, type=field_type, group_type_index=group_type_index
        )
        return property_type.value if property_type is not None else "String"

    @cached_property
    def _trends_display(self) -> TrendsDisplay:
        if self.query.trendsFilter is None or self.query.trendsFilter.display is None:
            display = ChartDisplayType.ACTIONS_LINE_GRAPH
        else:
            display = self.query.trendsFilter.display

        return TrendsDisplay(display)

    def _accepts_dashboard_compare_filter(self) -> bool:
        # These displays have no compare toggle in the insight editor (see `supportsCompare` in insightVizDataLogic)
        # and do not draw a previous-period series. The world map keeps one series per country, so a comparison
        # makes it show the previous period's counts.
        display = self.query.trendsFilter.display if self.query.trendsFilter else None
        return display not in (
            ChartDisplayType.WORLD_MAP,
            ChartDisplayType.CALENDAR_HEATMAP,
            ChartDisplayType.ACTIONS_PROPORTION_BAR,
        )

    def _format_breakdown_label(self, breakdown_value: Any):
        if self.query.breakdownFilter is not None and self.query.breakdownFilter.breakdowns is not None:
            labels = []
            for breakdown, label in zip(self.query.breakdownFilter.breakdowns, breakdown_value):
                if self._is_breakdown_field_boolean(breakdown.property, breakdown.type, breakdown.group_type_index):
                    labels.append(self._convert_boolean(label))
                else:
                    labels.append(label)

            # Mirrors the frontend formatting
            return "::".join(labels)
        return breakdown_value

    @cached_property
    def breakdown_enabled(self):
        return has_breakdown_filter(self.query.breakdownFilter)

    def _get_breakdown_items(
        self,
        breakdown_values: list[str],
        breakdown_value: str | int | list[int | str],
        breakdown_type: MultipleBreakdownType | BreakdownType | None,
        histogram_breakdown: bool | None = None,
        group_type_index: int | None = None,
        # Overwrite for data warehouse queries
        is_boolean_field: bool | None = None,
    ):
        if histogram_breakdown:
            breakdown_values.append(BREAKDOWN_NUMERIC_ALL_VALUES_PLACEHOLDER)

            if BREAKDOWN_OTHER_STRING_LABEL in breakdown_values:
                breakdown_values.remove(BREAKDOWN_OTHER_STRING_LABEL)
                breakdown_values.append(BREAKDOWN_OTHER_STRING_LABEL)

            if BREAKDOWN_NULL_STRING_LABEL in breakdown_values:
                breakdown_values.remove(BREAKDOWN_NULL_STRING_LABEL)
                breakdown_values.append(BREAKDOWN_NULL_STRING_LABEL)

        res_breakdown: list[BreakdownItem] = []
        for value in breakdown_values:
            if value == BREAKDOWN_OTHER_STRING_LABEL:
                label = BREAKDOWN_OTHER_DISPLAY
            elif value == BREAKDOWN_NULL_STRING_LABEL:
                label = BREAKDOWN_NULL_DISPLAY
            elif (
                self._is_breakdown_field_boolean(
                    breakdown_value, breakdown_type, breakdown_group_type_index=group_type_index
                )
                or is_boolean_field
            ):
                label = self._convert_boolean(value)
            else:
                label = str(value)

            item = BreakdownItem(label=label, value=value)

            if item not in res_breakdown:
                res_breakdown.append(item)

        return res_breakdown

    def _is_other_breakdown(self, breakdown: str | list[str]) -> bool:
        return (
            breakdown == BREAKDOWN_OTHER_STRING_LABEL
            or isinstance(breakdown, list)
            and BREAKDOWN_OTHER_STRING_LABEL in breakdown
        )
