from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import structlog

from posthog.dataclasses import frozen

from products.tasks.backend.models import THREAD_FORWARD_SIGNAL_ID_PREFIX, Task, TaskRun, TaskThreadMessage

logger = structlog.get_logger(__name__)

ClaimOutcome = Literal["claimed", "not_found", "already_forwarded", "no_run"]

UNCONFIRMED_CLAIM_TIMEOUT = timedelta(minutes=5)
FORWARD_SIGNAL_ID_KEY = "forward_signal_id"
FORWARD_SIGNAL_RUN_KEY = "forward_signal_run_id"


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
        payload = message.payload or {}
        signal_id = payload.get(FORWARD_SIGNAL_ID_KEY)
        if not isinstance(signal_id, str) or not signal_id or payload.get(FORWARD_SIGNAL_RUN_KEY) != str(run.id):
            # Random and never serialized, so a caller can't pre-deliver the id and have the agent drop this forward.
            signal_id = f"{THREAD_FORWARD_SIGNAL_ID_PREFIX}{uuid4()}"
            message.payload = {**payload, FORWARD_SIGNAL_ID_KEY: signal_id, FORWARD_SIGNAL_RUN_KEY: str(run.id)}
            update_fields.append("payload")
        message.save(update_fields=update_fields)
    return ForwardClaim(outcome="claimed", message=message, run=run, signal_id=signal_id)


def confirm_thread_message_forward(message: TaskThreadMessage, run: TaskRun) -> bool:
    if TaskThreadMessage.objects.filter(
        id=message.id, team_id=message.team_id, forwarded_to_agent_at=message.forwarded_to_agent_at
    ).update(forwarded_run=run):
        message.forwarded_run = run
        return True
    return False


def release_failed_thread_forward(message: TaskThreadMessage, run_id: UUID, signal_id: str) -> None:
    with transaction.atomic():
        current = TaskThreadMessage.objects.select_for_update().filter(id=message.id, team_id=message.team_id).first()
        # A newer attempt owns the claim and may be using the warm reservation under the same signal id.
        if current is not None and current.forwarded_to_agent_at != message.forwarded_to_agent_at:
            return
        release_warm_activation_claim(run_id, message.team_id, signal_id)
        if current is not None:
            current.forwarded_to_agent_at = None
            current.forwarded_by = None
            current.forwarded_run = None
            current.save(update_fields=["forwarded_to_agent_at", "forwarded_by", "forwarded_run"])


def release_warm_activation_claim(run_id: UUID, team_id: int, message_id: str) -> None:
    with transaction.atomic():
        run = TaskRun.objects.select_for_update().filter(id=run_id, team_id=team_id).first()
        state = (run.state if run is not None else None) or {}
        if run is None or not state.get("await_user_message") or state.get("warm_activation_message_id") != message_id:
            return
        _clear_warm_activation_claim(run, state)


def release_abandoned_forward_warm_claim(run_id: UUID, team_id: int, signal_id: str) -> None:
    with transaction.atomic():
        run = TaskRun.objects.select_for_update().filter(id=run_id, team_id=team_id).first()
        state = (run.state if run is not None else None) or {}
        owner_id = state.get("warm_activation_message_id")
        claimed_at = parse_datetime(str(state.get("warm_activation_claimed_at") or ""))
        stale_before = timezone.now() - UNCONFIRMED_CLAIM_TIMEOUT
        if (
            run is None
            or not state.get("await_user_message")
            or not state.get("warm_activation_started")
            or owner_id == signal_id
            or not is_reserved_signal_id(owner_id)
            or claimed_at is None
            or claimed_at > stale_before
        ):
            return
        owner = TaskThreadMessage.objects.filter(
            team_id=team_id, task_id=run.task_id, payload__forward_signal_id=owner_id
        ).first()
        if owner is not None and (
            owner.forwarded_run_id is not None
            or (owner.forwarded_to_agent_at is not None and owner.forwarded_to_agent_at > stale_before)
        ):
            return
        logger.warning("thread_forward_warm_claim_taken_over", run_id=str(run_id), owner_id=owner_id)
        _clear_warm_activation_claim(run, state)


def _clear_warm_activation_claim(run: TaskRun, state: dict) -> None:
    for key in ("warm_activation_started", "warm_activation_message_id", "warm_activation_claimed_at"):
        state.pop(key, None)
    run.state = state
    run.save(update_fields=["state", "updated_at"])


def visible_thread_message_payload(message: TaskThreadMessage) -> dict:
    hidden = {FORWARD_SIGNAL_ID_KEY, FORWARD_SIGNAL_RUN_KEY}
    return {key: value for key, value in (message.payload or {}).items() if key not in hidden}


def is_reserved_signal_id(value: str | int | float | None) -> bool:
    return isinstance(value, str) and value.startswith(THREAD_FORWARD_SIGNAL_ID_PREFIX)
