import dataclasses
from datetime import datetime, timedelta

from django.db import transaction

from structlog import get_logger
from structlog.contextvars import bind_contextvars
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool

from products.data_modeling.backend.facade.contracts import ScheduleOverrun
from products.data_modeling.backend.facade.models import Node
from products.data_modeling.backend.logic.freshness import humanize_cadence
from products.data_modeling.backend.logic.node_frequency import stage_schedule_overrun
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

SKIPPED_REFRESH_EXPLANATION = (
    "A run that takes longer than its schedule skips the next refresh, so these models update less often than set."
)


@frozen
class RecordScheduleOverrunInputs:
    team_id: int
    dag_id: str
    interval_seconds: int
    duration_seconds: float
    run_started_at: str
    node_ids: list[str]
    slowest_node_id: str | None


def _record_on_nodes(inputs: RecordScheduleOverrunInputs, overrun: ScheduleOverrun) -> None:
    with transaction.atomic():
        nodes = list(
            Node.objects.select_for_update()
            .only("id", "properties")
            .filter(team_id=inputs.team_id, dag_id=inputs.dag_id, id__in=inputs.node_ids)
            .order_by("id")
        )
        for node in nodes:
            stage_schedule_overrun(node, overrun)
        Node.objects.bulk_update(nodes, ["properties"])


def _slowest_view(inputs: RecordScheduleOverrunInputs) -> Node | None:
    if inputs.slowest_node_id is None:
        return None
    return (
        Node.objects.select_related("saved_query")
        .filter(team_id=inputs.team_id, id=inputs.slowest_node_id, saved_query__isnull=False)
        .first()
    )


def _overrun_title(overrun: ScheduleOverrun) -> str:
    took = humanize_cadence(timedelta(minutes=round(overrun.duration.total_seconds() / 60)))
    return f"Models set to refresh every {humanize_cadence(overrun.interval)} took {took} to run"


def _overrun_notification(
    inputs: RecordScheduleOverrunInputs, overrun: ScheduleOverrun, slowest: Node | None
) -> NotificationData:
    unnamed = NotificationData(
        team_id=inputs.team_id,
        notification_type=NotificationType.MATERIALIZATION_OVERRUN,
        priority=Priority.NORMAL,
        title=_overrun_title(overrun)[:255],
        body=SKIPPED_REFRESH_EXPLANATION,
        target_type=TargetType.TEAM,
        target_id=str(inputs.team_id),
        source_url=f"/project/{inputs.team_id}/models",
        source_id=inputs.dag_id,
        idempotency_key=f"schedule-overrun-{inputs.dag_id}-{inputs.interval_seconds}-{inputs.run_started_at[:10]}",
    )
    if slowest is None or slowest.saved_query is None:
        return unnamed
    saved_query = slowest.saved_query
    return dataclasses.replace(
        unnamed,
        body=(
            f"{SKIPPED_REFRESH_EXPLANATION} {saved_query.name} took the longest. "
            "Set it to refresh less often to keep the others on time."
        )[:400],
        resource_type="warehouse_objects",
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
    _record_on_nodes(inputs, overrun)
    create_notification(_overrun_notification(inputs, overrun, _slowest_view(inputs)))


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
