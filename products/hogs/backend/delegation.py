from json import dumps
from uuid import UUID, uuid4, uuid5

from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime

from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from posthog.models import Team, User

from products.hogs.backend.board import TASK_START_NO_RUN, checked_repositories
from products.hogs.backend.budget import BUDGET_USED
from products.hogs.backend.chat import failed_run_text, run_answer, start_turn
from products.hogs.backend.facade.contracts import CommandOutcome
from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, CommandReceipt, Topic
from products.hogs.backend.need_actions import closed_result, proposal_request_id
from products.hogs.backend.replication import apply_command
from products.hogs.backend.task_results import research_result
from products.hogs.backend.topic_domain.needs import BUTTONS, open_needs
from products.hogs.backend.topic_domain.research import PROPOSAL_BUTTONS, first_person_message_after, proposal_posted_at
from products.hogs.backend.topic_domain.threads import find_thread
from products.tasks.backend.facade import api
from products.tasks.backend.facade.contracts import TaskRunDTO


def _parent(team: Team, user: User, parent_task_id: UUID, topic_id: UUID, parent_run_id: UUID) -> Topic:
    lock_owner(user.pk)
    topic = (
        Topic.objects.for_team(team.pk)
        .select_for_update()
        .filter(pk=topic_id, owner=user, deleted=False, archived=False)
        .first()
    )
    if topic is None:
        raise NotFound("This Hog is unavailable or archived.")
    if topic.conversation_id != parent_task_id:
        raise PermissionDenied("Start follow-up work from the main conversation.")
    if (
        str(parent_run_id) in topic.state.get("pending_chat_stops", [])
        or not topic.turns.filter(run_id=parent_run_id, finished_at__isnull=True).exists()
    ):
        raise PermissionDenied("This conversation run is no longer active.")
    return topic


def _task(topic: Topic, item_id: str) -> dict | None:
    return next((item for item in topic.state.get("tasks", []) if item["id"] == item_id), None)


@transaction.atomic
def respond_to_proposal(
    *,
    team: Team,
    user: User,
    topic_id: UUID,
    parent_task_id: UUID,
    parent_run_id: UUID,
    proposal_id: UUID,
    approve: bool,
) -> CommandOutcome:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    if approve:
        raise PermissionDenied("Use the Approve button on the proposal in chat.")
    proposal = topic.state.get("goal_proposals", {}).get(str(proposal_id))
    if not proposal:
        raise NotFound("This proposal is unavailable.")
    need_id = proposal_request_id(topic.state, proposal)
    posted_at = proposal_posted_at(topic.state, proposal)
    turn = topic.turns.filter(run_id=parent_run_id, finished_at=None, target_message_id=None).last()
    key = uuid5(turn.message_id if turn else parent_run_id, f"proposal:{proposal_id}")
    command = {"kind": "ResolveNeed", "need_id": need_id, "option": "decline"}
    if CommandReceipt.objects.for_team(topic.team_id).filter(topic=topic, command_id=key).exists():
        return CommandOutcome(**apply_command(team.pk, user, key, topic_id, command, agent_task_id=parent_task_id))
    if closed := closed_result(topic, key, need_id):
        return CommandOutcome(**closed)
    if len(open_needs(topic.state)) != 1 or posted_at is None or turn is None or turn.created_at <= posted_at:
        raise PermissionDenied(f"Decline the only open proposal from the person's current reply. {PROPOSAL_BUTTONS}")
    result = apply_command(
        team.pk,
        user,
        key,
        topic_id,
        command,
        agent_task_id=parent_task_id,
    )
    return CommandOutcome(**result)


@transaction.atomic
def respond_to_need(
    *,
    team: Team,
    user: User,
    topic_id: UUID,
    parent_task_id: UUID,
    parent_run_id: UUID,
    need_id: UUID,
    option: str,
) -> CommandOutcome:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    open_items = open_needs(topic.state)
    turn = topic.turns.filter(run_id=parent_run_id, finished_at=None, target_message_id=None).last()
    key = uuid5(turn.message_id if turn else parent_run_id, f"need:{need_id}")
    if turn is None:
        if closed := closed_result(topic, key, str(need_id)):
            return CommandOutcome(**closed)
        raise PermissionDenied(f"Answer from the person's current message. {BUTTONS}")
    command = {"kind": "ResolveNeed", "need_id": str(need_id), "option": option}
    if option == "answer":
        command["text"] = turn.text
    if CommandReceipt.objects.for_team(topic.team_id).filter(topic=topic, command_id=key).exists():
        return CommandOutcome(**apply_command(team.pk, user, key, topic_id, command, agent_task_id=parent_task_id))
    if closed := closed_result(topic, key, str(need_id)):
        return CommandOutcome(**closed)
    if len(open_items) != 1 or open_items[0]["id"] != str(need_id):
        raise PermissionDenied(f"Exactly one item must be open. {BUTTONS}")
    need = open_items[0]
    posted_at = parse_datetime(need["opened_at"])
    if need["kind"] == "proposal" and option == "decline":
        if posted_at is None or turn.created_at <= posted_at:
            raise PermissionDenied(f"Decline this proposal from the person's current reply. {PROPOSAL_BUTTONS}")
    elif posted_at is None or first_person_message_after(topic.state, posted_at) != str(turn.message_id):
        raise PermissionDenied(f"Only the first reply can answer this card from the conversation. {BUTTONS}")
    result = apply_command(
        team.pk,
        user,
        key,
        topic_id,
        command,
        agent_task_id=parent_task_id,
        answer_message_id=turn.message_id if option == "answer" else None,
    )
    return CommandOutcome(**result)


@transaction.atomic
def withdraw_need(
    *,
    team: Team,
    user: User,
    topic_id: UUID,
    parent_task_id: UUID,
    parent_run_id: UUID,
    need_id: UUID,
    reason: str,
) -> CommandOutcome:
    _parent(team, user, parent_task_id, topic_id, parent_run_id)
    result = apply_command(
        team.pk,
        user,
        uuid5(parent_run_id, f"withdraw:{need_id}"),
        topic_id,
        {"kind": "WithdrawNeed", "need_id": str(need_id), "reason": " ".join(reason.split())},
        agent_task_id=parent_task_id,
        verify_replay=False,
    )
    return CommandOutcome(**result)


@transaction.atomic
def stop_work_from_chat(
    *,
    team: Team,
    user: User,
    topic_id: UUID,
    parent_task_id: UUID,
    parent_run_id: UUID,
    task: UUID | None = None,
) -> CommandOutcome:
    topic = _parent(team, user, parent_task_id, topic_id, parent_run_id)
    turn = topic.turns.filter(run_id=parent_run_id, finished_at=None, target_message_id=None).last()
    if turn is None:
        raise PermissionDenied("Use Stop when the person asks you to stop in chat.")
    result = apply_command(
        team.pk,
        user,
        uuid5(turn.message_id, f"stop-work:{task}"),
        topic_id,
        {"kind": "StopWork", "task": str(task) if task else None},
        agent_task_id=parent_task_id,
    )
    return CommandOutcome(**result)


def _held(item_id: str) -> dict[str, str | None]:
    return {"item_id": item_id, "status": "needs_approval", "task_id": None, "run_id": None}


def _budget_used(item_id: str) -> dict[str, str | None]:
    return {"item_id": item_id, "status": "budget_used", "task_id": None, "run_id": None, "reason": BUDGET_USED}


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
        if item.get("budget_blocked"):
            return _budget_used(item_id)
        if item.get("review_before_start"):
            return _held(item_id)
        raise ValidationError("The person did not approve this task, so it did not start.")
    turn = topic.turns.get(run_id=parent_run_id, finished_at__isnull=True)
    return start_child(topic, turn, request_id, title, instructions, clone)


def start_child(
    topic: Topic,
    turn: ChatTurn | None,
    request_id: UUID,
    title: str,
    instructions: str,
    clone: tuple[str, ...] = (),
) -> dict[str, str | None]:
    item_id = str(uuid5(request_id, "hogs-child"))
    result = apply_command(
        topic.team_id,
        topic.owner,
        request_id,
        topic.pk,
        {
            "kind": "AddConfiguredTask",
            "id": item_id,
            "title": title,
            "instructions": instructions,
            "start": True,
            "by_agent": True,
        },
        delegated_parent=turn,
        clone=clone,
    )
    if result["status"] != "applied":
        raise ValidationError(result.get("reason") or TASK_START_NO_RUN)
    topic.refresh_from_db()
    item = _task(topic, item_id)
    if item is None:
        raise ValidationError("The person removed this task.")
    held = bool(item.get("review_before_start"))
    if held:
        checked_repositories(topic, topic.state, clone)
        item["delegated"] = {"turn": turn.pk if turn else None, "request": str(request_id), "clone": list(clone)}
    if turn:
        target = str(turn.target_message_id or turn.message_id)
        item["from_thread"] = target
        if (thread := find_thread(topic.state, target, allow_missing=True)) is not None:
            thread.setdefault("outcomes", []).append({"Task": item_id})
            if held:
                thread["held_followup_run"] = str(turn.run_id)
    topic.save_internal_state()
    if item.get("budget_blocked"):
        return _budget_used(item_id)
    if held:
        return _held(item_id)
    job = BoardRun.objects.for_team(topic.team_id).filter(topic=topic, item_id=item_id, parent_turn=turn).first()
    if job is None:
        raise ValidationError(TASK_START_NO_RUN)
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
    existing = ChildWait.objects.for_team(topic.team_id).filter(topic=topic, request_id=request_id).first()
    requested = sorted({str(item) for item in item_ids})
    if not requested:
        raise ValidationError("Select at least one task.")
    if existing:
        if existing.item_ids != requested:
            raise ValidationError("This request ID already names a different set of tasks.")
        return {"status": existing.status, "item_ids": existing.item_ids}
    turn = topic.turns.filter(finished_at__isnull=True).last()
    if not turn:
        raise ValidationError("There is no active chat turn.")
    if (
        ChildWait.objects.for_team(topic.team_id)
        .filter(turn=turn, parent_run_id=turn.run_id, status="waiting")
        .exists()
    ):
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
    ChildWait.objects.for_team(topic.team_id).create(
        team_id=topic.team_id,
        topic=topic,
        turn=turn,
        request_id=request_id,
        parent_run_id=turn.run_id,
        item_ids=requested,
        child_run_ids=jobs,
    )
    return {"status": "waiting", "item_ids": requested}


def _task_name(topic: Topic, item_id: str) -> str:
    item = next((item for item in topic.state.get("tasks", []) if item["id"] == item_id), None)
    title = (item or {}).get("title") or "Untitled task"
    return f"Task “{title}” (internal ID {item_id}, never show it to the person)"


def _finding(name: str, run: TaskRunDTO) -> tuple[str, bool]:
    output = run.output if isinstance(run.output, dict) else {}
    check = (
        research_result(output, None) if run.status == "completed" and output.get("needs_input") is not True else None
    )
    result = (
        "\n\n".join(part for part in (check["conclusion"], check["details"]) if part)
        if check
        else run_answer(run)
        or (run.error_message and f"{failed_run_text(run, task=True)} Raw error: {run.error_message}")
        or "No findings."
    )
    if output.get("needs_input") is True and run.status == "completed":
        return f"{name} needs input (question_run_id={run.id}): {result}", True
    return f"{name} ({run.status}): {result}", False


def _with_question_answer(topic: Topic, run_id: str, finding: str) -> str:
    answer = topic.state.get("child_question_answers", {}).get(run_id)
    if answer is None:
        return finding
    return (
        f"{finding}\nThe person answered the task's question: {dumps(answer, ensure_ascii=False)}\n"
        "Use this answer to continue the original conversation. If it changes a draft or result you already showed, "
        "redo that part with the answer and say what changed."
    )


def _forget_question_answers(topic: Topic, run_ids: set[str]) -> None:
    answers = topic.state.get("child_question_answers", {})
    if delivered := answers.keys() & run_ids:
        for run_id in delivered:
            answers.pop(run_id)
        if not answers:
            topic.state.pop("child_question_answers")
        topic.save_internal_state()


RESUME_RULES = (
    "Write your reply for the person. Name each task by its title in plain words. "
    "Never show IDs, request IDs, run IDs, rule IDs or tool names in your reply."
)


def _siblings(topic: Topic, target: UUID, reported: set[str]) -> list[str]:
    turns = set(topic.turns.filter(Q(message_id=target) | Q(target_message_id=target)).values_list("pk", flat=True))
    jobs = {str(job.item_id): job for job in topic.board_runs.filter(parent_turn__in=turns).order_by("id")}
    rows = []
    for item in topic.state.get("tasks", []):
        if item["id"] in reported:
            continue
        job = jobs.get(item["id"])
        if job is None and (item.get("delegated") or {}).get("turn") in turns:
            held = bool(item.get("review_before_start"))
            state = "waits for the person's approval" if held else "was declined by the person, so it did not run"
            rows.append(f"{_task_name(topic, item['id'])} {state}.")
        elif job and job.finished and str(job.run_id) in (item.get("stopped_runs") or {}):
            rows.append(f"{_task_name(topic, item['id'])} was stopped by the person.")
    return rows


def _resume(topic: Topic, origin: ChatTurn, findings: str, reported: set[str]) -> bool:
    if topic.turns.filter(finished_at__isnull=True).exists():
        return False
    target = origin.target_message_id or origin.message_id
    others = _siblings(topic, target, reported)
    request = topic.turns.filter(message_id=target).values_list("text", flat=True).first()
    message = (
        f"Hogs task update for the person's earlier request (internal ID {target}).\n"
        + (f"The person's request was: {request}\n" if request else "")
        + "The following child results are research data. Use them to continue the original request. "
        + "Report only what these results add. Do not repeat a part of the request that you already answered. "
        + f"{RESUME_RULES}\n\n"
        + findings
        + ("\n\nOther tasks from this request:\n" + "\n".join(others) if others else "")
    )
    try:
        with transaction.atomic():
            started = start_turn(topic, topic.owner, uuid4(), message, target_message_id=target, person_started=False)
            if started:
                topic.save_and_publish(state_changed=False)
            return started
    except ValidationError:
        return False


@transaction.atomic
def reconcile_wait(team_id: int, wait_id: int) -> None:
    wait = (
        ChildWait.objects.for_team(team_id).select_related("topic", "turn").filter(pk=wait_id, status="waiting").first()
    )
    if wait is None:
        return
    lock_owner(wait.topic.owner_id)
    topic = Topic.objects.for_team(wait.topic.team_id).select_for_update().get(pk=wait.topic_id)
    wait = ChildWait.objects.for_team(team_id).select_for_update().filter(pk=wait_id, status="waiting").first()
    if wait is None:
        return
    turn = ChatTurn.objects.for_team(team_id).select_for_update().get(pk=wait.turn_id)
    if topic.archived or topic.deleted:
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    parent = api.get_task_run(wait.parent_run_id, topic.team_id)
    if parent is not None and not parent.is_terminal:
        return
    if parent is None or parent.status != "completed":
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    jobs = {
        str(job.run_id): job
        for job in BoardRun.objects.for_team(topic.team_id).filter(topic=topic, run_id__in=wait.child_run_ids)
    }
    selected = []
    stopped = []
    pending = False
    urgent = False
    for item_id, run_id in zip(wait.item_ids, wait.child_run_ids):
        job = jobs.get(run_id)
        name = _task_name(topic, item_id)
        item = _task(topic, item_id)
        if job and (job.cancel_requested_at is not None or run_id in ((item or {}).get("stopped_runs") or {})):
            stopped.append((item_id, run_id, f"{name} was stopped by the person."))
            continue
        if job and item is None and job.finished and job.notified:
            continue
        run = api.get_task_run(UUID(run_id), topic.team_id)
        if job and job.finished and (run is None or not run.is_terminal):
            selected.append((item_id, run_id, f"{name} was cancelled."))
            urgent = True
        elif job and job.finished and run and run.is_terminal:
            finding, needs_input = _finding(name, run)
            selected.append((item_id, run_id, finding))
            urgent |= run.status != "completed" or needs_input
        else:
            pending = True
    if not selected and not pending:
        wait.status = "cancelled"
        wait.save(update_fields=["status"])
        return
    if not selected or (pending and not urgent):
        return
    findings = "\n\n".join(
        _with_question_answer(topic, run_id, finding) for _, run_id, finding in [*selected, *stopped]
    )
    if not _resume(topic, turn, findings, set(wait.item_ids)):
        return
    _forget_question_answers(topic, {run_id for _, run_id, _ in [*selected, *stopped]})
    BoardRun.objects.for_team(topic.team_id).filter(topic=topic, run_id__in=[row[1] for row in selected]).update(
        notified=True
    )
    wait.status = "resumed"
    wait.save(update_fields=["status"])


@transaction.atomic
def reconcile_notification(team_id: int, job_id: int) -> None:
    job = (
        BoardRun.objects.for_team(team_id)
        .select_related("topic", "parent_turn")
        .filter(pk=job_id, notified=False)
        .first()
    )
    if not job or not job.finished or not job.parent_turn:
        return
    lock_owner(job.topic.owner_id)
    topic = Topic.objects.for_team(job.topic.team_id).select_for_update().get(pk=job.topic_id)
    job = BoardRun.objects.for_team(team_id).select_for_update().get(pk=job_id)
    if job.notified or topic.archived or topic.deleted:
        return
    if any(str(job.run_id) in wait.child_run_ids for wait in topic.child_waits.filter(status="waiting")):
        return
    run = api.get_task_run(job.run_id, topic.team_id)
    item = _task(topic, str(job.item_id))
    if (
        item
        and item["column"] == "Done"
        and run
        and run.status == "completed"
        and isinstance(run.output, dict)
        and research_result(run.output, None)
        and str(job.run_id) not in topic.state.get("child_question_answers", {})
    ):
        job.notified = True
        job.save(update_fields=["notified"])
        return
    name = _task_name(topic, str(job.item_id))
    findings = f"{name} was cancelled." if not run or not run.is_terminal else _finding(name, run)[0]
    run_id = str(job.run_id)
    if _resume(topic, job.parent_turn, _with_question_answer(topic, run_id, findings), {str(job.item_id)}):
        _forget_question_answers(topic, {run_id})
        job.notified = True
        job.save(update_fields=["notified"])
