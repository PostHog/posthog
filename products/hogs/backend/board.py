import json
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404

import requests
from pydantic import JsonValue
from rest_framework.exceptions import NotFound, ValidationError

from posthog.models import User

from products.hogs.backend.chat import check_access, environment
from products.hogs.backend.domain import transition
from products.hogs.backend.github import selected_repositories
from products.hogs.backend.models import BoardRun, ChatTurn, CommandReceipt, Topic
from products.hogs.backend.task_profiles import HOGS, HOGS_MCP_SCOPES, agent_instructions
from products.tasks.backend.facade import api
from products.tasks.backend.facade.profiles import TaskRunOptions


def task_conversation(team_id: int, owner_id: int, topic_id: UUID, item_id: UUID) -> dict[str, JsonValue]:
    topic = get_object_or_404(Topic.objects.for_team(team_id), pk=topic_id, owner_id=owner_id, deleted=False)
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == str(item_id)), None)
    if item is not None:
        jobs = [(job.run_id, job.task_id) for job in topic.board_runs.filter(item_id=item_id).order_by("id")]
        brief = item.get("instructions") or item["title"]
    else:
        turns = list(topic.turns.filter(Q(message_id=item_id) | Q(target_message_id=item_id)).order_by("id"))
        if not turns or topic.conversation_id is None:
            raise NotFound()
        jobs = [(turn.run_id, topic.conversation_id) for turn in turns]
        brief = turns[0].text
    seen_tasks = set()
    attempts = []
    status = ""
    for run_id, task_id in jobs:
        run = api.get_task_run(run_id, team_id)
        if run is None or run.task_id != task_id or run.created_by_id != owner_id:
            continue
        if not run.is_terminal:
            api.mark_task_run_stream_watched(run_id, task_id, team_id)
        events = api.read_task_run_history(run_id, task_id, team_id, max_bytes=None, include_ancestors=False)
        output = run.output if isinstance(run.output, dict) else {}
        attempts.append(
            {
                "id": str(run.id),
                "task_id": str(run.task_id),
                "started_at": run.created_at.isoformat() if run.created_at else None,
                "finished_at": run.completed_at.isoformat() if run.completed_at else None,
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
                "reply": output.get("reply") if isinstance(output.get("reply"), str) else None,
                "followup": run.state.get("pending_user_message"),
                "status": run.status,
            }
        )
        seen_tasks.add(task_id)
        if run_id == jobs[-1][0]:
            status = run.status
    return {"status": status, "brief": brief, "attempts": attempts}


def resume_board_run(
    topic: Topic,
    owner: User,
    previous: BoardRun,
    text: str,
    *,
    model: str | None = None,
    request_id: UUID | None = None,
) -> BoardRun | None:
    from products.hogs.backend.replication import apply_command  # noqa: PLC0415 — replication imports board actions

    apply_command(
        topic.team_id,
        owner,
        request_id or uuid4(),
        topic.pk,
        {"kind": "MoveTask", "task": str(previous.item_id), "column": "InProgress"},
    )
    result = api.run_task(
        previous.task_id,
        topic.team_id,
        owner.pk,
        validated_data={
            "resume_from_run_id": str(previous.run_id),
            "pending_user_message": text,
            "mode": "background",
            **({"model": model} if model else {}),
        },
    )
    if result is None or result.run_id is None:
        return None
    return BoardRun.objects.create(
        topic=topic,
        item_id=previous.item_id,
        task_id=previous.task_id,
        run_id=result.run_id,
        parent_turn_id=previous.parent_turn_id,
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
            f"Task: {item['title']}\n{item.get('instructions') or ''}\n\n"
            f"You asked: {item['input_question']}\n\nThe person answered: {text}"
        )
    if job.parent_turn_id:
        check_child_capacity(topic)
    if resume_board_run(topic, owner, job, text, model=model) is None:
        raise ValidationError("Couldn’t resume the task.")


def check_child_capacity(topic: Topic) -> None:
    live = BoardRun.objects.filter(
        topic__team_id=topic.team_id, topic__owner_id=topic.owner_id, parent_turn__isnull=False, finished=False
    )
    if live.count() >= 3:
        raise ValidationError("Three delegated tasks are already running. Wait for one to finish.")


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
    if kind in ("DeleteTopic", "ArchiveTopic", "DeleteTask", "CancelRun"):
        jobs = topic.board_runs.filter(finished=False)
        if kind in ("DeleteTask", "CancelRun"):
            jobs = jobs.filter(item_id=item_id)
        for job in jobs:
            transaction.on_commit(lambda run_id=job.run_id: api.send_cancel(run_id), robust=True)
            job.finished = True
            job.save(update_fields=["finished"])
        return state
    if kind not in ("StartTask", "StartTaskWithInput", "AddConfiguredTask") or command.get("start") is False:
        return state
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
    created = api.create_and_run_task(
        team=topic.team,
        user_id=topic.owner_id,
        profile=HOGS,
        repositories=repositories or None,
        create_pr=False,
        title=item["title"],
        description=(
            f"{agent_instructions()}\n\nInvestigate this task for topic {topic.pk}.\nMission: {topic.mission}\n"
            f"{item['title']}\n{item.get('instructions') or ''}\nReturn your findings in reply. Set needs_input to "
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
            model=item.get("model"),
            reasoning_effort=item.get("reasoning_effort"),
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
    BoardRun.objects.create(topic=topic, item_id=item_id, task_id=created.task_id, run_id=created.latest_run.id)
    return state


@transaction.atomic
def finish_board(run_id: UUID, team_id: int) -> None:
    job = BoardRun.objects.select_related("topic").filter(run_id=run_id, topic__team_id=team_id, finished=False).first()
    if not job:
        return
    run = api.get_task_run(run_id, team_id)
    if not run or not run.is_terminal or run.task_id != job.task_id:
        return
    User.objects.select_for_update().only("pk").get(pk=job.topic.owner_id)
    if not BoardRun.objects.filter(pk=job.pk, finished=False).update(finished=True):
        return
    topic = Topic.objects.for_team(team_id).select_for_update().get(pk=job.topic_id)
    if (
        topic.deleted
        or topic.archived
        or not any(t["id"] == str(job.item_id) and t["column"] == "InProgress" for t in topic.state["tasks"])
    ):
        return
    output = run.output if isinstance(run.output, dict) else {}
    reply = output.get("reply")
    answered = run.status == "completed" and isinstance(reply, str) and bool(reply.strip())
    asks_person = answered and output.get("needs_input") is True and job.parent_turn_id is None
    success = answered and not output.get("needs_input")
    topic.state = transition(
        "board",
        topic.state,
        {
            "id": job.item_id,
            "stage": "question" if asks_person else "done" if success else "failed",
            "text": reply
            if isinstance(reply, str) and reply.strip()
            else run.error_message or f"Run {run.status} without findings.",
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
                    "version": 0,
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
