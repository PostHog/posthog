from typing import Literal
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from products.tasks.backend.models import Task, TaskRun, TaskThreadMessage

ClaimOutcome = Literal["claimed", "not_found", "already_forwarded", "no_run"]


def claim_thread_message_forward(
    message_id: str | UUID, task: Task, team_id: int, user_id: int | None
) -> tuple[ClaimOutcome, TaskThreadMessage | None]:
    # Lock the message row so concurrent forwards of the same message can't
    # both pass the forwarded_to_agent_at check and double-signal the agent.
    with transaction.atomic():
        # of=("self",) locks only the message row: FOR UPDATE cannot span the nullable
        # outer joins that select_related on author/forwarded_by introduces.
        message = (
            TaskThreadMessage.objects.select_for_update(of=("self",))
            .select_related("author", "forwarded_by")
            .filter(id=message_id, task_id=task.id, team_id=team_id)
            .first()
        )
        if message is None:
            return "not_found", None
        if message.forwarded_to_agent_at is not None:
            return "already_forwarded", message
        run = task.latest_run
        if run is None or run.status in (TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED):
            return "no_run", None
        message.forwarded_to_agent_at = timezone.now()
        message.forwarded_by_id = user_id
        message.forwarded_run = run
        message.save(update_fields=["forwarded_to_agent_at", "forwarded_by", "forwarded_run"])
    return "claimed", message


def release_thread_message_forward(message: TaskThreadMessage) -> None:
    TaskThreadMessage.objects.filter(
        id=message.id, team_id=message.team_id, forwarded_to_agent_at=message.forwarded_to_agent_at
    ).update(forwarded_to_agent_at=None, forwarded_by=None, forwarded_run=None)
