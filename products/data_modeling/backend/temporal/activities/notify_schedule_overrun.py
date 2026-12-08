import math
import dataclasses
from datetime import datetime, timedelta

from django.db import connection, transaction

from structlog import get_logger
from structlog.contextvars import bind_contextvars
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool

from products.data_modeling.backend.facade.contracts import ScheduleOverrun
from products.data_modeling.backend.facade.models import Node
from products.data_modeling.backend.logic.freshness import humanize_cadence
from products.data_modeling.backend.logic.node_frequency import scheduled_cadences_by_node, stage_schedule_overrun
from products.data_modeling.backend.tasks.failure_emails import matview_view_path
from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationType,
    Priority,
    TargetType,
    create_notification,
)

from .notify_materialization_failure import SavedQueryViewers
from .utils import strip_hostname_from_error

LOGGER = get_logger(__name__)

NODE_LOCK_TIMEOUT = "5s"
MINUTES_SHOWN_AS_HOURS = 120

SKIPPED_REFRESH_EXPLANATION = "A run that takes longer than its schedule can skip the next refresh, so these models may update less often than set."


@frozen
class RecordScheduleOverrunInputs:
    team_id: int
    dag_id: str
    interval_seconds: int
    tier_schedule: str
    duration_seconds: float
    run_started_at: str
    node_ids: list[str]
    slowest_node_id: str | None


def _still_on_the_schedule(cadence: timedelta | None, interval: timedelta) -> bool:
    return cadence == interval


def _record_on_nodes(inputs: RecordScheduleOverrunInputs, overrun: ScheduleOverrun) -> set[str]:
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [NODE_LOCK_TIMEOUT])
        nodes = list(
            Node.objects.select_for_update()
            .only("id", "properties")
            .filter(team_id=inputs.team_id, dag_id=inputs.dag_id, id__in=inputs.node_ids)
            .order_by("id")
        )
        cadences = scheduled_cadences_by_node(inputs.team_id, [inputs.dag_id])
        marked = [node for node in nodes if _still_on_the_schedule(cadences.get(str(node.id)), overrun.interval)]
        for node in marked:
            stage_schedule_overrun(node, overrun)
        Node.objects.bulk_update(marked, ["properties"])
    return {str(node.id) for node in marked}


def _marked_views(inputs: RecordScheduleOverrunInputs, marked_node_ids: set[str]) -> list[Node]:
    return list(
        Node.objects.select_related("saved_query")
        .only(
            "id",
            "saved_query__id",
            "saved_query__name",
            "saved_query__team_id",
            "saved_query__created_by_id",
        )
        .filter(team_id=inputs.team_id, id__in=marked_node_ids, saved_query__team_id=inputs.team_id)
    )


def _run_length(duration: timedelta) -> str:
    minutes = math.ceil(duration.total_seconds() / 60)
    if minutes < MINUTES_SHOWN_AS_HOURS:
        return humanize_cadence(timedelta(minutes=minutes))
    return humanize_cadence(timedelta(hours=math.ceil(minutes / 60)))


def overrun_title(overrun: ScheduleOverrun) -> str:
    return (
        f"Models set to refresh every {humanize_cadence(overrun.interval)} took {_run_length(overrun.duration)} to run"
    )


def _overrun_notification(
    inputs: RecordScheduleOverrunInputs, overrun: ScheduleOverrun, marked_views: list[Node]
) -> NotificationData:
    unnamed = NotificationData(
        team_id=inputs.team_id,
        notification_type=NotificationType.MATERIALIZATION_OVERRUN,
        priority=Priority.NORMAL,
        title=overrun_title(overrun)[:255],
        body=SKIPPED_REFRESH_EXPLANATION,
        target_type=TargetType.TEAM,
        target_id=str(inputs.team_id),
        source_url=f"/project/{inputs.team_id}/models",
        source_id=inputs.dag_id,
        resource_type="warehouse_objects",
        idempotency_key=f"schedule-overrun-{inputs.dag_id}-{inputs.tier_schedule}-{inputs.run_started_at[:10]}",
        resolver=SavedQueryViewers(*(view.saved_query for view in marked_views if view.saved_query is not None)),
    )
    slowest = next((view for view in marked_views if str(view.id) == inputs.slowest_node_id), None)
    if slowest is None or slowest.saved_query is None:
        return unnamed
    saved_query = slowest.saved_query
    return dataclasses.replace(
        unnamed,
        body=(
            f"{SKIPPED_REFRESH_EXPLANATION} {saved_query.name} took the longest. "
            "Make its query faster, or set it and the models that read it to refresh less often."
        )[:400],
        resource_id=str(saved_query.id),
        source_url=matview_view_path(inputs.team_id, str(saved_query.id), str(slowest.id)),
        resolver=SavedQueryViewers(saved_query),
    )


@database_sync_to_async_pool
def _record_schedule_overrun(inputs: RecordScheduleOverrunInputs) -> None:
    overrun = ScheduleOverrun(
        interval=timedelta(seconds=inputs.interval_seconds),
        duration=timedelta(seconds=inputs.duration_seconds),
        at=datetime.fromisoformat(inputs.run_started_at),
    )
    marked_node_ids = _record_on_nodes(inputs, overrun)
    if not marked_node_ids:
        return
    create_notification(_overrun_notification(inputs, overrun, _marked_views(inputs, marked_node_ids)))


@activity.defn
async def record_schedule_overrun_activity(inputs: RecordScheduleOverrunInputs) -> None:
    bind_contextvars(team_id=inputs.team_id)
    try:
        await _record_schedule_overrun(inputs)
    except Exception as e:
        capture_exception(e)
        await LOGGER.aexception(
            f"Failed to record a schedule overrun for dag {inputs.dag_id}: {strip_hostname_from_error(str(e))}"
        )
        raise
