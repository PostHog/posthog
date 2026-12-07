import json
from collections.abc import Callable
from functools import partial
from typing import Any, Literal, Self, cast

from pydantic import JsonValue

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
from posthog.dataclasses import frozen
from posthog.event_usage import EventSource
from posthog.hogql_queries.utils.breakdowns import humanize_breakdown_label

# These helpers also back the anomaly detector, so they remain in the tasks module for now.
from posthog.tasks.alerts.trends import (
    _date_range_override_for_intervals,
    _has_breakdown,
    _is_non_time_series_trend,
    _pick_series_result,
    query_excludes_incomplete_periods,
)

from products.alerts.backend.evaluation.comparator import compared_points, evaluate_threshold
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
from products.alerts.backend.evaluation.precompute_comparison import calculate_alert_trends
from products.alerts.backend.models.alert import AlertConfiguration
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


@frozen
class TrendsThresholdSettings:
    alert_id: str
    config: dict[str, JsonValue] | None
    condition: dict[str, JsonValue]
    threshold: dict[str, JsonValue] | None
    evaluation_delay_intervals: int
    base_currency: str | None
    timezone: str

    @classmethod
    def of(cls, alert: AlertConfiguration) -> Self:
        return cls(
            alert_id=str(alert.id),
            config=alert.config,
            condition=alert.condition,
            threshold=alert.threshold.configuration if alert.threshold is not None else None,
            evaluation_delay_intervals=alert.evaluation_delay_intervals,
            base_currency=alert.team.base_currency,
            timezone=alert.team.timezone,
        )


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
        query: object,
        execution_mode: ExecutionMode,
        cache_age_seconds: int | None = None,
    ) -> ExtractionResult:
        extraction = _PreparedExtraction.of(TrendsThresholdSettings.of(alert), query)
        calculation_result = self._calculate(
            alert, insight, extraction.query, execution_mode, cache_age_seconds, extraction.filters_override
        )
        return extraction.extract(calculation_result)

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


def _anchor_is_current(
    condition: AlertCondition, threshold: InsightThreshold, check_current_interval: bool, is_non_time_series: bool
) -> bool:
    match condition.type:
        case AlertConditionType.ABSOLUTE_VALUE:
            if threshold.type != InsightThresholdType.ABSOLUTE:
                raise AlertExtractionError(PERCENTAGE_THRESHOLD_ON_ABSOLUTE_VALUE_MESSAGE)
            return check_current_interval or is_non_time_series
        case AlertConditionType.RELATIVE_INCREASE:
            if is_non_time_series:
                raise AlertExtractionError(RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE)
            return check_current_interval
        case AlertConditionType.RELATIVE_DECREASE:
            if is_non_time_series:
                raise AlertExtractionError(RELATIVE_CONDITION_ON_NON_TIME_SERIES_MESSAGE)
            return False
        case _:
            raise NotImplementedError(f"Unsupported alert condition type: {condition.type}")


@frozen
class _PreparedExtraction:
    alert_id: str
    query: TrendsQuery
    config: TrendsAlertConfig
    condition: AlertCondition
    threshold: InsightThreshold
    filters_override: dict | None
    delay: int
    timezone: str
    value_formatter: Callable[[float], str]
    anchor_is_current: bool
    ongoing_needs_upper_threshold: bool

    @classmethod
    def of(cls, settings: TrendsThresholdSettings, raw_query: object) -> Self:
        query = TrendsQuery.model_validate(raw_query)
        if not isinstance(settings.config, dict) or settings.config.get("type") != "TrendsAlertConfig":
            raise AlertExtractionError(INSIGHT_TYPE_CHANGED_MESSAGE)
        config = TrendsAlertConfig.model_validate(settings.config)
        condition = AlertCondition.model_validate(settings.condition)
        # Dispatcher short-circuits when threshold/bounds are missing, so both are present here.
        if settings.threshold is None:
            raise ValueError("TrendsExtractor requires a threshold — dispatcher invariant violated")
        threshold = InsightThreshold.model_validate(settings.threshold)
        if threshold.bounds is None:
            raise ValueError("TrendsExtractor requires threshold bounds — dispatcher invariant violated")

        # Render breach values the way the insight displays them (currency, prefix/postfix, decimals).
        value_formatter = make_trends_value_formatter(query.trendsFilter, settings.base_currency)

        is_non_time_series = _is_non_time_series_trend(query)
        check_current_interval = bool(config.check_ongoing_interval)
        # The query clips the ongoing interval, so the trailing point is complete.
        if check_current_interval and query_excludes_incomplete_periods(query):
            raise AlertExtractionError(ONGOING_PERIOD_EXCLUDED_MESSAGE)
        delay = settings.evaluation_delay_intervals
        filters_override = threshold_filters_override(query, condition, delay)
        anchor_is_current = _anchor_is_current(condition, threshold, check_current_interval, is_non_time_series)

        return cls(
            alert_id=settings.alert_id,
            query=query,
            config=config,
            condition=condition,
            threshold=threshold,
            filters_override=filters_override,
            delay=delay,
            timezone=settings.timezone,
            value_formatter=value_formatter,
            anchor_is_current=anchor_is_current,
            ongoing_needs_upper_threshold=(
                condition.type != AlertConditionType.RELATIVE_DECREASE
                and check_current_interval
                and threshold.bounds.upper is None
            ),
        )

    def extract(self, calculation_result: InsightResult) -> ExtractionResult:
        is_non_time_series = _is_non_time_series_trend(self.query)
        has_breakdown = _has_breakdown(self.query)
        interval_type = None if is_non_time_series else self.query.interval
        if (empty := self._empty_result(calculation_result, has_breakdown, interval_type)) is not None:
            return empty
        if self.ongoing_needs_upper_threshold:
            raise AlertExtractionError(ONGOING_PERIOD_NEEDS_UPPER_THRESHOLD_MESSAGE)

        # A clipped query's trailing point is complete: anchor on it instead of skipping back one
        # more period, while keeping is_current_interval false so breach wording stays "previous".
        series = self._to_series(
            calculation_result,
            has_breakdown,
            is_non_time_series,
            anchor_last_point=self.anchor_is_current or query_excludes_incomplete_periods(self.query),
            is_current_interval=self.anchor_is_current,
        )
        # subject/framed use the ExtractionResult defaults ("The insight value", framed).
        return apply_evaluation_delay(
            ExtractionResult(
                series=series,
                is_breakdown=has_breakdown,
                interval_type=interval_type,
                value_formatter=self.value_formatter,
                truncated=has_breakdown and bool(calculation_result.has_more),
            ),
            delay=self.delay,
            minimum_points=1 if self.condition.type == AlertConditionType.ABSOLUTE_VALUE else 2,
            timezone=self.timezone,
        )

    def _empty_result(
        self, calculation_result: InsightResult, has_breakdown: bool, interval_type: IntervalType | None
    ) -> ExtractionResult | None:
        """A ``None`` result means the query layer swallowed an error — raise to avoid a misfire.
        An empty result means no data, treated as a 0 value compared against the threshold (this
        can fire a breach, e.g. a lower-bound alert)."""
        if calculation_result.result is None:
            raise RuntimeError(f"No results found for insight with alert id = {self.alert_id}")
        if not calculation_result.result:
            # The window includes the delayed interval, so no rows still means that interval is zero.
            return ExtractionResult(
                series=[zero_sentinel_series()],
                is_breakdown=has_breakdown,
                interval_type=interval_type,
                framed=not self.delay,
                empty_query_result=True,
                value_formatter=self.value_formatter,
            )
        return None

    def _to_series(
        self,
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
            results = [
                cast(dict[str, Any], _pick_series_result(self.config.series_index, calculation_result, self.query))
            ]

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


BreachSide = Literal["lower", "upper"]


@frozen
class ThresholdDecision:
    breach: BreachSide | None
    compared_dates: frozenset[str]

    @property
    def breached(self) -> bool:
        return self.breach is not None


def threshold_decision(
    settings: TrendsThresholdSettings, query: object, calculation_result: InsightResult
) -> ThresholdDecision:
    extraction = _PreparedExtraction.of(settings, query)
    extracted = extraction.extract(calculation_result)
    evaluation = evaluate_threshold(extracted, extraction.condition, extraction.threshold)
    return ThresholdDecision(
        breach=_breach_side(extraction.threshold, evaluation.value) if evaluation.breaches else None,
        compared_dates=frozenset(
            point.date
            for series in extracted.series
            for point in compared_points(series, extraction.condition)
            if point.date is not None
        ),
    )


def _breach_side(threshold: InsightThreshold, breached_value: float | None) -> BreachSide:
    lower = threshold.bounds.lower if threshold.bounds else None
    return "lower" if lower is not None and breached_value is not None and breached_value < lower else "upper"


def _breakdown_identity(result: dict[str, Any]) -> str:
    """The series and the raw breakdown value, which the formatted label can merge across rows."""
    return json.dumps(
        [result.get("order"), result.get("breakdown_value")], separators=(",", ":"), ensure_ascii=False, default=str
    )
