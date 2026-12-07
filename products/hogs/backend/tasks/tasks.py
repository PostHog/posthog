from datetime import UTC, datetime, timedelta
from importlib import import_module
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import ExtractHour
from django.utils import timezone

import structlog
from celery import shared_task
from kombu.exceptions import OperationalError
from rest_framework.exceptions import NotFound, ValidationError

from products.hogs.backend.locks import lock_owner
from products.hogs.backend.models import Topic
from products.hogs.backend.topic_domain.needs import budget_current, week

logger = structlog.get_logger(__name__)
WATCH_POLL_PAGE = 100


def schedule_topic_reconciliation(team_id: int, topic_id: UUID) -> None:
    try:
        reconcile_topic_tasks.delay(team_id, str(topic_id))
    except OperationalError:
        logger.warning("hogs_reconciliation_queue_unavailable", team_id=team_id, topic_id=str(topic_id), exc_info=True)
        reconcile_topic_tasks(team_id, str(topic_id))


@shared_task(ignore_result=True)
def schedule_delegated_task_recovery() -> None:
    from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic  # noqa: PLC0415

    pending = BoardRun.objects.unscoped().filter(
        Q(finished=False) | Q(notified=False), parent_turn__isnull=False, topic__deleted=False, topic__archived=False
    )
    stopping = BoardRun.objects.unscoped().filter(finished=False, cancel_requested_at__isnull=False)
    stopping_chats = Topic.objects.unscoped().filter(state__has_key="pending_chat_stops").order_by()
    stopping_scouts = Topic.objects.unscoped().filter(state__has_key="scout_stop").order_by()
    submitted_goal_research = (
        Topic.objects.unscoped()
        .filter(
            deleted=False,
            archived=False,
            state__has_key="goal_scout_runs",
            state__pending_goal_research__contains=[{"status": "submitted"}],
        )
        .order_by()
    )
    waiting_for_budget = (
        Topic.objects.unscoped()
        .filter(
            deleted=False,
            archived=False,
            state__has_key="budget_wait",
        )
        .exclude(state__budget_wait__week=week(timezone.now()))
        .order_by()
    )
    waiting = ChildWait.objects.unscoped().filter(status="waiting")
    delivering = ChatTurn.objects.unscoped().filter(
        target_message_id__isnull=False, finished_at=None, topic__deleted=False, topic__archived=False
    )
    pending_followups = (
        Topic.objects.unscoped()
        .filter(deleted=False, archived=False, state__has_key="pending_board_followups")
        .order_by()
    )
    fields = ("team_id", "topic_id")
    topics = pending.values_list(*fields).union(
        waiting.values_list(*fields),
        delivering.order_by().values_list(*fields),
        stopping.values_list(*fields),
        stopping_chats.values_list("team_id", "pk"),
        stopping_scouts.values_list("team_id", "pk"),
        submitted_goal_research.values_list("team_id", "pk"),
        waiting_for_budget.values_list("team_id", "pk"),
        pending_followups.values_list("team_id", "pk"),
    )
    for team_id, topic_id in topics.iterator():
        schedule_topic_reconciliation(team_id, topic_id)
    if cache.add("hogs:watch-poll", 1, timeout=55):
        watched = (
            Topic.objects.unscoped()
            .filter(archived=False, deleted=False, state__has_key="scout_registry")
            .order_by("pk")
        )
        key = "hogs:watch-poll-cursor"
        after = cache.get(key)
        if after is not None:
            watched = watched.filter(pk__gt=after)
        page = list(watched.values_list("team_id", "pk")[:WATCH_POLL_PAGE])
        for team_id, topic_id in page:
            poll_watch_reports.delay(team_id, str(topic_id))
        if len(page) == WATCH_POLL_PAGE:
            cache.set(key, str(page[-1][1]), timeout=3600)
        else:
            cache.delete(key)
    now = timezone.now().astimezone(UTC)
    if cache.add(f"hogs:goal-check-sweep:{now:%Y-%m-%d-%H}", 1, timeout=3600):
        due = (
            Topic.objects.unscoped()
            .filter(deleted=False, archived=False)
            .filter(
                Q(state__topic__goals__0__isnull=False)
                | Q(state__has_key="scout_registry")
                | Q(scout_digest__isnull=False)
            )
            .annotate(check_hour=ExtractHour("created_at", tzinfo=UTC))
            .filter(check_hour=now.hour)
            .order_by()
            .values_list("team_id", "owner_id", "pk")
        )
        for team_id, owner_id, topic_id in due.iterator():
            check_topic_goals.delay(team_id, owner_id, str(topic_id))


@shared_task(ignore_result=True)
def poll_watch_reports(team_id: int, topic_id: str) -> None:
    import_module("products.hogs.backend.scouts").reconcile_watch_reports(team_id, UUID(topic_id))


@shared_task(ignore_result=True)
def check_topic_goals(team_id: int, owner_id: int, topic_id: str) -> None:
    try:
        import_module("products.hogs.backend.goal_checks").check_goals(team_id, owner_id, UUID(topic_id))
        topic = (
            import_module("products.hogs.backend.models")
            .Topic.objects.for_team(team_id)
            .get(pk=topic_id, owner_id=owner_id)
        )
        for proposal in topic.state.get("goal_proposals", {}).values():
            if proposal["status"] in ("approved", "ready") and (run_id := proposal.get("result_run_id")):
                import_module("products.hogs.backend.board").finish_board(UUID(run_id), team_id)
        import_module("products.hogs.backend.goal_scout_runs").advance_research(topic)
    except NotFound:
        return


@shared_task(ignore_result=True)
def reconcile_goal_scouts(team_id: int, topic_id: str, trigger_id: str) -> None:
    topic = Topic.objects.for_team(team_id).filter(pk=topic_id, archived=False, deleted=False).first()
    if topic is None:
        return
    import_module("products.hogs.backend.goal_scout_runs").reconcile(topic)
    topic.refresh_from_db(fields=["state"])
    run = topic.state.get("goal_scout_runs", {}).get(trigger_id)
    if (
        run
        and run["state"] in {"submitted", "running", "finished", "uncertain"}
        and any(
            row["id"] == trigger_id and row["status"] == "submitted" for row in topic.state["pending_goal_research"]
        )
        and timezone.now() - datetime.fromisoformat(run["submitted_at"]) < timedelta(hours=6)
    ):
        reconcile_goal_scouts.apply_async(args=(team_id, topic_id, trigger_id), countdown=60)


@shared_task(ignore_result=True)
def reconcile_topic_tasks(team_id: int, topic_id: str) -> None:
    from products.hogs.backend.board import deliver_board_followups, dispatch_board_stop, finish_board  # noqa: PLC0415
    from products.hogs.backend.chat import finish_turn, stop_turn  # noqa: PLC0415
    from products.hogs.backend.delegation import reconcile_notification, reconcile_wait  # noqa: PLC0415

    topic = Topic.objects.for_team(team_id).filter(pk=topic_id).first()
    if topic is None:
        return
    if topic.state.get("pending_board_followups"):
        deliver_board_followups(team_id, topic.pk)
    if topic.state.get("scout_stop"):
        try:
            import_module("products.hogs.backend.need_actions").deliver_scout_stops(topic)
        except Exception:
            logger.exception("hogs_scout_stop_delivery_failed", topic_id=topic_id)
    if topic.state.get("budget_wait") and not budget_current(topic.state, timezone.now()):
        try:
            with transaction.atomic():
                lock_owner(topic.owner_id)
                topic.refresh_from_db()
                import_module("products.hogs.backend.need_actions").settle_budget_wait(topic)
        except ValidationError:
            logger.warning("hogs_budget_resume_waiting", topic_id=topic_id, exc_info=True)
    for run_id in topic.state.get("pending_chat_stops", []):
        stop_turn(UUID(run_id), team_id, topic.owner)
    stopping = topic.board_runs.filter(finished=False, cancel_requested_at__isnull=False)
    for run_id in stopping.values_list("run_id", flat=True):
        dispatch_board_stop(run_id, team_id)
    if topic.archived or topic.deleted:
        topic.child_waits.filter(status="waiting").update(status="cancelled")
        topic.board_runs.filter(parent_turn__isnull=False, notified=False).update(notified=True)
        return
    if any(row["status"] == "submitted" for row in topic.state.get("pending_goal_research", [])):
        try:
            import_module("products.hogs.backend.goal_scout_runs").reconcile(topic)
        except Exception:
            logger.exception("hogs_goal_scout_recovery_failed", team_id=team_id, topic_id=topic_id)
    children = topic.board_runs.filter(parent_turn__isnull=False)
    for run_id in children.filter(finished=False).values_list("run_id", flat=True):
        finish_board(run_id, team_id)
    for run_id in topic.turns.filter(finished_at=None).values_list("run_id", flat=True):
        finish_turn(run_id, team_id)
    for wait_id in topic.child_waits.filter(status="waiting").values_list("pk", flat=True):
        reconcile_wait(team_id, wait_id)
    for job_id in children.filter(finished=True, notified=False).values_list("pk", flat=True):
        reconcile_notification(team_id, job_id)
