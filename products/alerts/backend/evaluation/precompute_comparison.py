import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal

import structlog
import posthoganalytics
from clickhouse_driver.errors import ServerException
from temporalio.exceptions import CancelledError

from posthog.schema import AlertCondition, InsightThreshold, TrendsAlertConfig, TrendsQuery

from posthog.hogql.constants import HogQLGlobalSettings

from posthog.caching.insight_result import InsightResult
from posthog.dataclasses import frozen
from posthog.errors import (
    CHQueryErrorQueryWasCancelled,
    QueryErrorCategory,
    classify_query_error,
    look_up_clickhouse_error_code_meta,
)
from posthog.event_usage import groups
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.apply_dashboard_filters import dashboard_filter_from_dict
from posthog.models.team import Team
from posthog.models.user import User

from products.alerts.backend.evaluation.attempt_budget import attempt_outlasts
from products.alerts.backend.evaluation.contract import AlertExtractionError
from products.alerts.backend.evaluation.delay import DelayedEvaluationUnavailable
from products.alerts.backend.evaluation.query_slot import QuerySlotFull
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts.backend.precompute_comparison_request import (
    SHADOW_ATTEMPT_MARGIN_SECONDS,
    SHADOW_BUILD_BUDGET_SECONDS,
    SHADOW_READ_MAX_SECONDS,
    SHADOW_REQUEST_MAX_BYTES,
    PrecomputeComparisonRequest,
    PrecomputeComparisonThreshold,
)
from products.alerts_platform.backend.facade.payload import payload_bytes
from products.product_analytics.backend.facade.contracts import (
    PrecomputeAsServed,
    PrecomputedValues,
    PrecomputeOutcome,
    PrecomputeUnavailable,
)
from products.product_analytics.backend.facade.queries import (
    TrendsQueryRunner,
    calculate_with_precompute,
    compared_precomputed_values,
    precompute_shadow_enabled,
)

logger = structlog.get_logger(__name__)

SHADOW_COMPARISON_EVENT = "alert series values shadow compared"

AlertKind = Literal["threshold", "detector"]
ShadowOutcome = Literal["match", "mismatch", "partial", "unavailable", "error", "served"]
_ALERT_KINDS_WITH_A_REPLAYED_DECISION: frozenset[AlertKind] = frozenset({"threshold"})
_CANCELLATION = (CancelledError, CHQueryErrorQueryWasCancelled)


@frozen
class ShadowComparison:
    outcome: ShadowOutcome
    reason: str | None = None
    buckets_compared: int = 0
    buckets_missing: int = 0
    buckets_differing: int = 0
    buckets_live_below_stored: int = 0
    max_abs_difference: float = 0.0
    max_rel_difference: float = 0.0
    newest_difference_hours_back: int | None = None
    freshly_built: bool = False
    features: tuple[str, ...] = ()
    decision_changed: bool | None = None
    decision_unknown: str | None = None
    as_served_buckets: int | None = None
    as_served_split_bucket: bool | None = None
    as_served_settled_hours: float | None = None

    @property
    def compared_values(self) -> bool:
        return self.outcome in ("match", "mismatch", "partial")


@frozen
class _ComparedCheck:
    alert_id: str
    calculation_interval: str | None
    alert_kind: str
    insight_kind: str
    live_cached: bool | None = None
    live_duration_ms: int | None = None
    not_served_reason: str | None = None
    partly_served: bool = False

    @classmethod
    def of_request(cls, request: PrecomputeComparisonRequest) -> "_ComparedCheck":
        return cls(
            alert_id=request.alert_id,
            calculation_interval=request.calculation_interval,
            alert_kind=request.alert_kind,
            insight_kind="trends",
            live_cached=request.live_cached,
            live_duration_ms=request.live_duration_ms,
            not_served_reason=request.not_served_reason,
            partly_served=request.partly_served,
        )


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
    precomputed: PrecomputedValues | PrecomputeUnavailable, live: list[Any]
) -> ShadowComparison:
    if isinstance(precomputed, PrecomputeUnavailable):
        return ShadowComparison(outcome="unavailable", reason=precomputed.reason.value)
    features = tuple(sorted(feature.value for feature in precomputed.features))
    series = live[0]
    live_by_bucket = {datetime.fromisoformat(day): value for day, value in zip(series["days"], series["data"])}
    compared = {
        bucket: (float(live_by_bucket[bucket]), stored)
        for bucket, stored in precomputed.values.items()
        if bucket in live_by_bucket
    }
    missing = len(precomputed.values) - len(compared)
    if not compared:
        return ShadowComparison(
            outcome="unavailable",
            reason="no_overlapping_buckets",
            buckets_missing=missing,
            freshly_built=precomputed.freshly_built,
            features=features,
        )
    differing = {bucket: (live, stored) for bucket, (live, stored) in compared.items() if live != stored}
    outcome: ShadowOutcome
    if differing:
        outcome = "mismatch"
    elif missing:
        outcome = "partial"
    else:
        outcome = "match"
    return ShadowComparison(
        outcome=outcome,
        buckets_compared=len(compared),
        buckets_missing=missing,
        buckets_differing=len(differing),
        buckets_live_below_stored=sum(1 for live, stored in differing.values() if live < stored),
        max_abs_difference=max((abs(live - stored) for live, stored in differing.values()), default=0.0),
        max_rel_difference=max(
            (abs(live - stored) / max(abs(live), 1.0) for live, stored in differing.values()), default=0.0
        ),
        newest_difference_hours_back=round((max(live_by_bucket) - max(differing)).total_seconds() / 3600)
        if differing
        else None,
        freshly_built=precomputed.freshly_built,
        features=features,
    )


@frozen
class RequestedComparison:
    """A shadow comparison that a check asked for. The check sends it on to run after its record."""

    alert: AlertConfiguration
    query: TrendsQuery
    filters_override: dict | None
    calculation_result: InsightResult
    alert_kind: AlertKind
    outcome: PrecomputeOutcome

    def deferred(self, *, live_duration_ms: int | None) -> PrecomputeComparisonRequest | None:
        """The comparison to run after the check, or None when the query or the live result alone settles it.

        A comparison settled here is recorded here, because it runs no query.
        """
        live = self.calculation_result.result
        try:
            if self.outcome.fully_served or (
                self.outcome.partly_served and not precompute_shadow_enabled(self.alert.team)
            ):
                self._record_without_query(ShadowComparison(outcome="served"), live_duration_ms)
                return None
            if self.outcome.mode == "live":
                if self.outcome.reason is not None:
                    self.skip(self.outcome.reason.value, live_duration_ms=live_duration_ms)
                return None
            if not live:
                self.skip("no_live_result", live_duration_ms=live_duration_ms)
                return None
            request = self._request(live[0], live_duration_ms)
            if payload_bytes(request) <= SHADOW_REQUEST_MAX_BYTES:
                return request
        except _CANCELLATION:
            raise
        except Exception as err:
            _capture(err, self.alert.team_id, str(self.alert.id))
            self._record_without_query(ShadowComparison(outcome="error", reason=type(err).__name__), live_duration_ms)
            return None
        self.skip("request_too_large", live_duration_ms=live_duration_ms)
        return None

    def skip(self, reason: str, *, live_duration_ms: int | None) -> None:
        self._record_without_query(ShadowComparison(outcome="unavailable", reason=reason), live_duration_ms)

    def _record_without_query(self, comparison: ShadowComparison, live_duration_ms: int | None) -> None:
        _record(self.alert.team, self._compared_check(live_duration_ms), comparison)

    def _compared_check(self, live_duration_ms: int | None) -> _ComparedCheck:
        return _ComparedCheck(
            alert_id=str(self.alert.id),
            calculation_interval=self.alert.calculation_interval,
            alert_kind=self.alert_kind,
            insight_kind="trends",
            live_cached=self.calculation_result.is_cached,
            live_duration_ms=live_duration_ms,
            not_served_reason=self._not_served_reason,
            partly_served=self.outcome.partly_served,
        )

    @property
    def _not_served_reason(self) -> str | None:
        reason = self.outcome.reason
        return reason.value if self.outcome.mode != "live" and reason is not None else None

    def _request(self, series: dict[str, Any], live_duration_ms: int | None) -> PrecomputeComparisonRequest:
        check = self._compared_check(live_duration_ms)
        return PrecomputeComparisonRequest(
            alert_id=check.alert_id,
            calculation_interval=check.calculation_interval,
            created_by_id=self.alert.created_by_id,
            alert_kind=check.alert_kind,
            query=self.query.model_dump(mode="json"),
            filters_override=self.filters_override,
            live_days=tuple(str(day) for day in series.get("days") or ()),
            live_values=tuple(float(value) for value in series.get("data") or ()),
            live_cached=check.live_cached,
            live_duration_ms=check.live_duration_ms,
            not_served_reason=check.not_served_reason,
            partly_served=check.partly_served,
            threshold=self._threshold,
        )

    @property
    def _threshold(self) -> PrecomputeComparisonThreshold | None:
        if self.alert_kind != "threshold" or self.alert.threshold is None:
            return None
        return PrecomputeComparisonThreshold(
            config=TrendsAlertConfig.model_validate(self.alert.config).model_dump(mode="json"),
            condition=AlertCondition.model_validate(self.alert.condition).model_dump(mode="json"),
            configuration=InsightThreshold.model_validate(self.alert.threshold.configuration).model_dump(mode="json"),
            evaluation_delay_intervals=self.alert.evaluation_delay_intervals,
        )


def compare_after_check(
    team: Team, request: PrecomputeComparisonRequest, query_slot: Callable[[], AbstractContextManager[object]]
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
        elif _timed_out(err):
            comparison = ShadowComparison(outcome="unavailable", reason="query_timed_out")
        else:
            _capture(err, team.pk, request.alert_id)
            comparison = ShadowComparison(outcome="error", reason=type(err).__name__)
    _record(
        team,
        _ComparedCheck.of_request(request),
        comparison,
        duration_ms=round((time.monotonic() - started) * 1000),
    )


def _compare_in(
    team: Team, request: PrecomputeComparisonRequest, query_slot: Callable[[], AbstractContextManager[object]]
) -> ShadowComparison:
    user = User.objects.filter(pk=request.created_by_id).first() if request.created_by_id is not None else None
    runner = effective_trends_runner(team, TrendsQuery.model_validate(request.query), request.filters_override, user)
    try:
        # The build and the read are ClickHouse queries, so they count against the caller's query cap.
        with query_slot():
            precomputed = compared_precomputed_values(runner, wait_timeout_seconds=SHADOW_BUILD_BUDGET_SECONDS)
    except QuerySlotFull:
        return ShadowComparison(outcome="unavailable", reason="no_query_slot")
    comparison = compare_precomputed_values(precomputed, [{"days": request.live_days, "data": request.live_values}])
    if request.partly_served and comparison.compared_values:
        return ShadowComparison(outcome="served", freshly_built=comparison.freshly_built, features=comparison.features)
    if not comparison.compared_values or not isinstance(precomputed, PrecomputedValues):
        return comparison
    return _with_decision(team, request, precomputed, comparison)


def _with_decision(
    team: Team, request: PrecomputeComparisonRequest, precomputed: PrecomputedValues, comparison: ShadowComparison
) -> ShadowComparison:
    from products.alerts.backend.evaluation.trends import (  # noqa: PLC0415
        ThresholdDecision,
        TrendsThresholdSettings,
        threshold_decision,
    )

    as_served = precomputed.as_served
    if request.threshold is None or as_served is None:
        return comparison
    checked = {datetime.fromisoformat(day) for day in request.live_days}
    split_checked = as_served.split_bucket in checked
    comparison = replace(
        comparison,
        as_served_settled_hours=as_served.settled_hours,
        as_served_buckets=len(as_served.stored_buckets & checked) + split_checked,
        as_served_split_bucket=split_checked,
    )
    if not comparison.as_served_buckets:
        return replace(comparison, decision_unknown="not_served")
    settings = TrendsThresholdSettings(
        alert_id=request.alert_id,
        config=request.threshold.config,
        condition=request.threshold.condition,
        threshold=request.threshold.configuration,
        evaluation_delay_intervals=request.threshold.evaluation_delay_intervals,
        base_currency=team.base_currency,
        timezone=team.timezone,
    )

    def decided(values: tuple[float, ...]) -> ThresholdDecision:
        return threshold_decision(settings, request.query, _as_result(request.live_days, values))

    try:
        live = decided(request.live_values)
        if live.compared_dates & _split_without_stored_value(request, precomputed.values, as_served):
            return replace(comparison, decision_unknown="split_bucket")
        decision_changed = any(
            decided(values).breach != live.breach
            for values in _as_served_candidates(request, precomputed.values, as_served)
        )
    except _CANCELLATION:
        raise
    except (AlertExtractionError, DelayedEvaluationUnavailable) as err:
        return replace(comparison, decision_unknown=type(err).__name__)
    except Exception as err:
        _capture(err, team.pk, request.alert_id)
        return replace(comparison, decision_unknown=type(err).__name__)
    return replace(comparison, decision_changed=decision_changed)


def _split_without_stored_value(
    request: PrecomputeComparisonRequest, stored: dict[datetime, float], as_served: PrecomputeAsServed
) -> set[str]:
    if as_served.split_bucket is None or as_served.split_bucket in stored:
        return set()
    return {day for day in request.live_days if datetime.fromisoformat(day) == as_served.split_bucket}


def _as_served_candidates(
    request: PrecomputeComparisonRequest, stored: dict[datetime, float], as_served: PrecomputeAsServed
) -> list[tuple[float, ...]]:
    buckets = [datetime.fromisoformat(day) for day in request.live_days]
    split_from_events = tuple(
        stored.get(bucket, live) if bucket in as_served.stored_buckets else live
        for bucket, live in zip(buckets, request.live_values)
    )
    split_from_stored = tuple(
        stored.get(bucket, value) if bucket == as_served.split_bucket else value
        for bucket, value in zip(buckets, split_from_events)
    )
    return [values for values in dict.fromkeys((split_from_events, split_from_stored)) if values != request.live_values]


def _as_result(days: tuple[str, ...], values: tuple[float, ...]) -> InsightResult:
    return InsightResult(
        result=[{"label": "", "days": list(days), "data": list(values)}],
        last_refresh=None,
        cache_key=None,
        is_cached=False,
        timezone=None,
    )


def _timed_out(err: Exception) -> bool:
    if isinstance(err, ClickHouseQueryTimeOut):
        return True
    return isinstance(err, ServerException) and look_up_clickhouse_error_code_meta(err).name == "TIMEOUT_EXCEEDED"


def _capture(err: Exception, team_id: int, alert_id: str) -> None:
    capture_exception(
        err, {"feature": "alerts", "phase": "series_values_shadow", "team_id": team_id, "alert_id": alert_id}
    )


# The shadow comparisons that the check in progress asked for. A build can take a minute, so a caller
# that wants them collects them during the check and runs each one after the check is recorded, in a
# query slot of its own. Without a collector nothing is shadowed.
_requested: ContextVar[list[RequestedComparison] | None] = ContextVar("series_values_shadow_requests", default=None)


@contextmanager
def collecting_shadow_comparisons() -> Iterator[list[RequestedComparison]]:
    requested: list[RequestedComparison] = []
    token = _requested.set(requested)
    try:
        yield requested
    finally:
        _requested.reset(token)


def _rerun_within_attempt(calculate: Callable[[], InsightResult]) -> Callable[[], InsightResult]:
    calls = 0

    def run() -> InsightResult:
        nonlocal calls
        calls += 1
        if calls > 1 and not attempt_outlasts(0):
            raise CancelledError("The attempt has no time left to run the check again on events.")
        return calculate()

    return run


def calculate_alert_trends(
    alert: AlertConfiguration | None,
    query: TrendsQuery,
    filters_override: dict | None,
    *,
    alert_kind: AlertKind,
    calculate: Callable[[], InsightResult],
) -> InsightResult:
    requested = _requested.get()
    if alert is None or requested is None:
        return calculate()
    result, outcome = calculate_with_precompute(
        alert.team,
        query,
        _rerun_within_attempt(calculate),
        filters_override=filters_override,
        may_serve=alert_kind in _ALERT_KINDS_WITH_A_REPLAYED_DECISION,
    )
    requested.append(
        RequestedComparison(
            alert=alert,
            query=query,
            filters_override=filters_override,
            calculation_result=result,
            alert_kind=alert_kind,
            outcome=outcome,
        )
    )
    return result


def record_unsupported_insight_kind(alert: AlertConfiguration, insight_kind: str) -> None:
    if _requested.get() is None or not precompute_shadow_enabled(alert.team):
        return
    _record(
        alert.team,
        _ComparedCheck(
            alert_id=str(alert.id),
            calculation_interval=alert.calculation_interval,
            alert_kind="detector" if alert.detector_config else "threshold",
            insight_kind=insight_kind,
        ),
        ShadowComparison(outcome="unavailable", reason="unsupported_insight_kind"),
    )


def _record(team: Team, check: _ComparedCheck, comparison: ShadowComparison, *, duration_ms: int | None = None) -> None:
    try:
        posthoganalytics.capture(
            event=SHADOW_COMPARISON_EVENT,
            distinct_id=str(team.uuid),
            properties={
                "outcome": comparison.outcome,
                "reason": comparison.reason,
                "buckets_compared": comparison.buckets_compared,
                "buckets_missing": comparison.buckets_missing,
                "buckets_differing": comparison.buckets_differing,
                "buckets_live_below_stored": comparison.buckets_live_below_stored,
                "max_abs_difference": comparison.max_abs_difference,
                "max_rel_difference": comparison.max_rel_difference,
                "newest_difference_hours_back": comparison.newest_difference_hours_back,
                "features": list(comparison.features),
                "alert_id": check.alert_id,
                "calculation_interval": check.calculation_interval,
                "alert_kind": check.alert_kind,
                "insight_kind": check.insight_kind,
                "duration_ms": duration_ms,
                "freshly_built": comparison.freshly_built,
                "live_cached": check.live_cached,
                "live_duration_ms": check.live_duration_ms,
                "not_served_reason": check.not_served_reason,
                "partly_served": check.partly_served,
                "decision_changed": comparison.decision_changed,
                "decision_unknown": comparison.decision_unknown,
                "as_served_buckets": comparison.as_served_buckets,
                "as_served_split_bucket": comparison.as_served_split_bucket,
                "as_served_settled_hours": comparison.as_served_settled_hours,
            },
            groups=groups(team.organization, team),
        )
    except _CANCELLATION:
        raise
    except Exception:
        logger.exception("alert_series_values_shadow_record_failed", team_id=team.pk, alert_id=check.alert_id)
