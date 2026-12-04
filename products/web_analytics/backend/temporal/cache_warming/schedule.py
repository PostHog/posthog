from django.conf import settings

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
)
from temporalio.common import RetryPolicy

from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from products.web_analytics.backend.temporal.cache_warming.types import (
    EXECUTION_TIMEOUT,
    SCHEDULE_ID,
    SCHEDULE_INTERVAL,
    SCHEDULE_OFFSET,
    WORKFLOW_NAME,
    CacheWarmingInputs,
)
from products.web_analytics.backend.warming.warm_pass import WARMING_RELEASE_WINDOW_SECONDS


def build_cache_warming_schedule(state: ScheduleState) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            WORKFLOW_NAME,
            CacheWarmingInputs(release_window_seconds=WARMING_RELEASE_WINDOW_SECONDS),
            id=WORKFLOW_NAME,
            task_queue=settings.WEB_ANALYTICS_WARMING_TASK_QUEUE,
            execution_timeout=EXECUTION_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=SCHEDULE_INTERVAL, offset=SCHEDULE_OFFSET)]),
        state=state,
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def create_cache_warming_schedule(client: Client) -> None:
    if await a_schedule_exists(client, SCHEDULE_ID):
        await a_update_schedule(client, SCHEDULE_ID, build_cache_warming_schedule(ScheduleState()), keep_paused=True)
    else:
        await a_create_schedule(
            client,
            SCHEDULE_ID,
            build_cache_warming_schedule(
                ScheduleState(paused=True, note="Unpause when the Dagster cache warming schedule is stopped")
            ),
            trigger_immediately=False,
        )
