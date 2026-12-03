from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    BaseMathType,
    Breakdown,
    BreakdownFilter,
    BreakdownType,
    CompareFilter,
    CountPerActorMathType,
    DataWarehouseNode,
    DateRange,
    EventsNode,
    HogQLQueryModifiers,
    MultipleBreakdownType,
    PropertyMathType,
    TrendsFilter,
    TrendsQuery,
)

from posthog.hogql_queries.validation.validation import QueryValidationContext

from products.product_analytics.backend.hogql_queries.trends.trend_validation_rules import (
    DisallowDaysOfWeekWithSmoothing,
    DisallowUnsupportedPropertyMathForHistogramBreakdown,
    ValidateDataWarehouseBreakdown,
)
from products.product_analytics.backend.hogql_queries.trends.trends_query_runner import TrendsQueryRunner


class TestValidateDataWarehouseBreakdown(BaseTest):
    def _context(self, query: TrendsQuery) -> QueryValidationContext[TrendsQuery]:
        runner = MagicMock(query=query, team=self.team, user=None)
        return QueryValidationContext(query=query, team=self.team, user=None, runner=runner)

    def _data_warehouse_series(self) -> list[DataWarehouseNode]:
        return [
            DataWarehouseNode(
                id="messages",
                table_name="messages",
                timestamp_field="sent_at",
                id_field="message_id",
                distinct_id_field="person_id",
            )
        ]

    def test_allows_queries_without_data_warehouse_series(self) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            breakdownFilter=BreakdownFilter(breakdown="$browser"),
        )

        ValidateDataWarehouseBreakdown().validate(self._context(query))

    def test_allows_data_warehouse_series_without_breakdown(self) -> None:
        query = TrendsQuery(series=self._data_warehouse_series())

        ValidateDataWarehouseBreakdown().validate(self._context(query))

    @parameterized.expand(
        [
            (
                "data_warehouse_type",
                BreakdownFilter(breakdown="plan", breakdown_type=BreakdownType.DATA_WAREHOUSE),
            ),
            (
                "hogql_type",
                BreakdownFilter(breakdown="status", breakdown_type=BreakdownType.HOGQL),
            ),
        ]
    )
    def test_allows_supported_single_breakdowns(self, _name: str, breakdown_filter: BreakdownFilter) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=breakdown_filter,
        )

        ValidateDataWarehouseBreakdown().validate(self._context(query))

    @parameterized.expand(
        [
            (
                "default_event_breakdown",
                BreakdownFilter(breakdown="$browser"),
            ),
            (
                "explicit_event_breakdown",
                BreakdownFilter(breakdown="$browser", breakdown_type=BreakdownType.EVENT),
            ),
            (
                "person_breakdown",
                BreakdownFilter(breakdown="$geoip_country_code", breakdown_type=BreakdownType.PERSON),
            ),
        ]
    )
    def test_disallows_unsupported_single_breakdowns(self, _name: str, breakdown_filter: BreakdownFilter) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=breakdown_filter,
        )

        with self.assertRaises(ValidationError) as context:
            ValidateDataWarehouseBreakdown().validate(self._context(query))

        self.assertIn(
            "Event based breakdowns are not supported for trends insights with a data warehouse series.",
            str(context.exception),
        )
        self.assertEqual(
            context.exception.get_codes(),
            ["data_warehouse_series_unsupported_breakdown"],
        )

    @parameterized.expand(
        [
            (
                "two_hogql_breakdowns",
                [
                    Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="plan", type=MultipleBreakdownType.HOGQL),
                ],
            ),
            (
                "hogql_and_data_warehouse",
                [
                    Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE),
                ],
            ),
            (
                "two_data_warehouse_breakdowns",
                [
                    Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE),
                    Breakdown(property="region", type=MultipleBreakdownType.DATA_WAREHOUSE),
                ],
            ),
            (
                "three_supported_breakdowns",
                [
                    Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE),
                    Breakdown(property="region", type=MultipleBreakdownType.HOGQL),
                ],
            ),
        ]
    )
    def test_allows_multi_breakdowns_with_supported_types(self, _name: str, breakdowns: list[Breakdown]) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=BreakdownFilter(breakdowns=breakdowns),
        )

        ValidateDataWarehouseBreakdown().validate(self._context(query))

    @parameterized.expand(
        [
            (
                "event_and_person",
                [
                    Breakdown(property="$browser", type=MultipleBreakdownType.EVENT),
                    Breakdown(property="$geoip_country_code", type=MultipleBreakdownType.PERSON),
                ],
            ),
            (
                "hogql_and_event",
                [
                    Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="$browser", type=MultipleBreakdownType.EVENT),
                ],
            ),
            (
                "data_warehouse_and_person",
                [
                    Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE),
                    Breakdown(property="$geoip_country_code", type=MultipleBreakdownType.PERSON),
                ],
            ),
            (
                "hogql_and_data_warehouse_person_property",
                [
                    Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE_PERSON_PROPERTY),
                ],
            ),
        ]
    )
    def test_disallows_multi_breakdowns_with_any_unsupported_type(
        self, _name: str, breakdowns: list[Breakdown]
    ) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=BreakdownFilter(breakdowns=breakdowns),
        )

        with self.assertRaises(ValidationError) as context:
            ValidateDataWarehouseBreakdown().validate(self._context(query))

        self.assertIn(
            "Event based breakdowns are not supported for trends insights with a data warehouse series.",
            str(context.exception),
        )
        self.assertEqual(
            context.exception.get_codes(),
            ["data_warehouse_series_unsupported_breakdown"],
        )

    @parameterized.expand(
        [
            (
                "data_warehouse_type",
                Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE),
            ),
            (
                "hogql_type",
                Breakdown(property="status", type=MultipleBreakdownType.HOGQL),
            ),
        ]
    )
    def test_allows_supported_single_item_multi_breakdown(self, _name: str, breakdown: Breakdown) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=BreakdownFilter(breakdowns=[breakdown]),
        )

        ValidateDataWarehouseBreakdown().validate(self._context(query))

    @parameterized.expand(
        [
            (
                "default_event_type",
                Breakdown(property="$browser"),
            ),
            (
                "explicit_event_type",
                Breakdown(property="$browser", type=MultipleBreakdownType.EVENT),
            ),
            (
                "person_type",
                Breakdown(property="$geoip_country_code", type=MultipleBreakdownType.PERSON),
            ),
            (
                "data_warehouse_person_property_type",
                Breakdown(property="plan", type=MultipleBreakdownType.DATA_WAREHOUSE_PERSON_PROPERTY),
            ),
        ]
    )
    def test_disallows_unsupported_single_item_multi_breakdown(self, _name: str, breakdown: Breakdown) -> None:
        query = TrendsQuery(
            series=self._data_warehouse_series(),
            breakdownFilter=BreakdownFilter(breakdowns=[breakdown]),
        )

        with self.assertRaises(ValidationError) as context:
            ValidateDataWarehouseBreakdown().validate(self._context(query))

        self.assertIn(
            "Event based breakdowns are not supported for trends insights with a data warehouse series.",
            str(context.exception),
        )
        self.assertEqual(
            context.exception.get_codes(),
            ["data_warehouse_series_unsupported_breakdown"],
        )


class TestDisallowUnsupportedPropertyMathForHistogramBreakdown(BaseTest):
    def _context(self, query: TrendsQuery) -> QueryValidationContext[TrendsQuery]:
        runner = MagicMock(query=query, team=self.team, user=None)
        return QueryValidationContext(query=query, team=self.team, user=None, runner=runner)

    @parameterized.expand(
        [
            ("no_breakdown", PropertyMathType.MEDIAN, None),
            ("breakdown_without_bins", PropertyMathType.MEDIAN, BreakdownFilter(breakdown="prop")),
            (
                "supported_math_with_bins",
                PropertyMathType.AVG,
                BreakdownFilter(breakdown="prop", breakdown_histogram_bin_count=10),
            ),
            (
                "multi_breakdown_without_bins",
                PropertyMathType.P90,
                BreakdownFilter(breakdowns=[Breakdown(property="prop")]),
            ),
        ]
    )
    def test_allows_supported_combinations(
        self, _name: str, math: PropertyMathType, breakdown_filter: BreakdownFilter | None
    ) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview", math=math, math_property="prop")],
            breakdownFilter=breakdown_filter,
        )

        DisallowUnsupportedPropertyMathForHistogramBreakdown().validate(self._context(query))

    @parameterized.expand(
        [
            (
                "single_breakdown",
                PropertyMathType.MEDIAN,
                BreakdownFilter(breakdown="prop", breakdown_histogram_bin_count=10),
            ),
            (
                "multi_breakdown",
                PropertyMathType.P90,
                BreakdownFilter(breakdowns=[Breakdown(property="prop", histogram_bin_count=10)]),
            ),
        ]
    )
    def test_disallows_unsupported_math_with_histogram_breakdown(
        self, _name: str, math: PropertyMathType, breakdown_filter: BreakdownFilter
    ) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview", math=math, math_property="prop")],
            breakdownFilter=breakdown_filter,
        )

        with self.assertRaises(ValidationError) as context:
            DisallowUnsupportedPropertyMathForHistogramBreakdown().validate(self._context(query))

        self.assertEqual(
            context.exception.get_codes(),
            ["property_math_unsupported_with_histogram_breakdown"],
        )

    def test_error_message_names_the_unsupported_math_types(self) -> None:
        query = TrendsQuery(
            series=[
                EventsNode(event="$pageview", math=PropertyMathType.MEDIAN, math_property="prop"),
                EventsNode(event="$pageview", math=PropertyMathType.SUM, math_property="prop"),
            ],
            breakdownFilter=BreakdownFilter(breakdown="prop", breakdown_histogram_bin_count=10),
        )

        with self.assertRaises(ValidationError) as context:
            DisallowUnsupportedPropertyMathForHistogramBreakdown().validate(self._context(query))

        self.assertIn("Median is not supported", str(context.exception))


class TestDisallowDaysOfWeekWithSmoothing(BaseTest):
    def _context(self, query: TrendsQuery) -> QueryValidationContext[TrendsQuery]:
        runner = MagicMock(query=query, team=self.team, user=None)
        return QueryValidationContext(query=query, team=self.team, user=None, runner=runner)

    @parameterized.expand(
        [
            ("smoothing_without_days_restriction", TrendsFilter(smoothingIntervals=7), None),
            ("days_restriction_without_smoothing", None, [1, 2]),
            ("smoothing_with_full_week", TrendsFilter(smoothingIntervals=7), [1, 2, 3, 4, 5, 6, 7]),
            ("smoothing_interval_of_one", TrendsFilter(smoothingIntervals=1), [1, 2]),
        ]
    )
    def test_allows(self, _name: str, trends_filter: TrendsFilter | None, days_of_week: list[int] | None) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=trends_filter,
            dateRange=DateRange(daysOfWeek=days_of_week),
        )

        DisallowDaysOfWeekWithSmoothing().validate(self._context(query))

    def test_disallows_smoothing_with_days_restriction(self) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=TrendsFilter(smoothingIntervals=7),
            dateRange=DateRange(daysOfWeek=[1, 2, 3, 4, 5]),
        )

        with self.assertRaises(ValidationError) as context:
            DisallowDaysOfWeekWithSmoothing().validate(self._context(query))

        self.assertEqual(context.exception.get_codes(), ["days_of_week_unsupported_with_smoothing"])


class TestRequirePropertyForPropertyMath(BaseTest):
    @parameterized.expand(
        [
            ("property_math_with_property", PropertyMathType.SUM, "price"),
            ("property_math_without_property", PropertyMathType.AVG, None),
            ("count_math_with_empty_property", BaseMathType.TOTAL, ""),
        ]
    )
    def test_allows(self, _name: str, math: PropertyMathType | BaseMathType, math_property: str | None) -> None:
        query = TrendsQuery(series=[EventsNode(event="$pageview", math=math, math_property=math_property)])

        TrendsQueryRunner(query=query, team=self.team).validate()

    @parameterized.expand([(math.value, math) for math in (PropertyMathType.AVG, PropertyMathType.P99)])
    def test_rejects_property_math_with_empty_property(self, _name: str, math: PropertyMathType) -> None:
        query = TrendsQuery(series=[EventsNode(event="$pageview", math=math, math_property="")])

        with self.assertRaises(ValidationError) as context:
            TrendsQueryRunner(query=query, team=self.team).validate()

        self.assertEqual(context.exception.get_codes(), ["property_math_requires_property"])


class TestRequirePercentileForCustomPercentileMath(BaseTest):
    @parameterized.expand(
        [
            ("property_math", PropertyMathType.CUSTOM_PERCENTILE, "price", 80),
            ("property_math_decimal", PropertyMathType.CUSTOM_PERCENTILE, "price", 99.9),
            ("property_math_lower_bound", PropertyMathType.CUSTOM_PERCENTILE, "price", 0),
            ("property_math_upper_bound", PropertyMathType.CUSTOM_PERCENTILE, "price", 100),
            ("count_per_actor_math", CountPerActorMathType.CUSTOM_PERCENTILE_COUNT_PER_ACTOR, None, 80),
            ("other_math_ignores_percentile", PropertyMathType.P99, "price", None),
        ]
    )
    def test_allows(
        self,
        _name: str,
        math: PropertyMathType | CountPerActorMathType,
        math_property: str | None,
        math_percentile: float | None,
    ) -> None:
        query = TrendsQuery(
            series=[
                EventsNode(event="$pageview", math=math, math_property=math_property, math_percentile=math_percentile)
            ]
        )

        TrendsQueryRunner(query=query, team=self.team).validate()

    @parameterized.expand(
        [
            ("property_math_missing", PropertyMathType.CUSTOM_PERCENTILE, "price", None),
            ("property_math_below_range", PropertyMathType.CUSTOM_PERCENTILE, "price", -1),
            ("property_math_above_range", PropertyMathType.CUSTOM_PERCENTILE, "price", 101),
            ("count_per_actor_math_missing", CountPerActorMathType.CUSTOM_PERCENTILE_COUNT_PER_ACTOR, None, None),
        ]
    )
    def test_rejects(
        self,
        _name: str,
        math: PropertyMathType | CountPerActorMathType,
        math_property: str | None,
        math_percentile: float | None,
    ) -> None:
        query = TrendsQuery(
            series=[
                EventsNode(event="$pageview", math=math, math_property=math_property, math_percentile=math_percentile)
            ]
        )

        with self.assertRaises(ValidationError) as context:
            TrendsQueryRunner(query=query, team=self.team).validate()

        self.assertEqual(context.exception.get_codes(), ["custom_percentile_math_requires_percentile"])


class TestRequireBoundsForTrimmedMeanMath(BaseTest):
    @parameterized.expand(
        [
            ("property_math", PropertyMathType.TRIMMED_MEAN, "price", 5, 95),
            ("property_math_full_range", PropertyMathType.TRIMMED_MEAN, "price", 0, 100),
            ("property_math_uneven_range", PropertyMathType.TRIMMED_MEAN, "price", 10, 99.5),
            ("property_math_three_decimals", PropertyMathType.TRIMMED_MEAN, "price", 0.29, 99.999),
            ("count_per_actor_math", CountPerActorMathType.TRIMMED_MEAN_COUNT_PER_ACTOR, None, 5, 95),
            ("other_math_ignores_range", PropertyMathType.AVG, "price", None, None),
        ]
    )
    def test_allows(
        self,
        _name: str,
        math: PropertyMathType | CountPerActorMathType,
        math_property: str | None,
        lower: float | None,
        upper: float | None,
    ) -> None:
        query = TrendsQuery(
            series=[
                EventsNode(
                    event="$pageview",
                    math=math,
                    math_property=math_property,
                    math_trim_lower_percentile=lower,
                    math_trim_upper_percentile=upper,
                )
            ]
        )

        TrendsQueryRunner(query=query, team=self.team).validate()

    @parameterized.expand(
        [
            ("missing_lower", PropertyMathType.TRIMMED_MEAN, "price", None, 95),
            ("missing_upper", PropertyMathType.TRIMMED_MEAN, "price", 5, None),
            ("lower_above_upper", PropertyMathType.TRIMMED_MEAN, "price", 95, 5),
            ("lower_equals_upper", PropertyMathType.TRIMMED_MEAN, "price", 50, 50),
            ("below_range", PropertyMathType.TRIMMED_MEAN, "price", -1, 95),
            ("above_range", PropertyMathType.TRIMMED_MEAN, "price", 5, 101),
            ("more_than_three_decimals", PropertyMathType.TRIMMED_MEAN, "price", 49.9999, 50.0001),
            ("count_per_actor_missing", CountPerActorMathType.TRIMMED_MEAN_COUNT_PER_ACTOR, None, None, None),
        ]
    )
    def test_rejects(
        self,
        _name: str,
        math: PropertyMathType | CountPerActorMathType,
        math_property: str | None,
        lower: float | None,
        upper: float | None,
    ) -> None:
        query = TrendsQuery(
            series=[
                EventsNode(
                    event="$pageview",
                    math=math,
                    math_property=math_property,
                    math_trim_lower_percentile=lower,
                    math_trim_upper_percentile=upper,
                )
            ]
        )

        with self.assertRaises(ValidationError) as context:
            TrendsQueryRunner(query=query, team=self.team).validate()

        self.assertEqual(context.exception.get_codes(), ["trimmed_mean_math_requires_bounds"])


class TestTrendsQueryRunnerSeriesFanOut(BaseTest):
    def test_runner_rejects_an_expansion_over_the_limit_before_it_expands_the_series(self) -> None:
        query = TrendsQuery(
            series=[EventsNode(event=f"event_{index}") for index in range(150)],
            compareFilter=CompareFilter(compare=True),
        )

        with self.assertRaises(ValidationError) as context:
            TrendsQueryRunner(query=query, team=self.team)

        self.assertEqual(context.exception.get_codes(), ["insight_series_fan_out_too_large"])

    @parameterized.expand(
        [
            (
                "conjoined_cohorts_do_not_expand",
                150,
                BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[1, 2]),
            ),
            (
                "non_cohort_breakdown_does_not_expand",
                150,
                BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown=[f"prop_{index}" for index in range(10)]),
            ),
            ("all_cohort_expands", 50, BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=["all", 1, 2])),
        ]
    )
    def test_accepted_query_expands_to_the_count_the_validator_used(
        self, _name: str, series_count: int, breakdown_filter: BreakdownFilter
    ) -> None:
        query = TrendsQuery(
            series=[EventsNode(event=f"event_{index}") for index in range(series_count)],
            breakdownFilter=breakdown_filter,
        )

        runner = TrendsQueryRunner(query=query, team=self.team)

        self.assertEqual(len(runner.series), 150)

    @parameterized.expand([(False,), (True,)])
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_actor_options_read_the_selected_events_table(self, native: bool) -> None:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(date_from="2024-01-01", date_to="2024-01-08"),
            breakdownFilter=BreakdownFilter(breakdown="$browser", breakdown_type=BreakdownType.EVENT),
            modifiers=HogQLQueryModifiers(useNewEventsSchema=native),
        )
        with patch("posthog.hogql.query.sync_execute", return_value=([], [])) as execute:
            result = TrendsQueryRunner(query=query, team=self.team).to_actors_query_options()
        assert result.breakdown == []
        execute.assert_called_once()
        assert ("events_json" in execute.call_args.args[0]) is native
