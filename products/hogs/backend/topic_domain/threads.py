from datetime import datetime

from .common import lookup


def all_threads(state: dict, *, allow_missing: bool = False) -> list[dict]:
    return state.get("threads", []) if allow_missing else state["threads"]


def has_threads(state: dict) -> bool:
    return "threads" in state


def find_thread(state: dict, thread_id: str | None, *, allow_missing: bool = False) -> dict | None:
    return next((row for row in all_threads(state, allow_missing=allow_missing) if row["id"] == thread_id), None)


def require_thread(state: dict, thread_id: str) -> dict:
    return lookup(all_threads(state), thread_id, "thread")


def expect_thread(state: dict, thread_id: str) -> dict:
    thread = find_thread(state, thread_id)
    if thread is None:
        raise StopIteration
    return thread


def threads_by_id(state: dict, *, allow_missing: bool = False) -> dict[str, dict]:
    return {row["id"]: row for row in all_threads(state, allow_missing=allow_missing)}


def latest_thread_for_key(state: dict, key: str) -> dict | None:
    newest = max(
        ((index, thread) for index, thread in enumerate(all_threads(state)) if thread["key"] == key),
        key=lambda item: (datetime.fromisoformat(item[1]["created_at"]), item[0]),
        default=None,
    )
    return newest[1] if newest is not None else None


def append_thread(state: dict, thread: dict) -> None:
    all_threads(state).append(thread)


def conversation_event(
    state: dict, event_id: str, text: str, now: str, *, system: bool = False, needs_you: dict | None = None
) -> dict:
    thread = {
        "id": event_id,
        "key": f"chat-event:{event_id}",
        "subject": text.splitlines()[0][:255],
        "summary": text,
        "state": {"NeedsYou": needs_you} if needs_you else "Handled",
        "review_version": 0,
        "question_source": None,
        "parent_task": None,
        "pending_questions": [],
        "messages": [],
        "outcomes": [{"Reply": {"to": "User", "text": text, "at": now, "system": system}}],
        "unseen": not system,
        "created_at": now,
        "updated_at": now,
    }
    state.setdefault("threads", []).append(thread)
    return thread
