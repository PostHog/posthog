from collections.abc import Collection
from typing import Any
from uuid import UUID, uuid5

from rest_framework.exceptions import ValidationError

from . import context
from .common import lookup, record
from .inbox import advance_question

SETUP_REASON = "Review the proposed setup."
SETUP_APPROVED = "Setup approved."
SETUP_DISMISSED = "Setup dismissed."
STALE_SETUP = "This setup proposal has changed. Open the current proposal to review it."
SETUP_LIMITS = {"goals": 3, "sources": 5, "facts": 5, "scouts": 2}


def proposal(thread: dict) -> dict | None:
    status = thread["state"]
    if not isinstance(status, dict):
        return None
    for choice in status.get("NeedsYou", {}).get("suggestions", []):
        if isinstance(choice, dict) and "Setup" in choice:
            return choice["Setup"]
    return None


def open_setup_thread(state: dict) -> dict | None:
    return next((thread for thread in reversed(state.get("threads", [])) if proposal(thread) is not None), None)


def selected_setup(state: dict, command: dict) -> dict[str, list]:
    thread = lookup(state["threads"], command["thread"], "thread")
    setup = proposal(thread)
    if setup is None or thread.get("review_version", 0) != command["expected_review"]:
        raise ValidationError(STALE_SETUP)
    selected = {}
    for key, indices in command.get("accepted", {}).items():
        if (
            len(indices) > len(setup[key])
            or len(set(indices)) != len(indices)
            or any(index >= len(setup[key]) for index in indices)
        ):
            raise ValidationError("Choose items from the current setup proposal.")
        selected[key] = [setup[key][index] for index in indices]
    return selected


def normalized_label(value: str) -> str:
    return value.strip().casefold()


def _item_keys(group: str, item: dict) -> set[tuple[str, ...]]:
    if group == "sources":
        return {(item["connection"], item["kind"], item["key"])}
    if group == "scouts":
        return {(normalized_label(item["name"]),)}
    keys = {("text", normalized_label(item["text"]))}
    if group == "goals" and (insight := item.get("insight")):
        keys.add(("insight", insight["short_id"]))
    return keys


def new_setup_items(topic: dict, items: dict[str, list], scout_names: Collection[str]) -> dict[str, list]:
    existing = {
        "goals": topic.get("goals", []),
        "sources": topic.get("context_sources", []),
        "facts": topic.get("facts", []),
        "scouts": [{"name": name} for name in scout_names],
    }
    new = {group: [] for group in SETUP_LIMITS}
    for group, rows in items.items():
        if not rows:
            continue
        seen = {key for item in existing[group] for key in _item_keys(group, item)}
        for item in rows:
            keys = _item_keys(group, item)
            if seen.isdisjoint(keys):
                new[group].append(item)
                seen.update(keys)
    return new


def close_proposal(thread: dict, now: str) -> None:
    thread.update(state="Handled", review_version=thread.get("review_version", 0) + 1, updated_at=now)
    advance_question(thread)


def apply(state: dict[str, Any], command: dict, command_id: str, now: str, scout_names: Collection[str]) -> bool:
    if command["kind"] not in {"ApproveSetup", "DismissSetup"}:
        return False
    selected = selected_setup(state, command)
    thread = lookup(state["threads"], command["thread"], "thread")
    items = new_setup_items(state["topic"], selected, scout_names)
    for index, goal in enumerate(items["goals"]):
        context.add_goal(state, {"better_when": "up", **goal, "id": str(uuid5(UUID(command_id), f"goal:{index}"))}, now)
    for index, source in enumerate(items["sources"]):
        context.apply(
            state,
            {"kind": "AddContextSource", "source": {**source, "id": str(uuid5(UUID(command_id), f"source:{index}"))}},
            now,
        )
    for index, fact in enumerate(items["facts"]):
        provenance = {"author": "Hog agent", "via": "topic chat", "at": now, "thread": thread["id"]}
        if fact["source_label"] or fact["source_url"]:
            provenance["source"] = {"label": fact["source_label"] or fact["source_url"], "url": fact["source_url"]}
        context.add_fact(
            state,
            {
                "id": str(uuid5(UUID(command_id), f"fact:{index}")),
                "text": fact["text"],
                "provenance": provenance,
                "superseded_by": None,
            },
            now,
        )
    if command["kind"] == "ApproveSetup":
        thread["setup_applied"] = {
            "applied": {group: len(items[group]) if group != "scouts" else 0 for group in SETUP_LIMITS},
            "already_present": {group: len(selected[group]) - len(items[group]) for group in SETUP_LIMITS},
        }
    close_proposal(thread, now)
    message = SETUP_APPROVED if command["kind"] == "ApproveSetup" else SETUP_DISMISSED
    record(state, now, "User", {"Thread": thread["id"]}, message, [{"ThreadUpdated": thread["id"]}])
    return True
