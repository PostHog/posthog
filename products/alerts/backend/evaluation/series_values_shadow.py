import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Literal

import structlog
import posthoganalytics
from temporalio.exceptions import CancelledError

from posthog.schema import ChartDisplayType, TrendsQuery

from posthog.hogql.constants import HogQLGlobalSettings

from posthog.caching.insight_result import InsightResult
from posthog.dataclasses import frozen
from posthog.errors import CHQueryErrorQueryWasCancelled, QueryErrorCategory, classify_query_error
from posthog.event_usage import groups
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.apply_dashboard_filters import dashboard_filter_from_dict
from posthog.hogql_queries.utils.breakdowns import has_breakdown_filter
from posthog.models.team import Team
from posthog.models.user import User

from products.alerts.backend.evaluation.attempt_budget import attempt_outlasts
from products.alerts.backend.evaluation.query_slot import QuerySlotFull
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts.backend.platform_series_values_shadow_detail import (
    SHADOW_ATTEMPT_MARGIN_SECONDS,
    SHADOW_BUILD_BUDGET_SECONDS,
    SHADOW_READ_MAX_SECONDS,
    SHADOW_REQUEST_MAX_BYTES,
    SeriesValuesShadowRequest,
)
from products.alerts_platform.backend.facade.payload import payload_bytes
from products.product_analytics.backend.facade.contracts import (
    PrecomputedSeriesValues,
    SeriesValuesFeature,
    SeriesValuesUnavailable,
)
from products.product_analytics.backend.facade.queries import (
    TrendsQueryRunner,
    precomputed_series_values,
    serving_ready_series_values,
)

logger = structlog.get_logger(__name__)

SERIES_VALUES_PRECOMPUTE_FLAG = "alerts-series-values-precompute"
SERIES_VALUES_SERVE_FLAG = "alerts-series-values-serve"
SHADOW_COMPARISON_EVENT = "alert series values shadow compared"

AlertKind = Literal["threshold", "detector"]
ShadowOutcome = Literal["match", "mismatch", "partial", "unavailable", "error"]
_CANCELLATION = (CancelledError, CHQueryErrorQueryWasCancelled)


@frozen
class ShadowComparison:
    outcome: ShadowOutcome
    reason: str | None = None
    buckets_compared: int = 0
    buckets_missing: int = 0
    max_abs_difference: float = 0.0
    freshly_built: bool = False
    features: tuple[str, ...] = ()


def _read_flag[T](team: Team, key: str, read: Callable[..., T]) -> T | None:
    try:
        return read(
            key,
            str(team.uuid),
            groups={
                "organization": str(team.organization_id),
                "project": str(team.id),
            },
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id), "uuid": str(team.uuid)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    except _CANCELLATION:
        raise
    except Exception as err:
        capture_exception(err, {"feature": "alerts", "phase": "series_values_flag_check", "team_id": team.pk})
        return None


def _flag_enabled(team: Team, key: str) -> bool:
    return bool(_read_flag(team, key, posthoganalytics.feature_enabled))


def _served_features(team: Team) -> frozenset[SeriesValuesFeature]:
    result = _read_flag(team, SERIES_VALUES_SERVE_FLAG, posthoganalytics.get_feature_flag_result)
    if result is None or not result.enabled:
        return frozenset()
    try:
        if not isinstance(result.payload, list):
            raise TypeError("the payload is not a list")
        return frozenset(SeriesValuesFeature(kind) for kind in result.payload)
    except (TypeError, ValueError):
        logger.warning("series_values_serve_payload_invalid", team_id=team.pk, payload=result.payload)
        return frozenset()


def _shadow_covers_result_shape(query: TrendsQuery) -> bool:
    # The shadow validates one result series. Comparisons, formulas and specialized displays can return more.
    trends = query.trendsFilter
    return (
        len(query.series) == 1
        and not has_breakdown_filter(query.breakdownFilter)
        and not (query.compareFilter and query.compareFilter.compare)
        and not (trends and (trends.formulaNodes or trends.formulas or trends.formula))
        and (
            not trends
            or trends.display
            in (
                None,
                ChartDisplayType.AUTO,
                ChartDisplayType.ACTIONS_LINE_GRAPH,
                ChartDisplayType.ACTIONS_AREA_GRAPH,
                ChartDisplayType.ACTIONS_BAR,
                ChartDisplayType.ACTIONS_STACKED_BAR,
                ChartDisplayType.ACTIONS_UNSTACKED_BAR,
            )
        )
    )


def calculate_alert_trends(
    alert: AlertConfiguration | None,
    query: TrendsQuery,
    filters_override: dict | None,
    *,
    alert_kind: AlertKind,
    calculate: Callable[[], InsightResult],
) -> InsightResult:
    if alert is None:
        return calculate()

    if not query.modifiers and _shadow_covers_result_shape(query) and (served_features := _served_features(alert.team)):
        try:
            with serving_ready_series_values(served_features) as served:
                result = calculate()
        except Exception as err:
            if not (served() and _retries_live(err)):
                raise
            capture_exception(
                err,
                {
                    "feature": "alerts",
                    "phase": "series_values_serve",
                    "team_id": alert.team_id,
                    "alert_id": str(alert.id),
                    "served_features": sorted(served_features),
                },
            )
            result = calculate()
        else:
            # A serving-cache hit may also contain stored values. Neither is an independent shadow baseline.
            if served() or result.is_cached:
                return result
    else:
        result = calculate()

    compare_series_values_shadow(alert, query, filters_override, result, alert_kind=alert_kind)
    return result


def _retries_live(err: Exception) -> bool:
    if isinstance(err, _CANCELLATION) or classify_query_error(err) in (
        QueryErrorCategory.RATE_LIMITED,
        QueryErrorCategory.QUERY_PERFORMANCE_ERROR,
    ):
        return False
    return attempt_outlasts(0)


def effective_trends_runner(
    team: Team, query: TrendsQuery, filters_override: dict | None, user: User | None
) -> TrendsQueryRunner:
    runner = TrendsQueryRunner(
        query=query,
        team=team,
        user=user,
        hogql_settings=HogQLGlobalSettings(max_execution_time=SHADOW_READ_MAX_SECONDS),
    )
    if filters_override:
        runner.apply_dashboard_filters(dashboard_filter_from_dict(filters_override))
    return runner


def compare_precomputed_values(
    precomputed: PrecomputedSeriesValues | SeriesValuesUnavailable, live: list[Any]
) -> ShadowComparison:
    if isinstance(precomputed, SeriesValuesUnavailable):
        return ShadowComparison(outcome="unavailable", reason=precomputed.reason.value)
    features = tuple(sorted(feature.value for feature in precomputed.features))
    series = live[0]
    live_by_bucket = {datetime.fromisoformat(day): value for day, value in zip(series["days"], series["data"])}
    differences = [
        abs(float(live_by_bucket[bucket]) - stored)
        for bucket, stored in precomputed.values.items()
        if bucket in live_by_bucket
    ]
    missing = len(precomputed.values) - len(differences)
    if not differences:
        return ShadowComparison(
            outcome="unavailable",
            reason="no_overlapping_buckets",
            buckets_missing=missing,
            freshly_built=precomputed.freshly_built,
            features=features,
        )
    largest = max(differences)
    outcome: ShadowOutcome
    if largest != 0:
        outcome = "mismatch"
    elif missing:
        outcome = "partial"
    else:
        outcome = "match"
    return ShadowComparison(
        outcome=outcome,
        buckets_compared=len(differences),
        buckets_missing=missing,
        max_abs_difference=largest,
        freshly_built=precomputed.freshly_built,
        features=features,
    )


@frozen
class ShadowComparisonRequest:
    """A shadow comparison that a check asked for. The check sends it on to run after its record."""

    alert: AlertConfiguration
    query: TrendsQuery
    filters_override: dict | None
    calculation_result: InsightResult
    alert_kind: AlertKind

    def deferred(self, *, live_duration_ms: int | None) -> SeriesValuesShadowRequest | None:
        """The comparison to run after the check, or None when the live result alone settles it.

        A comparison the live result settles is recorded here, because it runs no query.
        """
        live = self.calculation_result.result
        if not live:
            self.skip("no_live_result", live_duration_ms=live_duration_ms)
        elif len(live) > 1:
            # The comparison takes the first series of both results. An alert on a result with several
            # may watch another one, and a match on the first would say nothing about it.
            self.skip("multiple_series", live_duration_ms=live_duration_ms)
        else:
            try:
                request = self._request(live[0], live_duration_ms)
                if payload_bytes(request) <= SHADOW_REQUEST_MAX_BYTES:
                    return request
            except _CANCELLATION:
                raise
            except Exception as err:
                _capture(err, self.alert.team_id, str(self.alert.id))
                self._record_without_query(
                    ShadowComparison(outcome="error", reason=type(err).__name__), live_duration_ms
                )
                return None
            self.skip("request_too_large", live_duration_ms=live_duration_ms)
        return None

    def skip(self, reason: str, *, live_duration_ms: int | None) -> None:
        self._record_without_query(ShadowComparison(outcome="unavailable", reason=reason), live_duration_ms)

    def _record_without_query(self, comparison: ShadowComparison, live_duration_ms: int | None) -> None:
        _record(
            self.alert.team,
            str(self.alert.id),
            self.alert.calculation_interval,
            self.alert_kind,
            "trends",
            comparison,
            live_cached=self.calculation_result.is_cached,
            live_duration_ms=live_duration_ms,
        )

    def _request(self, series: dict[str, Any], live_duration_ms: int | None) -> SeriesValuesShadowRequest:
        return SeriesValuesShadowRequest(
            alert_id=str(self.alert.id),
            calculation_interval=self.alert.calculation_interval,
            created_by_id=self.alert.created_by_id,
            alert_kind=self.alert_kind,
            query=self.query.model_dump(mode="json"),
            filters_override=self.filters_override,
            live_days=tuple(str(day) for day in series.get("days") or ()),
            live_values=tuple(float(value) for value in series.get("data") or ()),
            live_cached=self.calculation_result.is_cached,
            live_duration_ms=live_duration_ms,
        )


def compare_after_check(
    team: Team, request: SeriesValuesShadowRequest, query_slot: Callable[[], AbstractContextManager[object]]
) -> None:
    """Runs a comparison a recorded check asked for in the slot `query_slot` gives, and records how it ended."""
    started = time.monotonic()
    try:
        if not attempt_outlasts(SHADOW_BUILD_BUDGET_SECONDS + SHADOW_ATTEMPT_MARGIN_SECONDS):
            # A build that starts without its budget left can outlive the attempt, and keep its query slot after it.
            comparison = ShadowComparison(outcome="unavailable", reason="attempt_out_of_time")
        else:
            comparison = _compare_in(team, request, query_slot)
    except CancelledError:
        raise
    except CHQueryErrorQueryWasCancelled:
        # A query cancelled while the attempt runs on was cancelled by someone else, such as an operator.
        if not attempt_outlasts(0):
            raise
        comparison = ShadowComparison(outcome="unavailable", reason="query_cancelled")
    except Exception as err:
        if classify_query_error(err) == QueryErrorCategory.RATE_LIMITED:
            comparison = ShadowComparison(outcome="unavailable", reason="capacity")
        else:
            _capture(err, team.pk, request.alert_id)
            comparison = ShadowComparison(outcome="error", reason=type(err).__name__)
    _record(
        team,
        request.alert_id,
        request.calculation_interval,
        request.alert_kind,
        "trends",
        comparison,
        duration_ms=round((time.monotonic() - started) * 1000),
        live_cached=request.live_cached,
        live_duration_ms=request.live_duration_ms,
    )


def _compare_in(
    team: Team, request: SeriesValuesShadowRequest, query_slot: Callable[[], AbstractContextManager[object]]
) -> ShadowComparison:
    user = User.objects.filter(pk=request.created_by_id).first() if request.created_by_id is not None else None
    runner = effective_trends_runner(team, TrendsQuery.model_validate(request.query), request.filters_override, user)
    try:
        # The build and the read are ClickHouse queries, so they count against the caller's query cap.
        with query_slot():
            precomputed = precomputed_series_values(runner, wait_timeout_seconds=SHADOW_BUILD_BUDGET_SECONDS)
    except QuerySlotFull:
        return ShadowComparison(outcome="unavailable", reason="no_query_slot")
    return compare_precomputed_values(precomputed, [{"days": request.live_days, "data": request.live_values}])


def _capture(err: Exception, team_id: int, alert_id: str) -> None:
    capture_exception(
        err, {"feature": "alerts", "phase": "series_values_shadow", "team_id": team_id, "alert_id": alert_id}
    )


# The shadow comparisons that the check in progress asked for. A build can take a minute, so a caller
# that wants them collects them during the check and runs each one after the check is recorded, in a
# query slot of its own. Without a collector nothing is shadowed.
_requested: ContextVar[list[ShadowComparisonRequest] | None] = ContextVar("series_values_shadow_requests", default=None)


@contextmanager
def collecting_shadow_comparisons() -> Iterator[list[ShadowComparisonRequest]]:
    requested: list[ShadowComparisonRequest] = []
    token = _requested.set(requested)
    try:
        yield requested
    finally:
        _requested.reset(token)


def compare_series_values_shadow(
    alert: AlertConfiguration,
    query: TrendsQuery,
    filters_override: dict | None,
    calculation_result: InsightResult,
    *,
    alert_kind: AlertKind,
) -> None:
    requested = _requested.get()
    if requested is not None and _flag_enabled(alert.team, SERIES_VALUES_PRECOMPUTE_FLAG):
        requested.append(
            ShadowComparisonRequest(
                alert=alert,
                query=query,
                filters_override=filters_override,
                calculation_result=calculation_result,
                alert_kind=alert_kind,
            )
        )


def record_unsupported_insight_kind(alert: AlertConfiguration, insight_kind: str) -> None:
    if _requested.get() is None or not _flag_enabled(alert.team, SERIES_VALUES_PRECOMPUTE_FLAG):
        return
    _record(
        alert.team,
        str(alert.id),
        alert.calculation_interval,
        "detector" if alert.detector_config else "threshold",
        insight_kind,
        ShadowComparison(outcome="unavailable", reason="unsupported_insight_kind"),
    )


def _record(
    team: Team,
    alert_id: str,
    calculation_interval: str | None,
    alert_kind: str,
    insight_kind: str,
    comparison: ShadowComparison,
    *,
    duration_ms: int | None = None,
    live_cached: bool | None = None,
    live_duration_ms: int | None = None,
) -> None:
    try:
        posthoganalytics.capture(
            event=SHADOW_COMPARISON_EVENT,
            distinct_id=str(team.uuid),
            properties={
                "outcome": comparison.outcome,
                "reason": comparison.reason,
                "buckets_compared": comparison.buckets_compared,
                "buckets_missing": comparison.buckets_missing,
                "max_abs_difference": comparison.max_abs_difference,
                "features": list(comparison.features),
                "alert_id": alert_id,
                "calculation_interval": calculation_interval,
                "alert_kind": alert_kind,
                "insight_kind": insight_kind,
                "duration_ms": duration_ms,
                "freshly_built": comparison.freshly_built,
                "live_cached": live_cached,
                "live_duration_ms": live_duration_ms,
            },
            groups=groups(team.organization, team),
        )
    except _CANCELLATION:
        raise
    except Exception:
        logger.exception("alert_series_values_shadow_record_failed", team_id=team.pk, alert_id=alert_id)
