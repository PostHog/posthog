from copy import deepcopy
from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from rest_framework.exceptions import ValidationError

from .common import lookup, record

JsonObject = dict[str, Any]
Actor = str | dict[str, str]
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_WITHDRAWAL = {"RetireDependent", "KeepDependent"}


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
        raise ValidationError("this fact review is no longer current")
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
            raise ValidationError(
                f"A fact used by this proposal is no longer current ({fact_id}). Request a revised proposal."
            )


def _validate_fact(state: JsonObject, fact: JsonObject) -> Actor:
    fact_id = fact["id"]
    if _seen_change(state, "FactAdded", fact_id) or any(item["id"] == fact_id for item in state["topic"]["facts"]):
        raise ValidationError(f"duplicate ID {fact_id}")
    if not _current(fact):
        raise ValidationError(f"fact {fact_id} is already superseded")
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


def _supersede_fact(state: JsonObject, old_id: str, new: JsonObject, now: str) -> None:
    facts = state["topic"]["facts"]
    old = lookup(facts, old_id, "fact")
    if not _current(old):
        raise ValidationError(f"fact {old_id} is already superseded")
    actor = _validate_fact(state, new)
    new_id = new["id"]
    old["superseded_by"] = new_id
    facts.append(new)
    record(
        state,
        now,
        actor,
        {"Fact": old_id},
        f"Replaced “{old['text']}” with “{new['text']}”.",
        [{"FactAdded": new_id}, {"FactSuperseded": [old_id, new_id]}],
    )


def _remove_fact(state: JsonObject, fact_id: str, now: str) -> None:
    facts = state["topic"]["facts"]
    fact = lookup(facts, fact_id, "fact")
    if fact.get("withdrawn_at") is not None:
        raise ValidationError(f"unknown fact {fact_id}")
    state.setdefault("removed_facts", {})[fact_id] = deepcopy(fact)
    if any(item.get("superseded_by") == fact_id or item.get("invalidated_by") == fact_id for item in facts):
        fact["withdrawn_at"] = now
    else:
        facts.remove(fact)
    record(state, now, "User", {"Fact": fact_id}, f"Removed the fact “{fact['text']}”.", [{"FactRemoved": fact_id}])


def _restore_fact(state: JsonObject, fact_id: str, now: str) -> None:
    removed = state.get("removed_facts", {})
    if fact_id not in removed:
        raise ValidationError(f"unknown fact {fact_id}")
    facts = state["topic"]["facts"]
    for index, fact in enumerate(facts):
        if fact["id"] == fact_id:
            if fact.get("withdrawn_at") is None:
                raise ValidationError(f"duplicate ID {fact_id}")
            facts[index] = removed.pop(fact_id)
            break
    else:
        facts.append(removed.pop(fact_id))
    record(state, now, "User", {"Fact": fact_id}, "Restored fact.", [{"FactAdded": fact_id}])


def add_rule(state: JsonObject, rule: JsonObject, now: str) -> None:
    rules = state["topic"]["rules"]
    rule_id = rule["id"]
    if any(item["id"] == rule_id for item in rules) or _seen_change(state, "RuleRemoved", rule_id):
        raise ValidationError(f"duplicate ID {rule_id}")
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
        raise ValidationError(f"unknown rule {rule_id}")
    rules = state["topic"]["rules"]
    if any(item["id"] == rule_id for item in rules):
        raise ValidationError(f"duplicate ID {rule_id}")
    _, index, rule = removed.pop(rule_id)
    rules.insert(index, rule)
    record(state, now, "User", {"Rule": rule_id}, "Restored rule.", [{"RuleAdded": rule_id}])


def _validate_progress(goal_id: str, progress: JsonObject | None) -> None:
    if progress is None:
        return
    if "Target" in progress:
        target = progress["Target"]
        valid = isfinite(target["current"]) and isfinite(target["target"])
    else:
        guardrail = progress["Guardrail"]
        valid = (
            all(isfinite(guardrail[key]) for key in ("current", "low", "high"))
            and guardrail["low"] <= guardrail["high"]
        )
    if not valid:
        raise ValidationError(f"invalid measurement for goal {goal_id}")


def _add_goal(state: JsonObject, goal: JsonObject, now: str) -> None:
    goals = state["topic"]["goals"]
    goal_id = goal["id"]
    if any(item["id"] == goal_id for item in goals):
        raise ValidationError(f"duplicate ID {goal_id}")
    _validate_progress(goal_id, goal.get("progress"))
    goals.append(goal)
    record(state, now, "User", "Topic", f"Added the goal “{goal['text']}”.", [{"GoalAdded": goal_id}])


def _update_progress(state: JsonObject, goal_id: str, progress: JsonObject | None, now: str) -> None:
    goal = lookup(state["topic"]["goals"], goal_id, "goal")
    _validate_progress(goal_id, progress)
    goal["progress"] = progress
    record(state, now, "User", "Topic", f"Updated progress on “{goal['text']}”.", [{"GoalUpdated": goal_id}])


def validate_watches(watches: list[JsonObject]) -> set[str]:
    ids = set()
    for watch in watches:
        if watch["id"] in ids:
            raise ValidationError(f"duplicate ID {watch['id']}")
        ids.add(watch["id"])
    return ids


def _destinations(topic: JsonObject) -> list[JsonObject]:
    return [*topic["routines"], topic["fallback"]]


def _is_default(routine: JsonObject, default_id: str | None) -> bool:
    if default_id is not None:
        return routine["id"] == default_id
    return routine["backend"] == "system" and routine["external_id"] == ""


def _default_destination(topic: JsonObject) -> JsonObject:
    return next(
        (routine for routine in topic["routines"] if routine["id"] == topic.get("default_sort")),
        topic["fallback"],
    )


def assign_watches(state: JsonObject, routine_id: str, watches: list[JsonObject]) -> None:
    ids = validate_watches(watches)
    destinations = _destinations(state["topic"])
    lookup(destinations, routine_id, "routine")
    for routine in destinations:
        if routine["id"] == routine_id:
            routine["watches"] = list(watches)
        else:
            routine["watches"] = [watch for watch in routine["watches"] if watch["id"] not in ids]


def _watches_changed(state: JsonObject, now: str) -> None:
    _topic_changed(state, now, "Updated the topic’s watches.")


def _set_default_watches(state: JsonObject, watches: list[JsonObject], now: str) -> None:
    validate_watches(watches)
    topic = state["topic"]
    default_id = topic.get("default_sort")
    if default_id is None:
        topic["fallback"]["enabled"] = True
    owned = {
        watch["id"]
        for routine in _destinations(topic)
        if not _is_default(routine, default_id)
        for watch in routine["watches"]
    }
    _default_destination(topic)["watches"] = [watch for watch in watches if watch["id"] not in owned]
    _watches_changed(state, now)


def _set_topic_watches(state: JsonObject, watches: list[JsonObject], now: str) -> None:
    validate_watches(watches)
    topic = state["topic"]
    remaining = watches
    for routine in _destinations(topic):
        if not _is_default(routine, topic.get("default_sort")):
            owned = {watch["id"] for watch in routine["watches"]}
            routine["watches"] = [watch for watch in remaining if watch["id"] in owned]
            remaining = [watch for watch in remaining if watch["id"] not in owned]
    _default_destination(topic)["watches"] = remaining
    _watches_changed(state, now)


def _set_routine_watches(state: JsonObject, routine_id: str, watches: list[JsonObject], now: str) -> None:
    assign_watches(state, routine_id, watches)
    fallback = state["topic"]["fallback"]
    if fallback["id"] == routine_id:
        fallback["enabled"] = True
    _watches_changed(state, now)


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


def _release_source(state: JsonObject, key: str, now: str) -> None:
    topic = state["topic"]
    fallback = topic["fallback"]
    watches = list(fallback["watches"])
    source = next(
        (watch for routine in _destinations(topic) for watch in routine["watches"] if watch["id"] == key),
        None,
    )
    if source is not None and source not in watches:
        watches.append(source)
    _set_routine_watches(state, fallback["id"], watches, now)


def _set_scout_feed(state: JsonObject, feed: str | None, now: str) -> None:
    settings = state["topic"]["settings"]
    if feed is None:
        settings.pop("scout_feed", None)
        text = "Stopped PostHog Scout reports."
    else:
        feed = feed.strip()[:200]
        settings["scout_feed"] = feed
        text = f"Receiving PostHog Scout reports about “{feed}”." if feed else "Receiving PostHog Scout reports."
    _topic_changed(state, now, text)


def _set_topic_setting(state: JsonObject, key: str, enabled: bool, now: str) -> None:
    if key not in {"check_facts", "system:check-facts"}:
        raise ValidationError(f"unknown routine {key}")
    settings = state["topic"]["settings"]
    if settings["check_facts"] != enabled:
        settings["check_facts"] = enabled
        _topic_changed(state, now, f"Changed {key} to {str(enabled).lower()}")


def _set_routine(state: JsonObject, binding: JsonObject, now: str) -> None:
    topic = state["topic"]
    routines = topic["routines"]
    routine_id = binding["id"]
    existing = next((item for item in routines if item["id"] == routine_id), None)
    if (
        routine_id == topic["fallback"]["id"]
        or binding["backend"] in {"local", "system"}
        or (existing is not None and existing["backend"] == "system")
    ):
        raise ValidationError(f"reserved routine {routine_id}")
    watches = binding.get("watches", [])
    validate_watches(watches)
    info = {
        **{field: binding[field] for field in ("id", "name", "trigger", "backend", "external_id")},
        "watches": list(existing["watches"]) if existing is not None else [],
        "enabled": True,
        "last_run": None,
        "health": "Unknown",
    }
    if existing is None:
        routines.append(info)
    else:
        routines[routines.index(existing)] = info
    if watches:
        assign_watches(state, routine_id, watches)
    _topic_changed(state, now, f"Bound routine {routine_id}.")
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


def _acknowledge_dispatch(state: JsonObject, routine_id: str, expected: str, now: str) -> None:
    routine = lookup(state["topic"]["routines"], routine_id, "routine")
    if routine.get("uncertain_manual_run") != expected:
        raise ValidationError("The uncertain run changed. Refresh before acknowledging it.")
    routine.pop("uncertain_manual_run")
    _topic_changed(state, now, f"Acknowledged the uncertain run of {routine_id}.")


def apply(state: JsonObject, command: JsonObject, now: str) -> bool:
    match command["kind"]:
        case "SetMission":
            state["topic"]["mission"] = command["mission"]
            _topic_changed(state, now, f"Set the mission to “{command['mission']}”.")
        case "AddGoal":
            _add_goal(state, command["goal"], now)
        case "UpdateGoalProgress":
            _update_progress(state, command["goal"], command.get("progress"), now)
        case "AddRule":
            add_rule(state, command["rule"], now)
        case "RemoveRule":
            _remove_rule(state, command["rule"], now)
        case "RestoreRule":
            _restore_rule(state, command["rule"], now)
        case "SetWatch":
            _set_default_watches(state, command["watches"], now)
        case "SetTopicWatches":
            _set_topic_watches(state, command["watches"], now)
        case "SetRoutineWatches":
            _set_routine_watches(state, command["routine"], command["watches"], now)
        case "ReleaseSource":
            _release_source(state, command["key"], now)
        case "SetContextSources":
            _replace_sources(state, command["sources"], "User", "Updated the topic’s context sources.", now)
        case "AddContextSource":
            _add_source(state, command["source"], command.get("by_agent", False), now)
        case "RemoveContextSource":
            _remove_source(state, command["source"], now)
        case "SelectGithubRepository":
            select_github_repository(state, command.get("previous"), command["id"], command["repository"], now)
        case "SetScoutFeed":
            _set_scout_feed(state, command.get("feed"), now)
        case "AddFact":
            add_fact(state, command["fact"], now)
        case "SupersedeFact":
            _supersede_fact(state, command["old"], command["new"], now)
        case "RemoveFact":
            _remove_fact(state, command["fact"], now)
        case "RestoreFact":
            _restore_fact(state, command["fact"], now)
        case "SetTopicSetting":
            _set_topic_setting(state, command["key"], command["enabled"], now)
        case "StartRoutine":
            lookup(state["topic"]["routines"], command["routine"], "routine")
        case "AcknowledgeRoutineDispatch":
            _acknowledge_dispatch(state, command["routine"], command["expected"], now)
        case "SetRoutine":
            _set_routine(state, command["routine"], now)
        case _:
            return False
    return True
