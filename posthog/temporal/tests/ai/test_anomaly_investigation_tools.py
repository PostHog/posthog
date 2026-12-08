import json
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from posthog.schema import (
    BaseMathType,
    Breakdown,
    BreakdownFilter,
    ChartDisplayType,
    EventsNode,
    HogQLQuery,
    IntervalType,
    TrendsFilter,
    TrendsQuery,
)

from posthog.caching.insight_result import InsightResult
from posthog.temporal.ai.anomaly_investigation.tools import (
    AlertedSeries,
    CompareSameSlotArgs,
    InvestigationToolkit,
    _run_detector_simulation,
)
from posthog.temporal.ai.anomaly_investigation.workflow import (
    _build_multimodal_context,
    _evaluated_detector_type,
    _evaluated_insight,
    _evaluated_series,
    _restore_triggered_indices,
)

from products.alerts.backend.models.alert import AlertCheck, AlertConfiguration
from products.product_analytics.backend.facade.models import Insight


def _trend_result(label: str, data: list[float]) -> dict[str, Any]:
    dates = [(date(2026, 7, 1) + timedelta(days=day)).isoformat() for day in range(len(data))]
    return {"data": data, "days": dates, "label": label}


@pytest.mark.parametrize(
    "alerted,expected_label",
    [
        pytest.param(
            AlertedSeries(series_index=0, breakdown_label="gpt", breakdown_index=0),
            "gpt",
            id="label_beats_a_shifted_position",
        ),
        pytest.param(AlertedSeries(series_index=0, breakdown_index=1), "gpt", id="unlabelled_check_uses_position"),
        pytest.param(
            AlertedSeries(series_index=0, breakdown_label="retired-model", breakdown_index=0),
            None,
            id="label_no_longer_in_results",
        ),
    ],
)
@patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
def test_run_detector_simulation_returns_the_breakdown_value_that_fired(
    mock_calculate: MagicMock, alerted: AlertedSeries, expected_label: str | None
) -> None:
    by_label = {"claude": [10.0, 11.0, 10.0, 9.0] * 9, "gpt": [100.0, 110.0, 100.0, 90.0] * 9}
    mock_calculate.return_value = InsightResult(
        result=[{**_trend_result(label, data), "breakdown_value": label} for label, data in by_label.items()],
        columns=[],
        timezone="UTC",
        last_refresh=None,
        cache_key="",
        is_cached=False,
    )
    insight = MagicMock(spec=Insight)
    insight.query = TrendsQuery(
        series=[EventsNode(event="$ai_generation", math=BaseMathType.TOTAL)],
        breakdownFilter=BreakdownFilter(breakdowns=[Breakdown(property="$ai_model")]),
        trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        interval=IntervalType.DAY,
    ).model_dump()
    alert = MagicMock(spec=AlertConfiguration)
    alert.insight = insight
    alert.evaluation_delay_intervals = 0
    alert.config = {"type": "TrendsAlertConfig", "series_index": 0}
    alert.detector_config = {"type": "zscore", "threshold": 0.9, "window": 10}
    alert.created_by = None

    result = _run_detector_simulation(alert=alert, team=MagicMock(), date_from=None, alerted=alerted)

    if expected_label is None:
        assert result == "The breakdown value that fired is not in the insight's results now."
    else:
        assert not isinstance(result, str)
        assert result["label"] == expected_label
        assert result["data"] == by_label[expected_label][:-1]
        assert result["interval"] == "day"


@pytest.mark.parametrize("delay", [0, 1])
@patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
def test_run_detector_simulation_returns_the_alerts_configured_series(mock_calculate: MagicMock, delay: int) -> None:
    configured_series = [1000.0, 1100.0, 1000.0, 900.0] * 9
    mock_calculate.return_value = InsightResult(
        result=[
            _trend_result("series 0", [10.0, 11.0, 10.0, 9.0] * 3),
            _trend_result("series 1", [100.0, 110.0, 100.0, 90.0] * 3),
            _trend_result("series 2", configured_series),
        ],
        columns=[],
        timezone="UTC",
        last_refresh=None,
        cache_key="",
        is_cached=False,
    )

    insight = MagicMock(spec=Insight)
    insight.query = TrendsQuery(
        series=[
            EventsNode(event="series_0", math=BaseMathType.TOTAL),
            EventsNode(event="series_1", math=BaseMathType.TOTAL),
            EventsNode(event="series_2", math=BaseMathType.TOTAL),
        ],
        trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        interval=IntervalType.DAY,
    ).model_dump()
    alert = MagicMock(spec=AlertConfiguration)
    alert.insight = insight
    alert.evaluation_delay_intervals = delay
    alert.config = {"type": "TrendsAlertConfig", "series_index": 2}
    alert.detector_config = {"type": "zscore", "threshold": 0.9, "window": 10}
    alert.created_by = None

    result = _run_detector_simulation(alert=alert, team=MagicMock(), date_from=None)

    assert not isinstance(result, str)
    assert result["data"] == configured_series[: -1 - delay]


@pytest.mark.parametrize(
    "label,triggered_value,expected_within_range",
    [
        pytest.param("2026-12-07 01:00:00", 170.0, True, id="weekly_seasonality"),
        pytest.param("2026-12-07 01:00:00", 600.0, False, id="real_surge"),
    ],
)
@patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
async def test_compare_same_slot_reads_the_same_weekday_and_hour_in_earlier_weeks(
    mock_calculate: MagicMock, label: str, triggered_value: float, expected_within_range: bool
) -> None:
    start = datetime(2026, 11, 8, 0)
    hours = [start + timedelta(hours=hour) for hour in range(29 * 24 + 3)]
    monday_one_am = {
        datetime(2026, 11, 9, 1): 140.0,
        datetime(2026, 11, 16, 1): 165.0,
        datetime(2026, 11, 23, 1): 180.0,
        datetime(2026, 11, 30, 1): 150.0,
        datetime(2026, 12, 7, 1): triggered_value,
    }
    mock_calculate.return_value = InsightResult(
        result=[
            {
                "data": [monday_one_am.get(hour, 20.0) for hour in hours],
                "days": [hour.strftime("%Y-%m-%d %H:%M:%S") for hour in hours],
                "label": "daily users",
            }
        ],
        columns=[],
        timezone="UTC",
        last_refresh=None,
        cache_key="",
        is_cached=False,
    )
    insight = MagicMock(spec=Insight)
    insight.query = TrendsQuery(
        series=[EventsNode(event="$pageview", math=BaseMathType.DAU)],
        trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        interval=IntervalType.HOUR,
    ).model_dump()
    alert = MagicMock(spec=AlertConfiguration)
    alert.insight = insight
    alert.insight_id = 1
    alert.evaluation_delay_intervals = 0
    alert.config = {"type": "TrendsAlertConfig", "series_index": 0}
    alert.detector_config = {"type": "zscore", "threshold": 0.9, "window": 10}
    alert.created_by = None

    result = json.loads(
        await InvestigationToolkit(team=MagicMock(), alert=alert).compare_same_slot(CompareSameSlotArgs(label=label))
    )

    assert result["triggered"] == {"label": label, "value": triggered_value}
    assert [point["value"] for point in result["same_slot_earlier_weeks"]] == [150.0, 180.0, 165.0, 140.0]
    assert result["triggered_within_same_slot_range"] is expected_within_range


@pytest.mark.parametrize("triggered_dates,expected_indices", [(["2026-07-09"], [8]), (["2026-06-01"], [])])
@pytest.mark.parametrize("current_detector_type", ["llm", "mad", None])
@patch("products.alerts.backend.judge.llm.LLMSeriesJudge._ask_model")
@patch("products.alerts.backend.evaluation.detector.calculate_for_query_based_insight")
def test_run_detector_simulation_never_rescores_an_ai_alert(
    mock_calculate: MagicMock,
    mock_ask: MagicMock,
    triggered_dates: list[str],
    expected_indices: list[int],
    current_detector_type: str | None,
) -> None:
    series = [10.0, 11.0, 10.0, 9.0] * 3
    mock_calculate.return_value = InsightResult(
        result=[_trend_result("series 0", series)],
        columns=[],
        timezone="UTC",
        last_refresh=None,
        cache_key="",
        is_cached=False,
    )
    insight = MagicMock(spec=Insight)
    insight.query = TrendsQuery(
        series=[EventsNode(event="series_0", math=BaseMathType.TOTAL)],
        trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        interval=IntervalType.DAY,
    ).model_dump()
    alert = MagicMock(spec=AlertConfiguration)
    alert.evaluation_delay_intervals = 0
    alert.insight = insight
    alert.config = {"type": "TrendsAlertConfig", "series_index": 0}
    alert.detector_config = {"type": "llm"}
    alert.created_by = None

    result = _run_detector_simulation(alert=alert, team=MagicMock(), date_from=None)

    assert not isinstance(result, str)
    assert result["data"] == series[:-1]
    assert result["triggered_indices"] == []
    alert.detector_config = (
        {"type": current_detector_type, "threshold": 0.7, "window": 10} if current_detector_type else None
    )
    with patch(
        "posthog.temporal.ai.anomaly_investigation.workflow.render_series_chart", return_value=b"chart"
    ) as render:
        context = _build_multimodal_context(
            alert=alert, context_text="Investigate the change.", triggered_dates=triggered_dates, detector_type="llm"
        )
    assert isinstance(context, list)
    assert render.call_args.kwargs["triggered_indices"] == expected_indices
    assert render.call_args.kwargs["scores"] is None
    mock_ask.assert_not_called()


@pytest.mark.parametrize(
    "triggered_metadata,expected",
    [
        ({"series_index": 1, "kind": "drop"}, AlertedSeries(series_index=1, breakdown_index=1)),
        ({"kind": "drop"}, AlertedSeries(series_index=2)),
        ({"series_index": True}, AlertedSeries(series_index=2)),
        pytest.param(
            {"series_index": 3, "breakdown_label": "gpt"},
            AlertedSeries(series_index=2, breakdown_label="gpt", breakdown_index=3),
            id="breakdown_check_position_is_not_a_query_series",
        ),
    ],
)
def test_investigation_reads_the_series_the_check_judged(triggered_metadata: dict, expected: AlertedSeries) -> None:
    # The alert can be repointed while the investigation waits, so the check's own record wins.
    alert = MagicMock(spec=AlertConfiguration)
    alert.config = {"type": "TrendsAlertConfig", "series_index": 2}
    check = MagicMock(spec=AlertCheck)
    check.triggered_metadata = triggered_metadata

    assert _evaluated_series(alert, check) == expected


@pytest.mark.parametrize(
    "triggered_metadata,current_detector_config,expected",
    [
        ({"detector_type": "zscore", "series_index": 0}, {"type": "llm"}, "zscore"),
        ({"verdict_is_anomaly": True, "confidence": 0.9}, {"type": "mad"}, "llm"),
        ({"series_index": 0}, {"type": "mad"}, "mad"),
        (None, None, "threshold"),
    ],
)
def test_investigation_reads_the_detector_that_produced_the_check(
    triggered_metadata: dict | None, current_detector_config: dict | None, expected: str
) -> None:
    alert = MagicMock(spec=AlertConfiguration)
    alert.detector_config = current_detector_config
    check = MagicMock(spec=AlertCheck)
    check.triggered_metadata = triggered_metadata

    assert _evaluated_detector_type(alert, check) == expected


@pytest.mark.parametrize(
    "dates,saved_points,saved_dates,expected",
    [
        (["d1", "d2", "d3", "d4"], [3], ["d4"], [3]),
        (["d3", "d4", "d5"], [3], ["d4"], [1]),
        # A SQL series can repeat a label; only the flagged row is marked.
        (["d1", "d2", "d2", "d2"], [3], ["d2"], [3]),
        (["d1", "d2", "d2"], [], ["d2"], [1, 2]),
        (["d1", "d9"], [3], ["d9"], [1]),
    ],
)
def test_saved_anomaly_markers_are_restored_by_point_identity(
    dates: list[str], saved_points: list[int], saved_dates: list[str], expected: list[int]
) -> None:
    assert _restore_triggered_indices(dates, saved_points, saved_dates) == expected


@pytest.mark.parametrize(
    "triggered_metadata,found,expect_saved",
    [
        ({"insight_id": 7}, True, True),
        ({"insight_id": 7}, False, False),
        ({"insight_id": 3}, True, False),
        ({}, True, False),
    ],
)
@patch("posthog.temporal.ai.anomaly_investigation.workflow.insights_including_soft_deleted_for_team")
def test_investigation_reads_the_insight_the_check_judged(
    mock_load: MagicMock, triggered_metadata: dict, found: bool, expect_saved: bool
) -> None:
    alert = MagicMock(spec=AlertConfiguration)
    alert.team_id = 1
    alert.insight_id = 3
    alert.insight = MagicMock(spec=Insight)
    saved_insight = MagicMock(spec=Insight)
    mock_load.return_value = [saved_insight] if found else []
    check = MagicMock(spec=AlertCheck)
    check.triggered_metadata = triggered_metadata

    assert _evaluated_insight(alert, check) is (saved_insight if expect_saved else alert.insight)
    if triggered_metadata.get("insight_id") == 3 or not triggered_metadata:
        mock_load.assert_not_called()


@patch("products.alerts.backend.evaluation.hogql.calculate_for_query_based_insight")
def test_run_detector_simulation_scores_the_configured_column_of_a_multi_numeric_sql_result(
    mock_calculate: MagicMock,
) -> None:
    # zscore needs 31 samples; give the series headroom so it scores.
    failure_rate = [10.0 + (i % 7) for i in range(40)]
    run_count = [1800.0 + i for i in range(len(failure_rate))]
    days = [f"2026-07-{(i % 30) + 1:02d}" for i in range(len(failure_rate))]
    # Two numeric columns: without the alert's config the simulation can't pick which one to score.
    rows = [[days[i], failure_rate[i], run_count[i]] for i in range(len(failure_rate))]
    mock_calculate.return_value = InsightResult(
        result=rows,
        columns=["day", "failure_rate_pct", "run_count"],
        has_more=False,
        timezone="UTC",
        last_refresh=None,
        cache_key="",
        is_cached=False,
    )

    insight = MagicMock(spec=Insight)
    insight.query = HogQLQuery(query="SELECT day, failure_rate_pct, run_count FROM ci_runs").model_dump()
    alert = MagicMock(spec=AlertConfiguration)
    alert.evaluation_delay_intervals = 0
    alert.insight = insight
    alert.config = {"type": "HogQLAlertConfig", "column": "failure_rate_pct", "evaluation": "last_row"}
    alert.detector_config = {"type": "zscore", "threshold": 0.9, "window": 7}
    alert.created_by = None

    result = _run_detector_simulation(alert=alert, team=MagicMock(), date_from=None)

    assert not isinstance(result, str)
    # Scores failure_rate_pct, not run_count. The data is the tail of the configured column.
    assert result["data"] == failure_rate[-len(result["data"]) :]
