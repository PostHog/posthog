from datetime import datetime, timedelta
from importlib import import_module
from typing import Any
from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import structlog
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

import products.hogs.backend.service as service
import products.hogs.backend.replication as replication
from products.hogs.backend.board import RETRY_MESSAGE, send_task_message
from products.hogs.backend.budget import BUDGET_USED, BudgetUsed, budget_blocked, weekly_limit
from products.hogs.backend.chat import start_turn
from products.hogs.backend.connectors import confirm as confirm_connector
from products.hogs.backend.domain import transition
from products.hogs.backend.github import repository_suggestion, selected_repositories
from products.hogs.backend.goal_scout_runs import start_followup
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import CommandReceipt, Topic
from products.hogs.backend.scout_registry import scout_team_id
from products.hogs.backend.tasks.tasks import check_topic_goals, schedule_topic_reconciliation
from products.hogs.backend.topic_domain import context, needs, research
from products.hogs.backend.topic_domain.commands import timestamp, weekly_budget
from products.hogs.backend.topic_domain.rules import POSTHOG_ACCESS_PREFIX, POSTHOG_WRITE_AREAS
from products.hogs.backend.topic_domain.threads import all_threads, conversation_event, find_thread
from products.signals.backend.facade import api as signals
from products.tasks.backend.facade import (
    api as tasks,
    cancellation,
)

logger = structlog.get_logger(__name__)


def _send(topic: Topic, command_id: UUID, body: dict, request: Request | None = None) -> None:
    result = replication.apply_command(
        topic.team_id, topic.owner, command_id, topic.pk, body, scout_request=request, from_need=True
    )
    if result["status"] != "applied":
        raise ValidationError(result.get("reason") or "This change could not be applied. Try again.")
    topic.refresh_from_db()


def _thread(state: dict, key: str) -> dict:
    thread = find_thread(state, key)
    if thread is None:
        raise ValidationError("This request is no longer available.")
    return thread


def _task(state: dict, key: str) -> dict:
    task = next((row for row in state["tasks"] if row["id"] == key), None)
    if not task:
        raise ValidationError("This task is no longer available.")
    return task


def _text(payload: dict) -> str:
    text = payload.get("text") or ""
    if not text.strip() or len(text) > 32000:
        raise ValidationError("Enter an answer of up to 32000 characters.")
    return text


def _retry_chat(topic: Topic, key: UUID, source: str, model: str | None) -> None:
    original = _thread(topic.state, source)
    message = original["messages"][0]["text"] if original["messages"] else None
    if not message:
        raise ValidationError("The original message is no longer available.")
    if model:
        service.chat_models(topic.team_id, topic.owner_id, topic.pk, True, model, None)
    message_id = str(uuid5(key, "message"))
    _send(topic, key, {"kind": "Chat", "message_id": message_id, "task_id": str(key), "text": message})
    if failure := original.get("run_failed", {}).get("start_failure"):
        _thread(topic.state, message_id)["retried_start_failure"] = failure


def _resume_chat(topic: Topic, source: str, message: str, *, allow_once: str | None = None) -> None:
    if not start_turn(topic, topic.owner, uuid4(), message, target_message_id=UUID(source), allow_once=allow_once):
        raise ValidationError("Wait for the current reply or stop it, then try again.")
    topic.refresh_from_db()


def _task_action(topic: Topic, key: UUID, need: dict, action: str, payload: dict) -> str:
    item = _task(topic.state, need["source"])
    task_id = item["id"]
    review: dict[str, Any] = {"task": task_id, "expected_review": item["review_version"]}
    if action == "answer":
        answer = _text(payload)
        send_task_message(topic.team_id, topic.owner_id, topic.pk, UUID(task_id), answer, None, message_id=key)
        topic.refresh_from_db()
        if _task(topic.state, task_id).get("budget_blocked"):
            return "The answer is waiting for budget."
        return "Passed your answer to the task."
    if action == "link":
        repository = item["repository_request"]
        _send(
            topic,
            key,
            {
                "kind": "AddContextSource",
                "source": {
                    "id": str(key),
                    "connection": "github",
                    "kind": "repository",
                    "key": repository,
                    "label": repository,
                },
            },
        )
        if context.approve_repository_permission(topic.state, repository, str(key), timestamp(timezone.now())):
            topic.save_internal_state()
        send_task_message(
            topic.team_id,
            topic.owner_id,
            topic.pk,
            UUID(task_id),
            "The person linked the repository. Continue the task.",
            None,
            message_id=key,
        )
        topic.refresh_from_db()
        return "Linked the repository."
    if action == "continue":
        confirm_connector(topic, item["connector_request"])
        topic.save_internal_state()
        send_task_message(
            topic.team_id,
            topic.owner_id,
            topic.pk,
            UUID(task_id),
            "The person connected the service. Continue the task.",
            None,
            message_id=key,
        )
        topic.refresh_from_db()
        return "The connection is ready. Continued the task."
    if action in {"approve", "always", "edit"}:
        _send(
            topic,
            key,
            {
                "kind": "Approve",
                **review,
                "rule_id": str(key),
                "always": action == "always",
                "edited_draft": _text(payload) if action == "edit" else None,
            },
        )
        return "Approved."
    if action == "decline":
        _send(topic, key, {"kind": "DeclineFollowUp", **review})
        return "Declined."
    if action == "leave":
        if need["kind"] == "question":
            return "Skipped the question."
        if need["kind"] in {"model", "retry"}:
            return "Dismissed the failure." if item.get("start_retry_exhausted") else "Left the task without retrying."
        if need["kind"] != "review":
            return "Left the task waiting."
        _send(topic, key, {"kind": "MoveTask", "task": task_id, "column": "Done"})
        return "Closed the task."
    if action == "retry" and (answer := item.get("queued_answer")):
        send_task_message(
            topic.team_id, topic.owner_id, topic.pk, UUID(task_id), answer, payload.get("model"), message_id=key
        )
        topic.refresh_from_db()
        if _task(topic.state, task_id).get("budget_blocked"):
            return "The answer is waiting for budget."
        return "Passed your answer to the task."
    if action == "retry" and payload.get("model"):
        send_task_message(
            topic.team_id, topic.owner_id, topic.pk, UUID(task_id), RETRY_MESSAGE, payload["model"], message_id=key
        )
        return "Retry requested."
    _send(topic, key, {"kind": "SendBack", **review, "note": payload.get("text") or ""})
    return "Sent the task back." if action == "send_back" else "Retry requested."


def _inbox_action(topic: Topic, key: UUID, need: dict, action: str) -> str:
    original = _thread(topic.state, need["source"])
    suggestion = original["state"]["NeedsYou"]["suggestions"][int(action.removeprefix("choice_"))]
    _send(
        topic,
        key,
        {
            "kind": "Answer",
            "thread": original["id"],
            "expected_review": original["review_version"],
            "suggestion": suggestion,
            "task_id": str(key),
        },
    )
    if isinstance(suggestion, dict) and "LinkRepository" in suggestion:
        if not original.get("mission_repository_link") and not topic.turns.filter(finished_at=None).exists():
            _resume_chat(topic, original["id"], "The person linked the repository. Continue the work they requested.")
        return "Linked the repository."
    return "Saved your choice."


def _resume_budget_work(topic: Topic, blocked: dict, key: UUID) -> None:
    if blocked["resource"] == "chat":
        _retry_chat(topic, uuid5(key, "budget-retry"), blocked["source"], None)
    elif blocked["resource"] == "task":
        task = next((t for t in topic.state["tasks"] if t["id"] == blocked["source"]), None)
        if task is None or task["column"] != "NeedsYou" or not task.get("budget_blocked"):
            return
        if task["review_before_start"]:
            task.pop("budget_blocked")
        elif answer := task.get("queued_answer"):
            send_task_message(topic.team_id, topic.owner_id, topic.pk, UUID(task["id"]), answer, None, message_id=key)
            topic.refresh_from_db()
        else:
            _task_action(topic, uuid5(key, "budget-retry"), {"source": task["id"], "kind": "retry"}, "retry", {})


def _budget_action(topic: Topic, key: UUID, action: str, payload: dict) -> str:
    if action == "wait":
        topic.state["budget_wait"]["resume_on_reset"] = True
        return "Waiting for the weekly reset."
    amount = weekly_budget(payload.get("weekly_usd"))
    current = weekly_limit(topic)
    if amount is None or current is None or amount <= current:
        raise ValidationError("Enter a weekly budget above the current limit.")
    blocked = topic.state["budget_wait"]
    _send(topic, key, {"kind": "SetBudget", "weekly_usd": amount})
    if budget_blocked(topic):
        needs.hold_for_budget(topic.state, blocked["resource"], blocked["source"], timezone.now())
        return "Raised the budget. This week’s spend still reaches the new limit."
    _resume_budget_work(topic, blocked, key)
    topic.state.pop("budget_wait", None)
    _offer_budget_retries(topic)
    return "Raised the weekly budget."


def _offer_budget_retries(topic: Topic) -> None:
    for task in topic.state["tasks"]:
        if task["column"] == "NeedsYou" and task.pop("budget_blocked", False) and not task["review_before_start"]:
            task.setdefault("run_failed", "failed")
            task["result"] = "This task was waiting for budget. Try again?"


def settle_budget_wait(topic: Topic) -> None:
    blocked = topic.state.get("budget_wait")
    if not blocked or needs.budget_current(topic.state, timezone.now()):
        return
    if budget_blocked(topic):
        return
    topic.state.pop("budget_wait")
    if blocked.get("resume_on_reset"):
        _resume_budget_work(topic, blocked, uuid5(topic.pk, f"budget-reset:{blocked['week']}:{blocked['source']}"))
        topic.state.pop("budget_wait", None)
    _offer_budget_retries(topic)
    topic.save_and_publish()


def _scout_action(topic: Topic, source: str, action: str) -> str:
    if action == "leave":
        return "Left goal research without retrying."
    trigger = next(row for row in topic.state["pending_goal_research"] if row["id"] == source)
    trigger.update(status="pending", attempts=0, reason="Goal research will try again.")
    trigger.pop("retry_at", None)
    transaction.on_commit(lambda: check_topic_goals.delay(topic.team_id, topic.owner_id, str(topic.pk)), robust=True)
    return "Queued goal research to try again."


def _proposal_repository(topic: Topic, key: UUID, source: str, action: str, payload: dict) -> None:
    repository = _text(payload).strip() if action == "link_repo" else action.removeprefix("repo:")
    linked = {name.casefold(): name for name in selected_repositories(topic.state)}
    if repository.casefold() in linked:
        repository = linked[repository.casefold()]
    else:
        if action != "link_repo" or not isinstance(repository_suggestion(repository, topic.state), dict):
            raise ValidationError("Enter a GitHub repository as owner/repository.")
        _send(
            topic,
            key,
            {
                "kind": "AddContextSource",
                "source": {
                    "id": str(key),
                    "connection": "github",
                    "kind": "repository",
                    "key": repository,
                    "label": repository,
                },
            },
        )
    topic.state["goal_proposals"][source]["where"] = f"repository:{repository}"
    thread = _thread(topic.state, topic.state["goal_proposals"][source]["trigger_id"])
    thread["outcomes"].append(
        {"Reply": {"to": "User", "text": f"Selected {repository}.", "at": timestamp(timezone.now()), "system": True}}
    )


def _save_owner_answer(topic: Topic, key: UUID, source: str, answer: str, message_id: str | None) -> None:
    at = timestamp(timezone.now())
    _send(topic, key, {"kind": "AddFact", "fact": context.owner_fact(str(key), answer, at, source, message_id)})
    topic.state["goal_findings"][source]["answer_fact_id"] = str(key)


def _goal_question(topic: Topic, key: UUID, source: str, action: str, payload: dict, message_id: str | None) -> str:
    if action == "leave":
        topic.state["goal_findings"][source]["question_status"] = "dismissed"
        return "Skipped the question."
    answer = _text(payload)
    _save_owner_answer(topic, key, source, answer, message_id)
    topic.state["goal_findings"][source]["question_status"] = "answered"
    queued = research.continue_research(topic.state, source, "answer", answer, timestamp(timezone.now()))
    if queued:
        transaction.on_commit(
            lambda: check_topic_goals.delay(topic.team_id, topic.owner_id, str(topic.pk)), robust=True
        )
    if queued or topic.state["goal_findings"][source].get("continuation_wait"):
        return "Saved your answer as a fact. I'll look again with your answer at the next check."
    return "Saved your answer as a fact."


def _goal_check(topic: Topic, source: str, action: str) -> str | None:
    finding = topic.state["goal_findings"][source]
    if action == "approve":
        try:
            task_id = start_followup(topic, finding, finding["check_brief"], approved=True)
        except BudgetUsed:
            finding["check_reason"] = BUDGET_USED
            now = timezone.now()
            if not needs.budget_current(topic.state, now):
                needs.hold_for_budget(topic.state, "goal_check", source, now)
            return None
        finding = topic.state["goal_findings"][source]
        finding.update(check_status="started", research_task_id=task_id)
        line = "Started the check."
    else:
        finding["check_status"] = "dismissed"
        line = "Skipped the check."
    for field in ("check_brief", "check_reason"):
        finding.pop(field, None)
    if (topic.state.get("budget_wait") or {}).get("source") == source:
        topic.state.pop("budget_wait")
    return line


def _implementation_action(topic: Topic, key: UUID, source: str, action: str) -> str | None:
    proposal = topic.state["goal_proposals"][source]
    if action == "wait":
        return None
    if action == "live":
        research.confirm_live(topic.state, proposal, timestamp(timezone.now()))
        if proposal.get("basis_kind") == "report":
            return "I’ll keep an eye on it."
        if proposal.get("effect") == "adds_data":
            return "Recorded that the new data is available."
        return "Recorded that the change is live."
    if action == "close":
        item = _task(topic.state, proposal["task_id"])
        if item["column"] == "NeedsYou":
            _send(topic, uuid4(), {"kind": "MoveTask", "task": item["id"], "column": "Done"})
        topic.state["goal_proposals"][source]["status"] = "closed"
        return "Closed the change."
    send_task_message(
        topic.team_id, topic.owner_id, topic.pk, UUID(proposal["task_id"]), RETRY_MESSAGE, None, message_id=key
    )
    topic.refresh_from_db()
    if _task(topic.state, proposal["task_id"]).get("budget_blocked"):
        return "The task is waiting for budget."
    topic.state["goal_proposals"][source].pop("build_result")
    return "Retry requested."


def _perform(
    topic: Topic, key: UUID, need: dict, action: str, payload: dict, request: Request | None, message_id: str | None
) -> str | None:
    source = need["source"]
    match need["resource"]:
        case "task":
            return _task_action(topic, key, need, action, payload)
        case "inbox":
            return _inbox_action(topic, key, need, action)
        case "chat":
            if action == "leave":
                failure = _thread(topic.state, source).get("run_failed", {})
                return (
                    "Dismissed the failure."
                    if failure.get("retry_allowed") is False
                    else "Left the reply without retrying."
                )
            _retry_chat(topic, key, source, payload.get("model"))
            return "Retry requested."
        case "proposal":
            if action == "link_repo" or action.startswith("repo:"):
                _proposal_repository(topic, key, source, action, payload)
                return None
            _send(
                topic,
                key,
                {"kind": "ApproveProposal" if action == "approve" else "DeclineProposal", "proposal": source},
            )
            return "Approved the proposal." if action == "approve" else "Declined the proposal."
        case "goal_question":
            return _goal_question(topic, key, source, action, payload, message_id)
        case "goal_check":
            return _goal_check(topic, source, action)
        case "report_question":
            if action == "answer":
                fact = context.owner_fact(str(key), _text(payload), timestamp(timezone.now()), source, message_id)
                _send(topic, key, {"kind": "AddFact", "fact": fact})
            _thread(topic.state, source)["report_reaction"].pop("need", None)
            return "Saved your answer as a fact." if action == "answer" else "Skipped the question."
        case "report_check":
            thread = _thread(topic.state, source)
            if action == "approve":
                import_module("products.hogs.backend.report_turns").start_check(
                    topic, thread, timestamp(timezone.now())
                )
                return "Started the check."
            thread["report_reaction"].pop("need", None)
            thread["report_reaction"].pop("report", None)
            return "Skipped the check."
        case "implementation":
            return _implementation_action(topic, key, source, action)
        case "goal":
            goal = next(row for row in topic.state["topic"]["goals"] if row["id"] == source)
            command = (
                {"kind": "SetGoalRhythm", "goal": source, "period": goal["suggested_rhythm"]}
                if action == "accept"
                else {"kind": "DismissGoalRhythm", "goal": source}
            )
            _send(topic, key, command, request)
            return "Updated the check schedule." if action == "accept" else "Kept the current check schedule."
        case "scout":
            return _scout_action(topic, source, action)
        case "budget":
            return _budget_action(topic, key, action, payload)
        case "posthog_chat" | "posthog_task":
            chat = need["resource"] == "posthog_chat"
            anchor = _thread(topic.state, source) if chat else _task(topic.state, source)
            area = anchor.pop("posthog_access_request")["area"]
            area_label = POSTHOG_WRITE_AREAS[area][0]
            label = area_label.lower()
            once = area if action == "allow_once" else None
            if not once:
                context.set_permission(
                    topic.state,
                    f"{POSTHOG_ACCESS_PREFIX}{area}",
                    "Allow" if action == "allow" else "Deny",
                    None,
                    str(key),
                    timestamp(timezone.now()),
                )
            if action in {"allow", "allow_once"}:
                line = f"{area_label}: Allow"
                if once:
                    line = f"{area_label}: Allow once"
                prompt = f"The person allowed changes to {label}. Continue the original request."
            else:
                line = f"{area_label}: Deny"
                prompt = f"The person declined changes to {label}. Continue the original request without those changes."
            topic.save_internal_state()
            if chat:
                _resume_chat(topic, source, prompt, allow_once=once)
            else:
                send_task_message(
                    topic.team_id, topic.owner_id, topic.pk, UUID(source), prompt, None, message_id=key, allow_once=once
                )
                topic.refresh_from_db()
            return line
        case "connector":
            anchor = _thread(topic.state, source)
            connector = anchor["connector_request"]
            if action == "leave":
                if connector.get("mode") == "grant":
                    declined = topic.state.setdefault("mcp_declined_grants", {}).setdefault(connector["use"], [])
                    declined.append(connector["gateway_server_id"])
                anchor.pop("connector_request")
                return "Left the connection unchanged."
            next_request = confirm_connector(topic, connector, grant=action == "grant")
            anchor.pop("connector_request")
            if next_request:
                anchor["connector_request"] = next_request
                return "Connected the service."
            topic.save_internal_state()
            _resume_chat(topic, source, "The person approved the connection. Continue the original request.")
            return "The connection is ready. Continued the request."
        case _:
            raise ValidationError("This request is no longer available.")


def _resolution(state: dict, need: dict, action: str, message: str) -> dict:
    resolution = {"option": action, "message": message}
    source = need["source"]
    match need["resource"]:
        case "task" | "posthog_task":
            item_id = source
        case "proposal" | "implementation":
            item_id = state["goal_proposals"][source].get("task_id")
        case "goal_check":
            item_id = state["goal_findings"][source].get("research_task_id")
        case _:
            item_id = None
    if item_id and (item := next((row for row in state["tasks"] if row["id"] == item_id), None)):
        resolution.update(task_id=item_id, task_column=item["column"])
    return resolution


def closed_result(topic: Topic, command_id: UUID, need_id: str) -> dict | None:
    thread = find_thread(topic.state, need_id, allow_missing=True)
    if thread is not None and (record := needs.closure_record(thread)):
        return {"status": "closed", "id": command_id, "topic": topic.pk, "closure": record}
    return None


def proposal_request_id(state: dict, proposal: dict) -> str:
    return next(
        (
            need["id"]
            for thread in all_threads(state)
            if (need := thread.get("need")) and need["resource"] == "proposal" and need["source"] == proposal["id"]
        ),
        proposal["trigger_id"],
    )


def legacy_answer(state: dict, command: dict) -> tuple[str | None, str | None]:
    kind = command["kind"]
    if kind in {"ApproveProposal", "DeclineProposal"}:
        proposal = state.get("goal_proposals", {}).get(command["proposal"])
        if proposal:
            return proposal_request_id(state, proposal), "approve" if kind == "ApproveProposal" else "decline"
    elif kind in {"Answer", "Approve", "DeclineFollowUp", "SendBack"}:
        inbox = kind == "Answer"
        resource = "inbox" if inbox else "task"
        source = command["thread" if inbox else "task"]
        expected = command.get("expected_review")
        for thread in reversed(all_threads(state)):
            need = thread.get("need")
            if not need or (need["resource"], need["source"]) != (resource, source):
                continue
            review = need.get("review_version")
            if review is None and inbox:
                review = int(need["version"])
            if expected is not None and review is not None and expected != review:
                continue
            if need["status"] != "open":
                return need["id"], None
            if inbox:
                anchor = find_thread(state, source)
                disposition = anchor["state"] if anchor else None
                suggestions = (
                    disposition.get("NeedsYou", {}).get("suggestions", []) if isinstance(disposition, dict) else []
                )
                if command["suggestion"] in suggestions:
                    return need["id"], f"choice_{suggestions.index(command['suggestion'])}"
            else:
                action = "decline" if kind == "DeclineFollowUp" else "send_back" if kind == "SendBack" else "approve"
                if kind == "SendBack" and need["kind"] in {"model", "retry"}:
                    action = "retry"
                if kind == "Approve":
                    action = "always" if command.get("always") else "edit" if command.get("edited_draft") else "approve"
                if any(option["id"] == action for option in need["options"]):
                    return need["id"], action
            break
    return None, None


def _withdraw(state: dict, thread: dict, reason: str, at: str) -> None:
    need = thread["need"]
    source = need["source"]
    match need["resource"]:
        case "proposal":
            state["goal_proposals"][source]["status"] = "closed"
        case "posthog_chat" | "posthog_task" | "connector":
            anchor = _task(state, source) if need["resource"] == "posthog_task" else _thread(state, source)
            field = "connector_request" if need["resource"] == "connector" else "posthog_access_request"
            anchor.pop(field, None)
        case "task" if need["kind"] in {"question", "connector", "repository"}:
            item = _task(state, source)
            for field in ("input_question", "input_question_details", "connector_request", "repository_request"):
                item.pop(field, None)
        case "inbox" if need["kind"] == "repository":
            anchor = _thread(state, source)
            if not any(message["producer"] == "User" and message["id"] == source for message in anchor["messages"]):
                raise PermissionDenied("This request belongs to the inbox.")
            anchor.update(state="Handled", unseen=False)
        case "goal_question":
            state["goal_findings"][source]["question_status"] = "dismissed"
        case "goal_check":
            state["goal_findings"][source]["check_status"] = "dismissed"
        case "report_question" | "report_check":
            reaction = _thread(state, source)["report_reaction"]
            reaction.pop("need", None)
            if need["resource"] == "report_check":
                reaction.pop("report", None)
        case _:
            raise PermissionDenied("The Hog can only withdraw its own requests.")
    needs.close(thread, at, state="withdrawn", reason=reason)


def resolve(
    topic: Topic,
    command_id: UUID,
    fingerprint: str,
    command: dict,
    *,
    agent: bool,
    request: Request | None,
    answer_message_id: UUID | None = None,
) -> dict:
    topic.state = replication.snapshot(topic)["state"]
    now = timezone.now()
    needs.sync_needs(topic.state, now)
    thread = _thread(topic.state, command["need_id"])
    need = thread.get("need")
    if closed := closed_result(topic, command_id, command["need_id"]):
        return closed
    if not need or need["status"] != "open":
        raise ValidationError("This request is no longer open.")
    if command["kind"] in {"DeferNeed", "WithdrawNeed"}:
        at = timestamp(now)
        if command["kind"] == "DeferNeed":
            if agent:
                raise PermissionDenied("Only the person can move a request to Later.")
            needs.move_to_queue_end(topic.state, need)
        else:
            if not agent:
                raise PermissionDenied("Only the Hog can withdraw its request.")
            _withdraw(topic.state, thread, command["reason"], at)
        topic.save_and_publish(command_id=command_id, fingerprint=fingerprint)
        return {"status": "applied", "id": command_id, "topic": topic.pk, "revision": topic.revision}
    is_reply = command["kind"] == "Chat"
    message_id = command["message_id"] if is_reply else str(answer_message_id) if answer_message_id else None
    action = "answer" if is_reply else command["option"]
    option = next((row for row in need["options"] if row["id"] == action), None)
    if option is None:
        raise ValidationError("Choose one of the options on this card.")
    if agent and option["person_only"]:
        raise PermissionDenied(needs.BUTTONS)
    if option.get("href"):
        raise ValidationError("Open the connection link on the card.")
    if option["input"] == "model" and not command.get("model"):
        raise ValidationError("Pick an available model to retry.")
    if option["input"] in {"text", "draft", "repository"}:
        _text(command)
    at = timestamp(now)
    if need["resource"] == "proposal" and action == "approve" and budget_blocked(topic):
        needs.hold_for_budget(topic.state, "proposal", need["source"], now)
        line = None
    else:
        line = _perform(topic, uuid5(command_id, "action"), need, action, command, request, message_id)
    if is_reply:
        topic.state = transition(
            "topic",
            topic.state,
            {"topic": topic.pk, "id": command_id, "issued_at": now, "command": command},
        )
        answer = _thread(topic.state, command["message_id"])
        answer.update(state="Handled", unseen=False)
    if line and (resolved := find_thread(topic.state, thread["id"])):
        resolution = _resolution(topic.state, need, action, line)
        if message_id:
            resolution["answer_message_id"] = message_id
        elif option["input"] and isinstance(command.get("text"), str) and command["text"].strip():
            resolution["answer_text"] = command["text"]
        needs.close(resolved, at, resolution)
    topic.save_and_publish(command_id=command_id, fingerprint=fingerprint)
    return {"status": "applied", "id": command_id, "topic": topic.pk, "revision": topic.revision}


def deliver_scout_stops(topic: Topic) -> None:
    stop = topic.state.get("scout_stop")
    if not stop:
        return
    requested = parse_datetime(stop["at"])
    if requested is None:
        return
    now = timezone.now()
    goal_starts = {skill: datetime.fromisoformat(at) for skill, at in stop["launching"].items()}
    skills = topic.state.get("scout_registry", {}).keys() | goal_starts.keys()
    team_id = scout_team_id(topic)
    runs = signals.scout_runs_for_skills(team_id, skills, start=requested - timedelta(days=1), end=now)
    for row in runs:
        if row.started_at > requested and (
            row.skill_name not in goal_starts or row.started_at > requested + timedelta(minutes=10)
        ):
            continue
        run = tasks.get_task_run(row.task_run_id, team_id)
        if run and not run.is_terminal:
            cancellation.cancel_task_run(
                row.task_run_id,
                run.task_id,
                team_id,
                source="hogs",
                requested_by_user_id=topic.owner_id,
            )
    if now >= requested + timedelta(minutes=10):
        with transaction.atomic():
            lock_owner(topic.owner_id)
            topic.refresh_from_db(fields=["state"])
            if topic.state.get("scout_stop") == stop:
                topic.state.pop("scout_stop")
                topic.save_internal_state()


def _record_scout_stop(topic: Topic) -> str | None:
    launching = {}
    stopped_goal = False
    for trigger in topic.state.get("pending_goal_research", []):
        if trigger["status"] == "submitted":
            run = topic.state.get("goal_scout_runs", {}).get(trigger["id"])
            if run:
                launching[run["skill_name"]] = run["submitted_at"]
            trigger.update(status="stopped", reason="Stopped by the person.")
            stopped_goal = True
    if not stopped_goal and not topic.state.get("scout_registry"):
        return None
    topic.state["scout_stop"] = {"at": timestamp(timezone.now()), "launching": launching}
    transaction.on_commit(lambda: schedule_topic_reconciliation(topic.team_id, topic.pk), robust=True)
    return "Stopped the goal research." if stopped_goal else "Asked the Scouts to stop."


def stop_work(topic: Topic, command_id: UUID, fingerprint: str, task_id: str | None) -> dict:
    stopped_work = []
    if task_id:
        task = _task(topic.state, task_id)
        if task["column"] == "InProgress":
            _send(topic, uuid5(command_id, "task"), {"kind": "CancelRun", "task": task_id})
        elif task["column"] == "NeedsYou":
            _send(topic, uuid5(command_id, "task"), {"kind": "MoveTask", "task": task_id, "column": "Done"})
        else:
            raise ValidationError("This task is no longer running or waiting for an answer.")
        stopped_work.append(f"Stopped “{task['title']}”.")
    else:
        latest = topic.turns.filter(finished_at=None).last()
        if latest:
            result = service.stop_chat(
                topic.team_id, topic.owner_id, topic.pk, latest.target_message_id or latest.message_id
            )
            if result["status"] == "unavailable":
                raise ValidationError(result.get("reason") or "Could not record the stop request.")
            topic.refresh_from_db()
            stopped_work.append("Asked the chat run to stop.")
        active = [task for task in topic.state["tasks"] if task["column"] == "InProgress"]
        for task in active:
            _send(topic, uuid5(command_id, task["id"]), {"kind": "CancelRun", "task": task["id"]})
        if active:
            stopped_work.append("Asked the running tasks to stop.")
        if scout_stop := _record_scout_stop(topic):
            stopped_work.append(scout_stop)
    if stopped_work:
        conversation_event(
            topic.state, str(uuid5(command_id, "stop")), " ".join(stopped_work), timestamp(timezone.now()), system=True
        )
        topic.save_and_publish(command_id=command_id, fingerprint=fingerprint)
    else:
        CommandReceipt.objects.for_team(topic.team_id).create(
            team_id=topic.team_id, topic=topic, command_id=command_id, revision=topic.revision, fingerprint=fingerprint
        )
    return {"status": "applied", "id": command_id, "topic": topic.pk, "revision": topic.revision}
