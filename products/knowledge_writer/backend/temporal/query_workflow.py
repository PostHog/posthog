from datetime import timedelta
from functools import partial

from django.conf import settings
from django.utils import timezone

from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.common import RetryPolicy

from posthog.sync import database_sync_to_async
from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule
from posthog.temporal.common.utils import close_db_connections

from ..logic.query_intake import run_query_intake
from ..settings import configured_writer_team_id
from .docs_queue_workflow import enqueue_docs_request

QUERY_INTAKE_WORKFLOW_NAME = "knowledge-writer-query-intake"
QUERY_INTAKE_SCHEDULE_ID = "knowledge-writer-query-intake-schedule"
QUERY_INTAKE_INTERVAL = timedelta(days=1)


def take_query_rows() -> list[str]:
    team_id = configured_writer_team_id()
    if team_id is None:
        return []

    return run_query_intake(now=timezone.now(), enqueue=partial(enqueue_docs_request, team_id=team_id))


@activity.defn
@close_db_connections
async def take_query_rows_activity() -> list[str]:
    return await database_sync_to_async(take_query_rows, thread_sensitive=False)()


@workflow.defn(name=QUERY_INTAKE_WORKFLOW_NAME)
class QueryIntakeWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        return await workflow.execute_activity(
            take_query_rows_activity,
            start_to_close_timeout=timedelta(minutes=6),
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=30), backoff_coefficient=2, maximum_attempts=5),
        )


async def create_knowledge_writer_query_intake_schedule(client: Client) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            QUERY_INTAKE_WORKFLOW_NAME,
            id=QUERY_INTAKE_SCHEDULE_ID,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=QUERY_INTAKE_INTERVAL, offset=timedelta(hours=9))],
            jitter=timedelta(minutes=30),
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=QUERY_INTAKE_INTERVAL),
    )
    if await a_schedule_exists(client, QUERY_INTAKE_SCHEDULE_ID):
        await a_update_schedule(client, QUERY_INTAKE_SCHEDULE_ID, schedule)
        return
    await a_create_schedule(client, QUERY_INTAKE_SCHEDULE_ID, schedule, trigger_immediately=False)
