from uuid import UUID, uuid5

from rest_framework.exceptions import ValidationError

from .goals import validate_goal_text
from .inbox import conversation_event

OFFER_AFTER_TURNS = 3
AUTO_OFFER_ENABLED = False
ACCEPT = "check_daily"
DECLINE = "not_now"


def _result_short_id(result: dict) -> str | None:
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and isinstance(short_id := structured.get("short_id"), str):
        return short_id
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(text := block.get("text"), str):
                for line in text.split("\n", 4)[:4]:
                    if line.startswith("short_id: "):
                        return line.removeprefix("short_id: ").strip()
    return None


def insights_read(events: list[dict]) -> set[str]:
    calls = set()
    read = set()
    for event in events:
        notification = event.get("notification")
        if not isinstance(notification, dict) or not isinstance(params := notification.get("params"), dict):
            continue
        if not isinstance(update := params.get("update"), dict) or not isinstance(
            call := update.get("toolCallId"), str
        ):
            continue
        meta = update.get("_meta")
        agent = meta.get("claudeCode") if isinstance(meta, dict) else None
        if isinstance(agent, dict) and agent.get("toolName") == "mcp__posthog__exec":
            raw = update.get("rawInput")
            command = raw.get("command") if isinstance(raw, dict) else None
            if isinstance(command, str) and command.startswith("call insight-get "):
                calls.add(call)
        result = update.get("rawOutput")
        if (
            call in calls
            and update.get("status") == "completed"
            and isinstance(result, dict)
            and result.get("isError") is False
            and (short_id := _result_short_id(result))
            and len(short_id) <= 12
            and short_id.isalnum()
        ):
            read.add(short_id)
    return read


def has_read(state: dict, short_id: str) -> bool:
    entry = state.get("insight_interest", {}).get(short_id, {})
    return bool(entry.get("read") or entry.get("count"))


def _interest(state: dict, short_id: str) -> dict:
    return state.setdefault("insight_interest", {}).setdefault(short_id, {"count": 0, "offered": False})


def record_reads(state: dict, reads: set[str], history_checked: str | None) -> None:
    for short_id in sorted(reads):
        _interest(state, short_id)["read"] = True
    if history_checked and history_checked not in reads:
        _interest(state, history_checked)["history_checked"] = True


def tracked(state: dict, short_id: str) -> bool:
    return any(goal["insight"]["short_id"] == short_id for goal in state["topic"]["goals"])


def current_offer(state: dict) -> dict | None:
    offer = state.get("daily_goal_offer")
    if not offer or tracked(state, offer["insight"]["short_id"]) or offer["event"] in state["archived_threads"]:
        return None
    thread = next((row for row in state["threads"] if row["id"] == offer["event"]), None)
    return offer if thread and thread.get("need", {}).get("status", "open") == "open" else None


def record_interest(state: dict, insight: dict[str, str], message_id: UUID, at: str) -> None:
    if not AUTO_OFFER_ENABLED:
        return
    short_id = insight["short_id"]
    interest = _interest(state, short_id)
    interest["count"] = min(interest["count"] + 1, OFFER_AFTER_TURNS)
    if interest["count"] < OFFER_AFTER_TURNS or interest["offered"] or tracked(state, short_id) or current_offer(state):
        return
    event = str(uuid5(message_id, "daily-goal-offer"))
    state["daily_goal_offer"] = {"event": event, "insight": insight}
    interest["offered"] = True
    conversation_event(
        state, event, "Daily check", at, system=True, needs_you={"reason": "Daily check", "suggestions": []}
    )


def goal_name(insight_name: str) -> str:
    subject = " ".join("".join(char for char in insight_name if not char.isdigit()).split()).strip(" .")
    if not subject:
        return "Track the saved insight daily"
    name = f"Track {subject}"
    try:
        validate_goal_text(name)
    except ValidationError:
        return "Track the saved insight daily"
    return name
