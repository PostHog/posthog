from collections.abc import Callable

from unittest import TestCase
from unittest.mock import MagicMock, patch

import numpy as np
from parameterized import parameterized

from posthog.schema import (
    AlertCondition,
    AlertConditionType,
    ChartDisplayType,
    DateRange,
    InsightThreshold,
    IntervalType,
    TrendsFilter,
    TrendsQuery,
)

from posthog.api.services.query import ExecutionMode
from posthog.caching.insight_result import InsightResult
from posthog.tasks.alerts.detector import _date_range_override_for_detector
from posthog.tasks.alerts.trends import (
    _date_range_override_for_intervals,
    _drop_incomplete_current_interval,
    query_excludes_incomplete_periods,
)

from products.alerts.backend.evaluation.comparator import evaluate_threshold
from products.alerts.backend.evaluation.contract import (
    INSIGHT_TYPE_CHANGED_MESSAGE,
    ONGOING_PERIOD_EXCLUDED_MESSAGE,
    AlertDataUnavailableError,
    AlertExtractionError,
)
from products.alerts.backend.evaluation.delay import DelayedEvaluationUnavailable
from products.alerts.backend.evaluation.detector import detector_filters_override
from products.alerts.backend.evaluation.funnels import _trailing_date_range_override
from products.alerts.backend.evaluation.metrics import MetricsExtractor
from products.alerts.backend.evaluation.trends import (
    ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE,
    PERCENTAGE_THRESHOLD_ON_ABSOLUTE_VALUE_MESSAGE,
    RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE,
    TrendsExtractor,
    TrendsThresholdSettings,
    threshold_decision,
    threshold_filters_override,
)

TRENDS_CALC_PATH = "products.alerts.backend.evaluation.trends.calculate_for_query_based_insight"


class TestDateRangeOverrides(TestCase):
    @parameterized.expand(
        [
            (IntervalType.DAY, "-2d"),
            (IntervalType.WEEK, "-2w"),
            (IntervalType.MONTH, "-2m"),
            (IntervalType.QUARTER, "-2q"),
            (IntervalType.YEAR, "-2y"),
            (IntervalType.HOUR, "-2h"),
        ]
    )
    def test_interval_maps_to_matching_date_from_unit(self, interval, expected_date_from):
        query = TrendsQuery(series=[], interval=interval)

        self.assertEqual(
            _date_range_override_for_intervals(query, last_x_intervals=2), {"date_from": expected_date_from}
        )
        self.assertEqual(_date_range_override_for_detector(query, min_samples=2), {"date_from": expected_date_from})
        self.assertEqual(_trailing_date_range_override(interval, periods=2), {"date_from": expected_date_from})


class TestFiltersOverride(TestCase):
    @parameterized.expand([("caller_range_is_shorter", "-1d", False), ("caller_range_is_longer", "-365d", True)])
    def test_a_detector_reads_the_longer_of_its_minimum_and_the_callers_range(
        self, _name: str, date_from: str, callers_range_wins: bool
    ) -> None:
        query = TrendsQuery(series=[], interval=IntervalType.DAY)
        detector = {"type": "zscore", "window": 24}
        detector_minimum = detector_filters_override(query, detector, evaluation_delay_intervals=0)

        override = detector_filters_override(query, detector, evaluation_delay_intervals=0, date_from=date_from)

        assert override == ({"date_from": date_from} if callers_range_wins else detector_minimum)

    def test_a_non_time_series_trend_keeps_its_own_range(self) -> None:
        query = TrendsQuery(
            series=[], interval=IntervalType.DAY, trendsFilter=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER)
        )
        condition = AlertCondition(type=AlertConditionType.ABSOLUTE_VALUE)

        assert threshold_filters_override(query, condition, delay=0) is None
        assert detector_filters_override(query, {"type": "zscore", "window": 24}, evaluation_delay_intervals=0) is None


class TestIncompletePeriodInteraction(TestCase):
    @parameterized.expand(
        [
            ("drops_ongoing_interval_by_default", True, [1.0, 2.0], ["d1", "d2"]),
            ("keeps_complete_trailing_interval_when_query_clips", False, [1.0, 2.0, 3.0], ["d1", "d2", "d3"]),
        ]
    )
    def test_drop_current_polarity(self, _name, drop_current, expected_data, expected_dates):
        data, dates = _drop_incomplete_current_interval(
            np.array([1.0, 2.0, 3.0]), ["d1", "d2", "d3"], False, drop_current=drop_current
        )
        self.assertEqual(list(data), expected_data)
        self.assertEqual(dates, expected_dates)

    @parameterized.expand(
        [
            ("flag_set", DateRange(date_from="-7d", excludeIncompletePeriods=True), True),
            ("flag_unset", DateRange(date_from="-7d"), False),
            ("no_date_range", None, False),
        ]
    )
    def test_query_excludes_incomplete_periods(self, _name, date_range, expected):
        query = TrendsQuery(series=[], dateRange=date_range)
        self.assertEqual(query_excludes_incomplete_periods(query), expected)


def _trends_alert(
    condition_type: AlertConditionType,
    check_ongoing: bool = False,
    threshold_configuration: dict | None = None,
    config_type: str = "TrendsAlertConfig",
    evaluation_delay_intervals: int = 0,
) -> MagicMock:
    alert = MagicMock()
    alert.config = {"type": config_type, "series_index": 0, "check_ongoing_interval": check_ongoing}
    alert.condition = {"type": condition_type}
    alert.evaluation_delay_intervals = evaluation_delay_intervals
    alert.team.timezone = "UTC"
    alert.team.base_currency = "USD"
    threshold = MagicMock()
    threshold.configuration = threshold_configuration or {"type": "absolute", "bounds": {"upper": 100}}
    alert.threshold = threshold
    return alert


def _relative_alert(condition_type: AlertConditionType) -> MagicMock:
    return _trends_alert(condition_type, threshold_configuration={"type": "absolute", "bounds": {"upper": 15}})


def _alert_with_config(config: object) -> MagicMock:
    alert = _trends_alert(AlertConditionType.ABSOLUTE_VALUE)
    alert.config = config
    return alert


def _decision(decide: Callable[[], bool]) -> bool | str:
    try:
        return decide()
    except (AlertExtractionError, DelayedEvaluationUnavailable) as err:
        return str(err)


def _ongoing_trends_query() -> dict:
    return {**_clipped_trends_query(), "dateRange": {"date_from": "-7d"}}


def _clipped_trends_query() -> dict:
    return {
        "kind": "TrendsQuery",
        "series": [{"kind": "EventsNode", "event": "$pageview"}],
        "interval": "day",
        "dateRange": {"date_from": "-7d", "excludeIncompletePeriods": True},
    }


class TestTrendsExtractorIncompletePeriods(TestCase):
    @parameterized.expand([(False,), (True,)])
    def test_evaluation_delay_skips_empty_completed_buckets(self, already_complete: bool) -> None:
        alert = _trends_alert(AlertConditionType.ABSOLUTE_VALUE)
        alert.evaluation_delay_intervals = 2
        query = _clipped_trends_query()
        query["interval"] = "hour"
        query["dateRange"]["excludeIncompletePeriods"] = already_complete
        row = {
            "data": [40.0, 42.0, 0.0, 0.0] + ([] if already_complete else [0.0]),
            "dates": [f"2026-01-15T{hour:02d}:00:00Z" for hour in range(6, 10 if already_complete else 11)],
            "label": "Orders",
        }
        with patch(TRENDS_CALC_PATH, return_value=MagicMock(result=[row])):
            result = TrendsExtractor().extract(alert, MagicMock(), query, ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        selected = result.series[0].points[result.series[0].current_index]
        self.assertEqual(selected.value, 42.0)
        self.assertEqual(selected.date, "2026-01-15T07:00:00Z")

    @parameterized.expand(
        [
            ("absolute", AlertConditionType.ABSOLUTE_VALUE),
            ("relative_increase", AlertConditionType.RELATIVE_INCREASE),
            ("relative_decrease", AlertConditionType.RELATIVE_DECREASE),
        ]
    )
    def test_clipped_query_anchors_last_point_worded_as_previous(self, _name, condition_type):
        # A clipped query's last returned point is the last complete interval: it must be the
        # comparison anchor (not one further back), but the breach wording must still call it a
        # previous interval, since the ongoing one was never queried.
        row = {"data": [1.0, 2.0, 3.0], "days": ["d1", "d2", "d3"], "label": "series"}
        with patch(TRENDS_CALC_PATH) as calc:
            calc.return_value = MagicMock(result=[row])
            result = TrendsExtractor().extract(
                _trends_alert(condition_type),
                MagicMock(),
                _clipped_trends_query(),
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
            )
        series = result.series[0]
        self.assertEqual(series.current_index, 2)
        self.assertFalse(series.is_current_interval)

    @parameterized.expand(
        [
            (
                "check ongoing period on a query that clips it",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE, check_ongoing=True),
                _clipped_trends_query(),
                ONGOING_PERIOD_EXCLUDED_MESSAGE,
                False,
            ),
            (
                "relative increase on a non time series insight",
                _trends_alert(AlertConditionType.RELATIVE_INCREASE),
                {**_clipped_trends_query(), "trendsFilter": {"display": "BoldNumber"}},
                RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE,
                False,
            ),
            (
                "relative decrease on a non time series insight",
                _trends_alert(AlertConditionType.RELATIVE_DECREASE),
                {**_clipped_trends_query(), "trendsFilter": {"display": "ActionsPie"}},
                RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE,
                False,
            ),
            (
                "absolute value with check ongoing period and no upper bound",
                _trends_alert(
                    AlertConditionType.ABSOLUTE_VALUE,
                    check_ongoing=True,
                    threshold_configuration={"type": "absolute", "bounds": {"lower": 1}},
                ),
                _ongoing_trends_query(),
                ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE,
                True,
            ),
            (
                "relative increase with check ongoing period and no upper bound",
                _trends_alert(
                    AlertConditionType.RELATIVE_INCREASE,
                    check_ongoing=True,
                    threshold_configuration={"type": "absolute", "bounds": {"lower": 1}},
                ),
                _ongoing_trends_query(),
                ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE,
                True,
            ),
            (
                "absolute value with a percentage threshold",
                _trends_alert(
                    AlertConditionType.ABSOLUTE_VALUE,
                    threshold_configuration={"type": "percentage", "bounds": {"upper": 0.5}},
                ),
                _ongoing_trends_query(),
                PERCENTAGE_THRESHOLD_ON_ABSOLUTE_VALUE_MESSAGE,
                False,
            ),
            (
                "funnel settings on an insight changed to trends",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE, config_type="FunnelsAlertConfig"),
                _ongoing_trends_query(),
                INSIGHT_TYPE_CHANGED_MESSAGE,
                False,
            ),
            (
                "settings that are not an object",
                _alert_with_config(["TrendsAlertConfig"]),
                _ongoing_trends_query(),
                INSIGHT_TYPE_CHANGED_MESSAGE,
                False,
            ),
        ]
    )
    def test_a_config_the_insight_no_longer_fits_is_a_broken_config(
        self, _name, alert, query, expected_message, queried
    ):
        with patch(TRENDS_CALC_PATH) as calc:
            calc.return_value = MagicMock(result=[{"data": [1.0, 2.0], "days": ["d1", "d2"], "label": "series"}])
            with self.assertRaises(AlertExtractionError) as raised:
                TrendsExtractor().extract(
                    alert, MagicMock(), query, ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
                )
        self.assertNotIsInstance(raised.exception, AlertDataUnavailableError)
        self.assertEqual(str(raised.exception), expected_message)
        self.assertIs(calc.called, queried)

    @parameterized.expand(
        [
            ("absolute value past its bound", _trends_alert(AlertConditionType.ABSOLUTE_VALUE), [1, 2, 300], True),
            ("absolute value inside its bounds", _trends_alert(AlertConditionType.ABSOLUTE_VALUE), [1, 300, 3], False),
            ("relative increase past its bound", _relative_alert(AlertConditionType.RELATIVE_INCREASE), [18, 40], True),
            (
                "relative increase inside its bound",
                _relative_alert(AlertConditionType.RELATIVE_INCREASE),
                [18, 30],
                False,
            ),
            ("relative decrease past its bound", _relative_alert(AlertConditionType.RELATIVE_DECREASE), [40, 18], True),
            (
                "ongoing period checked",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE, check_ongoing=True),
                [1, 2, 300],
                True,
                _ongoing_trends_query(),
            ),
            (
                "ongoing period left out",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE),
                [1, 2, 300],
                False,
                _ongoing_trends_query(),
            ),
            (
                "evaluation delay",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE, evaluation_delay_intervals=1),
                [1, 300, 3],
                True,
            ),
            (
                "no rows count as zero",
                _trends_alert(
                    AlertConditionType.ABSOLUTE_VALUE,
                    threshold_configuration={"type": "absolute", "bounds": {"lower": 1}},
                ),
                [],
                True,
            ),
            (
                "no rows with an ongoing period and no upper bound",
                _trends_alert(
                    AlertConditionType.ABSOLUTE_VALUE,
                    check_ongoing=True,
                    threshold_configuration={"type": "absolute", "bounds": {"lower": 1}},
                ),
                [],
                True,
                _ongoing_trends_query(),
            ),
            (
                "ongoing period without an upper bound",
                _trends_alert(
                    AlertConditionType.ABSOLUTE_VALUE,
                    check_ongoing=True,
                    threshold_configuration={"type": "absolute", "bounds": {"lower": 1}},
                ),
                [1, 2, 300],
                ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE,
                _ongoing_trends_query(),
            ),
            (
                "delay longer than the result",
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE, evaluation_delay_intervals=5),
                [1, 2, 300],
                "Not enough completed intervals after the evaluation delay. At least 1 eligible intervals are "
                "required. Wait for more data or reduce the evaluation delay.",
            ),
        ]
    )
    def test_a_result_handed_over_decides_as_the_check_that_fetched_it(
        self, _name: str, alert: MagicMock, values: list[float], expected: bool | str, query: dict | None = None
    ) -> None:
        query = query or _clipped_trends_query()
        days = [f"2026-01-{13 + position}" for position in range(len(values))]
        rows = [{"data": values, "days": days, "label": "series"}] if values else []
        result = InsightResult(result=rows, last_refresh=None, cache_key=None, is_cached=False, timezone=None)

        def fetched() -> bool:
            with patch(TRENDS_CALC_PATH, return_value=result):
                extracted = TrendsExtractor().extract(
                    alert, MagicMock(), query, ExecutionMode.CALCULATE_BLOCKING_ALWAYS
                )
            condition = AlertCondition.model_validate(alert.condition)
            threshold = InsightThreshold.model_validate(alert.threshold.configuration)
            return bool(evaluate_threshold(extracted, condition, threshold).breaches)

        def handed_over() -> bool:
            return threshold_decision(TrendsThresholdSettings.of(alert), query, result).breached

        assert _decision(fetched) == _decision(handed_over) == expected

    def test_metrics_settings_mismatch_is_a_broken_config(self):
        with self.assertRaisesRegex(AlertExtractionError, INSIGHT_TYPE_CHANGED_MESSAGE):
            MetricsExtractor().extract(
                _trends_alert(AlertConditionType.ABSOLUTE_VALUE),
                MagicMock(),
                {"kind": "MetricsQuery", "clauses": []},
                ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
            )
