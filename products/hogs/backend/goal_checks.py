from datetime import datetime, time, timedelta
from math import isclose, isfinite
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import structlog
from pydantic import BaseModel
from rest_framework.exceptions import NotFound, PermissionDenied, Throttled, ValidationError

from posthog.schema import FunnelVizType

from posthog.hogql.constants import LimitContext

from posthog.api.services.query import ExecutionMode, process_query_dict
from posthog.dataclasses import frozen
from posthog.query_creator_access import CreatorLeftOrganizationError, assert_creator_can_run

from products.access_control.backend.facade.user_access_control import UserAccessControl, UserAccessControlError
from products.hogs.backend.delegation import start_child
from products.hogs.backend.facade.contracts import GoalCheckResult
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import Topic
from products.hogs.backend.replication import apply_command
from products.product_analytics.backend.facade.api import viewable_saved_queries

logger = structlog.get_logger(__name__)

PERIOD_DAYS = 7
MIN_VOLUME = 20
MIN_CHANGE = 0.1
CHECK_INTERVAL = 600
INVESTIGATION_INTERVAL = timedelta(days=7)
UNSUPPORTED = "This insight type cannot be compared yet."
TIME_TO_CONVERT_UNSUPPORTED = "Time to convert funnels cannot be compared yet. Link the step funnel instead."
NOT_ENOUGH_DATA = "Not enough data yet."
MISSING_INSIGHT = "This saved insight is no longer available."
QUERY_FAILED = "Could not read this insight. Try again later."


@frozen
class _GoalMeasurement:
    current: float | None = None
    previous: float | None = None
    previous_volume: float | None = None
    reason: str | None = None


def _finite(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _trend_value(source: dict, rows: list) -> float | None:
    totals: list[float] = []
    filters = source.get("trendsFilter") or {}
    formula = any(filters.get(key) for key in ("formula", "formulas", "formulaNodes"))
    cumulative = filters.get("display") == "ActionsLineGraphCumulative"
    for row in rows:
        if row.get("order", 0) != 0 or row.get("compare_label") == "previous":
            continue
        if (total := _finite(row.get("aggregated_value"))) is not None:
            totals.append(total)
        elif formula and (total := _finite(row.get("count"))) is not None:
            totals.append(total)
        elif data := row.get("data"):
            values = [_finite(value) for value in (data[-1:] if cumulative else data)]
            if any(value is None for value in values):
                return None
            totals.append(sum(value for value in values if value is not None))
    return _finite(sum(totals)) if totals else None


def _funnel_value(rows: list, filters: dict) -> tuple[float | None, float | None]:
    steps = [step for step in rows if isinstance(step, dict) and step.get("compare_label") != "previous"]
    if filters.get("funnelVizType") == FunnelVizType.TRENDS:
        if len(steps) != 1:
            return None, None
        entrants = _finite(sum(steps[0].get("reached_from_step_count") or []))
        converted = _finite(sum(steps[0].get("reached_to_step_count") or []))
    else:
        start = filters.get("funnelFromStep") or 0
        end = filters.get("funnelToStep")
        if end is None:
            end = len(steps) - 1
        if not 0 <= start < end < len(steps):
            return None, None
        entrants, converted = _finite(steps[start].get("count")), _finite(steps[end].get("count"))
    return (converted / entrants if entrants and converted is not None else None), entrants


def _read_period(
    topic: Topic, query: dict, source: dict, end: datetime, access: UserAccessControl
) -> tuple[float | None, float | None]:
    date_range = {
        **(source.get("dateRange") or {}),
        "date_from": (end - timedelta(days=PERIOD_DAYS)).isoformat(),
        "date_to": (end - timedelta(microseconds=1)).isoformat(),
        "explicitDate": True,
        "excludeIncompletePeriods": False,
    }
    ranged_source = {**source, "dateRange": date_range}
    if source["kind"] == "FunnelsQuery":
        ranged_source.pop("breakdownFilter", None)
    ranged_query = {**query, "source": ranged_source} if source is not query else ranged_source
    response = process_query_dict(
        topic.team,
        ranged_query,
        user=topic.owner,
        user_access_control=access,
        limit_context=LimitContext.QUERY_ASYNC,
        execution_mode=ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE,
    )
    data = response.model_dump() if isinstance(response, BaseModel) else response
    if not isinstance(data, dict):
        raise ValueError(QUERY_FAILED)
    if data.get("error") or not isinstance(data.get("results"), list):
        raise ValueError(QUERY_FAILED)
    if source["kind"] == "FunnelsQuery":
        return _funnel_value(data["results"], source.get("funnelsFilter") or {})
    value = _trend_value(source, data["results"])
    return value, value


def _measurements(topic: Topic, query: dict, end: datetime, access: UserAccessControl) -> _GoalMeasurement:
    source = query.get("source") or query
    if not isinstance(source, dict):
        return _GoalMeasurement(reason=UNSUPPORTED)
    kind = source.get("kind")
    if kind not in {"TrendsQuery", "FunnelsQuery"}:
        return _GoalMeasurement(reason=UNSUPPORTED)
    if kind == "FunnelsQuery":
        viz = (source.get("funnelsFilter") or {}).get("funnelVizType")
        if viz == FunnelVizType.TIME_TO_CONVERT:
            return _GoalMeasurement(reason=TIME_TO_CONVERT_UNSUPPORTED)
        if viz not in (None, FunnelVizType.STEPS, FunnelVizType.TRENDS):
            return _GoalMeasurement(reason=UNSUPPORTED)
    try:
        current, _ = _read_period(topic, query, source, end, access)
        previous, previous_volume = _read_period(topic, query, source, end - timedelta(days=PERIOD_DAYS), access)
    except Exception:
        logger.exception("hogs_goal_insight_query_failed", topic_id=str(topic.pk))
        return _GoalMeasurement(reason=QUERY_FAILED)
    return _GoalMeasurement(current=current, previous=previous, previous_volume=previous_volume)


def _trends(topic: Topic, goals: list[dict], now: datetime) -> list[tuple[dict, dict]]:
    team, owner = topic.team, topic.owner
    short_ids = {insight["short_id"] for goal in goals if (insight := goal.get("insight"))}
    queries = {row.short_id: row.query for row in viewable_saved_queries(team=team, user=owner, short_ids=short_ids)}
    access = UserAccessControl(user=owner, team=team, organization_id=str(team.organization_id))
    today = now.astimezone(team.timezone_info).date()
    end = datetime.combine(today, time.min, tzinfo=team.timezone_info)
    measurements = {short_id: _measurements(topic, query, end, access) for short_id, query in queries.items()}
    trends = []
    for goal in goals:
        short_id = (goal.get("insight") or {}).get("short_id")
        measurement = measurements.get(short_id) or _GoalMeasurement(reason=MISSING_INSIGHT)
        current, previous = measurement.current, measurement.previous
        change = _finite((current - previous) / previous) if current is not None and previous else None
        reason = measurement.reason
        trend = {"current": current, "previous": previous, "change_pct": change}
        if reason or change is None or (measurement.previous_volume or 0) < MIN_VOLUME:
            direction = "unknown"
            trend["reason"] = reason or NOT_ENOUGH_DATA
        elif abs(change) < MIN_CHANGE and not isclose(abs(change), MIN_CHANGE):
            direction = "flat"
        else:
            went_up = change > 0
            direction = "better" if went_up == (goal.get("better_when", "up") == "up") else "worse"
        trends.append(
            (goal, {**trend, "direction": direction, "period_days": PERIOD_DAYS, "checked_at": now.isoformat()})
        )
    return trends


def _changed(trend: dict, previous: dict, now: datetime) -> bool:
    checked_at = parse_datetime(previous.get("checked_at", ""))
    return (
        checked_at is None
        or now - checked_at >= timedelta(days=1)
        or any(trend.get(key) != previous.get(key) for key in trend.keys() | previous.keys() if key != "checked_at")
    )


def _investigate(topic: Topic, goal: dict, trend: dict, now: datetime) -> bool:
    last = parse_datetime(goal.get("investigated_at", ""))
    if last and now - last < INVESTIGATION_INTERVAL:
        return False
    insight = goal["insight"]
    brief = (
        f"Goal: {goal['text']}\n"
        f"Saved insight: {insight['name']} (/project/{topic.team_id}/insights/{insight['short_id']}).\n"
        f"Last {PERIOD_DAYS} complete days: {trend['current']:.6g}. "
        f"Previous {PERIOD_DAYS} days: {trend['previous']:.6g}. "
        f"Change: {trend['change_pct']:+.1%}. "
        f"{'Higher' if goal.get('better_when', 'up') == 'up' else 'Lower'} is better for this goal.\n\n"
        "Investigate why the goal got worse using PostHog data. Save at most 3 facts with sources. "
        "Finish with one clear recommended next step or one question for the person. Do not add goals."
    )
    turn = topic.turns.filter(target_message_id__isnull=True).order_by("-id").first()
    try:
        with transaction.atomic():
            start_child(topic, turn, uuid4(), f"Find why {goal['text']} got worse", brief, goal_id=goal["id"])
    except (ValidationError, PermissionDenied):
        return False
    return True


@transaction.atomic
def _store(topic: Topic, trends: list[tuple[dict, dict]], now: datetime) -> GoalCheckResult:
    lock_owner(topic.owner_id)
    topic.refresh_from_db()
    if topic.deleted or topic.archived:
        return GoalCheckResult(checked=0, updated=0, investigations=0)
    current = {goal["id"]: goal for goal in topic.state["topic"]["goals"]}
    updates = []
    checked = investigations = 0
    for before, trend in trends:
        goal = current.get(before["id"])
        if goal is None or any(goal.get(key) != before.get(key) for key in ("insight", "better_when", "trend")):
            continue
        checked += 1
        previous = goal.get("trend") or {}
        if not _changed(trend, previous, now):
            continue
        update = {"goal": goal["id"], "trend": trend}
        if trend["direction"] == "worse" and previous.get("direction") != "worse":
            if _investigate(topic, goal, trend, now):
                investigations += 1
                update["investigated_at"] = now.isoformat()
        updates.append(update)
    if updates:
        apply_command(topic.team_id, topic.owner, uuid4(), topic.pk, {"kind": "SetGoalTrends", "trends": updates})
    return GoalCheckResult(checked=checked, updated=len(updates), investigations=investigations)


def check_goals(team_id: int, owner_id: int, topic_id: UUID) -> GoalCheckResult:
    topic = (
        Topic.objects.for_team(team_id)
        .select_related("team", "owner")
        .filter(pk=topic_id, owner_id=owner_id, archived=False, deleted=False)
        .first()
    )
    if topic is None:
        raise NotFound("This Hog is unavailable or archived.")
    try:
        assert_creator_can_run(topic.owner, topic.team)
    except (CreatorLeftOrganizationError, UserAccessControlError) as error:
        raise NotFound("This Hog is unavailable or archived.") from error
    if not cache.add(f"hogs:check-goals:{topic_id}", 1, CHECK_INTERVAL):
        raise Throttled(wait=CHECK_INTERVAL, detail="Check again in a few minutes.")
    now = timezone.now()
    goals = topic.state.get("topic", {}).get("goals", [])
    return (
        _store(topic, _trends(topic, goals, now), now)
        if goals
        else GoalCheckResult(checked=0, updated=0, investigations=0)
    )
