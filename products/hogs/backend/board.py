import json
from datetime import datetime
from hashlib import sha256
from importlib import import_module
from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

import requests
import structlog
from pydantic import JsonValue
from rest_framework.exceptions import NotFound, ValidationError

from posthog.models import User

from products.hogs.backend.budget import BUDGET_USED, budget_blocked, check_budget, research_budget_reason
from products.hogs.backend.chat import (
    check_access,
    environment,
    failed_run_text,
    model_unavailable,
    run_answer,
    start_failure,
    stop_turn,
)
from products.hogs.backend.connectors import (
    installation_ids,
    snapshot as connector_snapshot,
)
from products.hogs.backend.domain import transition
from products.hogs.backend.github import selected_repositories
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.model_selection import resolve_run_model
from products.hogs.backend.models import BoardRun, ChatTurn, Topic
from products.hogs.backend.report_access import may_read_report
from products.hogs.backend.source_links import normalize_reply_links
from products.hogs.backend.task_profiles import (
    HOGS,
    HOGS_BUILD,
    HOGS_CHAT,
    HOGS_PERSON_BOARD,
    HOGS_READ_SCOPES,
    agent_instructions,
    rule_instructions,
    run_scopes,
)
from products.hogs.backend.task_results import (
    implementation_result,
    output_instructions,
    research_output_error,
    research_question,
    research_result,
    task_output_schema,
)
from products.hogs.backend.tasks import schedule_topic_reconciliation
from products.hogs.backend.tasks.tasks import check_topic_goals
from products.hogs.backend.topic_domain.commands import timestamp
from products.hogs.backend.topic_domain.common import title_line
from products.hogs.backend.topic_domain.context import build_repository_keys
from products.hogs.backend.topic_domain.needs import close_stopped_access, hold_for_budget
from products.hogs.backend.topic_domain.research import continue_research, followup_finding, record_implementation
from products.hogs.backend.topic_domain.rules import compatible_rules
from products.hogs.backend.topic_domain.threads import conversation_event, find_thread
from products.tasks.backend.facade import api
from products.tasks.backend.facade.profiles import TaskProfile, TaskRunOptions

QUESTION_MARKER = "\n\nYou asked: "
ANSWER_MARKER = "\n\nThe person answered: "
RETRY_MESSAGE = "The person asked you to try this task again. Continue from where you stopped."
TASK_START_NO_RUN = "No run was created for this task. Try starting it again."
logger = structlog.get_logger(__name__)


def stopped_time(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def task_conversation(
    team_id: int, owner_id: int, topic_id: UUID, item_id: UUID, *, include_scouts: bool = False
) -> dict[str, JsonValue]:
    topic = get_object_or_404(Topic.objects.for_team(team_id), pk=topic_id, owner_id=owner_id, deleted=False)
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == str(item_id)), None)
    if item is not None:
        proposal = topic.state.get("goal_proposals", {}).get(item.get("proposal_id"), {})
        if proposal.get("basis_kind") == "report" and not may_read_report(
            topic, proposal.get("basis_id"), include_scouts
        ):
            raise NotFound()
    else:
        thread = find_thread(topic.state, str(item_id))
        source = ((thread or {}).get("report_sources") or {}).get("external") or {}
        if source.get("provider") == "posthog-scout" and not may_read_report(topic, source.get("id"), include_scouts):
            raise NotFound()
    jobs: list[tuple[UUID, UUID, bool, datetime | None, bool]]
    if item is not None:
        stops = item.get("stopped_runs") or {}
        jobs = [
            (job.run_id, job.task_id, job.finished, stopped_time(stops.get(str(job.run_id))), job.request_id is None)
            for job in topic.board_runs.filter(item_id=item_id).order_by("id")
        ]
        brief = item.get("instructions") or item["title"]
    else:
        turns = list(topic.turns.filter(Q(message_id=item_id) | Q(target_message_id=item_id)).order_by("id"))
        if not turns:
            raise NotFound()
        report_turns = import_module("products.hogs.backend.report_turns")
        jobs = [
            (turn.run_id, task_id, turn.finished_at is not None, turn.finished_at, False)
            for turn in turns
            if (task_id := report_turns.turn_task_id(topic, turn)) is not None
        ]
        if not jobs:
            raise NotFound()
        brief = turns[0].text
    seen_tasks = set()
    attempts = []
    status = ""
    for run_id, task_id, closed, closed_at, from_person in jobs:
        run = api.get_task_run(run_id, team_id)
        if run is None or run.task_id != task_id or run.created_by_id != owner_id:
            continue
        stopped = (item is not None and closed_at is not None) or (closed and not run.is_terminal)
        finished_at = run.completed_at
        if stopped:
            finished_at = closed_at or run.updated_at or timezone.now()
        elif not run.is_terminal:
            api.mark_task_run_stream_watched(run_id, task_id, team_id)
        events = api.read_task_run_history(run_id, task_id, team_id, max_bytes=None, include_ancestors=False)
        followup = run.state.get("pending_user_message")
        if followup is None and from_person and task_id in seen_tasks:
            followup = first_prompt(events or [])
        attempts.append(
            {
                "id": str(run.id),
                "task_id": str(run.task_id),
                "started_at": run.created_at.isoformat() if run.created_at else None,
                "finished_at": finished_at.isoformat() if finished_at else None,
                "logs": api.thread_view_of_log_content(
                    "\n".join(
                        json.dumps(event)
                        for event in events or []
                        if isinstance(notification := event.get("notification"), dict)
                        and notification.get("method")
                        in {
                            "session/prompt",
                            "session/update",
                            "_posthog/user_message",
                            "_posthog/run_started",
                            "_posthog/turn_complete",
                        }
                    )
                ),
                "reply": None if stopped else run_answer(run),
                "followup": followup,
                "followup_text": person_followup(followup) if from_person and task_id in seen_tasks else None,
                "status": "cancelled" if stopped else run.status,
            }
        )
        seen_tasks.add(task_id)
        if run_id == jobs[-1][0]:
            status = "cancelled" if stopped else run.status
    return {"status": status, "brief": brief, "attempts": attempts}


def first_prompt(events: list[dict]) -> str | None:
    for event in events:
        notification = event.get("notification")
        if isinstance(notification, dict) and notification.get("method") == "session/prompt":
            parts = (notification.get("params") or {}).get("prompt") or []
            return "".join(
                part["text"]
                for part in parts
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            )
    return None


def person_followup(text: object) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    head, marker, answer = text.partition(ANSWER_MARKER)
    if marker and head.startswith("Task: ") and QUESTION_MARKER in head:
        return answer
    return text


def stop_board_run(run_id: UUID, task_id: UUID, topic: Topic) -> bool:
    from products.tasks.backend.facade import cancellation  # noqa: PLC0415

    try:
        outcome, _ = cancellation.cancel_task_run(
            run_id,
            task_id,
            topic.team_id,
            source="hogs",
            requested_by_user_id=topic.owner_id,
            requested_by_distinct_id=topic.owner.distinct_id,
        )
    except Exception:
        logger.exception("hogs_board_stop_delivery_failed", run_id=str(run_id), team_id=topic.team_id)
        return False
    return outcome in ("accepted", "already_terminal", "not_found")


def dispatch_board_stop(run_id: UUID, team_id: int) -> None:
    jobs = BoardRun.objects.for_team(team_id).filter(run_id=run_id, finished=False, cancel_requested_at__isnull=False)
    job = jobs.select_related("topic", "topic__owner").first()
    if job is not None and stop_board_run(job.run_id, job.task_id, job.topic):
        jobs.update(finished=True)


def resume_board_run(
    topic: Topic,
    owner: User,
    previous: BoardRun,
    text: str,
    *,
    model: str | None = None,
    request_id: UUID | None = None,
    by_person: bool = False,
    allow_once: str | None = None,
) -> BoardRun | None:
    from products.hogs.backend.replication import apply_command  # noqa: PLC0415 — replication imports board actions

    check_budget(topic)
    apply_command(
        topic.team_id,
        owner,
        request_id or uuid4(),
        topic.pk,
        {"kind": "MoveTask", "task": str(previous.item_id), "column": "InProgress"},
    )
    topic.refresh_from_db(fields=["state"])
    item = next((t for t in topic.state.get("tasks", []) if t["id"] == str(previous.item_id)), {})
    return resume_run(
        topic, previous, item, text, model=model, request_id=request_id, by_person=by_person, allow_once=allow_once
    )


def _person_resume_source(topic: Topic, previous: BoardRun) -> UUID:
    candidates = (
        topic.board_runs.filter(
            item_id=previous.item_id,
            task_id=previous.task_id,
            pk__lte=previous.pk,
            finished=True,
            cancel_requested_at__isnull=True,
        )
        .order_by("-pk")
        .values_list("run_id", flat=True)
    )
    for run_id in candidates.iterator():
        run = api.get_task_run(run_id, topic.team_id)
        if (
            run
            and run.task_id == previous.task_id
            and run.created_by_id == topic.owner_id
            and run.status == "completed"
            and (run_answer(run) or run.state.get("snapshot_external_id"))
        ):
            return run_id
    return previous.run_id


def resume_run(
    topic: Topic,
    previous: BoardRun,
    item: dict,
    text: str,
    *,
    model: str | None = None,
    request_id: UUID | None = None,
    by_person: bool = False,
    allow_once: str | None = None,
) -> BoardRun | None:
    if item.get("proposal_id"):
        repository = build_repository(topic, topic.state, item)
        build_environment = str(environment(topic.team_id, HOGS_BUILD))
        prior = api.get_task_run(previous.run_id, topic.team_id)
        if prior is None or prior.state.get("sandbox_environment_id") != build_environment:
            return create_board_run(topic, topic.state, item, [repository], text, None, request_id, model=model)
    configured_model = item.get("model") or topic.chat_model or None
    effort = item.get("reasoning_effort") if not model or model == configured_model else None
    chosen, adapter, effort = resolve_run_model(topic, model or configured_model, effort)
    resume_from = _person_resume_source(topic, previous) if by_person else previous.run_id
    if item.get("proposal_id") or item.get("research_trigger"):
        updated = api.update_task(
            previous.task_id, topic.team_id, topic.owner_id, validated_data={"json_schema": task_output_schema(item)}
        )
        if updated is None:
            raise ValidationError("This task is no longer available.")
    rules = rule_instructions(topic.state, include_posthog=not item.get("report_check"), allow_once=allow_once)
    if allow_once or compatible_rules(topic.state):
        text = f"{rules}\n\n{text}"
    result = api.run_task(
        previous.task_id,
        topic.team_id,
        topic.owner_id,
        validated_data={
            "resume_from_run_id": str(resume_from),
            "pending_user_message": text,
            "mode": "background",
            "model": chosen,
            "runtime_adapter": adapter,
            "reasoning_effort": effort,
        },
        mcp_installation_ids=installation_ids(topic, bool(item.get("mcp_person_started"))),
        mcp_scopes=tuple(_board_profile_and_scopes(topic.state, item, allow_once=allow_once)[1]),
    )
    if result is None or result.run_id is None:
        return None
    return BoardRun.objects.for_team(topic.team_id).create(
        team_id=topic.team_id,
        topic=topic,
        item_id=previous.item_id,
        task_id=previous.task_id,
        run_id=result.run_id,
        parent_turn_id=None if by_person else previous.parent_turn_id,
        request_id=request_id,
    )


def deliver_board_followups(team_id: int, topic_id: UUID) -> None:
    topic = Topic.objects.for_team(team_id).filter(pk=topic_id, deleted=False, archived=False).first()
    if topic is None:
        return
    for message_id, message in topic.state.get("pending_board_followups", {}).items():
        try:
            api.signal_task_run_user_message(
                message["run_id"],
                message["task_id"],
                team_id,
                content=message["text"],
                artifact_ids=[],
                actor_user_id=topic.owner_id,
                message_id=message_id,
            )
        except Exception:
            logger.exception("hogs_board_followup_delivery_failed", topic_id=str(topic_id), message_id=message_id)
            continue
        with transaction.atomic():
            lock_owner(topic.owner_id)
            locked = Topic.objects.for_team(team_id).select_for_update().get(pk=topic_id)
            pending = locked.state.get("pending_board_followups", {})
            if message_id in pending:
                pending.pop(message_id)
                if not pending:
                    locked.state.pop("pending_board_followups")
                locked.save_internal_state()


@transaction.atomic
def send_task_message(
    team_id: int,
    owner_id: int,
    topic_id: UUID,
    item_id: UUID,
    text: str,
    model: str | None,
    *,
    message_id: UUID | None = None,
    allow_once: str | None = None,
) -> None:
    lock_owner(owner_id)
    owner = User.objects.get(pk=owner_id)
    topic = get_object_or_404(
        Topic.objects.for_team(team_id).select_for_update(),
        pk=topic_id,
        owner_id=owner_id,
        deleted=False,
        archived=False,
    )
    key = str(message_id or uuid4())
    fingerprint = sha256(json.dumps([str(item_id), text, model]).encode()).hexdigest()
    prior = topic.state.get("board_followup_receipts", {}).get(key)
    if prior is not None:
        if prior != fingerprint:
            raise ValidationError("This request already saved different contents. Use a new request ID.")
        if key in topic.state.get("pending_board_followups", {}):
            transaction.on_commit(lambda: deliver_board_followups(team_id, topic_id), robust=True)
        return
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == str(item_id)), None)
    if item is None:
        raise NotFound()
    job = topic.board_runs.filter(item_id=item_id).order_by("-id").first()
    if job is None:
        raise ValidationError("Start the task before sending a message.")
    check_access(topic.team, owner)
    run = api.get_task_run(job.run_id, team_id)
    if run is None or run.task_id != job.task_id or run.created_by_id != owner_id:
        raise NotFound()
    if not run.is_terminal:
        if allow_once:
            raise ValidationError("Wait for the current run to finish, then try again.")
        if job.finished or job.cancel_requested_at is not None:
            stop_board_run(job.run_id, job.task_id, topic)
            raise ValidationError("The task is still stopping. Send your message again in a moment.")
        if model and model != run.state.get("model"):
            raise ValidationError("Wait for the current run to finish before changing its model.")
        topic.state.setdefault("board_followup_receipts", {})[key] = fingerprint
        topic.state.setdefault("pending_board_followups", {})[key] = {
            "run_id": str(job.run_id),
            "task_id": str(job.task_id),
            "text": text,
        }
        topic.save_internal_state()
        transaction.on_commit(lambda: deliver_board_followups(team_id, topic_id), robust=True)
        return
    finish_board(job.run_id, team_id)
    topic.refresh_from_db(fields=["state"])
    if budget_blocked(topic):
        if allow_once:
            raise ValidationError(BUDGET_USED)
        question = item.get("input_question")
        state = _budget_block(topic.state, str(item_id))
        waiting = next(t for t in state["tasks"] if t["id"] == str(item_id))
        if question:
            waiting["input_question"] = question
            waiting["input_question_details"] = item.get("input_question_details", "")
            waiting["queued_answer"] = text
        if state != topic.state:
            topic.state = state
            topic.save_and_publish()
        return
    item = next((t for t in topic.state.get("tasks", []) if t["id"] == str(item_id)), item)
    question = item.get("input_question")
    access_request = (
        item.get("connector_request") or item.get("repository_request") or item.get("posthog_access_request")
    )
    answer = text if question and job.parent_turn_id and not access_request else None
    if question:
        if details := item.get("input_question_details"):
            question = f"{question}\n\n{details}"
        text = (
            f"Task: {item['title']}\n{item.get('instructions') or ''}{QUESTION_MARKER}{question}{ANSWER_MARKER}{text}"
        )
    if job.parent_turn_id:
        check_child_capacity(topic)
    resumed = resume_board_run(
        topic, owner, job, text, model=model, by_person=not (question and job.parent_turn_id), allow_once=allow_once
    )
    if resumed is None:
        raise ValidationError("Couldn’t resume the task.")
    if answer is not None:
        topic.state.setdefault("child_question_answers", {})[str(resumed.run_id)] = answer
    if allow_once:
        item = next(t for t in topic.state["tasks"] if t["id"] == str(item_id))
        item["posthog_access_once"] = {"run": str(resumed.run_id), "area": allow_once}
    topic.state.setdefault("board_followup_receipts", {})[key] = fingerprint
    topic.save_internal_state()


def check_child_capacity(topic: Topic) -> None:
    live = BoardRun.objects.for_team(topic.team_id).filter(
        topic__owner_id=topic.owner_id, parent_turn__isnull=False, finished=False
    )
    if live.count() >= 3:
        raise ValidationError("Three delegated tasks are already running. Wait for one to finish.")


def stop_jobs(topic: Topic, state: dict, jobs: list[BoardRun]) -> None:
    stopped_at = timezone.now()
    for job in jobs:
        transaction.on_commit(lambda run_id=job.run_id: dispatch_board_stop(run_id, topic.team_id), robust=True)
        if job.cancel_requested_at is not None:
            continue
        job.cancel_requested_at = stopped_at
        job.notified = True
        job.save(update_fields=["cancel_requested_at", "notified"])
        item = next((t for t in state["tasks"] if t["id"] == str(job.item_id)), None)
        if item is not None:
            item["stopped_runs"] = {**(item.get("stopped_runs") or {}), str(job.run_id): timestamp(stopped_at)}


def send_back(topic: Topic, state: dict, item_id: str, note: str) -> dict:
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    if item["column"] != "InProgress" or item.get("assignment") == "ChatAnswer":
        return state
    if budget_blocked(topic):
        return _budget_block(state, item_id)
    previous = topic.board_runs.filter(item_id=item_id).order_by("-id").first()
    if previous is None:
        return start_run(topic, state, item_id, note=note)
    run = api.get_task_run(previous.run_id, topic.team_id)
    if not previous.finished or (run is not None and not run.is_terminal):
        raise ValidationError("The task is still stopping. Try again in a moment.")
    check_access(topic.team, topic.owner)
    if previous.parent_turn_id:
        check_child_capacity(topic)
    state = transition("board", state, {"id": item_id, "text": "Starting PostHog task", "stage": "start"})
    if resume_run(topic, previous, item, note.strip() or RETRY_MESSAGE, by_person=True) is None:
        raise ValidationError("Couldn’t start the task again. Try again.")
    return state


def checked_repositories(topic: Topic, state: dict, clone: tuple[str, ...]) -> list[str]:
    linked = {name.lower(): name for name in selected_repositories(state)}
    unknown = [name for name in clone if name.lower() not in linked]
    if unknown:
        raise ValidationError(f"Link {', '.join(unknown)} before I can use it in a task.")
    repositories = [linked[name.lower()] for name in dict.fromkeys(name.lower() for name in clone)]
    for repository in repositories:
        if not api.personal_repository_available(topic.owner_id, repository):
            raise ValidationError(f"{repository} is unavailable through your connected GitHub account.")
    return repositories


def build_repository(topic: Topic, state: dict, item: dict) -> str:
    proposal = state.get("goal_proposals", {}).get(item["proposal_id"], {})
    repository = (proposal.get("where") or "").removeprefix("repository:")
    if proposal.get("status") != "approved" or not repository:
        raise ValidationError("Approve this change on a linked repository before starting the task.")
    if repository not in build_repository_keys(state):
        raise ValidationError("This repository is outside the allowed scope or is no longer linked.")
    return checked_repositories(topic, state, (repository,))[0]


def _budget_block(state: dict, item_id: str) -> dict:
    state = transition("board", state, {"id": item_id, "text": BUDGET_USED, "stage": "budget"})
    hold_for_budget(state, "task", item_id, timezone.now())
    return state


def start_run(
    topic: Topic,
    state: dict,
    item_id: str,
    *,
    delegated_parent: ChatTurn | None = None,
    clone: tuple[str, ...] = (),
    note: str = "",
    request_id: UUID | None = None,
    person_started: bool = False,
) -> dict:
    if budget_blocked(topic):
        return _budget_block(state, item_id)
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    if item.get("billing") == "own-subscription":
        raise ValidationError("Select PostHog gateway billing for this task.")
    if delegated_parent:
        check_child_capacity(topic)
    check_access(topic.team, topic.owner)
    state = transition("board", state, {"id": item_id, "text": "Starting PostHog task", "stage": "start"})
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    item["mcp_person_started"] = person_started and not (
        item.get("proposal_id") or item.get("research_trigger") or item.get("report_check")
    )
    repositories = (
        [build_repository(topic, state, item)] if item.get("proposal_id") else checked_repositories(topic, state, clone)
    )
    create_board_run(topic, state, item, repositories, note, delegated_parent, request_id)
    return state


def _board_profile_and_scopes(
    state: dict, item: dict, *, allow_once: str | None = None
) -> tuple[TaskProfile, list[str]]:
    if item.get("report_check"):
        return HOGS_CHAT, HOGS_READ_SCOPES
    profile = HOGS_BUILD if item.get("proposal_id") else HOGS_PERSON_BOARD if item.get("mcp_person_started") else HOGS
    excluded = {"hogs_task:write"}
    if item.get("proposal_id") or item.get("research_trigger"):
        excluded.add("hogs_scout:write")
    return profile, run_scopes(state, profile, excluded=excluded, allow_once=allow_once)


def create_board_run(
    topic: Topic,
    state: dict,
    item: dict,
    repositories: list[str],
    note: str,
    delegated_parent: ChatTurn | None,
    request_id: UUID | None,
    *,
    model: str | None = None,
) -> BoardRun:
    brief = item.get("instructions") or ""
    if note.strip():
        brief = f"{brief}\n\nThe person sent this task back with this note: {note.strip()}"
    configured_model = item.get("model") or topic.chat_model or None
    effort = item.get("reasoning_effort") if not model or model == configured_model else None
    model, adapter, effort = resolve_run_model(topic, model or configured_model, effort)
    publishing = bool(item.get("proposal_id") and repositories)
    report_check = item.get("report_check")
    person_started = bool(item.get("mcp_person_started"))
    profile, scopes = _board_profile_and_scopes(state, item)
    created = api.create_and_run_task(
        team=topic.team,
        user_id=topic.owner_id,
        profile=profile,
        repositories=None if report_check else repositories or None,
        create_pr=publishing,
        title=item["title"],
        description=(
            f"{agent_instructions()}\n\nWork on this task for the assigned Hog (ID {topic.pk}). Speak in first person in person-facing text.\nMission: {topic.mission}\n"
            f"{rule_instructions(state, include_posthog=not report_check)}\n\n"
            f"{item['title']}\n{brief}\n{output_instructions(item)} Work only in the linked repositories."
            + (
                ""
                if publishing or report_check
                else " Request access through the Hog context tool and wait for the person."
            )
        ),
        sandbox_environment_id=str(environment(topic.team_id, profile)),
        extra_run_state={
            "hogs_board_item": item["id"],
            **connector_snapshot(installation_ids(topic, person_started)),
            **(
                {
                    "agent_parent_task_id": str(topic.conversation_id),
                    "agent_parent_run_id": str(delegated_parent.run_id),
                }
                if delegated_parent
                else {}
            ),
        },
        options=TaskRunOptions(
            mcp_scopes=scopes,
            adapter=adapter,
            model=model,
            reasoning_effort=effort,
            github_access=profile.github_access,
            auto_publish=True if publishing else None,
            output_schema=task_output_schema(item),
        ),
    )
    if not created.latest_run:
        raise ValidationError(TASK_START_NO_RUN)
    return BoardRun.objects.for_team(topic.team_id).create(
        team_id=topic.team_id,
        topic=topic,
        item_id=item["id"],
        task_id=created.task_id,
        run_id=created.latest_run.id,
        parent_turn=delegated_parent,
        request_id=request_id,
    )


def _start_approved(topic: Topic, state: dict, item_id: str) -> dict:
    before = next((t for t in topic.state.get("tasks", []) if t["id"] == item_id), None)
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    delegated = item.get("delegated")
    if before is None or not before.get("review_before_start") or item["column"] != "Todo" or not delegated:
        return state
    turn = topic.turns.filter(pk=delegated["turn"]).first()
    state = start_run(
        topic,
        state,
        item_id,
        delegated_parent=turn,
        clone=tuple(delegated["clone"]),
        request_id=UUID(delegated["request"]),
    )
    next(t for t in state["tasks"] if t["id"] == item_id).pop("delegated")
    return state


def apply_board_action(
    topic: Topic,
    state: dict,
    command: dict,
    *,
    delegated_parent: ChatTurn | None = None,
    clone: tuple[str, ...] = (),
    person_started: bool = False,
) -> dict:
    kind = command["kind"]
    item_id = command.get("task", command.get("id"))
    leaves_progress = kind == "MoveTask" and command.get("column") != "InProgress"
    if kind in ("DeleteTopic", "ArchiveTopic", "DeleteTask", "CancelRun") or leaves_progress:
        jobs = topic.board_runs.filter(finished=False)
        if kind in ("DeleteTask", "CancelRun", "MoveTask"):
            jobs = jobs.filter(item_id=item_id)
        stop_jobs(topic, state, list(jobs))
        if kind in {"CancelRun", "DeleteTask"} or leaves_progress:
            close_stopped_access(state, item_id, timestamp(timezone.now()), task=True)
        if kind in ("DeleteTopic", "ArchiveTopic"):
            for run_id in topic.turns.filter(finished_at=None).values_list("run_id", flat=True).distinct():
                transaction.on_commit(lambda run_id=run_id: stop_turn(run_id, topic.team_id, topic.owner), robust=True)
        return state
    if kind == "SendBack":
        return send_back(topic, state, item_id, command.get("note") or "")
    if kind == "ApproveProposal":
        if reason := research_budget_reason(topic):
            raise ValidationError(reason)
        repository = state["goal_proposals"][command["proposal"]]["where"].removeprefix("repository:")
        if repository not in build_repository_keys(state):
            raise ValidationError("The proposal's repository is outside the allowed scope or is no longer linked.")
        try:
            return start_run(topic, state, command["proposal"], clone=(repository,))
        except ValueError as error:
            if not str(error).endswith("does not have a GitHub integration"):
                raise
            raise ValidationError("Connect GitHub for this repository before starting the task.") from error
    if kind == "Approve":
        return _start_approved(topic, state, item_id)
    if kind not in ("StartTask", "StartTaskWithInput", "AddConfiguredTask") or command.get("start") is False:
        return state
    if next(t for t in state["tasks"] if t["id"] == item_id).get("review_before_start"):
        if command.get("by_agent") and budget_blocked(topic):
            return _budget_block(state, item_id)
        return state
    return start_run(
        topic, state, item_id, delegated_parent=delegated_parent, clone=clone, person_started=person_started
    )


@transaction.atomic
def finish_board(run_id: UUID, team_id: int) -> None:
    job = BoardRun.objects.for_team(team_id).select_related("topic").filter(run_id=run_id).first()
    if not job:
        return
    if job.finished:
        _refresh_implementation_pr(job, team_id)
        return
    run = api.get_task_run(run_id, team_id)
    if run is not None and (not run.is_terminal or run.task_id != job.task_id):
        return
    lock_owner(job.topic.owner_id)
    job = BoardRun.objects.for_team(team_id).filter(pk=job.pk, finished=False).first()
    if job is None or not BoardRun.objects.for_team(team_id).filter(pk=job.pk, finished=False).update(finished=True):
        return
    if job.cancel_requested_at is not None:
        return
    topic = Topic.objects.for_team(team_id).select_for_update().get(pk=job.topic_id)
    item = next((t for t in topic.state["tasks"] if t["id"] == str(job.item_id)), None)
    if topic.deleted or topic.archived or item is None or item["column"] != "InProgress":
        return
    output = run.output if run and isinstance(run.output, dict) else {}
    proposal = topic.state.get("goal_proposals", {}).get(item.get("proposal_id"))
    build = proposal if proposal and proposal["status"] == "approved" else None
    research_trigger = item.get("research_trigger")
    answer = run_answer(run)
    finished = run is not None and run.status == "completed"
    requested = item.get("access_request_run") == str(job.run_id)
    research_error = research_output_error(output) if research_trigger and finished else None
    if build:
        asking = False
    elif research_trigger:
        information = research_question(output) if not research_error else ""
        asking = requested or bool(information)
        answer = information or answer
    else:
        asking = requested or (bool(answer) and output.get("needs_input") is True)
    asks_person = finished and asking
    success = bool(finished and answer and not asks_person)
    check = None
    result = None
    stage = "question" if asks_person else "done" if success else "failed"
    text = answer or ("Which access should I use?" if asks_person else failed_run_text(run, task=True))
    if build:
        result = implementation_result(
            output, (build.get("where") or "").removeprefix("repository:"), finished=finished
        )
        if result["outcome"] == "change_ready" and not api.is_verified_task_pr_url(
            task_id=job.task_id, team_id=team_id, pr_url=result["pr_url"]
        ):
            result = {
                "outcome": "incomplete",
                "reason": "GitHub has not verified a pull request for this task.",
                "pending_pr_url": result["pr_url"],
            }
        if result["outcome"] == "change_ready":
            result["pull_request_state"] = _pr_state(output)
            stage, text = "implementation_ready", "The change is ready for review."
        elif not asks_person:
            stage, text = "implementation_wait", result["reason"]
        details = output.get("details")
        if isinstance(details, str) and details.strip() and result["outcome"] != "blocked":
            result["details"] = normalize_reply_links(details)
    elif research_trigger and not asks_person:
        check = research_result(output, require_basis=True) if finished and not research_error else None
        if check:
            stage, text = "done", check["conclusion"]
        else:
            stage = "failed"
            if research_error:
                logger.info("hogs_research_output_refused", run_id=str(run_id), reason=research_error)
                text = "The check ended without a usable result."
            else:
                text = failed_run_text(run, task=True)
    elif success and (standalone := research_result(output, None)):
        text = "\n\n".join(part for part in (standalone["conclusion"], standalone["details"]) if part)
    details = output.get("details")
    at = timestamp(timezone.now())
    topic.state = transition(
        "board",
        topic.state,
        {
            "id": job.item_id,
            "stage": stage,
            "text": text,
            "details": normalize_reply_links(details) if asks_person and isinstance(details, str) else "",
            "failure_kind": "model" if model_unavailable(run) else "failed",
        },
    )
    updated_item = next(t for t in topic.state["tasks"] if t["id"] == str(job.item_id))
    updated_item.pop("access_request_run", None)
    updated_item.pop("posthog_access_once", None)
    if not (requested and asks_person):
        if requested:
            close_stopped_access(topic.state, updated_item["id"], at, task=True)
        updated_item.pop("repository_request", None)
        updated_item.pop("connector_request", None)
        updated_item.pop("posthog_access_request", None)
    if failure := start_failure(run):
        updated_item.update(start_failure=failure, start_retry_exhausted=item.get("start_failure") == failure)
    else:
        updated_item.pop("start_failure", None)
        updated_item.pop("start_retry_exhausted", None)
    if result:
        record_implementation(topic.state, item["proposal_id"], result, run_id, at)
    elif check and research_trigger:
        context = f"{check['conclusion']}\n\n{check['details']}"
        queued = continue_research(
            topic.state, research_trigger, "research_result", context, at, answered=check["answered"]
        )
        followup_finding(topic.state, research_trigger, check, at)
        finding = topic.state["goal_findings"].get(research_trigger, {})
        if queued or finding.get("continuation_wait"):
            conversation_event(
                topic.state,
                str(uuid5(run_id, "continue-research")),
                "I'll look again with this result at the next check.",
                at,
            )
        if queued:
            transaction.on_commit(lambda: check_topic_goals.delay(team_id, topic.owner_id, str(topic.pk)), robust=True)
    elif success and not research_trigger and job.parent_turn_id is None:
        conversation_event(topic.state, str(uuid5(run_id, "chat-result")), f"“{item['title']}”\n{title_line(text)}", at)
    topic.save_and_publish()
    if job.parent_turn_id:
        transaction.on_commit(lambda: schedule_topic_reconciliation(team_id, topic.pk), robust=True)


def _pr_state(output: dict) -> str:
    if output.get("pr_merged") is True:
        return "merged"
    return "closed" if output.get("pr_state") == "closed" else "open"


def _refresh_implementation_pr(job: BoardRun, team_id: int) -> None:
    event = str(uuid5(job.run_id, "implementation-result"))
    proposal = job.topic.state.get("goal_proposals", {}).get(str(job.item_id)) or {}
    if proposal.get("result_thread") != event:
        return
    lock_owner(job.topic.owner_id)
    topic = Topic.objects.for_team(team_id).get(pk=job.topic_id)
    proposal = topic.state.get("goal_proposals", {}).get(str(job.item_id)) or {}
    result = proposal.get("build_result") or {}
    url = result.get("pending_pr_url") or result.get("pr_url")
    if (
        topic.deleted
        or topic.archived
        or proposal.get("result_thread") != event
        or not url
        or proposal["status"] not in ("approved", "ready")
        or topic.board_runs.filter(item_id=job.item_id, pk__gt=job.pk).exists()
    ):
        return
    run = api.get_task_run(job.run_id, team_id)
    if not run or not isinstance(run.output, dict):
        return
    reported_url = run.output.get("pr_url")
    if not isinstance(reported_url, str) or reported_url.rstrip("/").lower() != url.lower():
        return
    state = _pr_state(run.output)
    if proposal["status"] == "approved":
        if not api.is_verified_task_pr_url(task_id=job.task_id, team_id=team_id, pr_url=url):
            return
        now = timezone.now()
        topic.state = transition(
            "board",
            topic.state,
            {"id": job.item_id, "stage": "implementation_ready", "text": "The change is ready for review."},
            now=now,
        )
        result = {key: value for key, value in result.items() if key == "details"}
        result.update(outcome="change_ready", pr_url=url, pull_request_state=state)
        record_implementation(topic.state, proposal["id"], result, job.run_id, timestamp(now))
    elif result.get("pull_request_state") != state:
        result["pull_request_state"] = state
    else:
        return
    topic.save_and_publish()


def topic_artifacts(team_id: int, owner_id: int, topic_id: UUID) -> list[dict[str, JsonValue]]:
    topic = get_object_or_404(Topic.objects.for_team(team_id), pk=topic_id, owner_id=owner_id, deleted=False)
    rows: list[dict[str, JsonValue]] = []
    for job in topic.board_runs.order_by("id"):
        run = api.get_task_run(job.run_id, team_id)
        if run is None or run.created_by_id != owner_id:
            continue
        for artifact in run.artifacts or []:
            if not isinstance(artifact, dict) or not artifact.get("storage_path"):
                continue
            rows.append(
                {
                    "task": str(job.item_id),
                    "run": str(job.run_id),
                    "id": str(artifact["id"]),
                    "name": str(artifact.get("name") or "file"),
                    "kind": str(artifact.get("type") or "output"),
                    "size": artifact.get("size") if isinstance(artifact.get("size"), int) else None,
                    "content_type": artifact.get("content_type"),
                    "updated_at": artifact.get("uploaded_at"),
                }
            )
    return rows


def read_topic_artifact(
    team_id: int, owner_id: int, topic_id: UUID, item_id: UUID, run_id: UUID, artifact_id: str, max_bytes: int
) -> tuple[bytes, str] | None:
    topic = get_object_or_404(Topic.objects.for_team(team_id), pk=topic_id, owner_id=owner_id, deleted=False)
    job = topic.board_runs.filter(item_id=item_id, run_id=run_id).first()
    if job is None:
        raise NotFound()
    url, error = api.presign_task_run_artifact_download(run_id, job.task_id, team_id, artifact_id=artifact_id)
    if url is None:
        raise NotFound()
    response = requests.get(url, timeout=20, stream=True)
    response.raise_for_status()
    declared = response.headers.get("content-length")
    if declared and int(declared) > max_bytes:
        return None
    data = response.raw.read(max_bytes + 1, decode_content=True)
    if len(data) > max_bytes:
        return None
    return data, response.headers.get("content-type") or "application/octet-stream"
