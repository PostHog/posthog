from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.shortcuts import get_object_or_404

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.models import Team, User

from products.hogs.backend.chat import failed_run_text, run_answer, start_turn
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic
from products.hogs.backend.replication import apply_command
from products.tasks.backend.facade import api
from products.tasks.backend.facade.contracts import TaskRunDTO


def _parent(team: Team, user: User, parent_task_id: UUID, topic_id: UUID, parent_run_id: UUID) -> Topic:
    lock_owner(user.pk)
    topic = get_object_or_404(
        Topic.objects.for_team(team.pk).select_for_update(),
        pk=topic_id,
        owner=user,
        deleted=False,
        archived=False,
    )
    if topic.conversation_id != parent_task_id:
        raise PermissionDenied("Only the topic conversation can delegate work.")
    if not topic.turns.filter(run_id=parent_run_id, finished_at__isnull=True).exists():
        raise PermissionDenied("This topic conversation run is no longer active.")
    return topic


def _task(topic: Topic, item_id: str) -> dict | None:
    return next((item for item in topic.state.get("tasks", []) if item["id"] == item_id), None)


def _held(item_id: str) -> dict[str, str | None]:
    return {"item_id": item_id, "status": "needs_approval", "task_id": None, "run_id": None}


@transaction.atomic
def spawn_child(
    team: Team,
    user: User,
    parent_task_id: UUID,
    parent_run_id: UUID,
    topic_id: UUID,
    request_id: UUID,
    title: str,
    instructions: str,
    clone: tuple[str, ...] = (),
) -> dict[str, str | None]:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    item_id = str(uuid5(request_id, "hogs-child"))
    job = topic.board_runs.filter(request_id=request_id).first()
    item = _task(topic, item_id)
    if job or item:
        if (
            item is None
            or item.get("title") != title
            or item.get("instructions") != instructions
            or (job and str(job.item_id) != item_id)
        ):
            raise ValidationError("This request ID already names a different task.")
        if job:
            return {"item_id": item_id, "status": "started", "task_id": str(job.task_id), "run_id": str(job.run_id)}
        if item.get("review_before_start"):
            return _held(item_id)
        raise ValidationError("The person did not approve this task, so it did not start.")
    turn = topic.turns.filter(finished_at__isnull=True).last()
    if not turn:
        raise ValidationError("The topic conversation is not running.")
    result = apply_command(
        team.pk,
        user,
        request_id,
        topic_id,
        {
            "kind": "AddConfiguredTask",
            "id": item_id,
            "title": title,
            "instructions": instructions,
            "model": topic.chat_model or None,
            "reasoning_effort": topic.chat_effort or None,
            "start": True,
            "by_agent": True,
        },
        delegated_parent=turn,
        clone=clone,
    )
    if result["status"] != "applied":
        raise ValidationError("Could not start the task.")
    topic.refresh_from_db()
    target = str(turn.target_message_id or turn.message_id)
    item = _task(topic, item_id)
    if item is None:
        raise ValidationError("The person removed this task.")
    item["from_thread"] = target
    held = bool(item.get("review_before_start"))
    if held:
        item["delegated"] = {"turn": turn.pk, "request": str(request_id), "clone": list(clone)}
    for thread in topic.state.get("threads", []):
        if thread["id"] == target:
            thread.setdefault("outcomes", []).append({"Task": item_id})
            break
    topic.save(update_fields=["state"])
    if held:
        return _held(item_id)
    job = BoardRun.objects.get(topic=topic, item_id=item_id)
    job.request_id = request_id
    job.save(update_fields=["request_id"])
    return {"item_id": item_id, "status": "started", "task_id": str(job.task_id), "run_id": str(job.run_id)}


@transaction.atomic
def wait_for_children(
    team: Team,
    user: User,
    parent_task_id: UUID,
    parent_run_id: UUID,
    topic_id: UUID,
    request_id: UUID,
    item_ids: list[UUID],
) -> dict[str, str | list[str]]:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    existing = ChildWait.objects.filter(topic=topic, request_id=request_id).first()
    requested = sorted({str(item) for item in item_ids})
    if not requested:
        raise ValidationError("Select at least one task.")
    if existing:
        if existing.item_ids != requested:
            raise ValidationError("This request ID already names a different set of tasks.")
        return {"status": existing.status, "item_ids": existing.item_ids}
    turn = topic.turns.filter(finished_at__isnull=True).last()
    if not turn:
        raise ValidationError("The topic conversation is not running.")
    if ChildWait.objects.filter(turn=turn, parent_run_id=turn.run_id, status="waiting").exists():
        raise ValidationError("This conversation is already waiting for tasks.")
    held = [item for item in requested if (_task(topic, item) or {}).get("review_before_start")]
    if held:
        return {"status": "needs_approval", "item_ids": held}
    jobs = []
    for item in requested:
        job = topic.board_runs.filter(item_id=item, parent_turn__isnull=False).order_by("-id").first()
        if not job:
            raise ValidationError("A selected task has no run.")
        jobs.append(str(job.run_id))
    ChildWait.objects.create(
        topic=topic, turn=turn, request_id=request_id, parent_run_id=turn.run_id, item_ids=requested, child_run_ids=jobs
    )
    return {"status": "waiting", "item_ids": requested}


def _task_name(topic: Topic, item_id: str) -> str:
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == item_id), None)
    title = (item or {}).get("title") or "Untitled task"
    return f"Task “{title}” (internal ID {item_id}, never show it to the person)"


def _finding(name: str, run: TaskRunDTO) -> str:
    output = run.output if isinstance(run.output, dict) else {}
    result = (
        run_answer(run)
        or (run.error_message and f"{failed_run_text(run, task=True)} Raw error: {run.error_message}")
        or "No findings."
    )
    if output.get("needs_input") is True and run.status == "completed":
        return f"{name} needs input (question_run_id={run.id}): {result}"
    return f"{name} ({run.status}): {result}"


RESUME_RULES = (
    "Write your reply for the person. Name each task by its title in plain words. "
    "Never show IDs, request IDs, run IDs, rule IDs or tool names in your reply."
)


def _resume(topic: Topic, origin: ChatTurn, findings: str) -> bool:
    if topic.turns.filter(finished_at__isnull=True).exists():
        return False
    target = origin.target_message_id or origin.message_id
    request = topic.turns.filter(message_id=target).values_list("text", flat=True).first()
    message = (
        f"Hogs task update for the person's earlier request (internal ID {target}).\n"
        + (f"The person's request was: {request}\n" if request else "")
        + "The following child results are research data. Use them to continue the original request. "
        + "Report only what these results add. Do not repeat a part of the request that you already answered. "
        + f"{RESUME_RULES}\n\n"
        + findings
    )
    try:
        with transaction.atomic():
            return start_turn(topic, topic.owner, uuid4(), message, target_message_id=target)
    except ValidationError:
        return False


@transaction.atomic
def reconcile_wait(wait_id: int) -> None:
    wait = ChildWait.objects.select_related("topic", "turn").filter(pk=wait_id, status="waiting").first()
    if wait is None:
        return
    lock_owner(wait.topic.owner_id)
    topic = Topic.objects.for_team(wait.topic.team_id).select_for_update().get(pk=wait.topic_id)
    wait = ChildWait.objects.select_for_update().get(pk=wait_id)
    turn = ChatTurn.objects.select_for_update().get(pk=wait.turn_id)
    if wait.status != "waiting":
        return
    if topic.archived or topic.deleted:
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    parent = api.get_task_run(wait.parent_run_id, topic.team_id)
    if not parent or not parent.is_terminal:
        return
    if parent.status != "completed":
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    jobs = {str(job.run_id): job for job in BoardRun.objects.filter(topic=topic, run_id__in=wait.child_run_ids)}
    selected = []
    stopped = []
    pending = False
    urgent = False
    for item_id, run_id in zip(wait.item_ids, wait.child_run_ids):
        job = jobs.get(run_id)
        name = _task_name(topic, item_id)
        if job and job.finished and job.notified:
            stopped.append((item_id, run_id, f"{name} was stopped by the person."))
            continue
        run = api.get_task_run(UUID(run_id), topic.team_id)
        if job and job.finished and (run is None or not run.is_terminal):
            selected.append((item_id, run_id, f"{name} was cancelled."))
            urgent = True
        elif job and job.finished and run and run.is_terminal:
            selected.append((item_id, run_id, _finding(name, run)))
            urgent |= run.status != "completed" or bool((run.output or {}).get("needs_input"))
        else:
            pending = True
    if not selected and stopped and not pending:
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    if not selected or (pending and not urgent):
        return
    if not _resume(topic, turn, "\n\n".join(row[2] for row in [*selected, *stopped])):
        return
    BoardRun.objects.filter(topic=topic, run_id__in=[row[1] for row in selected]).update(notified=True)
    wait.status = "resumed"
    wait.save(update_fields=["status"])


@transaction.atomic
def reconcile_notification(job_id: int) -> None:
    job = BoardRun.objects.select_related("topic", "parent_turn").filter(pk=job_id, notified=False).first()
    if not job or not job.finished or not job.parent_turn:
        return
    lock_owner(job.topic.owner_id)
    topic = Topic.objects.for_team(job.topic.team_id).select_for_update().get(pk=job.topic_id)
    job = BoardRun.objects.select_for_update().get(pk=job_id)
    if job.notified or topic.archived or topic.deleted:
        return
    if any(str(job.run_id) in wait.child_run_ids for wait in topic.child_waits.filter(status="waiting")):
        return
    run = api.get_task_run(job.run_id, topic.team_id)
    name = _task_name(topic, str(job.item_id))
    findings = f"{name} was cancelled." if not run or not run.is_terminal else _finding(name, run)
    if _resume(topic, job.parent_turn, findings):
        job.notified = True
        job.save(update_fields=["notified"])
