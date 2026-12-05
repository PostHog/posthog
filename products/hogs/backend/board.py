import json
from datetime import datetime
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

import requests
from pydantic import JsonValue
from rest_framework.exceptions import NotFound, ValidationError

from posthog.models import User

from products.hogs.backend.chat import check_access, environment, failed_run_text, run_answer, stop_turn
from products.hogs.backend.domain import transition
from products.hogs.backend.github import selected_repositories
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import BoardRun, ChatTurn, CommandReceipt, Topic
from products.hogs.backend.task_profiles import HOGS, HOGS_MCP_SCOPES, agent_instructions, rule_instructions
from products.hogs.backend.topic_domain.commands import timestamp
from products.tasks.backend.facade import api
from products.tasks.backend.facade.profiles import TaskRunOptions

QUESTION_MARKER = "\n\nYou asked: "
ANSWER_MARKER = "\n\nThe person answered: "
RETRY_MESSAGE = "The person asked you to try this task again. Continue from where you stopped."


def stopped_time(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def run_model(topic: Topic, item: dict) -> tuple[str | None, str | None]:
    model = item.get("model") or topic.chat_model or None
    effort = item.get("reasoning_effort")
    if not effort and model == (topic.chat_model or None):
        effort = topic.chat_effort
    return model, effort or None


def task_conversation(team_id: int, owner_id: int, topic_id: UUID, item_id: UUID) -> dict[str, JsonValue]:
    topic = get_object_or_404(Topic.objects.for_team(team_id), pk=topic_id, owner_id=owner_id, deleted=False)
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == str(item_id)), None)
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
        if not turns or topic.conversation_id is None:
            raise NotFound()
        jobs = [
            (turn.run_id, topic.conversation_id, turn.finished_at is not None, turn.finished_at, False)
            for turn in turns
        ]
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
                "initial": task_id not in seen_tasks,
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
                "followup": run.state.get("pending_user_message"),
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


def stop_board_run(run_id: UUID, task_id: UUID, topic: Topic) -> None:
    from products.tasks.backend.facade import cancellation  # noqa: PLC0415

    cancellation.cancel_task_run(
        run_id,
        task_id,
        topic.team_id,
        source="hogs",
        requested_by_user_id=topic.owner_id,
        requested_by_distinct_id=topic.owner.distinct_id,
    )


def resume_board_run(
    topic: Topic,
    owner: User,
    previous: BoardRun,
    text: str,
    *,
    model: str | None = None,
    request_id: UUID | None = None,
    by_person: bool = False,
) -> BoardRun | None:
    from products.hogs.backend.replication import apply_command  # noqa: PLC0415 — replication imports board actions

    apply_command(
        topic.team_id,
        owner,
        request_id or uuid4(),
        topic.pk,
        {"kind": "MoveTask", "task": str(previous.item_id), "column": "InProgress"},
    )
    item = next((t for t in topic.state.get("tasks", []) if t["id"] == str(previous.item_id)), {})
    return resume_run(topic, previous, item, text, model=model, request_id=request_id, by_person=by_person)


def resume_run(
    topic: Topic,
    previous: BoardRun,
    item: dict,
    text: str,
    *,
    model: str | None = None,
    request_id: UUID | None = None,
    by_person: bool = False,
) -> BoardRun | None:
    chosen, effort = run_model(topic, item)
    if model and model != chosen:
        chosen, effort = model, None
    result = api.run_task(
        previous.task_id,
        topic.team_id,
        topic.owner_id,
        validated_data={
            "resume_from_run_id": str(previous.run_id),
            "pending_user_message": text,
            "mode": "background",
            **({"model": chosen} if chosen else {}),
            **({"reasoning_effort": effort} if effort else {}),
        },
    )
    if result is None or result.run_id is None:
        return None
    return BoardRun.objects.create(
        topic=topic,
        item_id=previous.item_id,
        task_id=previous.task_id,
        run_id=result.run_id,
        parent_turn_id=None if by_person else previous.parent_turn_id,
        request_id=request_id,
    )


@transaction.atomic
def send_task_message(team_id: int, owner_id: int, topic_id: UUID, item_id: UUID, text: str, model: str | None) -> None:
    owner = User.objects.select_for_update().get(pk=owner_id)
    topic = get_object_or_404(
        Topic.objects.for_team(team_id).select_for_update(),
        pk=topic_id,
        owner_id=owner_id,
        deleted=False,
        archived=False,
    )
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
    if job.finished and not run.is_terminal:
        stop_board_run(job.run_id, job.task_id, topic)
        raise ValidationError("The task is still stopping. Send your message again in a moment.")
    if not run.is_terminal:
        if model and model != run.state.get("model"):
            raise ValidationError("Wait for the current run to finish before changing its model.")
        if api.signal_task_run_user_message(
            job.run_id, job.task_id, team_id, content=text, artifact_ids=[], actor_user_id=owner_id
        ):
            return
        raise ValidationError("The run just stopped. Try sending the message again.")
    finish_board(job.run_id, team_id)
    topic.refresh_from_db(fields=["state"])
    item = next((t for t in topic.state.get("tasks", []) if t["id"] == str(item_id)), item)
    if item.get("input_question"):
        text = (
            f"Task: {item['title']}\n{item.get('instructions') or ''}"
            f"{QUESTION_MARKER}{item['input_question']}{ANSWER_MARKER}{text}"
        )
    if job.parent_turn_id:
        check_child_capacity(topic)
    if resume_board_run(topic, owner, job, text, model=model, by_person=True) is None:
        raise ValidationError("Couldn’t resume the task.")


def check_child_capacity(topic: Topic) -> None:
    live = BoardRun.objects.filter(
        topic__team_id=topic.team_id, topic__owner_id=topic.owner_id, parent_turn__isnull=False, finished=False
    )
    if live.count() >= 3:
        raise ValidationError("Three delegated tasks are already running. Wait for one to finish.")


def stop_jobs(topic: Topic, state: dict, jobs: list[BoardRun]) -> None:
    stopped_at = timestamp(timezone.now())
    for job in jobs:
        transaction.on_commit(
            lambda run_id=job.run_id, task_id=job.task_id: stop_board_run(run_id, task_id, topic), robust=True
        )
        job.finished = True
        job.notified = True
        job.save(update_fields=["finished", "notified"])
        item = next((t for t in state["tasks"] if t["id"] == str(job.item_id)), None)
        if item is not None:
            item["stopped_runs"] = {**(item.get("stopped_runs") or {}), str(job.run_id): stopped_at}


def send_back(topic: Topic, state: dict, item_id: str, note: str) -> dict:
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    if item["column"] != "InProgress" or item.get("assignment") == "ChatAnswer":
        return state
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


def start_run(
    topic: Topic,
    state: dict,
    item_id: str,
    *,
    delegated_parent: ChatTurn | None = None,
    clone: tuple[str, ...] = (),
    note: str = "",
    request_id: UUID | None = None,
) -> dict:
    item = next(t for t in state["tasks"] if t["id"] == item_id)
    if item.get("billing") == "own-subscription":
        raise ValidationError("Select PostHog gateway billing for this task.")
    if delegated_parent:
        check_child_capacity(topic)
    check_access(topic.team, topic.owner)
    state = transition("board", state, {"id": item_id, "text": "Starting PostHog task", "stage": "start"})
    linked = {name.lower(): name for name in selected_repositories(state)}
    unknown = [name for name in clone if name.lower() not in linked]
    if unknown:
        raise ValidationError(f"Link {', '.join(unknown)} to this topic before a task clones it.")
    repositories = [linked[name.lower()] for name in dict.fromkeys(name.lower() for name in clone)]
    for repository in repositories:
        if not api.personal_repository_available(topic.owner_id, repository):
            raise ValidationError(f"{repository} is unavailable through your connected GitHub account.")
    brief = item.get("instructions") or ""
    if note.strip():
        brief = f"{brief}\n\nThe person sent this task back with this note: {note.strip()}"
    model, effort = run_model(topic, item)
    created = api.create_and_run_task(
        team=topic.team,
        user_id=topic.owner_id,
        profile=HOGS,
        repositories=repositories or None,
        create_pr=False,
        title=item["title"],
        description=(
            f"{agent_instructions()}\n\nInvestigate this task for topic {topic.pk}.\nMission: {topic.mission}\n"
            f"{rule_instructions(state)}\n\n"
            f"{item['title']}\n{brief}\nReturn your findings in reply. Set needs_input to "
            "true and put your question in reply if you need an answer before you can continue. Work only in "
            "the topic's linked repositories; to use another one, set needs_input to true and name it, as "
            "owner/repo, in reply."
        ),
        sandbox_environment_id=str(environment(topic.team_id)),
        extra_run_state={
            "hogs_board_item": item_id,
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
            mcp_scopes=[scope for scope in HOGS_MCP_SCOPES if scope != "hogs_task:write"],
            model=model,
            reasoning_effort=effort,
            output_schema={
                "type": "object",
                "properties": {
                    "reply": {"type": "string"},
                    "needs_input": {"type": "boolean"},
                },
                "required": ["reply", "needs_input"],
                "additionalProperties": False,
            },
        ),
    )
    if not created.latest_run:
        raise RuntimeError("PostHog did not create the board run.")
    BoardRun.objects.create(
        topic=topic,
        item_id=item_id,
        task_id=created.task_id,
        run_id=created.latest_run.id,
        parent_turn=delegated_parent,
        request_id=request_id,
    )
    return state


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
) -> dict:
    kind = command["kind"]
    item_id = command.get("task", command.get("id"))
    leaves_progress = kind == "MoveTask" and command.get("column") != "InProgress"
    if kind in ("DeleteTopic", "ArchiveTopic", "DeleteTask", "CancelRun") or leaves_progress:
        jobs = topic.board_runs.filter(finished=False)
        if kind in ("DeleteTask", "CancelRun", "MoveTask"):
            jobs = jobs.filter(item_id=item_id)
        stop_jobs(topic, state, list(jobs))
        if kind in ("DeleteTopic", "ArchiveTopic"):
            for run_id in topic.turns.filter(finished_at=None).values_list("run_id", flat=True).distinct():
                transaction.on_commit(lambda run_id=run_id: stop_turn(run_id, topic.team_id, topic.owner), robust=True)
        return state
    if kind == "SendBack":
        return send_back(topic, state, item_id, command.get("note") or "")
    if kind == "Approve":
        return _start_approved(topic, state, item_id)
    if kind not in ("StartTask", "StartTaskWithInput", "AddConfiguredTask") or command.get("start") is False:
        return state
    if next(t for t in state["tasks"] if t["id"] == item_id).get("review_before_start"):
        return state
    return start_run(topic, state, item_id, delegated_parent=delegated_parent, clone=clone)


@transaction.atomic
def finish_board(run_id: UUID, team_id: int) -> None:
    job = BoardRun.objects.select_related("topic").filter(run_id=run_id, topic__team_id=team_id, finished=False).first()
    if not job:
        return
    run = api.get_task_run(run_id, team_id)
    if run is not None and (not run.is_terminal or run.task_id != job.task_id):
        return
    lock_owner(job.topic.owner_id)
    if not BoardRun.objects.filter(pk=job.pk, finished=False).update(finished=True):
        return
    topic = Topic.objects.for_team(team_id).select_for_update().get(pk=job.topic_id)
    if (
        topic.deleted
        or topic.archived
        or not any(t["id"] == str(job.item_id) and t["column"] == "InProgress" for t in topic.state["tasks"])
    ):
        return
    output = run.output if run and isinstance(run.output, dict) else {}
    answer = run_answer(run)
    answered = run is not None and run.status == "completed" and answer is not None
    asks_person = answered and output.get("needs_input") is True and job.parent_turn_id is None
    success = answered and not output.get("needs_input")
    topic.state = transition(
        "board",
        topic.state,
        {
            "id": job.item_id,
            "stage": "question" if asks_person else "done" if success else "failed",
            "text": answer or failed_run_text(run, task=True),
        },
    )
    topic.revision += 1
    topic.save(update_fields=["state", "revision"])
    CommandReceipt.objects.create(topic=topic, command_id=uuid4(), revision=topic.revision)
    if job.parent_turn_id:
        from products.hogs.backend.tasks import reconcile_topic_tasks  # noqa: PLC0415

        transaction.on_commit(lambda: reconcile_topic_tasks.delay(team_id, str(topic.pk)), robust=True)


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
