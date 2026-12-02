from dataclasses import dataclass
from typing import Optional, Union, cast

from posthog.schema import (
    ActionsNode,
    BaseMathType,
    ChartDisplayType,
    CountPerActorMathType,
    DataWarehouseNode,
    EventsNode,
    GroupMathType,
    GroupNode,
    PropertyMathType,
)

from posthog.hogql import ast
from posthog.hogql.base import Expr
from posthog.hogql.database.schema.exchange_rate import convert_currency_call
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.placeholders import replace_placeholders

from posthog.clickhouse.query_tagging import tag_contains_user_hogql
from posthog.constants import NON_TIME_SERIES_DISPLAY_TYPES
from posthog.hogql_queries.data_warehouse_mixin import DataWarehouseInsightQueryMixin
from posthog.hogql_queries.utils.aggregations import FirstTimeForUserEventsQueryAlternator, QueryAlternator
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.team.team import Team

from products.product_analytics.backend.hogql_queries.trends.utils import is_groups_math

DEFAULT_CURRENCY_VALUE = "USD"
DEFAULT_REVENUE_PROPERTY = "$revenue"

# First-occurrence math, scoped to a person or a group. The `_for_group` variants group by `$group_N`
# instead of `person_id`; see FirstTimeForUserEventsQueryAlternator.
FIRST_TIME_FOR_GROUP_MATH_TYPES = frozenset(
    {GroupMathType.FIRST_TIME_FOR_GROUP, GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP}
)
FIRST_TIME_EVER_MATH_TYPES = frozenset(
    {BaseMathType.FIRST_TIME_FOR_USER, BaseMathType.FIRST_MATCHING_EVENT_FOR_USER} | FIRST_TIME_FOR_GROUP_MATH_TYPES
)
FIRST_MATCHING_EVENT_MATH_TYPES = frozenset(
    {BaseMathType.FIRST_MATCHING_EVENT_FOR_USER, GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP}
)

ALLOWED_SESSION_MATH_PROPERTIES = frozenset(
    [
        "$session_duration",
        "$pageview_count",
        "$screen_count",
        "$autocapture_count",
        "$num_uniq_urls",
        "$is_bounce",
    ]
)

# Property math types that can be meaningfully aggregated when rolling up histogram buckets
# e.g. taking p99 of p99 values doesn't make sense
SUPPORTED_PROPERTY_MATH_FOR_HISTOGRAM_BREAKDOWN = (
    PropertyMathType.SUM,
    PropertyMathType.AVG,  # buckets have same size
    PropertyMathType.MIN,
    PropertyMathType.MAX,
)


def create_placeholder(name: str) -> ast.Placeholder:
    return ast.Placeholder(expr=ast.Field(chain=[name]))


@dataclass(frozen=True)
class TrimmedMeanTrims:
    # Shares to drop from each end in thousandths of a percent. Integers keep the drop counts exact: as a float
    # share, 100 values * 0.29 is 28.999999999999996, which would floor to 28 instead of 29.
    lower: int
    upper: int


def is_valid_trimmed_mean_range(lower: float, upper: float) -> bool:
    """0 <= lower < upper <= 100, with at most three decimal places each so TrimmedMeanTrims holds them exactly."""
    if not 0 <= lower < upper <= 100:
        return False
    return all(abs(bound * 1000 - round(bound * 1000)) < 1e-6 for bound in (lower, upper))


class AggregationOperations(DataWarehouseInsightQueryMixin):
    team: Team
    series: Union[EventsNode, ActionsNode, DataWarehouseNode, GroupNode]
    chart_display_type: ChartDisplayType
    query_date_range: QueryDateRange
    is_total_value: bool

    def __init__(
        self,
        team: Team,
        series: Union[EventsNode, ActionsNode, DataWarehouseNode, GroupNode],
        chart_display_type: ChartDisplayType,
        query_date_range: QueryDateRange,
        is_total_value: bool,
    ) -> None:
        self.team = team
        self.series = series
        self.chart_display_type = chart_display_type
        self.query_date_range = query_date_range
        self.is_total_value = is_total_value

    def select_aggregation(self) -> ast.Expr:
        if self.series.math == "hogql" and self.series.math_hogql is not None:
            tag_contains_user_hogql()
            parsed = parse_expr(self.series.math_hogql)
            # An outer alias on the user expression (`avg(x) as foo`) is shadowed by the
            # `AS total` wrap added downstream. If we leave it in place, ClickHouse's
            # new analyzer expands `ORDER BY total` into a copy of the SELECT expression
            # with the inner alias stripped, producing two AST-different `AS total`
            # projections and a MULTIPLE_EXPRESSIONS_FOR_ALIAS rejection.
            if isinstance(parsed, ast.Alias):
                parsed = parsed.expr
            # Wrap in ifNull to handle empty result sets - formulas can't handle NULL values
            return ast.Call(
                name="ifNull",
                args=[
                    ast.Call(name="toFloat", args=[parsed]),
                    ast.Constant(value=0),
                ],
            )
        elif self.series.math in ("total", BaseMathType.FIRST_TIME_FOR_USER, GroupMathType.FIRST_TIME_FOR_GROUP):
            return parse_expr("count()")
        elif self.series.math == "dau":
            # `weekly_active` and `monthly_active` turn into `dau` for intervals longer than their period, hence the
            # need to use person field here so we need to get the actor accordingly.
            actor = self._get_person_field()
            return parse_expr(f"count(DISTINCT {actor})")
        elif self.series.math == "weekly_active":
            return create_placeholder("replaced")  # This gets replaced when doing query orchestration
        elif self.series.math == "monthly_active":
            return create_placeholder("replaced")  # This gets replaced when doing query orchestration
        elif self.series.math == "unique_session":
            return parse_expr('count(DISTINCT e."$session_id")')
        elif self.series.math == "unique_group" and self.series.math_group_type_index is not None:
            return parse_expr(f'count(DISTINCT e."$group_{int(self.series.math_group_type_index)}")')
        elif self.series.math_property is not None:
            if self.series.math == "avg":
                return self._math_func("avg")
            elif self.series.math == "sum":
                return self._math_func("sum")
            elif self.series.math == "min":
                return self._math_func("min")
            elif self.series.math == "max":
                return self._math_func("max")
            elif self.series.math == "median":
                return self._math_quantile(0.5)
            elif self.series.math == "p75":
                return self._math_quantile(0.75)
            elif self.series.math == "p90":
                return self._math_quantile(0.9)
            elif self.series.math == "p95":
                return self._math_quantile(0.95)
            elif self.series.math == "p99":
                return self._math_quantile(0.99)
            elif self.series.math == PropertyMathType.CUSTOM_PERCENTILE:
                return self._math_quantile(self._custom_percentile())
            elif self.series.math == PropertyMathType.TRIMMED_MEAN:
                return self._math_trimmed_mean()

        return parse_expr("count()")  # All "count per actor" get replaced during query orchestration

    @property
    def actor_id_field(self) -> str:
        """
        For group-based math (unique_group, weekly_active, monthly_active, dau with group index), returns the group
        field. Otherwise, returns person_id.

        Note: DAU can have math_group_type_index because weekly_active/monthly_active get converted to DAU when
        interval >= their time window.
        """
        if is_groups_math(series=self.series):
            return f'e."$group_{int(cast(int, self.series.math_group_type_index))}"'
        return "e.person_id"

    def actor_id(self) -> ast.Expr:
        return parse_expr(self.actor_id_field)

    def _get_person_field(self) -> str:
        """
        Similar to `actor_id_field` property, but here the aggregation option is factored in for `GROUP BY`s.
        `aggregate_users_by_distinct_id` only applies when the actor in question is a person.
        """
        if self.actor_id_field == "e.person_id":
            return "e.distinct_id" if self.team.aggregate_users_by_distinct_id else "e.person_id"
        return self.actor_id_field

    @property
    def person_field(self) -> Expr:
        return parse_expr(self._get_person_field())

    def requires_query_orchestration(self) -> bool:
        return self.is_count_per_actor_variant() or self.is_active_users_math() or self.is_first_time_ever_math()

    def _validate_session_property(self) -> str:
        if not self.series.math_property:
            raise ValueError("No math_property specified for session-level aggregation")

        if self.series.math_property not in ALLOWED_SESSION_MATH_PROPERTIES:
            raise ValueError(
                f"Invalid session property: {self.series.math_property}. "
                f"Allowed properties are: {', '.join(sorted(ALLOWED_SESSION_MATH_PROPERTIES))}"
            )

        return self.series.math_property

    def aggregating_on_session_property(self) -> bool:
        """
        Session-level aggregation groups events by session_id before applying math operations.
        This ensures each session contributes exactly once - critical for metrics like bounce rate
        where avg($is_bounce) must average across sessions, not events.
        """
        # Backwards compatibility: $session_duration works without explicit math_property_type
        if self.series.math_property == "$session_duration":
            return True

        return (
            self.series.math_property_type == "session_properties"
            and self.series.math_property in ALLOWED_SESSION_MATH_PROPERTIES
        )

    def aggregating_on_session_duration(self) -> bool:
        """@deprecated: Use aggregating_on_session_property() instead."""
        return self.aggregating_on_session_property()

    def is_count_per_actor_variant(self) -> bool:
        return self.series.math in [
            "avg_count_per_actor",
            "min_count_per_actor",
            "max_count_per_actor",
            "median_count_per_actor",
            "p75_count_per_actor",
            "p90_count_per_actor",
            "p95_count_per_actor",
            "p99_count_per_actor",
            CountPerActorMathType.CUSTOM_PERCENTILE_COUNT_PER_ACTOR,
            CountPerActorMathType.TRIMMED_MEAN_COUNT_PER_ACTOR,
        ]

    def is_active_users_math(self):
        return self.series.math in ["weekly_active", "monthly_active"]

    def is_first_time_ever_math(self):
        return self.series.math in FIRST_TIME_EVER_MATH_TYPES

    def is_first_matching_event(self):
        return self.series.math in FIRST_MATCHING_EVENT_MATH_TYPES

    def first_time_math_group_type_index(self) -> int | None:
        """Group type index to group the first-time subquery by, or None for person-scoped first-time math."""
        if self.series.math in FIRST_TIME_FOR_GROUP_MATH_TYPES:
            index = self.series.math_group_type_index
            return int(index) if index is not None else None
        return None

    def get_outer_aggregation(self, field: ast.Expr, is_histogram_breakdown: bool = False) -> ast.Expr:
        """
        Returns the aggregation expression to use when rolling up already-aggregated values.

        For example, if we computed max(price) per day per breakdown, rolling up across
        breakdowns should use max() not sum() - the max of maxes is the overall max.
        """
        if (
            is_histogram_breakdown
            and self.series.math in set(PropertyMathType)
            and self.series.math not in SUPPORTED_PROPERTY_MATH_FOR_HISTOGRAM_BREAKDOWN
        ):
            raise ValueError(
                f"Math type '{self.series.math}' is not supported with histogram breakdowns. "
                f"Supported property math types are: {', '.join(t.value for t in SUPPORTED_PROPERTY_MATH_FOR_HISTOGRAM_BREAKDOWN)}."
            )

        if self.series.math == "max":
            return ast.Call(name="max", args=[field])
        elif self.series.math == "min":
            return ast.Call(name="min", args=[field])
        elif self.series.math == "avg":
            return ast.Call(name="avg", args=[field])
        return ast.Call(name="sum", args=[field])

    def get_array_fold_merge_operation(self) -> str:
        """
        Returns the ClickHouse expression for combining two values in an arrayFold operation
        when rolling up "Other" breakdown values.

        Used in arrayFold like: arrayMap(i -> {operation}, range(...))
        where acc[i] and x[i] are the two values to combine.
        """
        if self.series.math == "max":
            return "greatest(acc[i], x[i])"
        elif self.series.math == "min":
            return "least(acc[i], x[i])"
        elif self.series.math == "avg":
            # For avg, we'd need to track counts separately, so we fall back to sum for now
            # This is a known limitation - averaging averages is not statistically sound anyway
            return "acc[i] + x[i]"
        else:
            # Default to sum for count, total, sum, etc.
            return "acc[i] + x[i]"

    def _get_math_chain(self) -> list[str | int]:
        if not self.series.math_property:
            raise ValueError("No math property set")
        if self.series.math_property == "$session_duration":
            # Backwards compatibility: existing queries expect "session_duration" alias
            return ["session_duration"]
        elif self.series.math_property_type == "session_properties" and self.aggregating_on_session_property():
            # Other session properties use "session_property" alias from wrapper query
            return ["session_property"]
        elif isinstance(self.series, DataWarehouseNode):
            return [self.series.math_property]
        elif self.series.math_property_type == "data_warehouse_person_properties":
            return ["person", *self.series.math_property.split(".")]
        elif self.series.math_property_type == "person_properties":
            return ["person", "properties", self.series.math_property]
        else:
            return ["properties", self.series.math_property]

    def _math_func(self, method: str, override_chain: Optional[list[str | int]] = None) -> ast.Call:
        if override_chain is not None:
            return ast.Call(name=method, args=[ast.Field(chain=override_chain)])

        if self.series.math_property == "$time":
            return ast.Call(
                name=method,
                args=[
                    ast.Call(
                        name="toUnixTimestamp",
                        args=[ast.Field(chain=["properties", "$time"])],
                    )
                ],
            )

        chain = self._get_math_chain()

        if self.series.math_property_revenue_currency is not None:
            event_currency = (
                ast.Constant(value=self.series.math_property_revenue_currency.static.value)
                if self.series.math_property_revenue_currency.static is not None
                else (
                    ast.Field(chain=["properties", self.series.math_property_revenue_currency.property])
                    if self.series.math_property_revenue_currency.property is not None
                    else ast.Field(chain=["properties", DEFAULT_REVENUE_PROPERTY])
                )
            )
            base_currency = (
                ast.Constant(value=self.team.base_currency)
                if self.team.base_currency is not None
                else ast.Constant(value=DEFAULT_CURRENCY_VALUE)
            )

            # For DataWarehouse nodes we have a timestamp field we need to use
            # This timestamp data can be nullable, so we need to handle NULL values
            # to avoid ClickHouse errors with dictGetOrDefault expecting non-nullable dates
            timestamp_expr: ast.Expr
            if isinstance(self.series, DataWarehouseNode):
                if self.series.dw_source_type == "self-managed":
                    # The database's automatic toDateTime wrapping causes parseDateTime64BestEffortOrNull issues
                    # for the timestamp field that are strings for self managed sources.
                    # We use today's date as the timestamp to avoid this issue.
                    timestamp_expr = ast.Call(name="today", args=[])
                else:
                    # Handle different timestamp field types in DataWarehouse
                    # Convert both to String format for coalesce, then _toDate will handle final conversion
                    timestamp_expr = ast.Call(
                        name="coalesce",
                        args=[
                            ast.Call(name="toString", args=[ast.Field(chain=[self.series.timestamp_field])]),
                            ast.Constant(value="1970-01-01"),
                        ],
                    )
            else:
                # For events, timestamp is never null
                timestamp_expr = ast.Field(chain=["timestamp"])

            # Apply math_multiplier to the field before currency conversion
            currency_field_expr: ast.Expr = ast.Field(chain=chain)
            if hasattr(self.series, "math_multiplier") and self.series.math_multiplier is not None:
                currency_field_expr = ast.ArithmeticOperation(
                    left=currency_field_expr,
                    right=ast.Constant(value=self.series.math_multiplier),
                    op=ast.ArithmeticOperationOp.Mult,
                )

            currency_field_expr = convert_currency_call(
                currency_field_expr,
                event_currency,
                base_currency,
                ast.Call(name="_toDate", args=[timestamp_expr]),
            )

            # Wrap in ifNull to handle empty result sets - formulas can't handle NULL values
            return ast.Call(
                name="ifNull",
                args=[
                    ast.Call(name=method, args=[currency_field_expr]),
                    ast.Constant(value=0),
                ],
            )

        # Apply math_multiplier if present
        field_expr: ast.Expr = ast.Field(chain=chain)
        if hasattr(self.series, "math_multiplier") and self.series.math_multiplier is not None:
            field_expr = ast.ArithmeticOperation(
                left=field_expr,
                right=ast.Constant(value=self.series.math_multiplier),
                op=ast.ArithmeticOperationOp.Mult,
            )

        return ast.Call(
            # Two caveats here - similar to the math_quantile, but not quite:
            # 1. We always parse/convert the value to a Float64, to make sure it's a number. This truncates precision
            # of very large integers, but it's a tradeoff preventing queries failing with "Illegal type String"
            # 2. We fall back to 0 when there's no data, which is not quite kosher for math functions other than sum
            # (null would actually be more meaningful for e.g. min or max), but formulas aren't equipped to handle nulls
            name="ifNull",
            args=[
                ast.Call(name=method, args=[ast.Call(name="toFloat", args=[field_expr])]),
                ast.Constant(value=0),
            ],
        )

    def _custom_percentile(self) -> float:
        percentile = self.series.math_percentile
        if percentile is None or not 0 <= percentile <= 100:
            raise ValueError(f"The {self.series.math} math type needs a math_percentile between 0 and 100.")
        return percentile / 100

    def _trimmed_mean_trims(self) -> TrimmedMeanTrims:
        """The shares of values to drop from the bottom and from the top, from the series' kept percentile range."""
        lower = self.series.math_trim_lower_percentile
        upper = self.series.math_trim_upper_percentile
        if lower is None or upper is None or not is_valid_trimmed_mean_range(lower, upper):
            raise ValueError(
                f"The {self.series.math} math type needs math_trim_lower_percentile and math_trim_upper_percentile, "
                "with 0 <= lower < upper <= 100 and at most three decimal places."
            )
        return TrimmedMeanTrims(lower=round(lower * 1000), upper=round((100 - upper) * 1000))

    def _math_trimmed_mean(self, override_chain: Optional[list[str | int]] = None) -> ast.Expr:
        trims = self._trimmed_mean_trims()
        chain = override_chain or self._get_math_chain()

        # Apply math_multiplier if present
        field_expr: ast.Expr = ast.Field(chain=chain)
        if hasattr(self.series, "math_multiplier") and self.series.math_multiplier is not None:
            field_expr = ast.ArithmeticOperation(
                left=field_expr,
                right=ast.Constant(value=self.series.math_multiplier),
                op=ast.ArithmeticOperationOp.Mult,
            )

        # Sort the values, drop the given share from each end and average what's left. groupArray skips nulls, so
        # values that aren't numbers don't count towards the total. With no values we fall back to 0, like the
        # other property math, because arrayAvg of an empty array is NaN.
        return parse_expr(
            """
            if(
                empty(groupArray(toFloat({field}))),
                0,
                arrayAvg(arraySlice(
                    arraySort(groupArray(toFloat({field}))),
                    intDiv(length(groupArray(toFloat({field}))) * {lower_trim}, 100000) + 1,
                    length(groupArray(toFloat({field})))
                    - intDiv(length(groupArray(toFloat({field}))) * {lower_trim}, 100000)
                    - intDiv(length(groupArray(toFloat({field}))) * {upper_trim}, 100000)
                ))
            )
            """,
            placeholders={
                "field": field_expr,
                "lower_trim": ast.Constant(value=trims.lower),
                "upper_trim": ast.Constant(value=trims.upper),
            },
        )

    def _math_quantile(self, percentile: float, override_chain: Optional[list[str | int]] = None) -> ast.Call:
        chain = override_chain or self._get_math_chain()

        # Apply math_multiplier if present
        field_expr: ast.Expr = ast.Field(chain=chain)
        if hasattr(self.series, "math_multiplier") and self.series.math_multiplier is not None:
            field_expr = ast.ArithmeticOperation(
                left=field_expr,
                right=ast.Constant(value=self.series.math_multiplier),
                op=ast.ArithmeticOperationOp.Mult,
            )

        return ast.Call(
            # Two caveats here - similar to the math_func, but not quite:
            # 1. We always parse/convert the value to a Float64, to make sure it's a number. This truncates precision
            # of very large integers, but it's a tradeoff preventing queries failing with "Illegal type String"
            # 2. We fall back to 0 when there's no data, which makes some kind of sense for percentile,
            # (null would actually be more meaningful for e.g. min or max), but formulas aren't equipped to handle nulls
            name="ifNull",
            args=[
                ast.Call(
                    name="quantile",
                    params=[ast.Constant(value=percentile)],
                    args=[ast.Call(name="toFloat", args=[field_expr])],
                ),
                ast.Constant(value=0),
            ],
        )

    def _interval_placeholders(self):
        if self.series.math == "weekly_active":
            return {
                "exclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=6)]),
                "inclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=7)]),
            }
        elif self.series.math == "monthly_active":
            return {
                "exclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=29)]),
                "inclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=30)]),
            }

        return {
            "exclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=0)]),
            "inclusive_lookback": ast.Call(name="toIntervalDay", args=[ast.Constant(value=0)]),
        }

    @property
    def _interval_function_name(self) -> str:
        return f"toStartOf{self.query_date_range.interval_name.title()}"

    def _actors_parent_select_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        if self.is_count_per_actor_variant():
            query = parse_select(
                "SELECT total FROM {inner_query}",
                placeholders={"inner_query": create_placeholder("inner_query")},
            )
            assert isinstance(query, ast.SelectQuery)

            if not self.is_total_value:
                query.select.append(ast.Field(chain=["day_start"]))

            return query

        day_start = ast.Alias(
            alias="day_start",
            expr=ast.Call(name=self._interval_function_name, args=[ast.Field(chain=["timestamp"])]),
        )

        query = cast(
            ast.SelectQuery,
            parse_select(
                """
                SELECT counts AS total
                FROM {inner_query}
                WHERE timestamp >= {date_from_start_of_interval} AND timestamp <= {date_to}
            """,
                placeholders={
                    **self.query_date_range.to_placeholders(),
                    "inner_query": create_placeholder("inner_query"),
                },
            ),
        )

        if self.is_total_value:
            query.select = [
                ast.Alias(
                    alias="total", expr=ast.Call(name="count", distinct=True, args=[ast.Field(chain=["actor_id"])])
                )
            ]
        else:
            query.select.append(day_start)

        return query

    def _actors_inner_select_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        if self.is_count_per_actor_variant():
            math_func: ast.Expr
            if self.series.math == "avg_count_per_actor":
                math_func = self._math_func("avg", ["total"])
            elif self.series.math == "min_count_per_actor":
                math_func = self._math_func("min", ["total"])
            elif self.series.math == "max_count_per_actor":
                math_func = self._math_func("max", ["total"])
            elif self.series.math == "median_count_per_actor":
                math_func = self._math_quantile(0.5, ["total"])
            elif self.series.math == "p75_count_per_actor":
                math_func = self._math_quantile(0.75, ["total"])
            elif self.series.math == "p90_count_per_actor":
                math_func = self._math_quantile(0.9, ["total"])
            elif self.series.math == "p95_count_per_actor":
                math_func = self._math_quantile(0.95, ["total"])
            elif self.series.math == "p99_count_per_actor":
                math_func = self._math_quantile(0.99, ["total"])
            elif self.series.math == CountPerActorMathType.CUSTOM_PERCENTILE_COUNT_PER_ACTOR:
                math_func = self._math_quantile(self._custom_percentile(), ["total"])
            elif self.series.math == CountPerActorMathType.TRIMMED_MEAN_COUNT_PER_ACTOR:
                math_func = self._math_trimmed_mean(["total"])
            else:
                raise NotImplementedError()

            total_alias = ast.Alias(alias="total", expr=math_func)

            query = parse_select(
                """
                    SELECT
                        {total_alias}
                    FROM {inner_query}
                """,
                placeholders={
                    "inner_query": create_placeholder("events_query"),
                    "total_alias": total_alias,
                },
            )
            assert isinstance(query, ast.SelectQuery)

            if not self.is_total_value:
                query.select.append(ast.Field(chain=["day_start"]))
                query.group_by = [ast.Field(chain=["day_start"])]

            return query

        # For a given label, WAU is calculated as the 7 days leading up to the time on that label, non inclusive of that label.
        # For example, hourly WAU for 2024/03/10 06:00:00 shows events with 2024/03/03 06:00:00 <= timestamp < 2024/03/10 06:00:00
        # MAU is the same but for 30 days
        query = parse_select(
            """
                SELECT
                    d.timestamp,
                    COUNT(DISTINCT actor_id) AS counts
                FROM {cross_join_select_query} e
                CROSS JOIN (
                    SELECT
                        {date_to_start_of_interval} - {number_interval_period} AS timestamp
                    FROM
                        numbers(dateDiff({interval}, {date_from_start_of_interval} - {inclusive_lookback}, {date_to}))
                ) d
                WHERE
                    e.timestamp <= d.timestamp AND
                    e.timestamp > d.timestamp - {inclusive_lookback}
                GROUP BY d.timestamp
                ORDER BY d.timestamp
            """,
            placeholders={
                **self.query_date_range.to_placeholders(),
                **self._interval_placeholders(),
                "cross_join_select_query": create_placeholder("events_query"),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        assert isinstance(query.group_by, list)

        if self.is_total_value:
            query.select = [ast.Field(chain=["d", "timestamp"]), ast.Field(chain=["actor_id"])]
            query.group_by.append(ast.Field(chain=["actor_id"]))

        return query

    def _actors_events_query(
        self, events_where_clause: ast.Expr, sample_value: ast.RatioExpr
    ) -> ast.SelectQuery | ast.SelectSetQuery:
        date_from_with_lookback = "{date_from} - {inclusive_lookback}"
        if self.chart_display_type in NON_TIME_SERIES_DISPLAY_TYPES and self.series.math in (
            BaseMathType.WEEKLY_ACTIVE,
            BaseMathType.MONTHLY_ACTIVE,
        ):
            # TRICKY: On total value (non-time-series) insights, WAU/MAU math is simply meaningless.
            # There's no intuitive way to define the semantics of such a combination, so what we do is just turn it
            # into a count of unique users between `date_to - INTERVAL (7|30) DAY` and `date_to`.
            # This way we at least ensure the date range is the probably expected 7 or 30 days.
            date_from_with_lookback = "{date_to} - {inclusive_lookback}"

        date_filters = [
            parse_expr(
                f"timestamp >= {date_from_with_lookback}",
                placeholders={
                    **self.query_date_range.to_placeholders(),
                    **self._interval_placeholders(),
                },
            ),
            parse_expr(
                "timestamp <= {date_to}",
                placeholders={
                    **self.query_date_range.to_placeholders(),
                    **self._interval_placeholders(),
                },
            ),
        ]

        where_clause_combined = ast.And(exprs=[events_where_clause, *date_filters])

        if self.is_count_per_actor_variant():
            day_start = ast.Alias(
                alias="day_start",
                expr=ast.Call(
                    name=self._interval_function_name,
                    args=[ast.Field(chain=["timestamp"])],
                ),
            )

            query = parse_select(
                (
                    """
                    SELECT
                        count() AS total
                    FROM {table} AS e
                    WHERE {events_where_clause}
                    GROUP BY {person_field}
                """
                    if isinstance(self.series, DataWarehouseNode)
                    else """
                    SELECT
                        count() AS total
                    FROM events AS e
                    SAMPLE {sample}
                    WHERE {events_where_clause}
                    GROUP BY {person_field}
                """
                ),
                placeholders={
                    "table": self._table_expr,
                    "events_where_clause": where_clause_combined,
                    "sample": sample_value,
                    "person_field": self.person_field,
                },
            )
            assert isinstance(query, ast.SelectQuery)
            assert isinstance(query.group_by, list)

            if not self.is_total_value:
                query.select.append(day_start)
                query.group_by.append(ast.Field(chain=["day_start"]))

            return query

        if self.query_date_range.interval_name == "hour":
            timestamp_expr = "toStartOfHour(timestamp) AS timestamp"
        elif self.query_date_range.interval_name == "minute":
            timestamp_expr = "toStartOfMinute(timestamp) AS timestamp"
        else:
            timestamp_expr = "toStartOfDay(timestamp) AS timestamp"

        return parse_select(
            f"""
                SELECT
                    {timestamp_expr},
                    {{person_field}} AS actor_id
                FROM
                    events e
                SAMPLE {{sample}}
                WHERE {{events_where_clause}}
                GROUP BY
                    timestamp,
                    actor_id
            """,
            placeholders={
                "events_where_clause": where_clause_combined,
                "sample": sample_value,
                "person_field": self.person_field,
            },
        )

    def get_actors_query_orchestrator(self, events_where_clause: ast.Expr, sample_value: ast.RatioExpr):
        events_query = cast(ast.SelectQuery, self._actors_events_query(events_where_clause, sample_value))
        inner_select = cast(ast.SelectQuery, self._actors_inner_select_query())
        parent_select = cast(ast.SelectQuery, self._actors_parent_select_query())

        class QueryOrchestrator:
            events_query_builder: QueryAlternator
            inner_select_query_builder: QueryAlternator
            parent_select_query_builder: QueryAlternator

            def __init__(self):
                self.events_query_builder = QueryAlternator(events_query)
                self.inner_select_query_builder = QueryAlternator(inner_select)
                self.parent_select_query_builder = QueryAlternator(parent_select)

            def build(self):
                events_query = self.events_query_builder.build()
                inner_query = replace_placeholders(
                    self.inner_select_query_builder.build(), {"events_query": events_query}
                )
                return replace_placeholders(self.parent_select_query_builder.build(), {"inner_query": inner_query})

        return QueryOrchestrator()

    def _first_time_parent_query(self):
        aggregation_type = self.select_aggregation()
        query = ast.SelectQuery(
            select=[
                ast.Alias(expr=aggregation_type, alias="total"),
            ],
            select_from=ast.JoinExpr(table=create_placeholder("events_query")),
        )
        query.group_by = []

        if not self.is_total_value:
            query.select.append(
                ast.Alias(
                    expr=ast.Call(
                        name=self._interval_function_name,
                        args=[ast.Field(chain=["min_timestamp"])],
                    ),
                    alias="day_start",
                )
            )
            query.group_by.append(ast.Field(chain=["day_start"]))

        return query

    def get_first_time_math_query_orchestrator(
        self,
        events_where_clause: ast.Expr,
        sample_value: ast.RatioExpr,
        event_name_filter: ast.Expr | None = None,
    ):
        date_placeholders = self.query_date_range.to_placeholders()
        date_from = parse_expr(
            "timestamp >= {date_from_with_adjusted_start_of_interval}",
            placeholders=date_placeholders,
        )
        date_to = parse_expr(
            "timestamp <= {date_to}",
            placeholders=date_placeholders,
        )

        events_query = ast.SelectQuery(select=[])
        parent_select = self._first_time_parent_query()
        is_first_matching_event = self.is_first_matching_event()
        math_group_type_index = self.first_time_math_group_type_index()

        class QueryOrchestrator:
            events_query_builder: FirstTimeForUserEventsQueryAlternator
            parent_query_builder: QueryAlternator

            def __init__(self):
                self.events_query_builder = FirstTimeForUserEventsQueryAlternator(
                    events_query,
                    date_from,
                    date_to,
                    filters=events_where_clause,
                    event_or_action_filter=event_name_filter,
                    ratio=sample_value,
                    is_first_matching_event=is_first_matching_event,
                    math_group_type_index=math_group_type_index,
                )
                self.parent_query_builder = QueryAlternator(parent_select)

            def build(self):
                events_query = self.events_query_builder.build()
                return replace_placeholders(self.parent_query_builder.build(), {"events_query": events_query})

        return QueryOrchestrator()
