"""Build JSON-serializable insight payloads for subscription delivery history.

``SubscriptionDelivery.content_snapshot`` is built in two layers so the shape
lives here only:

1. :func:`build_initial_content_snapshot` — top-level ``dashboard`` / ``insights`` /
   ``total_insight_count`` when the delivery row is created (minimal per-insight
   rows: ``id``, ``short_id``, ``name``).
2. :func:`build_insight_delivery_snapshot` — per-exported-insight payload (same
   core keys plus ``dashboard_tile_id``, ``query_hash``, cache/results fields).
   The workflow merges these into ``content_snapshot`` on finalize; keep the
   overlapping keys aligned when changing either builder.
"""

from __future__ import annotations

from typing import Any

import orjson
import structlog
from pydantic_core import to_jsonable_python

from posthog.hogql.constants import LimitContext

from posthog.api.services.query import ExecutionMode, PlannedQuery
from posthog.caching.calculate_results import (
    calculate_cache_key,
    calculate_for_query_based_insight,
    calculate_planned_query_based_insight,
    plan_query_based_insight,
)
from posthog.caching.insight_result import InsightResult, NothingInCacheResult
from posthog.models import Team, User
from posthog.models.utils import strip_null_bytes
from posthog.query_creator_access import CreatorLeftOrganizationError, assert_creator_can_run

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.dashboards.backend.facade.contracts import DashboardInsightTileSummary, DashboardSummary
from products.product_analytics.backend.facade.models import Insight
from products.subscriptions.backend.models.subscription import Subscription
from products.subscriptions.backend.temporal.results_summarizer import is_time_series_query
from products.subscriptions.backend.temporal.types import MISSING_QUERY_ERROR_TYPE, safe_error_message

logger = structlog.get_logger(__name__)


def _json_safe_value(val: Any) -> Any:
    """Coerce to JSONField-safe Python (dict/list/scalars); unknown types use fallback, not pass-through."""
    return to_jsonable_python(val, fallback=lambda x: str(x))


def build_initial_content_snapshot(subscription: Subscription) -> dict[str, Any]:
    """Skeleton ``content_snapshot`` persisted when a delivery row is created.

    Must stay consistent with the keys :func:`build_insight_delivery_snapshot`
    sets for each insight (``id``, ``short_id``, ``name``).
    """
    content_snapshot: dict[str, Any] = {
        "dashboard": None,
        "insights": [],
        "total_insight_count": 0,
    }
    if subscription.dashboard:
        content_snapshot["dashboard"] = {
            "id": subscription.dashboard.id,
            "name": subscription.dashboard.name,
        }
    if subscription.insight:
        content_snapshot["insights"] = [
            {
                "id": subscription.insight.id,
                "short_id": str(subscription.insight.short_id),
                "name": subscription.insight.name or subscription.insight.derived_name or "",
                "description": subscription.insight.description or "",
            }
        ]
    return content_snapshot


def _serialize_insight_result(result: InsightResult) -> dict[str, Any]:
    # Coerce NaN / ±Inf to null via orjson — Postgres JSONB rejects the bare tokens that stdlib
    # json.dumps (Django JSONField's default encoder) emits for non-finite floats.
    # `default=str` covers types orjson doesn't serialize natively (notably Decimal) the way
    # DjangoJSONEncoder would have, so switching encoders is a no-op for non-finite-float payloads.
    dumped = orjson.dumps(
        {
            "result": result.result,
            "columns": result.columns,
            "types": result.types,
            "resolved_date_range": _json_safe_value(result.resolved_date_range),
            "last_refresh": result.last_refresh.isoformat() if result.last_refresh else None,
            "is_cached": result.is_cached,
            "timezone": result.timezone,
            "has_more": result.has_more,
            "query_status": _json_safe_value(result.query_status),
        },
        default=str,
    )
    parsed = orjson.loads(dumped)
    # Query results can carry NUL bytes from upstream data, and Django's JSONField serializes a NUL
    # to a unicode escape that Postgres text/jsonb columns reject — failing the whole delivery write
    # with a DataError. So we strip NUL before returning, but only when one is actually present:
    #
    # - Cost: result.result is arbitrary ClickHouse output and can reach several MB; strip_null_bytes
    #   rebuilds the entire dict/list tree, so running it on every delivery (nearly none carry a NUL)
    #   would be pure waste. The gate is a single byte scan over the buffer we already serialized.
    # - Correctness: orjson always emits a real NUL as an escape sequence (JSON forbids a raw control
    #   byte), including inside object keys, so the check never misses a genuine NUL. It can only
    #   over-trigger on literal escape text in the data, which is harmless — the walk then finds none.
    #
    # The AI-report path scrubs unconditionally instead, since those payloads are small (see
    # the strip_null_bytes calls in ai_subscription/activities.py).
    if b"\\u0000" in dumped:
        parsed = strip_null_bytes(parsed)
    return parsed


def _insight_snapshot_base_metadata(*, insight: Insight, tile: DashboardInsightTileSummary | None) -> dict[str, Any]:
    return {
        "id": insight.id,
        "short_id": str(insight.short_id),
        "name": insight.name or insight.derived_name or "",
        "description": insight.description or "",
        "dashboard_tile_id": tile.id if tile is not None else None,
    }


def _default_query_hash(
    *, tile: DashboardInsightTileSummary | None, insight: Insight, dashboard: DashboardSummary | None
) -> str | None:
    """Best-effort hash from layout target before execution (may be replaced by ``cache_key`` later)."""
    query_hash = calculate_cache_key(insight, dashboard=dashboard if tile is not None else None)
    if query_hash is None:
        query_hash = insight.filters_hash
    return query_hash


def _extract_value_format(query_json: Any) -> dict[str, Any] | None:
    """Pull the trends Y-axis format (duration, percentage, prefix/postfix) from a query.

    The summarizer uses this to render metric values the way the chart does, so the AI
    summary reads "4d 4h" instead of a raw "360000". Returns None when no non-default
    format is configured. Mirrors the trendsFilter fields read by
    frontend/src/lib/insights/aggregationAxisFormat.ts.
    """
    if not isinstance(query_json, dict):
        return None
    source = query_json.get("source", query_json)
    if not isinstance(source, dict):
        return None
    trends_filter = source.get("trendsFilter")
    if not isinstance(trends_filter, dict):
        return None

    axis_format = trends_filter.get("aggregationAxisFormat")
    prefix = trends_filter.get("aggregationAxisPrefix")
    postfix = trends_filter.get("aggregationAxisPostfix")
    value_format: dict[str, Any] = {}
    if axis_format:
        value_format["format"] = axis_format
    if prefix:
        value_format["prefix"] = prefix
    if postfix:
        value_format["postfix"] = postfix
    return value_format or None


def _has_comparison_enabled(query_json: Any) -> bool:
    """True if the insight has 'Compare to previous period' turned on.

    Used to help the AI summary suggest enabling the overlay when it would
    make the insight easier to interpret, without nagging when it is already
    configured. Handles TrendsQuery / LifecycleQuery / StickinessQuery and
    the DataVisualizationNode wrapper shape.
    """
    if not isinstance(query_json, dict):
        return False
    source = query_json.get("source", query_json)
    if not isinstance(source, dict):
        return False
    compare_filter = source.get("compareFilter")
    return bool(isinstance(compare_filter, dict) and compare_filter.get("compare"))


def _failed_query_fields(*, insight: Insight, team: Team, error: Exception) -> dict[str, Any]:
    logger.exception(
        "subscription_insight_snapshot.query_failed",
        insight_id=insight.id,
        team_id=team.id,
    )
    return {
        "query_results": None,
        "cache_key": None,
        # str(e) can echo offending query data, so scrub it like the result payload. The UI
        # renders human_readable_error (safe subset) instead of message.
        "query_error": {
            "type": type(error).__name__,
            "message": strip_null_bytes(str(error)),
            "human_readable_error": safe_error_message(error),
        },
    }


def _execute_and_serialize_insight_query(
    *,
    insight: Insight,
    team: Team,
    dashboard: DashboardSummary | None,
    user: User | None,
    planned: PlannedQuery | None,
) -> dict[str, Any]:
    """Run cache/calculate path and return snapshot fields to merge (``query_*`` / ``cache_key`` only)."""
    # Same rule as the export: no query runs for an owner who left or who cannot view the insight.
    try:
        assert_creator_can_run(user, team, dashboard.access_ref if dashboard is not None else None, insight)
    except (CreatorLeftOrganizationError, UserAccessControlError) as error:
        # Both messages are ours and name no query data, so they are safe to show as they are.
        return {
            "query_results": None,
            "cache_key": None,
            "query_error": {"type": type(error).__name__, "message": str(error), "human_readable_error": str(error)},
        }
    try:
        if planned is None:
            insight_result = calculate_for_query_based_insight(
                insight,
                team=team,
                dashboard=dashboard,
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                user=user,
            )
        else:
            insight_result = calculate_planned_query_based_insight(
                insight,
                planned,
                team=team,
                dashboard=dashboard,
                execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
                user=user,
                cache_age_seconds=None,
                analytics_props=None,
            )
    except Exception as e:
        return _failed_query_fields(insight=insight, team=team, error=e)

    if isinstance(insight_result, NothingInCacheResult):
        out: dict[str, Any] = {
            "query_results": None,
            "query_error": {
                "type": "cache_miss",
                "message": "No synchronous result (async or cache-only response)",
                # Static, audience-safe: a cold cache is a routine condition, not an internal error.
                "human_readable_error": "No cached result was available for this insight.",
            },
        }
        if insight_result.cache_key:
            out["query_hash"] = insight_result.cache_key
            out["cache_key"] = insight_result.cache_key
        else:
            out["cache_key"] = None
        return out

    ck = insight_result.cache_key
    out = {
        "query_results": _serialize_insight_result(insight_result),
        "cache_key": ck,
    }
    if ck:
        out["query_hash"] = ck
    return out


def build_insight_delivery_snapshot(
    *,
    insight: Insight,
    team: Team,
    dashboard: DashboardSummary | None,
    tile: DashboardInsightTileSummary | None,
    user: User | None,
) -> dict[str, Any]:
    """Metadata + query hash + serialized query results for one exported insight.

    Core fields (``id``, ``short_id``, ``name``) match :func:`build_initial_content_snapshot`
    so workflow merges do not contradict the row created at delivery start.
    """
    base = _insight_snapshot_base_metadata(insight=insight, tile=tile)
    base["query_hash"] = _default_query_hash(tile=tile, insight=insight, dashboard=dashboard)

    planned = None
    if insight.query is not None:
        try:
            planned = plan_query_based_insight(
                insight,
                team=team,
                dashboard=dashboard,
                user=user,
                user_access_control=None,
                filters_override=None,
                variables_override=None,
                tile_filters_override=None,
                allow_raw_results=False,
                limit_context=LimitContext.QUERY_ASYNC,
            )
        except Exception as e:
            return {**base, **_failed_query_fields(insight=insight, team=team, error=e)}
    query_json: Any = planned.query if planned is not None else insight.query
    if query_json is None:
        base["query_results"] = None
        base["cache_key"] = None
        base["query_error"] = {
            "type": MISSING_QUERY_ERROR_TYPE,
            "message": "Insight has no query",
            "human_readable_error": "This insight has no query to run.",
        }
        base["comparison_enabled"] = False
        base["value_format"] = None
        return base

    base["comparison_enabled"] = _has_comparison_enabled(query_json)
    base["value_format"] = _extract_value_format(query_json)
    source = query_json.get("source") or query_json
    if is_time_series_query(source.get("kind")):
        base["interval"] = source.get("interval") or "day"
    if source.get("kind") == "EventsQuery":
        # Event lists omit resolved_date_range; weekly delivery must not imply a weekly data window.
        base["query_date_range"] = {
            "date_from": source.get("after") or "-24h",
            "date_to": source.get("before") or "now",
        }
    base.update(
        _execute_and_serialize_insight_query(
            insight=insight,
            team=team,
            dashboard=dashboard,
            user=user,
            planned=planned,
        )
    )
    return base
