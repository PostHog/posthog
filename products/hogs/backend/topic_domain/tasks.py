from typing import Any

from rest_framework.exceptions import ValidationError

from . import context, inbox
from .common import lookup, record

_COLUMNS = {"Todo": "To do", "InProgress": "In progress", "NeedsYou": "Needs you", "Done": "Done"}
_STALE_REVIEW = "This task review has changed. Open the current proposal to review it."
_START_FOLLOW_UP = "start-follow-up"
_ACTION_LABELS = {
    _START_FOLLOW_UP: "starting follow-ups",
    "copy-change": "copy-only changes",
    "slack-reply": "replies in Slack",
    "slack-post-general": "posts in #general",
    "merge-pr": "pull request merges",
}


def _with_note(event: str, note: str) -> str:
    note = note.strip()
    if not note:
        return event
    return f"{event} {note}." if note[-1].isalnum() else f"{event} {note}"


def new_task(
    task_id: str, title: str, actor: str | dict[str, str], from_thread: str | None, now: str
) -> dict[str, Any]:
    return {
        "id": task_id,
        "title": title,
        "column": "Todo",
        "added_by": actor,
        "from_thread": from_thread,
        "queued": False,
        "review_before_start": False,
        "review_version": 0,
        "worker": None,
        "action": None,
        "result": None,
        "draft": None,
        "log": [],
        "created_at": now,
        "updated_at": now,
    }


def insert_task(state: dict[str, Any], task: dict[str, Any], now: str) -> None:
    task_id = task["id"]
    if any(item["id"] == task_id for item in state["tasks"]):
        raise ValidationError(f"duplicate ID {task_id}")
    if task["from_thread"] is not None:
        source = lookup(state["threads"], task["from_thread"], "thread")
        if task.get("parent") is None and source.get("parent_task") is not None:
            task["parent"] = source["parent_task"]
        if task.get("source_message") is None and (message := inbox.question_message(source)) is not None:
            task["source_message"] = message["id"]
    actor = task["added_by"]
    if isinstance(actor, dict) and "Inbox" in actor:
        lookup(state["threads"], actor["Inbox"], "thread")
    state["tasks"].append(task)
    record(
        state,
        now,
        actor,
        {"Task": task_id},
        f"Added “{task['title']}” to {_COLUMNS[task['column']]}.",
        [{"TaskAdded": task_id}],
    )


def add_task(
    state: dict[str, Any],
    task_id: str,
    title: str,
    actor: str | dict[str, str],
    from_thread: str | None,
    now: str,
) -> None:
    insert_task(state, new_task(task_id, title, actor, from_thread, now), now)


def decide(rules: list[dict[str, Any]], action: dict[str, Any]) -> tuple[str, str | None]:
    for rule in reversed(rules):
        effect, kind = next(iter(rule["effect"].items()))
        if effect in ("Allow", "Ask", "Deny") and kind == action["kind"]:
            return effect, rule["id"]
    return "Ask", None


def _is_routine_assignment(assignment: object) -> bool:
    return isinstance(assignment, dict) and "Routine" in assignment


def _follow_up_action(task: dict[str, Any]) -> dict[str, Any] | None:
    assignment = task.get("assignment")
    if task.get("parent") is None and task["added_by"] != "Agent":
        return None
    if assignment != "Investigate" and not _is_routine_assignment(assignment):
        return None
    return {
        "kind": _START_FOLLOW_UP,
        "label": "Start follow-up",
        "done_label": "Started follow-up",
        "depends_on_facts": [],
        "payload": {"task": task["id"]},
    }


def _reviewed_action(task: dict[str, Any]) -> dict[str, Any] | None:
    if task["column"] == "Done":
        return task["action"]
    if task["column"] in ("Todo", "InProgress") and task.get("approval_rule") is not None:
        return _follow_up_action(task)
    return None


def _pending_start(task: dict[str, Any]) -> dict[str, Any] | None:
    action = task["action"]
    if action is not None and action["kind"] == _START_FOLLOW_UP:
        return action
    action = _reviewed_action(task)
    return action if action is not None and action["kind"] == _START_FOLLOW_UP else None


def _start_error(state: dict[str, Any], task: dict[str, Any], action: dict[str, Any]) -> str | None:
    verdict, rule = decide(state["topic"]["rules"], action)
    if verdict == "Deny":
        return f"A current topic rule blocks this action ({rule})."
    if verdict == "Ask" and task.get("approval_rule") is None:
        return f"approve task {task['id']} before starting it"
    return None


def add_requested_task(
    state: dict[str, Any], task_id: str, thread: str, title: str, assignment: str | dict[str, str], now: str
) -> None:
    actor = "User" if assignment == "ChatAnswer" else {"Inbox": thread}
    task = new_task(task_id, title, actor, thread, now)
    task["assignment"] = assignment
    insert_task(state, task, now)


def _task_in(task: dict[str, Any], column: str) -> None:
    if task["column"] != column:
        raise ValidationError(f"task {task['id']} is in {task['column']}")


def _log(task: dict[str, Any], text: str, now: str) -> None:
    task["updated_at"] = now
    task["log"].append({"at": now, "text": text})


def add_task_evidence(state: dict[str, Any], task_id: str, thread: str, text: str, now: str) -> None:
    lookup(state["threads"], thread, "thread")
    task = lookup(state["tasks"], task_id, "task")
    _log(task, text, now)
    record(state, now, {"Inbox": thread}, {"Task": task_id}, text, [{"TaskUpdated": task_id}])


def _move_with_log(
    state: dict[str, Any],
    task: dict[str, Any],
    column: str,
    actor: str,
    text: str,
    now: str,
    extra: dict[str, Any] | None = None,
) -> None:
    task_id = task["id"]
    previous = task["column"]
    if previous == "Done":
        task.pop("suggestions", None)
    if previous == "NeedsYou":
        task.pop("input_question", None)
        task["review_version"] = task.get("review_version", 0) + 1
    # The worker may start before the person's Always allow command arrives.
    if not (previous == "Todo" and column == "InProgress" and _follow_up_action(task) is not None):
        task.pop("approval_rule", None)
    task.update(queued=False, column=column)
    if column != "InProgress":
        task["worker"] = None
    _log(task, text, now)
    kinds = [{"TaskMoved": {"task": task_id, "from": previous, "to": column}}]
    if extra is not None:
        kinds.append(extra)
    record(state, now, actor, {"Task": task_id}, text, kinds)


def routine_review_changed(state: dict[str, Any], task_id: str, now: str) -> None:
    task = lookup(state["tasks"], task_id, "task")
    _task_in(task, "NeedsYou")
    task["review_version"] = task.get("review_version", 0) + 1
    if task["review_before_start"]:
        detail = "The assigned routine changed. Review the updated automation before starting."
    else:
        task.update(action=None, draft=None)
        detail = "The proposing routine changed. Its previous action was withdrawn."
    task["result"] = detail
    _log(task, detail, now)
    record(state, now, "Agent", {"Task": task_id}, detail, [{"TaskUpdated": task_id}])


def move_task(state: dict[str, Any], task_id: str, column: str, now: str) -> None:
    task = lookup(state["tasks"], task_id, "task")
    if task["column"] == column:
        return
    if column in ("Todo", "InProgress"):
        if task["review_before_start"]:
            raise ValidationError(f"approve task {task_id} before starting it")
        if task["column"] != "InProgress" and (action := _follow_up_action(task)) is not None:
            if error := _start_error(state, task, action):
                raise ValidationError(error)
    if column == "Done":
        task["review_before_start"] = False
    task["action"] = None
    _move_with_log(state, task, column, "User", f"Moved “{task['title']}” to {_COLUMNS[column]}.", now)


def progress(state: dict[str, Any], task_id: str, worker: str, now: str) -> None:
    task = lookup(state["tasks"], task_id, "task")
    _task_in(task, "InProgress")
    task["worker"] = worker
    text = _with_note("Updated progress.", worker)
    _log(task, text, now)
    record(state, now, "Agent", {"Task": task_id}, text, [{"TaskUpdated": task_id}])


def approve(state: dict[str, Any], task_id: str, draft: str | None, now: str) -> None:
    task = lookup(state["tasks"], task_id, "task")
    _task_in(task, "NeedsYou")
    rules = state["topic"]["rules"]
    if task["review_before_start"]:
        if (action := _follow_up_action(task)) is not None:
            verdict, rule = decide(rules, action)
            if verdict == "Deny":
                raise ValidationError(f"A current topic rule blocks this action ({rule}).")
        task.update(review_before_start=False, action=None, result=None)
        _move_with_log(state, task, "Todo", "User", "Approved starting the task.", now)
        return
    action = task["action"]
    if action is not None:
        verdict, rule = decide(rules, action)
        if verdict == "Deny":
            raise ValidationError(f"A current topic rule blocks this action ({rule}).")
        context.check_action_evidence(state, action)
    if draft is not None:
        task["draft"] = draft
    offer_always = action is not None and not any(
        rule["effect"] in ({"Allow": action["kind"]}, {"Deny": action["kind"]}) for rule in rules
    )
    text = f"Completed “{task['title']}”." if action is None else f"Approved “{action['label']}”."
    _move_with_log(
        state, task, "Done", "User", text, now, {"TaskApproved": {"task": task_id, "offer_always": offer_always}}
    )


def _rule_from_approval(task: dict[str, Any], rule_id: str, now: str) -> dict[str, Any] | None:
    action = _reviewed_action(task)
    if action is None:
        return None
    kind = action["kind"]
    description = _ACTION_LABELS.get(kind, kind.replace("-", " ").replace("_", " "))
    return {
        "id": rule_id,
        "text": f"Always allow {description}.",
        "effect": {"Allow": kind},
        "from_task": task["id"],
        "created_at": now,
    }


def _check_review(task: dict[str, Any], expected: int | None) -> None:
    if task.get("review_version", 0) != (0 if expected is None else expected):
        raise ValidationError(_STALE_REVIEW)


def _approve_command(state: dict[str, Any], task: dict[str, Any], command: dict[str, Any], now: str) -> None:
    start = task["review_before_start"] and _follow_up_action(task) is not None
    approve(state, task["id"], command.get("edited_draft"), now)
    if start or task["column"] == "Done" and task["action"] is not None:
        task["approval_rule"] = command["rule_id"]
    if command["always"] and (rule := _rule_from_approval(task, command["rule_id"], now)) is not None:
        context.add_rule(state, rule, now)


def _allow_command(state: dict[str, Any], task: dict[str, Any], command: dict[str, Any], now: str) -> None:
    rule_id = command["rule_id"]
    rule = _rule_from_approval(task, rule_id, now)
    if rule is None or rule["effect"] != {"Allow": command["action_kind"]} or task.get("approval_rule") != rule_id:
        raise ValidationError(_STALE_REVIEW)
    action = _reviewed_action(task)
    if action is not None:
        verdict, denying_rule = decide(state["topic"]["rules"], action)
        if verdict == "Deny":
            raise ValidationError(f"A current topic rule blocks this action ({denying_rule}).")
    context.add_rule(state, rule, now)


def _send_back(state: dict[str, Any], task: dict[str, Any], note: str, now: str) -> None:
    _task_in(task, "NeedsYou")
    if task["review_before_start"]:
        column, event = "NeedsYou", "Requested a change before starting."
    else:
        task["action"] = None
        if _is_routine_assignment(task.get("assignment")):
            column, event = "Todo", "Requested another routine run."
        else:
            task["worker"] = "Revising"
            column, event = "InProgress", "Sent back for revision."
    _move_with_log(state, task, column, "User", _with_note(event, note), now)


def _decline_follow_up(state: dict[str, Any], task: dict[str, Any], now: str) -> None:
    _task_in(task, "NeedsYou")
    if not task["review_before_start"] or (task.get("parent") is None and task["added_by"] != "Agent"):
        raise ValidationError(_STALE_REVIEW)
    text = "Declined this follow-up."
    task.update(review_before_start=False, action=None, result=text)
    _move_with_log(state, task, "Done", "User", text, now)


def _accept_suggestion(state: dict[str, Any], command: dict[str, Any], now: str) -> None:
    parent_id, title = command["parent"], command["title"]
    parent = lookup(state["tasks"], parent_id, "task")
    suggestions = parent.get("suggestions", [])
    if title not in suggestions:
        raise ValidationError(_STALE_REVIEW)
    child = new_task(command["id"], title, "User", parent["from_thread"], now)
    child.update(parent=parent_id, queued=True)
    insert_task(state, child, now)
    suggestions.remove(title)
    if not suggestions:
        parent.pop("suggestions", None)
    record(
        state,
        now,
        "User",
        {"Task": parent_id},
        "Created a task from a suggested next step.",
        [{"TaskUpdated": parent_id}],
    )


def _add_report_task(state: dict[str, Any], command: dict[str, Any], now: str) -> None:
    report = lookup(state["threads"], command["thread"], "thread")
    if not inbox.is_agent_report(report):
        raise ValidationError("This item is not an agent report")
    message = inbox.question_message(report)
    detail = message["text"] if message is not None else ""
    instructions = [command["instructions"].strip(), f"# {report['subject']}", detail]
    sources = report.get("report_sources") or {}
    for evidence in sources.get("evidence", []):
        instructions.append(f"Evidence: {evidence['description']}\nSource: {evidence['source_id']}")
    instructions.extend(f"Source: {reference}" for reference in sources.get("references", []))
    task = new_task(command["id"], command["title"], "User", command["thread"], now)
    task.update(instructions="\n\n".join(instructions), queued=True)
    insert_task(state, task, now)


def _start_queued(state: dict[str, Any], task: dict[str, Any], command: dict[str, Any], now: str) -> None:
    task_id = task["id"]
    if not task["queued"]:
        raise ValidationError(f"task {task_id} is not queued")
    move_task(state, task_id, "InProgress", now)
    if command["kind"] == "StartTaskWithInput":
        if command.get("model") is not None:
            task["model"] = command["model"]
            task.pop("billing", None)
            task.pop("reasoning_effort", None)
        if message := command["message"]:
            task["instructions"] = f"{task.get('instructions', task['title'])}\n\n{message}"


def _add_configured(state: dict[str, Any], command: dict[str, Any], now: str) -> None:
    task = new_task(command["id"], command["title"], "User", None, now)
    task["queued"] = not command.get("start", True)
    if command.get("untitled", False):
        task["untitled"] = True
    for field in ("model", "reasoning_effort", "instructions", "billing"):
        if command.get(field) is not None:
            task[field] = command[field]
    insert_task(state, task, now)


def _plan_task(state: dict[str, Any], command: dict[str, Any], now: str) -> None:
    owner = command["owner"]
    if owner not in ("Human", "Session", "Investigate"):
        raise ValidationError("A planned task is for the person, the topic agent or a sub-agent")
    task = new_task(command["id"], command["title"], "Agent", None, now)
    task["assignment"] = owner
    if brief := command["brief"].strip():
        task["instructions"] = brief
    insert_task(state, task, now)


def _delete_task(state: dict[str, Any], task: dict[str, Any], now: str) -> None:
    task_id = task["id"]
    state["tasks"].remove(task)
    for thread in state["threads"]:
        thread["outcomes"] = [outcome for outcome in thread["outcomes"] if outcome != {"Task": task_id}]
    record(state, now, "User", {"Task": task_id}, "Deleted task.", [{"TaskUpdated": task_id}])


def _cancel(state: dict[str, Any], task: dict[str, Any], now: str) -> None:
    _task_in(task, "InProgress")
    text = "Run cancelled by person."
    task.update(action=None, result=text)
    _move_with_log(state, task, "NeedsYou", "User", text, now)


def _start(state: dict[str, Any], task: dict[str, Any], worker: str, now: str) -> None:
    _task_in(task, "Todo")
    if (action := _pending_start(task)) is not None:
        if error := _start_error(state, task, action):
            raise ValidationError(error)
        task["action"] = None
    task["worker"] = worker
    _move_with_log(state, task, "InProgress", "Agent", _with_note("Started work.", worker), now)


def _complete(state: dict[str, Any], task: dict[str, Any], result: str, now: str) -> None:
    _task_in(task, "InProgress")
    chat = task["from_thread"] if task.get("assignment") == "ChatAnswer" else None
    if chat is not None:
        lookup(state["threads"], chat, "thread")
    task["result"] = result
    _move_with_log(state, task, "Done", "Agent", _with_note("Completed the task.", result), now)
    if chat is not None:
        inbox.apply_inbox_decision(
            state, chat, {"Handle": {"summary": result, "outcomes": [{"Reply": {"to": "User", "text": result}}]}}, now
        )


def board(state: dict[str, Any], envelope: dict[str, Any], now: str) -> None:
    task = lookup(state["tasks"], envelope["id"], "task")
    stage = envelope.get("stage")
    raw_text = envelope.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    if stage == "start" and task["column"] == "Todo":
        _start(state, task, text, now)
    elif stage == "start":
        progress(state, task["id"], text, now)
    elif stage == "done":
        _complete(state, task, text, now)
    elif stage == "question":
        _task_in(task, "InProgress")
        task.update(input_question=text, result=None)
        _move_with_log(state, task, "NeedsYou", "Agent", text, now)
    else:
        if task["column"] not in ("Todo", "InProgress"):
            raise ValidationError(f"task {task['id']} is in {task['column']}")
        task.update(action=None, result=text)
        _move_with_log(state, task, "NeedsYou", "Agent", text, now)


def apply(state: dict[str, Any], command: dict[str, Any], now: str) -> bool:
    kind = command["kind"]
    if kind == "AddTask":
        add_task(state, command["id"], command["title"], "User", None, now)
    elif kind == "AddConfiguredTask":
        _add_configured(state, command, now)
    elif kind == "PlanTask":
        _plan_task(state, command, now)
    elif kind == "AddReportTask":
        _add_report_task(state, command, now)
    elif kind == "AcceptTaskSuggestion":
        _accept_suggestion(state, command, now)
    elif kind in (
        "DeleteTask",
        "Approve",
        "SendBack",
        "AllowReviewedAction",
        "CancelRun",
        "MoveTask",
        "StartTask",
        "StartTaskWithInput",
        "DeclineFollowUp",
    ):
        task = lookup(state["tasks"], command["task"], "task")
        if kind in ("Approve", "SendBack", "AllowReviewedAction", "DeclineFollowUp"):
            _check_review(task, command.get("expected_review"))
        if kind == "DeleteTask":
            _delete_task(state, task, now)
        elif kind == "Approve":
            _approve_command(state, task, command, now)
        elif kind == "AllowReviewedAction":
            _allow_command(state, task, command, now)
        elif kind == "SendBack":
            _send_back(state, task, command["note"], now)
        elif kind == "DeclineFollowUp":
            _decline_follow_up(state, task, now)
        elif kind == "CancelRun":
            _cancel(state, task, now)
        elif kind == "MoveTask":
            move_task(state, task["id"], command["column"], now)
        else:
            _start_queued(state, task, command, now)
    else:
        return False
    return True
