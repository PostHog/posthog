"""Tell the person who started a PostHog AI chat, in the notifications bell, that it needs them.

The tasks push dispatcher calls this next to its mobile channel. It only fires for interactive
PostHog AI runs, which are the sandbox engine chats, and skips anyone who is watching the chat.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection
from typing import Literal

from django.db import transaction

import structlog
import posthoganalytics

from posthog.event_usage import groups
from posthog.models.user import User

from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationType,
    Priority,
    TargetType,
    create_notification,
)
from products.tasks.backend.feature_flags import posthog_ai_attention_notifications_enabled
from products.tasks.backend.metrics import PUSH_DISPATCHER_FAILURES_TOTAL, PUSH_DISPATCHER_OUTCOMES_TOTAL
from products.tasks.backend.mobile_push import user_is_watching_task
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.redis import get_tasks_cache

logger = structlog.get_logger(__name__)

NOTIFICATION_SENT_EVENT = "posthog_ai notification sent"
NOTIFICATION_TITLE = "PostHog"

AttentionKind = Literal["turn_completed", "awaiting", "failed"]

# Generic on purpose: the bell and browser notifications can show on a lock screen or a shared
# screen, so they never carry the chat title or anything the user typed.
_BODIES: dict[AttentionKind, str] = {
    "turn_completed": "PostHog AI finished your chat",
    "awaiting": "PostHog AI needs your input",
    "failed": "PostHog AI ran into an error",
}


def notify_posthog_ai_attention(
    task: Task,
    task_run: TaskRun,
    *,
    kind: str,
    recipient_ids: Collection[int],
    cooldown_seconds: int,
    on_enqueued: Callable[[], None] | None = None,
) -> bool:
    """Create a bell notification for each recipient who isn't watching the chat.

    Returns whether any notification was scheduled. Like the rest of the dispatcher it never
    raises, because it runs on the agent's turn-end and failure paths.
    """
    if kind not in _BODIES or task.origin_product != Task.OriginProduct.POSTHOG_AI or task_run.mode != "interactive":
        return False
    attention_kind: AttentionKind = kind  # type: ignore[assignment]
    accepted = False
    for user in User.objects.filter(id__in=recipient_ids):
        try:
            scheduled = _notify_user(
                user, task=task, task_run=task_run, kind=attention_kind, cooldown_seconds=cooldown_seconds
            )
        except Exception:
            PUSH_DISPATCHER_FAILURES_TOTAL.labels(kind=f"posthog_ai_{kind}", reason="other").inc()
            logger.warning(
                "posthog_ai_notifications.enqueue_failed",
                task_id=str(task.id),
                user_id=user.id,
                kind=kind,
                exc_info=True,
            )
            continue
        accepted = accepted or scheduled
    if accepted and on_enqueued is not None:
        transaction.on_commit(on_enqueued)
    return accepted


def _notify_user(user: User, *, task: Task, task_run: TaskRun, kind: AttentionKind, cooldown_seconds: int) -> bool:
    metric_kind = f"posthog_ai_{kind}"
    if not posthog_ai_attention_notifications_enabled(task.team, user):
        PUSH_DISPATCHER_OUTCOMES_TOTAL.labels(kind=metric_kind, outcome="flag_disabled").inc()
        return False
    if user_is_watching_task(user_id=user.id, task_id=task.id, team_id=task.team_id):
        PUSH_DISPATCHER_OUTCOMES_TOTAL.labels(kind=metric_kind, outcome="presence_suppressed").inc()
        return False

    cooldown_key = f"posthog_ai_notification:{task_run.id}:{user.id}:{kind}"
    # Backs up the cooldown when the cache loses its key.
    idempotency_key = (
        f"posthog_ai_attention:{task_run.id}:{user.id}:{kind}:{int(time.time()) // max(cooldown_seconds, 1)}"
    )

    def dispatch() -> None:
        try:
            if not get_tasks_cache().add(cooldown_key, True, timeout=cooldown_seconds):
                PUSH_DISPATCHER_OUTCOMES_TOTAL.labels(kind=metric_kind, outcome="cooldown_deduped").inc()
                return
            try:
                event = create_notification(
                    NotificationData(
                        notification_type=NotificationType.POSTHOG_AI_ATTENTION,
                        title=NOTIFICATION_TITLE,
                        body=_BODIES[kind],
                        target_type=TargetType.USER,
                        target_id=str(user.id),
                        team_id=task.team_id,
                        resource_type="task",
                        resource_id=str(task.id),
                        source_url=f"/project/{task.team_id}/ai?task={task.id}",
                        priority=Priority.NORMAL,
                        idempotency_key=idempotency_key,
                    )
                )
            except Exception:
                get_tasks_cache().delete(cooldown_key)
                raise
            if event is None:
                PUSH_DISPATCHER_OUTCOMES_TOTAL.labels(kind=metric_kind, outcome="preferences_disabled").inc()
                return
            PUSH_DISPATCHER_OUTCOMES_TOTAL.labels(kind=metric_kind, outcome="enqueued").inc()
            _capture_sent(user, task=task, notification_id=str(event.id), kind=kind)
        except Exception:
            PUSH_DISPATCHER_FAILURES_TOTAL.labels(kind=metric_kind, reason="other").inc()
            logger.warning(
                "posthog_ai_notifications.dispatch_failed",
                task_id=str(task.id),
                user_id=user.id,
                kind=kind,
                exc_info=True,
            )

    transaction.on_commit(dispatch)
    return True


def _capture_sent(user: User, *, task: Task, notification_id: str, kind: AttentionKind) -> None:
    try:
        posthoganalytics.capture(
            distinct_id=user.distinct_id or f"user_{user.id}",
            event=NOTIFICATION_SENT_EVENT,
            properties={"notification_id": notification_id, "kind": kind, "task_id": str(task.id)},
            groups=groups(team=task.team),
        )
    except Exception:
        logger.warning("posthog_ai_notifications.capture_failed", exc_info=True)
