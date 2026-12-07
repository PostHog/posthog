from datetime import date, datetime, time, timedelta
from hashlib import sha256
from json import dumps
from math import sqrt
from statistics import mean, median
from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.utils import timezone

import structlog
from rest_framework.exceptions import NotFound

from posthog.dataclasses import frozen
from posthog.query_creator_access import CreatorLeftOrganizationError, assert_creator_can_run

from products.access_control.backend.facade.user_access_control import UserAccessControl, UserAccessControlError
from products.hogs.backend.goal_queries import (
    MISSING_INSIGHT,
    GoalQuery,
    Sample,
    Window,
    insight_period,
    mature_end,
    measurement_population,
    measurement_series,
    move,
    unsupported_reason,
)
from products.hogs.backend.goal_segments import PROPERTIES, Comparison, segment_table
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import Topic
from products.hogs.backend.replication import apply_command
from products.product_analytics.backend.facade.api import viewable_saved_queries

logger = structlog.get_logger(__name__)

LEARNING = "Learning the normal range."
OPPORTUNITY_PERIODS = 4
REFERENCE_LOOKBACK_WINDOWS = 6
MEASUREMENT_VERSION = 2


@frozen
class GoalCheckResult:
    checked: int
    updated: int
    pending: int


@frozen
class GoalCheck:
    before: dict
    update: dict
    replace_trigger: bool
    trigger: dict | None = None

    def command(self) -> dict:
        return {
            "goal": self.before["id"],
            "update": self.update,
            "replace_trigger": self.replace_trigger,
            "trigger": self.trigger,
        }


def _min_periods(period: str) -> int:
    return 14 if period == "day" else 6


def _window(end: date, period: str, offset: int = 0) -> Window:
    return Window(start=move(end, period, -offset - 1), end=move(end, period, -offset))


def _history(query: GoalQuery, end: date, period: str, length: int) -> list[Sample]:
    return [query.sample(_window(end, period, offset)) for offset in range(length - 1, -1, -1)]


def _baseline(query: GoalQuery, samples: list[Sample], period: str) -> dict | None:
    needed = _min_periods(period)
    first = next(
        (index for index, row in enumerate(samples) if (row.entrants if query.funnel else row.value)), len(samples)
    )
    window = samples[max(first, len(samples) - needed) :]
    values = [row.value for row in window if row.value is not None]
    if len(values) != needed:
        return None
    center = median(values)
    band = 3 * 1.4826 * median(abs(value - center) for value in values)
    duration = median((row.window.end - row.window.start).days for row in window)
    if query.funnel:
        entrants = median(row.entrants for row in window if row.entrants is not None)
        band = max(band, 2 * sqrt(2 * center * (1 - center) / entrants))
    elif query.plain_count:
        noise = sqrt(2 * center)
        if center <= max(noise, duration):
            return None
        band = max(band, noise)
    representative = min(reversed(window), key=lambda row: abs((row.value or 0) - center))
    return {
        "center": center,
        "band": band,
        "periods": needed,
        "start": window[0].window.start.isoformat(),
        "end": window[-1].window.end.isoformat(),
        "representative": representative.snapshot(),
    }


def _reference_history(query: GoalQuery, end: date, period: str, *, backfill: bool) -> tuple[list[Sample], dict | None]:
    needed = _min_periods(period)
    history = _history(query, end, period, needed)
    baseline = _baseline(query, history, period)
    if baseline is not None or not backfill:
        return history, baseline
    for _ in range(REFERENCE_LOOKBACK_WINDOWS - 1):
        end = history[0].window.start
        if query.funnel or query.plain_count:
            total = query.sample(Window(start=move(end, period, -needed), end=end))
            has_data = total.entrants if query.funnel else total.value
        else:
            has_data = True
        older = (
            _history(query, end, period, needed)
            if has_data
            else [
                Sample(window=_window(end, period, offset), value=None if query.funnel else 0)
                for offset in range(needed - 1, -1, -1)
            ]
        )
        history = older + history
        for start in range(needed - 1, -1, -1):
            window = history[start : start + needed]
            if query.plain_count and not window[-1].value:
                continue
            if baseline := _baseline(query, window, period):
                return history, baseline
    return history, None


def _weekday_cycle(samples: list[Sample]) -> bool:
    profiles = []
    for index in range(0, 28, 7):
        block = samples[index : index + 7]
        if len(block) != 7 or any(row.value is None for row in block):
            return False
        average = mean(row.value or 0 for row in block)
        if average <= 0:
            return False
        profiles.append({row.window.start.weekday(): (row.value or 0) / average for row in block})
    model = {day: median(week[day] for week in profiles[:3]) for day in range(7)}
    amplitude = max(model.values()) - min(model.values())
    return amplitude >= 0.20 and all(
        median(abs(week[day] - model[day]) for day in range(7)) <= max(0.05, amplitude / 4)
        and sum((week[day] >= 1) == (model[day] >= 1) for day in range(7)) >= 5
        for week in profiles
    )


def _derive_period(query: GoalQuery, now: datetime, *, use_insight: bool = True) -> str | None:
    declared = insight_period(query.query) if use_insight else None
    if declared:
        return declared
    daily = _history(query, query.bounds("day", now), "day", 28)
    if _weekday_cycle(daily):
        return "week"
    for period in ("day", "week", "month"):
        needed = _min_periods(period) + 6
        series = daily[-needed:] if period == "day" else _history(query, query.bounds(period, now), period, needed)
        baseline = _baseline(query, series[:-6], period)
        recent = [row.value for row in series[-6:] if row.value is not None]
        if baseline and len(recent) == 6 and abs(median(recent[:3]) - median(recent[3:])) > baseline["band"]:
            return period
    return None


def _direction(value: float | None, baseline: dict | None, better_when: str) -> str:
    if value is None or baseline is None:
        return "learning"
    delta = value - baseline["center"]
    if abs(delta) <= baseline["band"]:
        return "flat"
    return "better" if (delta > 0) == (better_when == "up") else "worse"


def _mode(goal: dict, state: str, previous: str | None) -> str | None:
    if state == "worse":
        return "recover"
    if goal["role"] == "primary" and (state == "better" or state == "flat" and previous == "worse"):
        return "explain"
    return None


def _period_days(period: str, anchor: date, baseline: dict | None) -> int:
    if period == "month" and baseline is not None:
        representative = baseline["representative"]
        return (date.fromisoformat(representative["end"]) - date.fromisoformat(representative["start"])).days
    return (anchor - move(anchor, period, -1)).days


def _episode_update(goal: dict, state: str, latest: Window, days: int, *, accepted: bool) -> dict:
    established = goal.get("episode_state")
    candidate = None
    changed = not established or not goal["episode"] or accepted
    if established != state and not changed:
        if established in {"learning", "unknown", "flat"} or state in {"learning", "unknown"}:
            changed = True
        else:
            previous = goal.get("episode_candidate") or {}
            since = date.fromisoformat(previous["since"]) if previous.get("state") == state else latest.end
            changed = (latest.end - since).days >= days
            if not changed:
                candidate = {"state": state, "since": since.isoformat()}
    episode = (
        str(uuid5(UUID(goal["id"]), f"{goal['revision']}:{state}:{latest.end}:{accepted}"))
        if changed
        else goal["episode"]
    )
    return {
        "episode": episode,
        "episode_state": state if changed else established,
        "episode_candidate": candidate,
    }


def _flat_history(history: list[Sample], baseline: dict | None, better_when: str) -> int:
    streak = 0
    for sample in reversed(history):
        if _direction(sample.value, baseline, better_when) != "flat":
            break
        streak += 1
    return streak


def _flat_update(goal: dict, state: str, window: Window, days: int, history: int) -> tuple[int, str | None]:
    if state != "flat":
        return 0, None
    prior_end = goal.get("flat_counted_through")
    if prior_end is None:
        return history + 1, window.end.isoformat()
    advanced = (window.end - date.fromisoformat(prior_end)).days
    if advanced >= days:
        streak = goal["flat_periods"] + 1 if advanced < 2 * days else 1
        return streak, window.end.isoformat()
    return goal["flat_periods"], prior_end


def _trigger(query: GoalQuery, goal: dict, reference: dict, latest: Sample, episode: str, mode: str) -> dict:
    nearest = Sample(
        window=Window(start=date.fromisoformat(reference["start"]), end=date.fromisoformat(reference["end"])),
        value=reference["value"],
        entrants=reference["entrants"],
        converted=reference["converted"],
    )
    pair = Comparison(before=nearest, after=latest)
    return {
        "id": str(uuid5(UUID(episode), mode)),
        "goal_id": goal["id"],
        "goal_revision": goal["revision"],
        "episode": episode,
        "mode": mode,
        "status": "pending",
        "comparison": pair.snapshot(),
        "population": measurement_population(query.source, query.team),
        "measurement": {
            "insight": goal["insight"],
            "events": measurement_series(query.source),
            "event_property_keys": dict(PROPERTIES),
            "recorded_events": query.plain_count,
        },
        "segments": segment_table(query, goal, pair),
    }


def _query_key(query: GoalQuery) -> str:
    measurement = {
        key: value
        for key, value in query.source.items()
        if key not in {"dateRange", "compareFilter", "breakdownFilter"}
    }
    payload = dumps([measurement, str(query.team.timezone_info), query.team.week_start_day], sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def _rhythm_suggestion(
    query: GoalQuery, now: datetime, goal: dict, latest: Sample, baseline: dict | None, period: str
) -> tuple[int, str | None, float | None]:
    center = baseline["center"] if baseline else None
    if not query.plain_count or not center or latest.value is None or center / 10 < latest.value < center * 10:
        return 0, None, None
    dismissed = goal.get("rhythm_dismissed_at_value")
    if dismissed is not None:
        same_regime = latest.value == dismissed or dismissed / 10 < latest.value < dismissed * 10
        if same_regime:
            return 0, None, dismissed
        return 1, None, None
    old_trend = goal["trend"] or {}
    old_value = old_trend.get("value")
    same_side = old_value is not None and (old_value > center) == (latest.value > center)
    streak = goal.get("volume_shift_periods", 0) + 1 if same_side else 1
    suggestion = goal.get("suggested_rhythm") if same_side else None
    if streak == 3:
        candidate = _derive_period(query, now, use_insight=False)
        if candidate != period:
            suggestion = candidate
    return streak, suggestion, None


def _periods_have(query: GoalQuery, history: list[Sample], baseline: dict | None, needed: int) -> int:
    if baseline:
        return needed
    first = next(
        (index for index, row in enumerate(history) if (row.entrants if query.funnel else row.value)), len(history)
    )
    return min(
        needed,
        sum(
            row.value is not None and (not query.plain_count or row.value > (row.window.end - row.window.start).days)
            for row in history[first:]
        ),
    )


def _check(goal: dict, query: GoalQuery | None, now: datetime, proposals: list[dict]) -> GoalCheck | None:
    reason = unsupported_reason(query.source) if query else MISSING_INSIGHT
    previous = goal["trend"] or {}
    if reason or query is None:
        if previous.get("reason") == reason:
            return None
        trend = {
            "state": "unknown",
            "value": None,
            "unit": None,
            "window": None,
            "checked_at": now.isoformat(),
            "reason": reason,
        }
        return GoalCheck(
            before=goal,
            update={
                "trend": trend,
                "flat_periods": 0,
                "flat_counted_through": None,
                "episode": None,
                "episode_state": None,
                "episode_candidate": None,
                "opportunity_episode": None,
            },
            replace_trigger=True,
        )

    query_key = _query_key(query)
    changed_measure = goal.get("query_key") not in (None, query_key)
    upgrade = bool(previous or goal["baseline"]) and goal.get("measurement_version") != MEASUREMENT_VERSION
    old_goal = goal
    legacy_end = (goal["baseline"] or {}).get("end") if upgrade and not changed_measure else None
    if changed_measure or upgrade:
        goal = {
            **goal,
            "revision": goal["revision"] + 1,
            "baseline": None,
            "trend": None,
            "flat_periods": 0,
            "flat_counted_through": None,
            "episode": None,
            "episode_state": None,
            "episode_candidate": None,
            "opportunity_episode": None,
            "suggested_rhythm": None,
            "rhythm_dismissed_at_value": None,
            "volume_shift_periods": 0,
            "rhythm_pending": goal["rhythm"]["source"] == "derived" if changed_measure else goal["rhythm_pending"],
        }
        previous = {}
    rhythm = goal["rhythm"]
    derived = _derive_period(query, now) if goal["rhythm_pending"] else rhythm["period"]
    period = derived or rhythm["period"]
    anchor = query.bounds(period, now)
    end = query.closed_day(now)
    baseline = goal["baseline"]
    requested = goal["baseline_requested"]
    unit = "percent" if query.funnel else "count"
    if (previous.get("window") or {}).get("end", "") >= end.isoformat() and baseline is not None and not requested:
        if previous.get("unit") != unit:
            trend = {**previous, "unit": unit}
            if previous.get("state") == "learning":
                trend.update(periods_needed=_min_periods(period), periods_have=baseline["periods"])
            return GoalCheck(before=goal, update={"trend": trend}, replace_trigger=False)
        return None

    history = []
    first_reference = baseline is None
    if derived and (first_reference or requested):
        initial_window_start = end - timedelta(days=_period_days(period, anchor, baseline))
        reference_end = anchor if requested else mature_end(query.team, initial_window_start, period)
        if legacy_end and not requested:
            reference_end = date.fromisoformat(legacy_end)
        history, refreshed = _reference_history(query, reference_end, period, backfill=not requested and not legacy_end)
        if refreshed is not None:
            baseline, requested = refreshed, False

    accepted = goal["baseline_requested"] and not requested
    days = _period_days(period, anchor, baseline)
    window = Window(start=end - timedelta(days=days), end=end)
    latest = query.sample(window)
    state = "unknown" if latest.value is None and baseline else _direction(latest.value, baseline, goal["better_when"])
    episode_update = _episode_update(goal, state, window, days, accepted=accepted)
    episode = episode_update["episode"]
    new_episode = goal["episode"] != episode
    prior_flat = _flat_history(history, baseline, goal["better_when"]) if first_reference and not accepted else 0
    streak_goal = {**goal, "flat_counted_through": None} if accepted else goal
    flat_periods, counted_through = _flat_update(streak_goal, state, window, days, prior_flat)
    trend = {
        "state": state,
        "value": latest.value,
        "unit": unit,
        "window": window.snapshot(),
        "checked_at": now.isoformat(),
    }
    if state == "learning":
        needed = _min_periods(period)
        trend.update(
            reason=LEARNING, periods_needed=needed, periods_have=_periods_have(query, history, baseline, needed)
        )
    elif state == "unknown":
        trend["reason"] = "No funnel entrants in this period." if query.funnel else "No result for this period."
    same_window = previous.get("window") == window.snapshot()
    if accepted:
        streak, suggestion, dismissed = 0, None, None
    elif same_window:
        streak, suggestion, dismissed = (
            goal.get("volume_shift_periods", 0),
            goal.get("suggested_rhythm"),
            goal.get("rhythm_dismissed_at_value"),
        )
    else:
        streak, suggestion, dismissed = _rhythm_suggestion(query, now, goal, latest, baseline, period)
    mode = _mode(goal, state, goal.get("episode_state")) if new_episode and not accepted else None
    opportunity_episode = goal.get("opportunity_episode")
    if (
        mode is None
        and not accepted
        and goal["role"] == "primary"
        and state == "flat"
        and episode_update["episode_state"] == "flat"
        and flat_periods >= OPPORTUNITY_PERIODS
        and opportunity_episode != episode
    ):
        mode = "opportunity"
        opportunity_episode = episode
    trigger = _trigger(query, goal, baseline["representative"], latest, episode, mode) if mode and baseline else None
    if latest.value is not None and not changed_measure:
        cutoff = datetime.combine(window.start, time.min, tzinfo=query.team.timezone_info)
        outcome = next(
            (
                row
                for row in proposals
                if row["goal_id"] == goal["id"]
                and row.get("kind") == "change_product"
                and row.get("effect") != "adds_data"
                and row["goal_revision"] == goal["revision"]
                and row["status"] == "completed"
                and row.get("live_at")
                and not row.get("measure_trigger")
                and datetime.fromisoformat(row["live_at"]) < cutoff
            ),
            None,
        )
        if outcome:
            trigger = _trigger(query, goal, outcome["comparison"]["after"], latest, outcome["id"], "measure")
            trigger["proposal_id"] = outcome["id"]
    return GoalCheck(
        before=old_goal,
        update={
            "revision": goal["revision"],
            "measurement_version": MEASUREMENT_VERSION,
            "query_key": query_key,
            "volume_shift_periods": streak,
            "suggested_rhythm": suggestion,
            "rhythm_dismissed_at_value": dismissed,
            "rhythm": {**rhythm, "period": period},
            "rhythm_pending": derived is None,
            "baseline": baseline,
            "baseline_requested": requested,
            "trend": trend,
            **episode_update,
            "opportunity_episode": opportunity_episode,
            "flat_counted_through": counted_through,
            "flat_periods": flat_periods,
        },
        replace_trigger=changed_measure or upgrade or new_episode,
        trigger=trigger,
    )


@transaction.atomic
def _store(topic: Topic, results: list[GoalCheck]) -> GoalCheckResult:
    lock_owner(topic.owner_id)
    topic.refresh_from_db()
    if topic.deleted or topic.archived:
        return GoalCheckResult(checked=0, updated=0, pending=0)
    current = {goal["id"]: goal for goal in topic.state["topic"]["goals"]}
    updates = [result.command() for result in results if current.get(result.before["id"]) == result.before]
    if updates:
        apply_command(
            topic.team_id, topic.owner, uuid4(), topic.pk, {"kind": "StoreGoalChecks", "measurements": updates}
        )
        topic.refresh_from_db(fields=["state"])
    return GoalCheckResult(
        checked=len(current),
        updated=len(updates),
        pending=sum(
            trigger["status"] in {"pending", "submitted"} for trigger in topic.state.get("pending_goal_research", [])
        ),
    )


def check_goals(team_id: int, owner_id: int, topic_id: UUID, *, now: datetime | None = None) -> GoalCheckResult:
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
    goals = topic.state["topic"]["goals"]
    if not any(goal.get("role") == "primary" for goal in goals):
        return GoalCheckResult(checked=0, updated=0, pending=0)
    team, owner = topic.team, topic.owner
    access = UserAccessControl(user=owner, team=team, organization_id=str(team.organization_id))
    queries = {
        row.short_id: GoalQuery(team=team, user=owner, access=access, query=row.query)
        for row in viewable_saved_queries(
            team=team, user=owner, short_ids={goal["insight"]["short_id"] for goal in goals}
        )
    }
    now = now or timezone.now()
    proposals = list(topic.state.get("goal_proposals", {}).values())
    results = []
    for goal in goals:
        try:
            result = _check(goal, queries.get(goal["insight"]["short_id"]), now, proposals)
        except Exception:
            logger.exception("hogs_goal_insight_query_failed", topic_id=str(topic.pk), goal_id=goal["id"])
        else:
            if result is not None:
                results.append(result)
    return _store(topic, results)
