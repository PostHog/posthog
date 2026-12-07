from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen

from products.tasks.backend.models import Task, TaskRun, TaskThreadMessage

logger = structlog.get_logger(__name__)

ClaimOutcome = Literal["claimed", "not_found", "already_forwarded", "no_run"]

UNCONFIRMED_CLAIM_TIMEOUT = timedelta(minutes=5)
THREAD_FORWARD_ID_PREFIX = "thread-forward:"
FORWARD_SIGNAL_ID_KEY = "forward_signal_id"


@frozen
class ForwardClaim:
    outcome: ClaimOutcome
    message: TaskThreadMessage | None = None
    run: TaskRun | None = None
    signal_id: str | None = None


def claim_thread_message_forward(message_id: str | UUID, task: Task, team_id: int, user_id: int | None) -> ForwardClaim:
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
            return ForwardClaim(outcome="not_found")
        now = timezone.now()
        if message.forwarded_to_agent_at is not None and (
            message.forwarded_run_id is not None or message.forwarded_to_agent_at > now - UNCONFIRMED_CLAIM_TIMEOUT
        ):
            return ForwardClaim(outcome="already_forwarded", message=message)
        run = task.latest_run
        if run is None or run.status in (TaskRun.Status.COMPLETED, TaskRun.Status.FAILED, TaskRun.Status.CANCELLED):
            return ForwardClaim(outcome="no_run")
        if message.forwarded_to_agent_at is not None:
            logger.warning("thread_message_forward_reclaimed", message_id=str(message.id), run_id=str(run.id))
        message.forwarded_to_agent_at = now
        message.forwarded_by_id = user_id
        message.forwarded_run = None
        update_fields = ["forwarded_to_agent_at", "forwarded_by", "forwarded_run"]
        signal_id = (message.payload or {}).get(FORWARD_SIGNAL_ID_KEY)
        if not isinstance(signal_id, str) or not signal_id:
            # Random and never serialized, so a caller can't pre-deliver the id and have the agent drop this forward.
            signal_id = f"{THREAD_FORWARD_ID_PREFIX}{uuid4()}"
            message.payload = {**(message.payload or {}), FORWARD_SIGNAL_ID_KEY: signal_id}
            update_fields.append("payload")
        message.save(update_fields=update_fields)
    return ForwardClaim(outcome="claimed", message=message, run=run, signal_id=signal_id)


def confirm_thread_message_forward(message: TaskThreadMessage, run: TaskRun) -> None:
    if TaskThreadMessage.objects.filter(
        id=message.id, team_id=message.team_id, forwarded_to_agent_at=message.forwarded_to_agent_at
    ).update(forwarded_run=run):
        message.forwarded_run = run


def release_thread_message_forward(message: TaskThreadMessage) -> bool:
    return bool(
        TaskThreadMessage.objects.filter(
            id=message.id, team_id=message.team_id, forwarded_to_agent_at=message.forwarded_to_agent_at
        ).update(forwarded_to_agent_at=None, forwarded_by=None, forwarded_run=None)
    )


def release_warm_activation_claim(run_id: UUID, team_id: int, message_id: str) -> None:
    with transaction.atomic():
        run = TaskRun.objects.select_for_update().filter(id=run_id, team_id=team_id).first()
        state = (run.state if run is not None else None) or {}
        if run is None or not state.get("await_user_message") or state.get("warm_activation_message_id") != message_id:
            return
        state.pop("warm_activation_started", None)
        state.pop("warm_activation_message_id", None)
        run.state = state
        run.save(update_fields=["state", "updated_at"])


def visible_thread_message_payload(message: TaskThreadMessage) -> dict:
    return {key: value for key, value in (message.payload or {}).items() if key != FORWARD_SIGNAL_ID_KEY}
