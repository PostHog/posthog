import re
from typing import Any

from products.hogs.backend.knowledge import resolve_insight, resolve_source
from products.hogs.backend.models import Topic
from products.hogs.backend.source_links import normalize_source_url
from products.hogs.backend.topic_domain.setup import (
    SETUP_APPROVED,
    SETUP_DISMISSED,
    SETUP_LIMITS,
    close_proposal,
    new_setup_items,
    open_setup_thread,
)
from products.signals.backend.facade.api import scouts_for_source
from products.signals.backend.facade.taxonomy import SignalSourceProduct

_SETUP_GUIDELINES = (
    "Read the project’s data. In setup, propose up to 3 goals, 5 PostHog sources, "
    "5 facts, and 2 scouts. For every goal, find or create a saved insight and give its real short ID. Write the goal "
    "using only what that insight measures, including any relevant filters or event order. "
    "Set better_when to down when a lower value is better, or up when a higher value is better. "
    "For every source, give its kind and ID. In reply, write two to four sentences about what you learned about "
    "the area. Use plain prose without item lists, counts, or numbers. "
    "Wait for the person to approve the setup. Do not call tools that save topic context, link sources, "
    "create scouts, or start child tasks during setup."
)
SETUP_INSTRUCTIONS = f"Set up this Hog for its mission. {_SETUP_GUIDELINES}"
SETUP_ON_REQUEST = f"Use the optional setup field only when the person asks for a setup proposal. {_SETUP_GUIDELINES}"
SETUP_LOCKED = "Wait for the person to approve the setup before saving changes."
SETUP_RECAP = "I prepared a setup for you to review."
SETUP_EMPTY = "I didn’t find any setup items I could propose."
_NUMBER_WORD = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|dozens?|hundreds?|thousands?)\b",
    re.IGNORECASE,
)
_ITEM_QUANTITY = re.compile(
    r"\b(?:a couple of|a handful of|all|both|each|few|many|multiple|no|numerous|several|single|some)\s+"
    r"(?:goals?|sources?|facts?|scouts?)\b",
    re.IGNORECASE,
)

_ITEM_FIELDS = {
    "goals": ("text", "insight_short_id"),
    "sources": ("kind", "key"),
    "facts": ("text", "source_label", "source_url"),
    "scouts": ("name", "instructions"),
}
_TEXT = {"type": "string"}
CHAT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": _TEXT,
        "suggested_repository": {"type": ["string", "null"]},
        "setup": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        key: {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    **dict.fromkeys(fields, _TEXT),
                                    **({"better_when": {"enum": ["up", "down"]}} if key == "goals" else {}),
                                },
                            },
                        }
                        for key, fields in _ITEM_FIELDS.items()
                    },
                },
                {},
            ]
        },
    },
    "required": ["reply"],
    "additionalProperties": False,
}


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value) > limit:
        return ""
    try:
        value.encode()
    except UnicodeEncodeError:
        return ""
    return value.strip()


def _setup_recap(value: object) -> str:
    recap = _text(value, 600)
    if not recap or any(char.isdigit() for char in recap) or _NUMBER_WORD.search(recap) or _ITEM_QUANTITY.search(recap):
        return SETUP_RECAP
    if re.search(r"</?(?:ul|ol|li|table|thead|tbody|tfoot|tr|th|td)(?=[\s/>])", recap, re.IGNORECASE):
        return SETUP_RECAP
    for line in recap.splitlines():
        if line.lstrip().startswith(("-", "*", "+", "•", "◦", "▪", "‣", "⁃")):
            return SETUP_RECAP
        if "|" in line and "-" in line and not line.strip(" |:-\t"):
            return SETUP_RECAP
    return recap


def topic_scout_names(topic: Topic) -> set[str]:
    team_id = topic.team.parent_team_id or topic.team_id
    return {
        row.display_name or row.skill_name
        for row in scouts_for_source(team_id, SignalSourceProduct.HOGS.value, str(topic.pk))
    }


def validate_proposal(topic: Topic, candidate: object) -> dict[str, Any] | None:
    if not isinstance(candidate, dict):
        return None
    validated: dict[str, list] = {key: [] for key in SETUP_LIMITS}
    for key, limit in SETUP_LIMITS.items():
        items = candidate.get(key)
        if not isinstance(items, list):
            continue
        for item in items[:limit]:
            if not isinstance(item, dict):
                continue
            row = _validate_item(topic, key, item)
            if row:
                validated[key].append(row)
    scout_names = topic_scout_names(topic) if validated["scouts"] else ()
    items = new_setup_items(topic.state["topic"], validated, scout_names)
    if not any(items.values()):
        return None
    return {**items, "summary": "Choose what to add to your Hog."}


def setup_status(state: dict) -> str:
    if open_setup_thread(state) is not None:
        return "A setup proposal is open for the person to review."
    for entry in reversed(state.get("activity", [])):
        if entry.get("actor") != "User" or entry.get("text") not in {SETUP_APPROVED, SETUP_DISMISSED}:
            continue
        subject = entry.get("subject")
        if not isinstance(subject, dict) or not (thread_id := subject.get("Thread")):
            continue
        if entry["text"] == SETUP_DISMISSED:
            return "The person dismissed setup. Nothing was added and no setup proposal is open."
        thread = next((thread for thread in state["threads"] if thread["id"] == thread_id), {})
        applied = thread.get("setup_applied", {}).get("applied")
        status = "The person approved setup. No setup proposal is open."
        if applied is None:
            return status
        added = ", ".join(
            f"{count} {group if count != 1 else group[:-1]}" for group in SETUP_LIMITS if (count := applied.get(group))
        )
        return f"{status} Added {added}." if added else f"{status} Nothing was added."
    return ""


def finish_setup(
    topic: Topic, run_id: str, status: str, output: dict, now: str
) -> tuple[dict[str, Any] | None, str | None]:
    active = topic.state.get("setup_run")
    if active and active["run_id"] == run_id:
        topic.state.pop("setup_run")
    else:
        active = None
    if status != "completed" or topic.archived or topic.deleted:
        return None, None
    prior = open_setup_thread(topic.state)
    if active is None and prior is not None:
        return None, None
    if active and active["replaces"] and (prior is None or prior["id"] != active["replaces"]):
        return None, setup_status(topic.state) or "That setup proposal is closed."
    candidate = output.get("setup")
    if candidate is None:
        return None, None
    setup = validate_proposal(topic, candidate)
    if setup is None:
        return None, SETUP_EMPTY
    if prior:
        close_proposal(prior, now)
    return setup, _setup_recap(output.get("reply"))


def _validate_item(topic: Topic, group: str, item: dict) -> dict | None:
    if group == "goals":
        text = _text(item.get("text"), 500)
        short_id = _text(item.get("insight_short_id"), 12)
        insight = resolve_insight(topic.team, topic.owner, short_id) if text and short_id else None
        better_when = "down" if item.get("better_when") == "down" else "up"
        return {"text": text, "insight": insight, "better_when": better_when} if insight else None
    if group == "sources":
        kind, key = _text(item.get("kind"), 40), _text(item.get("key"), 300)
        return resolve_source(topic.team, topic.owner, kind, key) if kind and key else None
    if group == "facts":
        text = _text(item.get("text"), 500)
        label = _text(item.get("source_label"), 120)
        url = normalize_source_url(_text(item.get("source_url"), 1000))
        return {"text": text, "source_label": label, "source_url": url} if text else None
    name = _text(item.get("name"), 100)
    instructions = _text(item.get("instructions"), 16000)
    return {"name": name, "instructions": instructions} if name and instructions else None
