from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from django.conf import settings
from django.core.cache import cache

import structlog
import posthoganalytics
from dateutil.parser import isoparse
from temporalio.exceptions import CancelledError

from posthog.schema import ChartDisplayType, TrendsQuery

from posthog.caching.utils import last_refresh_from_cached_result
from posthog.dataclasses import frozen
from posthog.errors import QueryErrorCategory, classify_query_error
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.apply_dashboard_filters import apply_dashboard_filters, dashboard_filter_from_dict
from posthog.models.team import Team

from products.product_analytics.backend.facade.contracts import (
    PrecomputedSeriesValues,
    SeriesValuesBlocker as Blocker,
    SeriesValuesFeature as Feature,
    SeriesValuesMode,
    SeriesValuesOutcome,
    SeriesValuesUnavailable,
)
from products.product_analytics.backend.hogql_queries.trends.series_values_rewrite import (
    SeriesValuesRewrite,
    precomputed_series_values,
    rewriting_series_values,
    series_values_blocker,
)
from products.product_analytics.backend.hogql_queries.trends.trends_query_runner import (
    TrendsQueryRunner,
    series_values_cache_variant,
)

logger = structlog.get_logger(__name__)

SERIES_VALUES_SERVE_FLAG = "series-values-serve"
SERIES_VALUES_SHADOW_FLAG = "alerts-series-values-precompute"
PROPOSED_SETTLED_HOURS = 6


class _Cacheable(Protocol):
    @property
    def is_cached(self) -> bool: ...

    @property
    def cache_key(self) -> str | None: ...


@frozen
class _Trust:
    kinds: frozenset[Feature]
    settled_hours: float


def _stops_the_caller(err: Exception) -> bool:
    return isinstance(err, CancelledError) or classify_query_error(err) in (
        QueryErrorCategory.CANCELLED,
        QueryErrorCategory.RATE_LIMITED,
    )


def _flag[T](team: Team, key: str, read: Callable[..., T]) -> T | None:
    try:
        return read(
            key,
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id), "uuid": str(team.uuid)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    except Exception as err:
        if _stops_the_caller(err):
            raise
        capture_exception(err, {"feature": "series_values", "phase": "flag_check", "team_id": team.pk})
        return None


def _trust(team: Team) -> _Trust | None:
    flag = _flag(team, SERIES_VALUES_SERVE_FLAG, posthoganalytics.get_feature_flag_result)
    if flag is None or not flag.enabled:
        return None
    payload = flag.payload if isinstance(flag.payload, dict) else {}
    kinds, settled_hours = payload.get("kinds"), payload.get("settled_hours")
    try:
        if not isinstance(kinds, list) or not kinds:
            raise TypeError("the payload does not list kinds")
        if isinstance(settled_hours, bool) or not isinstance(settled_hours, int | float) or settled_hours <= 0:
            raise TypeError("the payload does not give settled_hours")
        return _Trust(kinds=frozenset(Feature(kind) for kind in kinds), settled_hours=settled_hours)
    except (TypeError, ValueError):
        logger.warning("series_values_serve_payload_invalid", team_id=team.pk, payload=flag.payload)
        return None


def _effective_query(team: Team, query: TrendsQuery, filters_override: dict[str, Any] | None) -> TrendsQuery:
    if not filters_override:
        return query
    return apply_dashboard_filters(query.model_copy(deep=True), dashboard_filter_from_dict(filters_override), team)


@contextmanager
def _serving(trust: _Trust) -> Iterator[SeriesValuesRewrite]:
    variant = series_values_cache_variant.set(f":series_values:{','.join(sorted(trust.kinds))}:{trust.settled_hours:g}")
    try:
        with rewriting_series_values(
            "serve", trusted=trust.kinds, settled_seconds=trust.settled_hours * 3600, build_on_miss=False
        ) as request:
            yield request
    finally:
        series_values_cache_variant.reset(variant)


def _outcome_key(cache_key: str) -> str:
    return f"series_values_outcome:{cache_key}"


def _remember_outcome(team: Team, result: _Cacheable, outcome: SeriesValuesOutcome) -> None:
    calculated_at = last_refresh_from_cached_result(result)
    if not result.cache_key or calculated_at is None:
        return
    reason = outcome.reason.value if outcome.reason else ""
    remembered = reason
    if outcome.mode == "served":
        remembered = f"served:{reason}" if reason else "served"
    try:
        cache.set(
            _outcome_key(result.cache_key),
            {"outcome": remembered, "calculated_at": calculated_at.isoformat()},
            settings.CACHED_RESULTS_TTL,
        )
    except Exception as err:
        if _stops_the_caller(err):
            raise
        capture_exception(err, {"feature": "series_values", "phase": "remember_outcome", "team_id": team.pk})


def _remembered_outcome(team: Team, result: _Cacheable, unserved: SeriesValuesMode) -> SeriesValuesOutcome:
    try:
        remembered = cache.get(_outcome_key(result.cache_key)) if result.cache_key else None
        calculated_at = last_refresh_from_cached_result(result)
        if isinstance(remembered, dict) and isoparse(remembered["calculated_at"]) == calculated_at:
            outcome = remembered["outcome"]
            served = outcome == "served" or outcome.startswith("served:")
            reason = outcome.removeprefix("served").removeprefix(":")
            return SeriesValuesOutcome(
                mode="served" if served else unserved, reason=Blocker(reason) if reason else None
            )
    except Exception as err:
        if _stops_the_caller(err):
            raise
        capture_exception(err, {"feature": "series_values", "phase": "remembered_outcome", "team_id": team.pk})
    return SeriesValuesOutcome(mode="live", reason=Blocker.UNKNOWN_OUTCOME)


def _replayed(err: Exception) -> bool:
    return bool(
        getattr(err, "served_from_query_failure_cache", False) or getattr(err, "served_from_query_single_flight", False)
    )


def _serve[R: _Cacheable](
    team: Team, trust: _Trust, calculate: Callable[[], R], unserved: SeriesValuesMode
) -> tuple[R, SeriesValuesOutcome]:
    with _serving(trust) as request:
        try:
            result = calculate()
        except Exception as err:
            changed_by_serving = request.reads_stored_values or request.raised or _replayed(err)
            if _stops_the_caller(err) or not changed_by_serving:
                raise
            failure = err
        else:
            if result.is_cached:
                return result, _remembered_outcome(team, result, unserved)
            outcome = (
                SeriesValuesOutcome(mode="served", reason=request.unstored[0] if request.unstored else None)
                if request.reads_stored_values
                else SeriesValuesOutcome(mode=unserved, reason=request.declined[0] if request.declined else None)
            )
            _remember_outcome(team, result, outcome)
            return result, outcome
    if not _replayed(failure):
        capture_exception(
            failure,
            {"feature": "series_values", "phase": "serve", "team_id": team.pk, "trusted_kinds": sorted(trust.kinds)},
        )
    return calculate(), SeriesValuesOutcome(mode=unserved, reason=Blocker.SERVE_FAILED)


def series_values_shadow_enabled(team: Team) -> bool:
    return bool(_flag(team, SERIES_VALUES_SHADOW_FLAG, posthoganalytics.feature_enabled))


def compared_series_values(
    runner: TrendsQueryRunner, *, wait_timeout_seconds: float | None = None
) -> PrecomputedSeriesValues | SeriesValuesUnavailable:
    trust = _trust(runner.team)
    settled_hours = trust.settled_hours if trust is not None else PROPOSED_SETTLED_HOURS
    return precomputed_series_values(
        runner,
        wait_timeout_seconds=wait_timeout_seconds,
        as_served_settled_hours=settled_hours if _served_bucket_by_bucket(runner.query) else None,
    )


def _served_bucket_by_bucket(query: TrendsQuery) -> bool:
    trends_filter = query.trendsFilter
    cumulative = bool(trends_filter and trends_filter.display == ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE)
    smoothed = bool(trends_filter and trends_filter.smoothingIntervals and trends_filter.smoothingIntervals > 1)
    return not (query.modifiers or cumulative or smoothed)


def calculate_with_series_values[R: _Cacheable](
    team: Team,
    query: TrendsQuery,
    calculate: Callable[[], R],
    *,
    filters_override: dict[str, Any] | None = None,
) -> tuple[R, SeriesValuesOutcome]:
    trust = _trust(team)
    shadow = series_values_shadow_enabled(team)
    if trust is None and not shadow:
        return calculate(), SeriesValuesOutcome(mode="live")
    try:
        blocker = series_values_blocker(_effective_query(team, query, filters_override))
    except Exception as err:
        if _stops_the_caller(err):
            raise
        capture_exception(err, {"feature": "series_values", "phase": "plan", "team_id": team.pk})
        return calculate(), SeriesValuesOutcome(mode="live")
    if blocker is not None:
        return calculate(), SeriesValuesOutcome(mode="live", reason=blocker)
    unserved: SeriesValuesMode = "shadow" if shadow else "live"
    if trust is None:
        return calculate(), SeriesValuesOutcome(mode=unserved)
    if query.modifiers:
        return calculate(), SeriesValuesOutcome(mode=unserved, reason=Blocker.MODIFIERS)
    return _serve(team, trust, calculate, unserved)
