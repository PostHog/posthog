import re
from typing import Any

from rest_framework.exceptions import ValidationError

from .common import ALREADY_DONE, lookup, record

RESET_GOAL_EPISODE = {
    "flat_periods": 0,
    "flat_counted_through": None,
    "episode": None,
    "episode_state": None,
    "episode_candidate": None,
    "opportunity_episode": None,
}


def validate_goal_text(text: str) -> None:
    text = text.strip()
    if not text or len(text) > 90:
        raise ValidationError("Write a goal of up to 90 characters.")
    if any(character.isdigit() for character in text):
        raise ValidationError("Write the goal without numbers.")
    if re.search(
        r"[,;:\r\n]|[.!?]\s+\S|\b(?:so that|because|which means|in order to)\b"
        r"|\b(?:and|or)\s+(?:improve|reduce|increase|lower|raise|keep|protect|track|grow|maintain)\b",
        text,
        re.I,
    ):
        raise ValidationError("Write the goal as one short clause, like “Improve signup conversion”.")


def add_goal(state: dict, goal: dict, now: str) -> None:
    goals = state["topic"]["goals"]
    if any(item["id"] == goal["id"] for item in goals):
        raise ValidationError(ALREADY_DONE)
    validate_goal_text(goal["text"])
    if not goal["insight"]:
        raise ValidationError("Choose a saved insight in this project.")
    has_primary = any(item["role"] == "primary" for item in goals)
    if goal["role"] == "primary" and has_primary:
        raise ValidationError("This Hog already has a primary goal.")
    if goal["role"] == "secondary" and not has_primary:
        raise ValidationError("Add a primary goal before adding secondary goals.")
    goals.append(
        {
            **goal,
            "revision": 1,
            "baseline": None,
            "baseline_requested": False,
            "trend": None,
            "flat_periods": 0,
            "episode": None,
            "suggested_rhythm": None,
        }
    )
    record(state, now, "User", "Topic", f"Added the goal “{goal['text']}”.", [{"GoalAdded": goal["id"]}])


def clear_trigger(state: dict, goal_id: str, *, keep_measures: bool = False) -> None:
    triggers = state.setdefault("pending_goal_research", [])
    triggers[:] = [
        trigger
        for trigger in triggers
        if trigger["goal_id"] != goal_id or (keep_measures and trigger["mode"] == "measure")
    ]


def _revise(state: dict, goal: dict, *, reset_baseline: bool) -> None:
    goal.update(
        revision=goal["revision"] + 1,
        trend=None,
        suggested_rhythm=None,
        volume_shift_periods=0,
        **RESET_GOAL_EPISODE,
    )
    if reset_baseline:
        goal.update(baseline=None, baseline_requested=False, rhythm_dismissed_at_value=None)
        goal.pop("query_key", None)
    clear_trigger(state, goal["id"])


def _set_role(state: dict, goal: dict, role: str) -> None:
    if goal["role"] == role:
        return
    if role == "secondary":
        raise ValidationError("Choose another goal to make primary.")
    primary = next(item for item in state["topic"]["goals"] if item["role"] == "primary")
    primary["role"] = "secondary"
    goal["role"] = "primary"
    _revise(state, primary, reset_baseline=False)
    _revise(state, goal, reset_baseline=False)


def apply(state: dict, command: dict[str, Any], now: str) -> bool:
    kind = command["kind"]
    if kind == "AddGoal":
        add_goal(
            state,
            {key: command[key] for key in ("id", "text", "insight", "better_when", "role", "rhythm", "rhythm_pending")},
            now,
        )
        return True
    if kind == "StoreGoalChecks":
        for measurement in command["measurements"]:
            goal = lookup(state["topic"]["goals"], measurement["goal"], "goal")
            revision = goal["revision"]
            goal.update(measurement["update"])
            if measurement["replace_trigger"]:
                clear_trigger(
                    state, goal["id"], keep_measures=measurement["update"].get("revision", goal["revision"]) == revision
                )
            if trigger := measurement.get("trigger"):
                pending = state.setdefault("pending_goal_research", [])
                if all(row["id"] != trigger["id"] for row in pending):
                    pending.append(trigger)
                    if proposal_id := trigger.get("proposal_id"):
                        state["goal_proposals"][proposal_id]["measure_trigger"] = trigger["id"]
        return True
    if kind not in {
        "EditGoal",
        "DismissGoalRhythm",
        "SetGoalInsight",
        "SetGoalRole",
        "SetGoalDirection",
        "SetGoalRhythm",
        "RemoveGoal",
        "AcceptGoalBaseline",
    }:
        return False

    goals = state["topic"]["goals"]
    goal = lookup(goals, command["goal"], "goal")
    match kind:
        case "EditGoal":
            validate_goal_text(command["text"])
            changed_insight = goal["insight"]["short_id"] != command["insight"]["short_id"]
            period = command.get("period")
            changed_rhythm = bool(period and (goal["rhythm"]["period"] != period or goal["rhythm_pending"]))
            if changed_insight or changed_rhythm or goal["better_when"] != command["better_when"]:
                _revise(state, goal, reset_baseline=changed_insight or changed_rhythm)
            goal.update(text=command["text"], insight=command["insight"], better_when=command["better_when"])
            if period:
                _set_person_period(goal, period)
            elif changed_insight and goal["rhythm"]["source"] != "person":
                goal.update(rhythm=command["rhythm"], rhythm_pending=command["rhythm_pending"])
            message = "Updated the goal."
        case "DismissGoalRhythm":
            if goal.get("suggested_rhythm") is None:
                return True
            goal.update(suggested_rhythm=None, rhythm_dismissed_at_value=(goal["trend"] or {}).get("value"))
            message = "Dismissed the suggested rhythm."
        case "SetGoalInsight":
            if goal["insight"]["short_id"] != command["insight"]["short_id"]:
                _revise(state, goal, reset_baseline=True)
                if goal["rhythm"]["source"] != "person":
                    goal.update(rhythm=command["rhythm"], rhythm_pending=command["rhythm_pending"])
            goal["insight"] = command["insight"]
            message = "Changed the goal’s insight."
        case "SetGoalDirection":
            if goal["better_when"] != command["better_when"]:
                goal["better_when"] = command["better_when"]
                _revise(state, goal, reset_baseline=False)
            message = "Changed what counts as better for the goal."
        case "SetGoalRole":
            _set_role(state, goal, command["role"])
            message = "Changed the goal’s role."
        case "SetGoalRhythm":
            if goal["rhythm"]["period"] != command["period"] or goal["rhythm_pending"]:
                _revise(state, goal, reset_baseline=True)
            _set_person_period(goal, command["period"])
            message = "Changed the goal’s rhythm."
        case "AcceptGoalBaseline":
            if not goal["baseline"]:
                raise ValidationError("I’m still learning the normal range.")
            goal["baseline_requested"] = True
            message = "I’ll learn a new normal range at my next check."
        case "RemoveGoal":
            promote = command.get("promote")
            if goal["role"] == "primary" and len(goals) > 1:
                if not promote or promote == goal["id"]:
                    raise ValidationError("Choose another primary goal before removing this one.")
                _set_role(state, lookup(goals, promote, "goal"), "primary")
            elif promote:
                raise ValidationError("Choose a replacement only when removing the primary goal.")
            goals.remove(goal)
            clear_trigger(state, goal["id"])
            message = "Removed the goal."
        case _:
            raise AssertionError(kind)
    record(state, now, "User", "Topic", message, [{"TopicUpdated": state["topic"]["id"]}])
    return True


def _set_person_period(goal: dict, period: str) -> None:
    goal.update(
        rhythm={"period": period, "source": "person"},
        rhythm_pending=False,
        suggested_rhythm=None,
        rhythm_dismissed_at_value=None,
        volume_shift_periods=0,
    )
