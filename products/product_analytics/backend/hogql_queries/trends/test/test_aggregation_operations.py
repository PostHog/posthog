from datetime import datetime
from typing import Literal, Union

import pytest

from posthog.schema import (
    BaseMathType,
    ChartDisplayType,
    CountPerActorMathType,
    DataWarehouseNode,
    EventsNode,
    GroupMathType,
    MathGroupTypeIndex,
    PropertyMathType,
)

from posthog.hogql import ast

from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.team.team import Team

from products.product_analytics.backend.hogql_queries.trends.aggregation_operations import (
    AggregationOperations,
    TrimmedMeanTrims,
)


@pytest.mark.parametrize(
    "math,math_property",
    [
        [BaseMathType.TOTAL, None],
        [BaseMathType.DAU, None],
        [BaseMathType.WEEKLY_ACTIVE, None],
        [BaseMathType.MONTHLY_ACTIVE, None],
        [BaseMathType.UNIQUE_SESSION, None],
        [BaseMathType.FIRST_TIME_FOR_USER, None],
        [PropertyMathType.AVG, "$browser"],
        [PropertyMathType.SUM, "$browser"],
        [PropertyMathType.MIN, "$browser"],
        [PropertyMathType.MAX, "$browser"],
        [PropertyMathType.MEDIAN, "$browser"],
        [PropertyMathType.P75, "$browser"],
        [PropertyMathType.P90, "$browser"],
        [PropertyMathType.P95, "$browser"],
        [PropertyMathType.P99, "$browser"],
        [CountPerActorMathType.AVG_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.MIN_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.MAX_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.MEDIAN_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.P75_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.P90_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.P95_COUNT_PER_ACTOR, None],
        [CountPerActorMathType.P99_COUNT_PER_ACTOR, None],
        ["hogql", None],
    ],
)
@pytest.mark.django_db
def test_all_cases_return(
    math: Union[
        BaseMathType,
        PropertyMathType,
        CountPerActorMathType,
        Literal["unique_group"],
        Literal["hogql"],
    ],
    math_property: str,
):
    team = Team()
    series = EventsNode(event="$pageview", math=math, math_property=math_property)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    res = agg_ops.select_aggregation()
    assert isinstance(res, ast.Expr)


@pytest.mark.parametrize(
    "math,result",
    [
        [BaseMathType.TOTAL, False],
        [BaseMathType.DAU, False],
        [BaseMathType.WEEKLY_ACTIVE, True],
        [BaseMathType.MONTHLY_ACTIVE, True],
        [BaseMathType.UNIQUE_SESSION, False],
        [BaseMathType.FIRST_TIME_FOR_USER, True],
        [BaseMathType.FIRST_MATCHING_EVENT_FOR_USER, True],
        [GroupMathType.UNIQUE_GROUP, False],
        [GroupMathType.FIRST_TIME_FOR_GROUP, True],
        [GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP, True],
        [PropertyMathType.AVG, False],
        [PropertyMathType.SUM, False],
        [PropertyMathType.MIN, False],
        [PropertyMathType.MAX, False],
        [PropertyMathType.MEDIAN, False],
        [PropertyMathType.P75, False],
        [PropertyMathType.P90, False],
        [PropertyMathType.P95, False],
        [PropertyMathType.P99, False],
        [CountPerActorMathType.AVG_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.MIN_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.MAX_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.MEDIAN_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.P75_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.P90_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.P95_COUNT_PER_ACTOR, True],
        [CountPerActorMathType.P99_COUNT_PER_ACTOR, True],
        [PropertyMathType.CUSTOM_PERCENTILE, False],
        [CountPerActorMathType.CUSTOM_PERCENTILE_COUNT_PER_ACTOR, True],
        [PropertyMathType.TRIMMED_MEAN, False],
        [CountPerActorMathType.TRIMMED_MEAN_COUNT_PER_ACTOR, True],
        ["hogql", False],
    ],
)
def test_requiring_query_orchestration(
    math: Union[
        BaseMathType,
        PropertyMathType,
        CountPerActorMathType,
        GroupMathType,
        Literal["hogql"],
    ],
    result: bool,
):
    team = Team()
    series = EventsNode(event="$pageview", math=math)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    res = agg_ops.requires_query_orchestration()
    assert res == result


@pytest.mark.parametrize(
    "math_percentile,expected_level",
    [
        [80, 0.8],
        [99.9, 0.999],
        [0, 0.0],
        [100, 1.0],
    ],
)
def test_custom_percentile_uses_math_percentile(math_percentile: float, expected_level: float):
    team = Team()
    series = EventsNode(
        event="$pageview",
        math=PropertyMathType.CUSTOM_PERCENTILE,
        math_property="$browser",
        math_percentile=math_percentile,
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    res = agg_ops.select_aggregation()

    assert isinstance(res, ast.Call)
    quantile_call = res.args[0]
    assert isinstance(quantile_call, ast.Call)
    assert quantile_call.name == "quantile"
    assert quantile_call.params is not None
    level = quantile_call.params[0]
    assert isinstance(level, ast.Constant)
    assert level.value == pytest.approx(expected_level)


@pytest.mark.parametrize("math_percentile", [None, -1, 100.5])
def test_custom_percentile_rejects_missing_or_out_of_range_percentile(math_percentile: float | None):
    team = Team()
    series = EventsNode(
        event="$pageview",
        math=PropertyMathType.CUSTOM_PERCENTILE,
        math_property="$browser",
        math_percentile=math_percentile,
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)

    with pytest.raises(ValueError, match="math_percentile between 0 and 100"):
        agg_ops.select_aggregation()


@pytest.mark.parametrize(
    "lower,upper,expected_lower_trim,expected_upper_trim",
    [
        [5, 95, 5000, 5000],
        [10, 90, 10000, 10000],
        [0, 100, 0, 0],
        [25, 99, 25000, 1000],
        [2.5, 97.5, 2500, 2500],
        [29, 71, 29000, 29000],
    ],
)
def test_trimmed_mean_trims_from_percentile_range(
    lower: float, upper: float, expected_lower_trim: int, expected_upper_trim: int
):
    team = Team()
    series = EventsNode(
        event="$pageview",
        math=PropertyMathType.TRIMMED_MEAN,
        math_property="$browser",
        math_trim_lower_percentile=lower,
        math_trim_upper_percentile=upper,
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)

    assert agg_ops._trimmed_mean_trims() == TrimmedMeanTrims(lower=expected_lower_trim, upper=expected_upper_trim)
    assert isinstance(agg_ops.select_aggregation(), ast.Call)


@pytest.mark.parametrize(
    "lower,upper",
    [
        [None, 95],
        [5, None],
        [95, 5],
        [50, 50],
        [-1, 95],
        [5, 101],
        [49.9999, 50.0001],
    ],
)
def test_trimmed_mean_rejects_invalid_percentile_range(lower: float | None, upper: float | None):
    team = Team()
    series = EventsNode(
        event="$pageview",
        math=PropertyMathType.TRIMMED_MEAN,
        math_property="$browser",
        math_trim_lower_percentile=lower,
        math_trim_upper_percentile=upper,
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)

    with pytest.raises(ValueError, match="math_trim_lower_percentile and math_trim_upper_percentile"):
        agg_ops.select_aggregation()


@pytest.mark.parametrize(
    "math_hogql",
    [
        "avg((properties.duration_seconds)/60) as avg_duration_mins",
        "avg((properties.duration_seconds)/60) AS avg_duration_mins",
        "sum(properties.amount) as total_amount",
    ],
)
@pytest.mark.django_db
def test_hogql_math_strips_outer_user_alias(math_hogql: str):
    """The user's outer alias on a `math=hogql` expression is shadowed by the downstream
    `AS total` wrap. Leaving it in place causes ClickHouse's new analyzer to reject the
    query with MULTIPLE_EXPRESSIONS_FOR_ALIAS (code 179) because `ORDER BY total` expands
    into a copy of the SELECT expression with the inner alias stripped, producing two
    AST-different `AS total` projections.
    """
    team = Team()
    series = EventsNode(event="$pageview", math="hogql", math_hogql=math_hogql)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    result = agg_ops.select_aggregation()

    assert isinstance(result, ast.Call)
    assert result.name == "ifNull"
    to_float = result.args[0]
    assert isinstance(to_float, ast.Call)
    assert to_float.name == "toFloat"
    # The expression inside toFloat must NOT be an Alias; the user's `as foo` is stripped.
    assert not isinstance(to_float.args[0], ast.Alias)


@pytest.mark.django_db
def test_math_multiplier_with_sum():
    team = Team()
    series = EventsNode(event="$pageview", math=PropertyMathType.SUM, math_property="$cost", math_multiplier=0.001)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    result = agg_ops.select_aggregation()

    assert isinstance(result, ast.Call)
    assert result.name == "ifNull"
    assert len(result.args) == 2

    sum_call = result.args[0]
    assert isinstance(sum_call, ast.Call)
    assert sum_call.name == "sum"
    assert len(sum_call.args) == 1

    mult_call = sum_call.args[0]
    assert isinstance(mult_call, ast.Call)
    assert mult_call.name == "toFloat"
    assert len(mult_call.args) == 1

    actual_mult = mult_call.args[0]
    assert isinstance(actual_mult, ast.ArithmeticOperation)
    assert actual_mult.op == ast.ArithmeticOperationOp.Mult

    field_arg = actual_mult.left
    multiplier_arg = actual_mult.right
    assert isinstance(field_arg, ast.Field)
    assert field_arg.chain == ["properties", "$cost"]
    assert isinstance(multiplier_arg, ast.Constant)
    assert multiplier_arg.value == 0.001


@pytest.mark.django_db
def test_math_multiplier_with_datawarehouse_node():
    team = Team()
    series = DataWarehouseNode(
        id="test_table",
        name="test_table",
        table_name="test_table",
        timestamp_field="timestamp",
        distinct_id_field="distinct_id",
        id_field="id",
        math=PropertyMathType.SUM,
        math_property="cost_micros",
        math_multiplier=1 / 1000000,
        math_property_revenue_currency={"static": "USD"},
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    result = agg_ops.select_aggregation()

    assert isinstance(result, ast.Call)
    assert result.name == "ifNull"
    assert len(result.args) == 2

    sum_call = result.args[0]
    assert isinstance(sum_call, ast.Call)
    assert sum_call.name == "sum"
    assert len(sum_call.args) == 1

    convert_call = sum_call.args[0]
    assert isinstance(convert_call, ast.Call)
    assert convert_call.name == "convertCurrency"
    assert len(convert_call.args) == 4

    mult_expr = convert_call.args[2]
    assert isinstance(mult_expr, ast.ArithmeticOperation)
    assert mult_expr.op == ast.ArithmeticOperationOp.Mult

    field_arg = mult_expr.left
    multiplier_arg = mult_expr.right
    assert isinstance(field_arg, ast.Field)
    assert field_arg.chain == ["cost_micros"]
    assert isinstance(multiplier_arg, ast.Constant)
    assert multiplier_arg.value == 1 / 1000000


@pytest.mark.parametrize(
    "math,math_property,math_group_type_index,expected_actor_field",
    [
        # Person-based math types
        [BaseMathType.TOTAL, None, None, "sql(e.person_id)"],
        [BaseMathType.DAU, None, None, "sql(e.person_id)"],
        [BaseMathType.WEEKLY_ACTIVE, None, None, "sql(e.person_id)"],
        [BaseMathType.MONTHLY_ACTIVE, None, None, "sql(e.person_id)"],
        [BaseMathType.UNIQUE_SESSION, None, None, "sql(e.person_id)"],
        [PropertyMathType.AVG, "$browser", None, "sql(e.person_id)"],
        [PropertyMathType.SUM, "$browser", None, "sql(e.person_id)"],
        [CountPerActorMathType.AVG_COUNT_PER_ACTOR, None, None, "sql(e.person_id)"],
        # Group-based math types
        [BaseMathType.WEEKLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_0, "sql(e.$group_0)"],
        [BaseMathType.WEEKLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_1, "sql(e.$group_1)"],
        [BaseMathType.WEEKLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_2, "sql(e.$group_2)"],
        [BaseMathType.MONTHLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_0, "sql(e.$group_0)"],
        [BaseMathType.MONTHLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_1, "sql(e.$group_1)"],
        [BaseMathType.MONTHLY_ACTIVE, None, MathGroupTypeIndex.NUMBER_2, "sql(e.$group_2)"],
        ["unique_group", None, MathGroupTypeIndex.NUMBER_0, "sql(e.$group_0)"],
        ["unique_group", None, MathGroupTypeIndex.NUMBER_1, "sql(e.$group_1)"],
        ["unique_group", None, MathGroupTypeIndex.NUMBER_2, "sql(e.$group_2)"],
        # Property math with group index should use person_id
        [PropertyMathType.AVG, "$browser", MathGroupTypeIndex.NUMBER_0, "sql(e.person_id)"],
        [PropertyMathType.SUM, "$browser", MathGroupTypeIndex.NUMBER_1, "sql(e.person_id)"],
        [CountPerActorMathType.AVG_COUNT_PER_ACTOR, None, MathGroupTypeIndex.NUMBER_2, "sql(e.person_id)"],
    ],
)
def test_actor_id_returns_correct_field(
    math: Union[BaseMathType, PropertyMathType, CountPerActorMathType, Literal["unique_group"]],
    math_property: str,
    math_group_type_index: MathGroupTypeIndex,
    expected_actor_field: str,
):
    team = Team()
    series = EventsNode(
        event="$pageview", math=math, math_property=math_property, math_group_type_index=math_group_type_index
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    result = agg_ops.actor_id()
    assert str(result) == expected_actor_field


@pytest.mark.parametrize(
    "math,is_histogram_breakdown,should_raise",
    [
        [PropertyMathType.MEDIAN, True, True],
        [PropertyMathType.P75, True, True],
        [PropertyMathType.P90, True, True],
        [PropertyMathType.P95, True, True],
        [PropertyMathType.P99, True, True],
        [PropertyMathType.CUSTOM_PERCENTILE, True, True],
        [PropertyMathType.TRIMMED_MEAN, True, True],
        [PropertyMathType.SUM, True, False],
        [PropertyMathType.AVG, True, False],
        [PropertyMathType.MIN, True, False],
        [PropertyMathType.MAX, True, False],
        [BaseMathType.TOTAL, True, False],
    ],
)
def test_get_outer_aggregation_histogram_validation(
    math: Union[BaseMathType, PropertyMathType],
    is_histogram_breakdown: bool,
    should_raise: bool,
):
    team = Team()
    series = EventsNode(event="$pageview", math=math)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    field = ast.Field(chain=["total"])

    if should_raise:
        with pytest.raises(ValueError) as exc_info:
            agg_ops.get_outer_aggregation(field, is_histogram_breakdown=is_histogram_breakdown)
        assert "is not supported with histogram breakdowns" in str(exc_info.value)
    else:
        result = agg_ops.get_outer_aggregation(field, is_histogram_breakdown=is_histogram_breakdown)
        assert isinstance(result, ast.Call)


@pytest.mark.parametrize(
    "math,expected_agg_name",
    [
        [PropertyMathType.MAX, "max"],
        [PropertyMathType.MIN, "min"],
        [PropertyMathType.AVG, "avg"],
        [PropertyMathType.SUM, "sum"],
        [BaseMathType.TOTAL, "sum"],
    ],
)
def test_get_outer_aggregation(
    math: Union[BaseMathType, PropertyMathType],
    expected_agg_name: str,
):
    team = Team()
    series = EventsNode(event="$pageview", math=math)
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)
    field = ast.Field(chain=["total"])
    result = agg_ops.get_outer_aggregation(field)

    assert isinstance(result, ast.Call)
    assert result.name == expected_agg_name
    assert result.args == [field]


@pytest.mark.parametrize(
    "math,math_group_type_index,expected_group_field",
    [
        [BaseMathType.WEEKLY_ACTIVE, MathGroupTypeIndex.NUMBER_0, "sql(e.$group_0)"],
        [BaseMathType.MONTHLY_ACTIVE, MathGroupTypeIndex.NUMBER_1, "sql(e.$group_1)"],
    ],
)
@pytest.mark.django_db
def test_active_groups_query_orchestration(math, math_group_type_index, expected_group_field):
    team = Team()
    series = EventsNode(
        event="$pageview",
        math=math,
        math_group_type_index=math_group_type_index,
    )
    query_date_range = QueryDateRange(date_range=None, interval=None, now=datetime.now(), team=team)

    agg_ops = AggregationOperations(team, series, ChartDisplayType.ACTIONS_LINE_GRAPH, query_date_range, False)

    assert agg_ops.requires_query_orchestration() is True
    assert str(agg_ops.actor_id()) == expected_group_field, "Should use group field as actor id"
    result = agg_ops.select_aggregation()
    assert isinstance(result, ast.Placeholder)
