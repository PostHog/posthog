from datetime import datetime
from typing import Any
from uuid import UUID

from rest_framework.exceptions import ValidationError

from . import context, tasks
from .common import ALREADY_DONE, CHANGED, NOT_OFFERED, TASK_MOVED, lookup, record

MAX_CHAT_EVENT_THREADS = 100


def compact_chat_events(state: dict) -> None:
    events = [thread for thread in state["threads"] if thread["key"].startswith("chat-event:")]
    excess = len(events) - MAX_CHAT_EVENT_THREADS
    if excess <= 0:
        return
    handled = [thread["id"] for thread in events if thread["state"] == "Handled"]
    removed = set(handled[:excess])
    if removed:
        state["threads"] = [thread for thread in state["threads"] if thread["id"] not in removed]
        state["archived_threads"] = [thread_id for thread_id in state["archived_threads"] if thread_id not in removed]


def _choices(thread: dict[str, Any]) -> dict[str, Any] | None:
    state = thread["state"]
    return state.get("NeedsYou") if isinstance(state, dict) else None


def _reply_target(message: dict[str, Any]) -> str | dict[str, Any] | None:
    origin = message.get("origin")
    if origin is None:
        return "User" if message["producer"] == "User" else None
    connection = origin["connection"]
    if connection == "user":
        return "User"
    if connection == "topic":
        try:
            return {"Topic": str(UUID(origin["channel"]))}
        except ValueError:
            return None
    return {"Connection": {"connection": connection, "channel": origin["channel"]}}


def _message(
    message_id: str, producer: str, author: str, at: str, text: str, external_id: str | None = None
) -> dict[str, Any]:
    return {
        "id": message_id,
        "producer": producer,
        "origin": None,
        "author": author,
        "at": at,
        "text": text,
        "external_id": external_id,
    }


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
    compact_chat_events(state)
    return thread


def notice_line(text: str) -> str:
    line = " ".join(text.split())
    if len(line) > 200:
        line = line[:197].rsplit(" ", 1)[0] + "…"
    return line


def conversation_notice(
    state: dict, event_id: str, thread_id: str | None, text: str, now: str, *, change: dict | None = None
) -> None:
    line = notice_line(text)
    thread = next((row for row in state.get("threads", []) if row["id"] == thread_id), None)
    if thread is None:
        thread = conversation_event(state, event_id, line, now, system=True)
    else:
        thread["outcomes"].append({"Reply": {"to": "User", "text": line, "at": now, "system": True}})
        thread.update(updated_at=now)
    if change is not None:
        thread["outcomes"][-1]["Reply"]["change"] = change


def _check_message_id(state: dict[str, Any], message_id: str) -> None:
    if any(message["id"] == message_id for thread in state["threads"] for message in thread["messages"]):
        raise ValidationError(ALREADY_DONE)


def _receive(state: dict[str, Any], message: dict[str, Any], key: str, thread_id: str, now: str) -> bool:
    message_id = message["id"]
    _check_message_id(state, message_id)
    newest = max(
        ((index, thread) for index, thread in enumerate(state["threads"]) if thread["key"] == key),
        key=lambda item: (datetime.fromisoformat(item[1]["created_at"]), item[0]),
        default=None,
    )
    existing = newest[1] if newest is not None else None
    if existing is not None and isinstance(existing["state"], dict):
        if existing["state"].get("Skipped", {}).get("rule") is not None:
            existing = None
    if existing is not None:
        thread_id = existing["id"]
        if existing.get("question_source") is None and _choices(existing) is not None and existing["messages"]:
            existing["question_source"] = existing["messages"][-1]["id"]
        existing["messages"].append(message)
        existing.update(updated_at=now, unseen=True)
        change = {"ThreadUpdated": thread_id}
    else:
        if any(thread["id"] == thread_id for thread in state["threads"]) or any(
            isinstance(entry["kind"], dict) and entry["kind"].get("ThreadJoined", {}).get("incoming") == thread_id
            for entry in state["history"]
        ):
            raise ValidationError(ALREADY_DONE)
        subject = next((line for raw in message["text"].split("\n") if (line := raw.strip())), key)
        state["threads"].append(
            {
                "id": thread_id,
                "subject": subject,
                "summary": "",
                "state": "Sorting",
                "review_version": 0,
                "question_source": None,
                "parent_task": None,
                "pending_questions": [],
                "messages": [message],
                "outcomes": [],
                "key": key,
                "unseen": True,
                "created_at": now,
                "updated_at": now,
            }
        )
        change = {"ThreadOpened": thread_id}
    actor = _reply_target(message)
    if actor != "User" and (not isinstance(actor, dict) or "Topic" not in actor):
        actor = {"Inbox": thread_id}
    record(
        state,
        now,
        actor,
        {"Thread": thread_id},
        f"Received a message from {message['author']}.",
        [change, {"MessageReceived": [thread_id, message_id]}],
    )
    return existing is None


def question_message(thread: dict[str, Any]) -> dict[str, Any] | None:
    messages = thread["messages"]
    source = thread.get("question_source")
    return next((message for message in messages if message["id"] == source), messages[-1] if messages else None)


def advance_question(thread: dict[str, Any]) -> bool:
    thread["review_version"] = thread.get("review_version", 0) + 1
    thread["question_source"] = None
    pending = thread.setdefault("pending_questions", [])
    if not pending:
        return False
    question = pending.pop(0)
    thread.update(
        question_source=question["source"],
        summary=question["summary"],
        state={"NeedsYou": {"reason": question["reason"], "suggestions": question["suggestions"]}},
        unseen=True,
    )
    return True


def is_agent_report(thread: dict[str, Any]) -> bool:
    sources = thread.get("report_sources")
    if sources is None or thread.get("source_material") or not thread["messages"]:
        return False
    producer = thread["messages"][0]["producer"]
    return (producer == "System" and sources.get("external") is not None) or (
        isinstance(producer, dict) and ("PostHogTask" in producer or "Routine" in producer)
    )


def apply_inbox_decision(state: dict[str, Any], thread_id: str, decision: dict[str, Any], now: str) -> None:
    thread = lookup(state["threads"], thread_id, "thread")
    if not thread["messages"]:
        raise ValidationError(CHANGED)
    message_id = thread["messages"][-1]["id"]
    mode, details = next(iter(decision.items()))
    kinds = [{"ThreadUpdated": thread_id}]
    preserve_question = _choices(thread) is not None
    outcomes = []
    if mode == "Ask":
        summary, verb = details["summary"], "Asked for a decision on"
        disposition = {"NeedsYou": {"reason": details["reason"], "suggestions": details["suggestions"]}}
    elif mode == "Handle":
        summary, verb = details["summary"], "Handled"
        disposition = "Handled"
        outcomes = details["outcomes"]
        for outcome in outcomes:
            if "Fact" in outcome:
                lookup(state["topic"]["facts"], outcome["Fact"], "fact")
            elif "Task" in outcome:
                lookup(state["tasks"], outcome["Task"], "task")
    else:
        summary, verb = details["reason"], "Skipped"
        rule = details.get("rule")
        if rule is not None:
            lookup(state["topic"]["rules"], rule, "rule")
        disposition = {"Skipped": {"reason": summary, "rule": rule}}
        if not preserve_question:
            kinds.append({"ThreadSkipped": thread_id})
    if not preserve_question:
        thread.update(question_source=message_id if mode == "Ask" else None, state=disposition, summary=summary)
    elif mode == "Ask":
        thread.setdefault("pending_questions", []).append(
            {
                "source": message_id,
                "summary": summary,
                "reason": details["reason"],
                "suggestions": details["suggestions"],
            }
        )
    for outcome in outcomes:
        if outcome not in thread["outcomes"]:
            thread["outcomes"].append(outcome)
    thread["updated_at"] = now
    record(state, now, "Agent", {"Thread": thread_id}, f"{verb} “{thread['subject']}”.", kinds)


def _receive_report(state: dict[str, Any], command: dict[str, Any], now: str) -> None:
    report_id = command["report_id"]
    if any(
        ((thread.get("report_sources") or {}).get("external") or {}).get("id") == report_id
        for thread in state["threads"]
    ):
        raise ValidationError(ALREADY_DONE)
    thread_id = command["thread"]
    _receive(
        state,
        _message(command["message"], "System", "PostHog", command["at"], command["summary"], report_id),
        f"report:{report_id}",
        thread_id,
        now,
    )
    thread = next((thread for thread in state["threads"] if thread["id"] == thread_id), None)
    if thread is not None:
        thread.update(
            subject=command["title"],
            summary=command["summary"],
            state="Handled",
            report_sources={
                "references": [],
                "observation": None,
                "external": {"provider": "posthog-scout", "id": report_id, "url": command["url"]},
            },
        )
        if command.get("chat"):
            thread["key"] = f"chat-event:{thread_id}"


def _set_report_verdict(state: dict[str, Any], thread: dict[str, Any], command: dict[str, Any], now: str) -> None:
    if not is_agent_report(thread):
        raise ValidationError("This item is not an agent report.")
    outcome = command.get("outcome")
    sources = thread["report_sources"]
    if outcome is None:
        sources.pop("verdict", None)
        text = "Reopened the report."
    else:
        sources["verdict"] = {"outcome": outcome, "reason": command["reason"].strip(), "at": now}
        text = "Resolved the report." if outcome == "Resolved" else "Dismissed the report."
    thread_id = thread["id"]
    record(state, now, "User", {"Thread": thread_id}, text, [{"ThreadUpdated": thread_id}])


def _file_choices(thread: dict[str, Any], path: str) -> list[dict[str, Any]]:
    return [
        suggestion["ChooseFileRevision"]
        for suggestion in (_choices(thread) or {}).get("suggestions", [])
        if isinstance(suggestion, dict) and suggestion.get("ChooseFileRevision", {}).get("path") == path
    ]


def _delete_file(state: dict[str, Any], path: str, now: str) -> None:
    if not path.strip():
        raise ValidationError("Choose a file to delete.")
    state["deleted_files"].setdefault(path, 0)
    for thread in state["threads"]:
        if _file_choices(thread, path):
            thread.update(
                state="Handled",
                summary=f"{path} was deleted.",
                review_version=thread.get("review_version", 0) + 1,
                updated_at=now,
            )
    record(state, now, "User", "Topic", f"Deleted file {path}.", [{"TopicUpdated": state["topic"]["id"]}])


def file(state: dict[str, Any], envelope: dict[str, Any], now: str) -> None:
    path, current = envelope["path"], envelope["current"]
    state["deleted_files"].pop(path, None)
    for thread in state["threads"]:
        choices = [choice for choice in _file_choices(thread, path) if choice["current"] != current]
        if not choices:
            continue
        for choice in choices:
            choice["current"] = current
        thread.update(
            review_version=thread.get("review_version", 0) + 1,
            updated_at=now,
            summary=f"Choose the current revision of {path}. Revision {current} is now current.",
        )
        thread_id = thread["id"]
        record(
            state,
            now,
            "Agent",
            {"Thread": thread_id},
            f"File head advanced to revision {current}.",
            [{"ThreadUpdated": thread_id}],
        )
    candidate = envelope.get("candidate")
    if candidate is None:
        return
    thread_id = envelope["id"]
    text = f"Conflicting revisions {current} and {candidate} of {path}"
    _receive(
        state,
        _message(thread_id, "System", "File sync", now, text),
        f"file-review/{candidate}/{path}",
        thread_id,
        now,
    )
    thread = lookup(state["threads"], thread_id, "thread")
    if thread["state"] != "Sorting":
        raise ValidationError(CHANGED)
    apply_inbox_decision(
        state,
        thread_id,
        {
            "Ask": {
                "summary": f"Choose the current revision of {path}",
                "reason": "Both revisions are saved.",
                "suggestions": [
                    {
                        "ChooseFileRevision": {
                            "path": path,
                            "current": current,
                            "candidate": candidate,
                            "use_candidate": use_candidate,
                        }
                    }
                    for use_candidate in (False, True)
                ],
            }
        },
        now,
    )


def _draft_reply(
    state: dict[str, Any], thread: dict[str, Any], task_id: str, details: dict[str, Any], now: str
) -> None:
    thread_id = thread["id"]
    original = question_message(thread)
    target = _reply_target(original) if original is not None else None
    if original is None or target is None:
        raise ValidationError(CHANGED)
    if target == "User":
        kind, destination = "user-reply", "your inbox"
    elif "Topic" in target:
        kind, destination = "topic-reply", target["Topic"]
    else:
        connection = target["Connection"]["connection"]
        destination = target["Connection"]["channel"]
        kind = (
            "slack-post-general"
            if connection == "slack" and destination.lstrip("#") == "general"
            else f"{connection}-reply"
        )
    task = tasks.new_task(task_id, details["task_title"], {"Inbox": thread_id}, thread_id, now)
    task.update(
        column="NeedsYou",
        action={
            "kind": kind,
            "label": "Send reply",
            "done_label": f"Reply sent in {destination}",
            "payload": {"to": target, "message": original["id"]},
        },
        result="Draft reply ready.",
        draft=details["draft"],
    )
    task["log"].append({"at": now, "text": "Drafted a reply for you to check."})
    tasks.insert_task(state, task, now)


def _accept_evidence(
    state: dict[str, Any], thread: dict[str, Any], fact_id: str, details: dict[str, Any], now: str
) -> None:
    thread_id = thread["id"]
    message = next((message for message in thread["messages"] if message["id"] == details["message"]), None)
    if message is None:
        raise ValidationError(NOT_OFFERED)
    task_id = details.get("task")
    if task_id is not None and lookup(state["tasks"], task_id, "task")["column"] == "Done":
        raise ValidationError(TASK_MOVED)
    outcomes = []
    if (text := details.get("fact")) is not None:
        target = _reply_target(message)
        via = message["author"]
        if target == "User":
            via = "user"
        elif isinstance(target, dict):
            via = "topic" if "Topic" in target else target["Connection"]["connection"]
        origin = message.get("origin")
        context.add_fact(
            state,
            {
                "id": fact_id,
                "text": text,
                "provenance": {
                    **({"origin": origin} if origin is not None else {}),
                    "author": message["author"],
                    "via": via,
                    "at": message["at"],
                    "thread": thread_id,
                },
                "superseded_by": None,
            },
            now,
        )
        outcomes.append({"Fact": fact_id})
    if task_id is not None:
        tasks.add_task_evidence(state, task_id, thread_id, f"{message['author']}: {message['text']}", now)
        outcomes.append({"Task": task_id})
    thread["outcomes"].extend(outcome for outcome in outcomes if outcome not in thread["outcomes"])


def _answer_suggestion(
    state: dict[str, Any], thread: dict[str, Any], task_id: str, kind: str, details: dict[str, Any], now: str
) -> str:
    thread_id = thread["id"]
    if kind == "DraftReply":
        _draft_reply(state, thread, task_id, details, now)
        return "Drafted a reply for review."
    if kind == "MakeTask":
        tasks.add_task(state, task_id, details["title"], {"Inbox": thread_id}, thread_id, now)
        return "Added a task from this thread."
    if kind == "AnswerInChat":
        messages = thread["messages"]
        if not messages or messages[0]["id"] != thread_id or _reply_target(messages[0]) != "User":
            raise ValidationError(CHANGED)
        tasks.add_requested_task(state, task_id, thread_id, messages[0]["text"], "ChatAnswer", now)
        return "Queued a PostHog Task to answer."
    if kind == "Investigate":
        source = question_message(thread)
        if source is None:
            raise ValidationError(CHANGED)
        tasks.add_requested_task(state, task_id, thread_id, f"Investigate: {source['text']}", "Investigate", now)
        return "Requested an investigation."
    if kind == "AcceptEvidence":
        _accept_evidence(state, thread, task_id, details, now)
        return "Accepted the proposed evidence."
    if kind == "LinkRepository":
        if context.select_github_repository(state, details.get("previous"), task_id, details["repository"], now):
            return "Linked the repository."
        return "The repository selection has changed."
    if kind == "ChooseFileRevision":
        if thread["key"] != f"file-review/{details['candidate']}/{details['path']}":
            raise ValidationError(NOT_OFFERED)
        return "Selected the offline revision." if details["use_candidate"] else "Kept the current file revision."
    if kind == "ResolveFacts":
        resolution = details["resolution"]
        context.resolve_facts(state, details["changed"], details["other"], resolution, "User", now)
        return {
            "KeepChanged": "Kept the added fact.",
            "KeepExisting": "Kept the existing fact.",
            "KeepBoth": "Kept both facts.",
            "KeepDependent": "Kept the remaining fact.",
            "RetireDependent": "Retired the unsupported fact.",
        }[resolution]
    raise ValidationError(NOT_OFFERED)


def _answer(state: dict[str, Any], thread: dict[str, Any], command: dict[str, Any], now: str) -> None:
    thread_id = thread["id"]
    if thread.get("review_version", 0) != (command.get("expected_review") or 0):
        raise ValidationError("This inbox question has changed. Open the current question to answer it.")
    question = _choices(thread)
    if question is None:
        raise ValidationError(CHANGED)
    suggestion = command["suggestion"]
    if suggestion not in question["suggestions"]:
        raise ValidationError(NOT_OFFERED)
    task_id = command["task_id"]
    kind, details = next(iter(suggestion.items())) if isinstance(suggestion, dict) else (suggestion, {})
    if kind == "SortAgain":
        text = "Queued for sorting."
        thread.update(state="Sorting", summary=text)
    elif kind == "Leave":
        text = "You chose to leave it."
        thread.update(state={"Skipped": {"reason": text, "rule": None}}, summary=text)
    else:
        text = _answer_suggestion(state, thread, task_id, kind, details, now)
        if kind in {"DraftReply", "MakeTask", "AnswerInChat", "Investigate"}:
            thread["outcomes"].append({"Task": task_id})
        thread.update(state="Handled", summary=f"{thread['summary']} {text}".strip())
    thread.update(updated_at=now, unseen=False)
    advanced = advance_question(thread)
    kinds = [{"ThreadUpdated": thread_id}]
    if kind == "Leave" and not advanced:
        kinds.append({"ThreadSkipped": thread_id})
    record(state, now, "User", {"Thread": thread_id}, text, kinds)
    if kind == "DraftReply":
        action = lookup(state["tasks"], task_id, "task")["action"]
        verdict, rule = tasks.decide(state["topic"]["rules"], action)
        if verdict == "Allow":
            tasks.approve(state, task_id, None, now)
        elif verdict == "Deny":
            tasks.move_task(state, task_id, "InProgress", now)
            tasks.progress(state, task_id, f"Refused by rule {rule}.", now)


def _stale_fact_choices(state: dict[str, Any], suggestions: list[Any]) -> bool:
    for suggestion in suggestions:
        if isinstance(suggestion, dict) and "ResolveFacts" in suggestion:
            review = suggestion["ResolveFacts"]
            if not context.can_resolve_facts(state, review["changed"], review["other"], review["resolution"]):
                return True
    return False


def close_stale_fact_reviews(state: dict[str, Any], now: str) -> None:
    for thread in state["threads"]:
        pending = thread.get("pending_questions", [])
        remaining = [question for question in pending if not _stale_fact_choices(state, question["suggestions"])]
        active = _stale_fact_choices(state, (_choices(thread) or {}).get("suggestions", []))
        thread["pending_questions"] = remaining
        if active:
            thread.update(state="Handled", summary="The facts changed. This review is closed.")
            advance_question(thread)
        if active or len(remaining) != len(pending):
            thread["updated_at"] = now
            thread_id = thread["id"]
            record(
                state,
                now,
                "Agent",
                {"Thread": thread_id},
                "Closed an outdated fact review.",
                [{"ThreadUpdated": thread_id}],
            )


def apply(state: dict[str, Any], command: dict[str, Any], now: str) -> bool:
    kind = command["kind"]
    if kind == "Chat":
        if any(task["id"] == command["task_id"] for task in state["tasks"]):
            raise ValidationError(ALREADY_DONE)
        message_id = command["message_id"]
        if not _receive(state, _message(message_id, "User", "You", now, command["text"]), message_id, message_id, now):
            raise ValidationError(ALREADY_DONE)
    elif kind == "ReceiveReport":
        _receive_report(state, command, now)
    elif kind == "DeleteFile":
        _delete_file(state, command["path"], now)
    elif kind in {"Answer", "MarkSeen", "ArchiveThread", "SetReportVerdict"}:
        thread_id = command["thread"]
        thread = lookup(state["threads"], thread_id, "thread")
        if kind == "Answer":
            _answer(state, thread, command, now)
        elif kind == "SetReportVerdict":
            _set_report_verdict(state, thread, command, now)
        else:
            if kind == "MarkSeen":
                thread.update(unseen=False, updated_at=now)
                text = f"Read “{thread['subject']}”."
            else:
                archived = state["archived_threads"]
                if thread_id not in archived:
                    archived.append(thread_id)
                    archived.sort()
                text = "Archived thread."
            record(state, now, "User", {"Thread": thread_id}, text, [{"ThreadUpdated": thread_id}])
    else:
        return False
    return True
