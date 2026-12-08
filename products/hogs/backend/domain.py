from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import UUID

from django.utils import timezone

from rest_framework.exceptions import ValidationError

from products.hogs.backend.topic_domain import commands, context, goals, inbox, research, tasks
from products.hogs.backend.topic_domain.common import record

_PORTRAITS = (
    "classic",
    "lawyer",
    "sunglasses",
    "red-eyes",
    "dinosaur",
    "bigfoot",
    "glasses",
    "blushing",
    "astronaut",
    "chef",
    "wizard",
    "pirate",
    "construction",
    "headphones",
    "beanie",
    "crown",
    "party",
    "sleepy",
    "cowboy",
    "viking",
    "scuba",
    "graduate",
    "scientist",
    "painter",
)
_COLORS = ("ink", "orange", "teal", "plum", "mustard", "moss", "brick")


def _new_topic(topic_id: str, name: str, now: str, weekly_usd: float | None = None) -> dict:
    key = UUID(topic_id).bytes
    return {
        "topic": {
            "id": topic_id,
            "name": name,
            "mission": "",
            "created_at": now,
            "icon": {
                "hedgehog": _PORTRAITS[(key[0] * 256 + key[3]) % len(_PORTRAITS)],
                "color": _COLORS[(key[1] * 256 + key[2]) % len(_COLORS)],
            },
            "goals": [],
            "facts": [],
            "rules": [],
            "routines": [],
            "context_sources": [],
            "budget": {"weekly_usd": weekly_usd},
            "posthog_changes": "ask_first",
        },
        "archived": False,
        "deleted": False,
        "archived_threads": [],
        "deleted_files": {},
        "removed_facts": {},
        "removed_rules": {},
        "threads": [],
        "tasks": [],
        "activity": [],
        "pending_goal_research": [],
        "history": [],
    }


def _edit_topic(state: dict, envelope: dict, now: str, goal_insight: dict | None) -> None:
    topic = state["topic"]
    command = envelope["command"]
    kind = command["kind"]
    if topic["id"] != envelope["topic"]:
        raise ValidationError("This change belongs to another Hog.")
    if (
        state["deleted"]
        or state["archived"]
        and kind not in {"ArchiveTopic", "UnarchiveTopic", "DeleteTopic", "RenameTopic", "SetTopicIcon", "MarkVisited"}
    ):
        raise ValidationError("This Hog is archived or deleted. Unarchive it to make changes.")
    match kind:
        case "MarkVisited":
            state["last_visited_at"] = now
            return
        case "SetTopicIcon":
            icon = command["icon"]
            if icon["hedgehog"] not in _PORTRAITS or icon["color"] not in _COLORS:
                raise ValidationError("Choose a supported icon and color.")
            topic["icon"] = icon
            message = "Changed the Hog icon."
        case "RenameTopic":
            name = command["name"].strip()
            if not name:
                raise ValidationError("Enter a name.")
            topic["name"] = name
            message = f"Renamed the Hog to {name}."
        case "ArchiveTopic" | "UnarchiveTopic":
            state["archived"] = kind == "ArchiveTopic"
            message = "Archived the Hog." if state["archived"] else "Unarchived the Hog."
        case "DeleteTopic":
            state.clear()
            state.update(_new_topic(topic["id"], "", now))
            state["deleted"] = True
            return
        case "CreateTopic" | "CreateTopicWithoutSort":
            raise ValidationError("This Hog already exists.")
        case _:
            count = len(state["history"])
            if not (
                context.apply(state, command, now, change_id=envelope["id"])
                or goals.apply(state, {**command, "id": envelope["id"], **(goal_insight or {})}, now)
                or research.apply(state, command, now)
                or tasks.apply(state, command, now)
                or inbox.apply(state, command, now)
            ):
                raise AssertionError(f"Missing transition for {kind}")
            for change in state["history"][count:]:
                if change["kind"].keys() & {"FactRemoved", "FactSuperseded", "FactInvalidated"}:
                    inbox.close_stale_fact_reviews(state, now)
                    break
            return
    record(state, now, "User", "Topic", message, [{"TopicUpdated": topic["id"]}])


_FILE = commands.fields(
    path=commands.text,
    current=commands.unsigned,
    candidate=commands.nullable(commands.unsigned),
    id=commands.identifier,
)
_BOARD = commands.fields(
    id=commands.identifier,
    stage=commands.text,
    text=commands.default(commands.text, ""),
    details=commands.default(commands.text, ""),
)


def transition(
    operation: str,
    state: dict | None,
    envelope: dict,
    *,
    now: str | datetime | None = None,
    goal_insight: dict | None = None,
) -> dict[str, Any]:
    at = commands.timestamp(timezone.now() if now is None else now)
    if operation == "topic":
        request = commands.envelope(envelope)
        if state is None:
            command = request["command"]
            if command["kind"] not in {"CreateTopic", "CreateTopicWithoutSort"}:
                raise ValidationError("This Hog no longer exists. Reload and try again.")
            created = _new_topic(request["topic"], command["name"], at, command.get("weekly_usd"))
            record(created, at, "User", "Topic", "Created the Hog.", [{"TopicUpdated": request["topic"]}])
            return created
        updated = deepcopy(state)
        _edit_topic(updated, request, at, goal_insight)
        return updated

    if state is None:
        raise ValidationError("Choose a Hog.")
    updated = deepcopy(state)
    match operation:
        case "file":
            inbox.file(updated, _FILE(envelope), at)
        case "board":
            tasks.board(updated, _BOARD(envelope), at)
        case _:
            raise ValueError(f"Unknown topic operation: {operation}")
    return updated
