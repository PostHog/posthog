from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

from rest_framework.exceptions import ValidationError

from .common import ALREADY_DONE, lookup, record
from .rules import UNSUPPORTED_RULE, enforced_rule

JsonObject = dict[str, Any]
Actor = str | dict[str, str]
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_WITHDRAWAL = {"RetireDependent", "KeepDependent"}
CHANGED_ELSEWHERE = "This was changed in another tab. Reload to see the latest."


def _topic_changed(state: JsonObject, now: str, text: str, actor: Actor = "User") -> None:
    record(state, now, actor, "Topic", text, [{"TopicUpdated": state["topic"]["id"]}])


def _seen_change(state: JsonObject, kind: str, value: str) -> bool:
    return any(change["kind"] == {kind: value} for change in state["history"])


def _current(fact: JsonObject) -> bool:
    return all(fact.get(field) is None for field in ("superseded_by", "invalidated_by", "withdrawn_at"))


def can_resolve_facts(state: JsonObject, changed: str, other: str, resolution: str) -> bool:
    facts = {fact["id"]: fact for fact in state["topic"]["facts"]}
    if changed == other or other not in facts or not _current(facts[other]):
        return False
    current = changed in facts and _current(facts[changed])
    if resolution in _WITHDRAWAL:
        return not current and (changed in facts or _seen_change(state, "FactRemoved", changed))
    return current


def resolve_facts(state: JsonObject, changed: str, other: str, resolution: str, actor: Actor, now: str) -> None:
    if not can_resolve_facts(state, changed, other, resolution):
        raise ValidationError("This fact review is no longer current. Reload and try again.")
    if resolution in {"KeepBoth", "KeepDependent"}:
        return
    loser, winner = (changed, other) if resolution == "KeepExisting" else (other, changed)
    facts = state["topic"]["facts"]
    fact = lookup(facts, loser, "fact")
    if resolution == "RetireDependent":
        fact["invalidated_by"] = winner
        text = f"Retired “{fact['text']}” after its evidence was withdrawn."
        kind = "FactInvalidated"
    else:
        replacement = lookup(facts, winner, "fact")
        text = f"Replaced “{fact['text']}” with “{replacement['text']}”."
        fact["superseded_by"] = winner
        kind = "FactSuperseded"
    record(state, now, actor, {"Fact": loser}, text, [{kind: [loser, winner]}])


def check_action_evidence(state: JsonObject, action: JsonObject) -> None:
    disputes = set()
    for thread in state["threads"]:
        status = thread["state"]
        active = status.get("NeedsYou", {}).get("suggestions", []) if isinstance(status, dict) else []
        for suggestions in [active, *(q["suggestions"] for q in thread.get("pending_questions", []))]:
            for choice in suggestions:
                if (
                    isinstance(choice, dict)
                    and (review := choice.get("ResolveFacts")) is not None
                    and can_resolve_facts(state, review["changed"], review["other"], review["resolution"])
                ):
                    disputes.update((review["changed"], review["other"]))

    evidence = action.get("depends_on_facts")
    if evidence is None:
        if disputes:
            raise ValidationError("Resolve the disputed evidence in Needs You before approving this action.")
        return
    current = {fact["id"] for fact in state["topic"]["facts"] if _current(fact)}
    for fact_id in evidence:
        if fact_id in disputes:
            raise ValidationError("Resolve the disputed evidence in Needs You before approving this action.")
        if fact_id not in current:
            raise ValidationError("A fact used by this proposal is no longer current. Request a revised proposal.")


def _validate_fact(state: JsonObject, fact: JsonObject) -> Actor:
    fact_id = fact["id"]
    if _seen_change(state, "FactAdded", fact_id) or any(item["id"] == fact_id for item in state["topic"]["facts"]):
        raise ValidationError(ALREADY_DONE)
    if not _current(fact):
        raise ValidationError("This fact was already replaced by a newer one.")
    thread_id = fact["provenance"].get("thread")
    if thread_id is None:
        return "User"
    lookup(state["threads"], thread_id, "thread")
    return {"Inbox": thread_id}


def add_fact(state: JsonObject, fact: JsonObject, now: str) -> None:
    actor = _validate_fact(state, fact)
    state["topic"]["facts"].append(fact)
    fact_id = fact["id"]
    record(state, now, actor, {"Fact": fact_id}, f"Learned “{fact['text']}”.", [{"FactAdded": fact_id}])


def _remove_fact(state: JsonObject, fact_id: str, now: str) -> None:
    facts = state["topic"]["facts"]
    fact = lookup(facts, fact_id, "fact")
    if fact.get("withdrawn_at") is not None:
        raise ValidationError("This fact no longer exists. Reload and try again.")
    state.setdefault("removed_facts", {})[fact_id] = deepcopy(fact)
    if any(item.get("superseded_by") == fact_id or item.get("invalidated_by") == fact_id for item in facts):
        fact["withdrawn_at"] = now
    else:
        facts.remove(fact)
    record(state, now, "User", {"Fact": fact_id}, f"Removed the fact “{fact['text']}”.", [{"FactRemoved": fact_id}])


def _restore_fact(state: JsonObject, fact_id: str, now: str) -> None:
    removed = state.get("removed_facts", {})
    if fact_id not in removed:
        raise ValidationError("This fact no longer exists. Reload and try again.")
    facts = state["topic"]["facts"]
    for index, fact in enumerate(facts):
        if fact["id"] == fact_id:
            if fact.get("withdrawn_at") is None:
                raise ValidationError(ALREADY_DONE)
            facts[index] = removed.pop(fact_id)
            break
    else:
        facts.append(removed.pop(fact_id))
    record(state, now, "User", {"Fact": fact_id}, "Restored fact.", [{"FactAdded": fact_id}])


def add_rule(state: JsonObject, rule: JsonObject, now: str) -> None:
    if not enforced_rule(rule):
        raise ValidationError(UNSUPPORTED_RULE)
    rules = state["topic"]["rules"]
    rule_id = rule["id"]
    if any(item["id"] == rule_id for item in rules) or _seen_change(state, "RuleRemoved", rule_id):
        raise ValidationError(ALREADY_DONE)
    if rule.get("from_task") is not None:
        lookup(state["tasks"], rule["from_task"], "task")
    rules.append(rule)
    record(state, now, "User", {"Rule": rule_id}, f"Added the rule “{rule['text']}”", [{"RuleAdded": rule_id}])


def _sortable_timestamp(value: str) -> str:
    clock, _, fraction = value.removesuffix("Z").partition(".")
    return f"{clock}.{fraction.ljust(9, '0')}"


def _rule_removal_cutoff(now: str) -> str:
    cutoff_date = (datetime.fromisoformat(now[:10]) - timedelta(days=30)).date().isoformat()
    return _sortable_timestamp(cutoff_date + now[10:])


def _remove_rule(state: JsonObject, rule_id: str, now: str) -> None:
    rules = state["topic"]["rules"]
    rule = lookup(rules, rule_id, "rule")
    index = rules.index(rule)
    rules.pop(index)
    cutoff = _rule_removal_cutoff(now)
    removed = {
        key: entry for key, entry in state.get("removed_rules", {}).items() if _sortable_timestamp(entry[0]) > cutoff
    }
    removed[rule_id] = [now, index, rule]
    state["removed_rules"] = removed
    record(state, now, "User", {"Rule": rule_id}, f"Removed the rule “{rule['text']}”", [{"RuleRemoved": rule_id}])


def _restore_rule(state: JsonObject, rule_id: str, now: str) -> None:
    removed = state.get("removed_rules", {})
    entry = removed.get(rule_id)
    if entry is None or _sortable_timestamp(entry[0]) <= _rule_removal_cutoff(now):
        raise ValidationError("This rule can no longer be restored. Add it again as a new rule.")
    rules = state["topic"]["rules"]
    if any(item["id"] == rule_id for item in rules):
        raise ValidationError(ALREADY_DONE)
    _, index, rule = entry
    if not enforced_rule(rule):
        raise ValidationError(UNSUPPORTED_RULE)
    removed.pop(rule_id)
    rules.insert(index, rule)
    record(state, now, "User", {"Rule": rule_id}, "Restored rule.", [{"RuleAdded": rule_id}])


def add_goal(state: JsonObject, goal: JsonObject, now: str) -> None:
    goals = state["topic"]["goals"]
    goal_id = goal["id"]
    if any(item["id"] == goal_id for item in goals):
        raise ValidationError(ALREADY_DONE)
    if not goal.get("insight"):
        raise ValidationError("Choose a saved insight in this project.")
    goals.append(goal)
    record(state, now, "User", "Topic", f"Added the goal “{goal['text']}”.", [{"GoalAdded": goal_id}])


def validate_watches(watches: list[JsonObject]) -> set[str]:
    ids = set()
    for watch in watches:
        if watch["id"] in ids:
            raise ValidationError(ALREADY_DONE)
        ids.add(watch["id"])
    return ids


def _replace_sources(state: JsonObject, sources: list[JsonObject], actor: Actor, text: str, now: str) -> None:
    validate_watches(sources)
    state["topic"]["context_sources"] = sources
    _topic_changed(state, now, text, actor)


def _add_source(state: JsonObject, source: JsonObject, by_agent: bool, now: str) -> None:
    sources = state["topic"]["context_sources"]
    if any(all(item[key] == source[key] for key in ("connection", "kind", "key")) for item in sources):
        return
    _replace_sources(state, [*sources, source], "Agent" if by_agent else "User", f"Linked “{source['label']}”.", now)


def _remove_source(state: JsonObject, source_id: str, now: str) -> None:
    sources = state["topic"]["context_sources"]
    removed = next((watch for watch in sources if watch["id"] == source_id), None)
    if removed is not None:
        _replace_sources(
            state,
            [watch for watch in sources if watch["id"] != source_id],
            "User",
            f"Unlinked “{removed['label']}”.",
            now,
        )


def select_github_repository(state: JsonObject, previous: str | None, new_id: str, repo: str, now: str) -> bool:
    sources = list(state["topic"]["context_sources"])
    repositories = [watch for watch in sources if watch["connection"] == "github" and watch["kind"] == "repository"]
    if any(watch["key"].translate(_ASCII_LOWER) == repo.translate(_ASCII_LOWER) for watch in repositories):
        return False
    if previous is not None:
        replaced = next((watch for watch in repositories if watch["id"] == previous), None)
        if replaced is None:
            return False
        sources.remove(replaced)
    sources.append({"id": new_id, "connection": "github", "kind": "repository", "label": repo, "key": repo})
    _replace_sources(state, sources, "User", f"Linked “{repo}”.", now)
    return True


def _set_routine(state: JsonObject, binding: JsonObject, now: str) -> None:
    topic = state["topic"]
    routines = topic["routines"]
    routine_id = binding["id"]
    existing = next((item for item in routines if item["id"] == routine_id), None)
    if binding["backend"] != "posthog":
        raise ValidationError("This routine cannot be changed.")
    info = {
        **{field: binding[field] for field in ("id", "name", "trigger", "backend", "external_id")},
        "enabled": binding.get("enabled", True),
        "last_run": None,
        "health": "Unknown",
    }
    if existing is None:
        routines.append(info)
    else:
        routines[routines.index(existing)] = info
    _topic_changed(state, now, f"Linked the routine “{binding['name']}”.")
    held = [
        task["id"]
        for task in state["tasks"]
        if task.get("review_before_start")
        and task["column"] == "NeedsYou"
        and task.get("assignment") == {"Routine": routine_id}
    ]
    if held:
        from .tasks import routine_review_changed  # noqa: PLC0415

        for task_id in held:
            routine_review_changed(state, task_id, now)


def apply(state: JsonObject, command: JsonObject, now: str) -> bool:
    match command["kind"]:
        case "SetMission":
            if "expected" in command and command["expected"] != state["topic"]["mission"]:
                raise ValidationError(CHANGED_ELSEWHERE)
            state["topic"]["mission"] = command["mission"]
            _topic_changed(state, now, f"Set the mission to “{command['mission']}”.")
        case "AddGoal":
            add_goal(
                state,
                {
                    "id": command["id"],
                    "text": command["text"].strip(),
                    "insight": command.get("insight"),
                    "better_when": command["better_when"],
                },
                now,
            )
        case "SetGoalInsight":
            goal = lookup(state["topic"]["goals"], command["goal"], "goal")
            if not command.get("insight"):
                raise ValidationError("Choose a saved insight in this project.")
            goal.pop("progress", None)
            if (goal.get("insight") or {}).get("short_id") != command["insight"]["short_id"]:
                goal.pop("trend", None)
            goal["insight"] = command["insight"]
            _topic_changed(state, now, "Changed the goal’s insight.")
        case "SetGoalDirection":
            goal = lookup(state["topic"]["goals"], command["goal"], "goal")
            if goal.get("better_when", "up") != command["better_when"]:
                goal.pop("trend", None)
                goal["better_when"] = command["better_when"]
                _topic_changed(state, now, "Changed what counts as better for the goal.")
        case "SetGoalTrends":
            goals = {goal["id"]: goal for goal in state["topic"]["goals"]}
            for entry in command["trends"]:
                goal = goals[entry["goal"]]
                goal["trend"] = entry["trend"]
                if "investigated_at" in entry:
                    goal["investigated_at"] = entry["investigated_at"]
        case "RemoveGoal":
            goals = state["topic"]["goals"]
            goals.remove(lookup(goals, command["goal"], "goal"))
            _topic_changed(state, now, "Removed the goal.")
        case "SetBudget":
            state["topic"]["budget"] = {"weekly_usd": command["weekly_usd"]}
            _topic_changed(state, now, "Changed the weekly budget.")
        case "AddRule":
            add_rule(state, command["rule"], now)
        case "RemoveRule":
            _remove_rule(state, command["rule"], now)
        case "RestoreRule":
            _restore_rule(state, command["rule"], now)
        case "AddContextSource":
            _add_source(state, command["source"], command.get("by_agent", False), now)
        case "RemoveContextSource":
            _remove_source(state, command["source"], now)
        case "AddFact":
            add_fact(state, command["fact"], now)
        case "RemoveFact":
            _remove_fact(state, command["fact"], now)
        case "RestoreFact":
            _restore_fact(state, command["fact"], now)
        case "SetRoutine":
            _set_routine(state, command["routine"], now)
        case _:
            return False
    return True
