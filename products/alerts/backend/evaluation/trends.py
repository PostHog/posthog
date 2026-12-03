import json
from collections.abc import Callable, Sequence
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

from posthog.schema import (
    AlertCondition,
    AlertConditionType,
    InsightThreshold,
    InsightThresholdType,
    IntervalType,
    TrendsAlertConfig,
    TrendsQuery,
)

from posthog.api.services.query import ExecutionMode
from posthog.caching.calculate_results import calculate_for_query_based_insight
from posthog.caching.insight_result import InsightResult
from posthog.event_usage import EventSource
from posthog.hogql_queries.utils.breakdowns import humanize_breakdown_label
from posthog.models.team import Team

# These helpers also back the anomaly detector, so they remain in the tasks module for now.
from posthog.tasks.alerts.trends import (
    _date_range_override_for_intervals,
    _has_breakdown,
    _is_non_time_series_trend,
    _pick_series_result,
    query_excludes_incomplete_periods,
)

from products.alerts.backend.evaluation.comparator import evaluate_threshold
from products.alerts.backend.evaluation.contract import (
    INSIGHT_TYPE_CHANGED_MESSAGE,
    ONGOING_PERIOD_EXCLUDED_MESSAGE,
    AlertExtractionError,
    ComparableSeries,
    ExtractionResult,
    SeriesPoint,
    lookback_intervals_for,
    zero_sentinel_series,
)
from products.alerts.backend.evaluation.delay import apply_evaluation_delay
from products.alerts.backend.evaluation.formatting import make_trends_value_formatter
from products.alerts.backend.evaluation.series_values_shadow import calculate_alert_trends
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts.backend.platform_series_values_shadow_detail import SeriesValuesShadowThreshold
from products.product_analytics.backend.facade.models import Insight

# The alert is switched off and its owner receives this text, so each message says what to change.
ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE = (
    "Check ongoing period needs an upper threshold. "
    "Edit the alert and add an upper threshold, or turn off Check ongoing period."
)
PERCENTAGE_THRESHOLD_ON_ABSOLUTE_VALUE_MESSAGE = (
    "A percentage threshold only works when the alert compares against the previous period. "
    "Edit the alert and set an absolute threshold."
)
RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE = (
    "The insight no longer shows values over time, so the alert can't compare against the previous period. "
    "Edit the alert to check the value itself, or change the insight back to a time series."
)


def threshold_filters_override(query: TrendsQuery, condition: AlertCondition, delay: int) -> dict | None:
    # Non-time-series aggregates over the full interval; time-series looks back N intervals.
    if _is_non_time_series_trend(query):
        return None
    return _date_range_override_for_intervals(query, last_x_intervals=lookback_intervals_for(condition) + delay)


class TrendsExtractor:
    """Execute a trends insight and normalize the result into ``ComparableSeries``.

    Owns the trends-specific decisions — series/breakdown picking, how many intervals to
    fetch per condition, and which interval is the comparison anchor (the "wait for the
    current interval to complete" policy) — and hides them behind the contract. The
    comparator then interprets the series without knowing it came from a trend.

    Execution order per condition is significant and must hold: pre-execution config guards,
    run the query, handle empty/None results, post-execution ongoing-interval guard, then
    normalize. A config that no longer fits the insight raises ``AlertExtractionError``.
    """

    def extract(
        self,
        alert: AlertConfiguration,
        insight: Insight,
        query: Any,
        execution_mode: ExecutionMode,
        cache_age_seconds: int | None = None,
    ) -> ExtractionResult:
        query = TrendsQuery.model_validate(query)
        if not (alert.config and "type" in alert.config and alert.config["type"] == "TrendsAlertConfig"):
            raise AlertExtractionError(INSIGHT_TYPE_CHANGED_MESSAGE)
        config = TrendsAlertConfig.model_validate(alert.config)
        condition = AlertCondition.model_validate(alert.condition)
        # Dispatcher short-circuits when threshold/bounds are missing, so both are present here.
        if alert.threshold is None:
            raise ValueError("TrendsExtractor requires a threshold — dispatcher invariant violated")
        threshold = InsightThreshold.model_validate(alert.threshold.configuration)
        if threshold.bounds is None:
            raise ValueError("TrendsExtractor requires threshold bounds — dispatcher invariant violated")

        # Render breach values the way the insight displays them (currency, prefix/postfix, decimals).
        value_formatter = make_trends_value_formatter(query.trendsFilter, alert.team.base_currency)

        is_non_time_series = _is_non_time_series_trend(query)
        has_breakdown = _has_breakdown(query)
        check_current_interval = bool(config.check_ongoing_interval)
        # The query clips the ongoing interval, so the trailing point is complete.
        already_complete = query_excludes_incomplete_periods(query)
        if check_current_interval and already_complete:
            raise AlertExtractionError(ONGOING_PERIOD_EXCLUDED_MESSAGE)
        delay = alert.evaluation_delay_intervals
        filters_override = threshold_filters_override(query, condition, delay)
        interval_type = None if is_non_time_series else query.interval

        match condition.type:
            case AlertConditionType.ABSOLUTE_VALUE:
                if threshold.type != InsightThresholdType.ABSOLUTE:
                    raise AlertExtractionError(PERCENTAGE_THRESHOLD_ON_ABSOLUTE_VALUE_MESSAGE)
                calculation_result = self._calculate(
                    alert, insight, query, execution_mode, cache_age_seconds, filters_override
                )
                if (
                    empty := self._empty_result(
                        calculation_result, alert, has_breakdown, interval_type, value_formatter
                    )
                ) is not None:
                    return empty
                if check_current_interval and threshold.bounds.upper is None:
                    raise AlertExtractionError(ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE)
                anchor_is_current = check_current_interval or is_non_time_series

            case AlertConditionType.RELATIVE_INCREASE:
                if is_non_time_series:
                    raise AlertExtractionError(RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE)
                calculation_result = self._calculate(
                    alert, insight, query, execution_mode, cache_age_seconds, filters_override
                )
                if (
                    empty := self._empty_result(
                        calculation_result, alert, has_breakdown, interval_type, value_formatter
                    )
                ) is not None:
                    return empty
                if check_current_interval and threshold.bounds.upper is None:
                    raise AlertExtractionError(ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE)
                anchor_is_current = check_current_interval

            case AlertConditionType.RELATIVE_DECREASE:
                if is_non_time_series:
                    raise AlertExtractionError(RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE)
                calculation_result = self._calculate(
                    alert, insight, query, execution_mode, cache_age_seconds, filters_override
                )
                if (
                    empty := self._empty_result(
                        calculation_result, alert, has_breakdown, interval_type, value_formatter
                    )
                ) is not None:
                    return empty
                anchor_is_current = False

            case _:
                raise NotImplementedError(f"Unsupported alert condition type: {condition.type}")

        # A clipped query's trailing point is complete: anchor on it instead of skipping back one
        # more period, while keeping is_current_interval false so breach wording stays "previous".
        series = self._to_series(
            config,
            query,
            calculation_result,
            has_breakdown,
            is_non_time_series,
            anchor_last_point=anchor_is_current or already_complete,
            is_current_interval=anchor_is_current,
        )
        # subject/framed use the ExtractionResult defaults ("The insight value", framed).
        return apply_evaluation_delay(
            ExtractionResult(
                series=series,
                is_breakdown=has_breakdown,
                interval_type=interval_type,
                value_formatter=value_formatter,
                truncated=has_breakdown and bool(calculation_result.has_more),
            ),
            delay=delay,
            minimum_points=1 if condition.type == AlertConditionType.ABSOLUTE_VALUE else 2,
            timezone=alert.team.timezone,
        )

    def _calculate(
        self,
        alert: AlertConfiguration,
        insight: Insight,
        query: TrendsQuery,
        execution_mode: ExecutionMode,
        cache_age_seconds: int | None,
        filters_override: dict | None,
    ) -> InsightResult:
        return calculate_alert_trends(
            alert,
            query,
            filters_override,
            alert_kind="threshold",
            calculate=partial(
                calculate_for_query_based_insight,
                insight,
                team=alert.team,
                execution_mode=execution_mode,
                cache_age_seconds=cache_age_seconds,
                # Scheduled alert check (no request user); attribute the read to the alert owner so
                # warehouse HogQL access control resolves against their access.
                user=alert.created_by,
                filters_override=filters_override,
                analytics_props={"source": EventSource.ALERT},
            ),
        )

    def _empty_result(
        self,
        calculation_result: InsightResult,
        alert: AlertConfiguration,
        has_breakdown: bool,
        interval_type: IntervalType | None,
        value_formatter: Callable[[float], str],
    ) -> ExtractionResult | None:
        """A ``None`` result means the query layer swallowed an error — raise to avoid a misfire.
        An empty result means no data, treated as a 0 value compared against the threshold (this
        can fire a breach, e.g. a lower-bound alert)."""
        if calculation_result.result is None:
            raise RuntimeError(f"No results found for insight with alert id = {alert.id}")
        if not calculation_result.result:
            # The window includes the delayed interval, so no rows still means that interval is zero.
            return ExtractionResult(
                series=[zero_sentinel_series()],
                is_breakdown=has_breakdown,
                interval_type=interval_type,
                framed=not alert.evaluation_delay_intervals,
                empty_query_result=True,
                value_formatter=value_formatter,
            )
        return None

    def _to_series(
        self,
        config: TrendsAlertConfig,
        query: TrendsQuery,
        calculation_result: InsightResult,
        has_breakdown: bool,
        is_non_time_series: bool,
        *,
        anchor_last_point: bool,
        is_current_interval: bool,
    ) -> list[ComparableSeries]:
        if has_breakdown:
            results = cast(list[dict[str, Any]], calculation_result.result)
        else:
            results = [cast(dict[str, Any], _pick_series_result(config.series_index, calculation_result, query))]

        series: list[ComparableSeries] = []
        for result in results:
            if is_non_time_series:
                points = [SeriesPoint(date=None, value=result["aggregated_value"])]
            else:
                data = result["data"]
                dates = result.get("dates") or result.get("days") or [None] * len(data)
                points = [SeriesPoint(date=date, value=value) for date, value in zip(dates, data)]

            # Anchor on the last point (the ongoing interval, or the last complete one on a clipped
            # query), or the second-to-last. On a series shorter than expected this can go negative
            # and wrap, which the comparator then treats as having no previous point — acceptable
            # for a degenerate sparse series.
            current_index = len(points) - 1 if anchor_last_point else len(points) - 2
            series.append(
                ComparableSeries(
                    label=humanize_breakdown_label(result["label"]),
                    points=points,
                    current_index=current_index,
                    is_current_interval=is_current_interval,
                    identity=_breakdown_identity(result) if has_breakdown else None,
                )
            )
        return series


class _ReplayedTrendsExtractor(TrendsExtractor):
    def __init__(self, calculation_result: InsightResult) -> None:
        self._calculation_result = calculation_result

    def _calculate(
        self,
        alert: AlertConfiguration,
        insight: Insight,
        query: TrendsQuery,
        execution_mode: ExecutionMode,
        cache_age_seconds: int | None,
        filters_override: dict | None,
    ) -> InsightResult:
        return self._calculation_result


def threshold_breached(
    team: Team, settings: SeriesValuesShadowThreshold, query: TrendsQuery, days: Sequence[str], values: Sequence[float]
) -> bool:
    alert = cast(
        AlertConfiguration,
        SimpleNamespace(
            id=None,
            team=team,
            config=settings.config,
            condition=settings.condition,
            threshold=SimpleNamespace(configuration=settings.configuration),
            evaluation_delay_intervals=settings.evaluation_delay_intervals,
        ),
    )
    series = {"label": "", "days": list(days), "data": list(values)}
    calculation_result = InsightResult(
        result=[series], last_refresh=None, cache_key=None, is_cached=False, timezone=None
    )
    extracted = _ReplayedTrendsExtractor(calculation_result).extract(
        alert, cast(Insight, None), query, ExecutionMode.CACHE_ONLY_NEVER_CALCULATE
    )
    condition = AlertCondition.model_validate(settings.condition)
    threshold = InsightThreshold.model_validate(settings.configuration)
    return bool(evaluate_threshold(extracted, condition, threshold).breaches)


def _breakdown_identity(result: dict[str, Any]) -> str:
    """The series and the raw breakdown value, which the formatted label can merge across rows."""
    return json.dumps(
        [result.get("order"), result.get("breakdown_value")], separators=(",", ":"), ensure_ascii=False, default=str
    )
