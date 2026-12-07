from datetime import datetime

from .threads import all_threads

_CHANGES = (
    "Added the goal ",
    "Learned ",
    "Removed the fact ",
    "Added the rule ",
    "Removed the rule ",
    "Set up the Scout ",
    "Linked the routine ",
    'Linked "',
    "Linked “",
)


def _from_owner(message: dict) -> bool:
    if origin := message.get("origin"):
        return origin["connection"] == "user"
    return message["producer"] == "User"


def _thread_items(thread: dict, tasks: dict) -> list[tuple[str, str, str, bool]]:
    messages = thread["messages"]
    first = messages[0] if messages else None
    if not thread["key"].startswith(("chat-event:", "goal-research:")) and (
        not first or first["id"] != thread["id"] or not _from_owner(first)
    ):
        return []
    items = [
        (message["id"], message["at"], thread["created_at"] if index == 0 else message["at"], _from_owner(message))
        for index, message in enumerate(messages)
    ]
    replies = [
        (i, outcome["Reply"])
        for i, outcome in enumerate(thread["outcomes"])
        if isinstance(outcome, dict) and "Reply" in outcome and outcome["Reply"]["to"] == "User"
    ]
    last_reply = max((i for i, reply in replies if not reply.get("system")), default=-1)
    held = []
    for index, reply in replies:
        at = reply.get("at") or thread["updated_at"]
        row = (f"{thread['id']}-reply-{index}", at, at, False)
        if index < last_reply and reply.get("system") and not (thread.get("need") and index > 0):
            if reply.get("change") or reply["text"].strip().startswith(_CHANGES):
                held.append(row)
                continue
        items.append(row)
        if not reply.get("system") and held:
            items.extend(held)
            held.clear()
    if not replies:
        for outcome in thread["outcomes"]:
            task = tasks.get(outcome.get("Task")) if isinstance(outcome, dict) else None
            if task and task.get("assignment") == "ChatAnswer" and task.get("from_thread") == thread["id"]:
                if task["column"] == "NeedsYou":
                    if task.get("input_question") or not task.get("action"):
                        at = task["updated_at"]
                        items.append((f"{thread['id']}-status-{task['id']}", at, at, False))
                    break
    return items


def first_unseen(state: dict, last_visit: str) -> dict[str, str | None] | None:
    visit = datetime.fromisoformat(last_visit)
    tasks = {task["id"]: task for task in state["tasks"]}
    candidates: list[tuple[datetime, dict[str, str | None]]] = []
    for thread in all_threads(state):
        first = thread["messages"][0] if thread["messages"] else None
        position = datetime.fromisoformat(first["at"] if first else thread["created_at"])
        for item, displayed_at, arrived_at, from_owner in _thread_items(thread, tasks):
            position = max(position, datetime.fromisoformat(displayed_at))
            if not from_owner and datetime.fromisoformat(arrived_at) > visit:
                candidates.append((position, {"thread_id": thread["id"], "item_id": item}))
    for task in tasks.values():
        actor = task.get("added_by")
        if isinstance(actor, dict) and actor.get("Routine") and not task.get("assignment") and task["column"] == "Done":
            at = datetime.fromisoformat(task["updated_at"])
            if at > visit:
                candidates.append((at, {"thread_id": None, "item_id": task["id"]}))
    return min(candidates, key=lambda row: row[0])[1] if candidates else None
