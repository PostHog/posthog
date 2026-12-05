from datetime import UTC
from importlib import import_module
from uuid import UUID

from django.core.cache import cache
from django.db.models import Q
from django.db.models.functions import ExtractHour
from django.utils import timezone

import structlog
from celery import shared_task
from kombu.exceptions import OperationalError
from rest_framework.exceptions import NotFound, Throttled

logger = structlog.get_logger(__name__)


def schedule_topic_reconciliation(team_id: int, topic_id: UUID) -> None:
    try:
        reconcile_topic_tasks.delay(team_id, str(topic_id))
    except OperationalError:
        logger.warning("hogs_reconciliation_queue_unavailable", team_id=team_id, topic_id=str(topic_id), exc_info=True)
        reconcile_topic_tasks(team_id, str(topic_id))


@shared_task(ignore_result=True)
def schedule_delegated_task_recovery() -> None:
    from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic  # noqa: PLC0415

    pending = BoardRun.objects.filter(
        Q(finished=False) | Q(notified=False), parent_turn__isnull=False, topic__deleted=False, topic__archived=False
    )
    stopping = BoardRun.objects.filter(finished=False, cancel_requested_at__isnull=False)
    stopping_chats = Topic.objects.unscoped().filter(state__has_key="pending_chat_stops").order_by()
    waiting = ChildWait.objects.filter(status="waiting")
    delivering = ChatTurn.objects.filter(
        target_message_id__isnull=False, finished_at=None, topic__deleted=False, topic__archived=False
    )
    fields = ("topic__team_id", "topic_id")
    topics = pending.values_list(*fields).union(
        waiting.values_list(*fields),
        delivering.order_by().values_list(*fields),
        stopping.values_list(*fields),
        stopping_chats.values_list("team_id", "pk"),
    )
    for team_id, topic_id in topics.iterator():
        schedule_topic_reconciliation(team_id, topic_id)
    now = timezone.now().astimezone(UTC)
    if cache.add(f"hogs:goal-check-sweep:{now:%Y-%m-%d-%H}", 1, timeout=3600):
        due = (
            Topic.objects.unscoped()
            .filter(deleted=False, archived=False, state__topic__goals__0__isnull=False)
            .annotate(check_hour=ExtractHour("created_at", tzinfo=UTC))
            .filter(check_hour=now.hour)
            .order_by()
            .values_list("team_id", "owner_id", "pk")
        )
        for team_id, owner_id, topic_id in due.iterator():
            check_topic_goals.delay(team_id, owner_id, str(topic_id))


@shared_task(ignore_result=True)
def check_topic_goals(team_id: int, owner_id: int, topic_id: str) -> None:
    try:
        import_module("products.hogs.backend.goal_checks").check_goals(team_id, owner_id, UUID(topic_id))
    except (NotFound, Throttled):
        return


@shared_task(ignore_result=True)
def reconcile_topic_tasks(team_id: int, topic_id: str) -> None:
    from products.hogs.backend.board import dispatch_board_stop, finish_board  # noqa: PLC0415
    from products.hogs.backend.chat import finish_turn, stop_turn  # noqa: PLC0415
    from products.hogs.backend.delegation import reconcile_notification, reconcile_wait  # noqa: PLC0415
    from products.hogs.backend.models import Topic  # noqa: PLC0415

    topic = Topic.objects.for_team(team_id).filter(pk=topic_id).first()
    if topic is None:
        return
    for run_id in topic.state.get("pending_chat_stops", []):
        stop_turn(UUID(run_id), team_id, topic.owner)
    stopping = topic.board_runs.filter(finished=False, cancel_requested_at__isnull=False)
    for run_id in stopping.values_list("run_id", flat=True):
        dispatch_board_stop(run_id, team_id)
    if topic.archived or topic.deleted:
        topic.child_waits.filter(status="waiting").update(status="cancelled")
        topic.board_runs.filter(parent_turn__isnull=False, notified=False).update(notified=True)
        return
    children = topic.board_runs.filter(parent_turn__isnull=False)
    for run_id in children.filter(finished=False).values_list("run_id", flat=True):
        finish_board(run_id, team_id)
    for run_id in topic.turns.filter(finished_at=None).values_list("run_id", flat=True):
        finish_turn(run_id, team_id)
    for wait_id in topic.child_waits.filter(status="waiting").values_list("pk", flat=True):
        reconcile_wait(wait_id)
    for job_id in children.filter(finished=True, notified=False).values_list("pk", flat=True):
        reconcile_notification(job_id)
