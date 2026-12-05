from datetime import timedelta

from django.conf import settings

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)

from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from products.feature_flags.backend.temporal.flag_windows.types import (
    SCORE_FLAG_WINDOWS_WORKFLOW,
    TICK_FLAG_WINDOWS_WORKFLOW,
    TickFlagWindowsInputs,
)

SCHEDULE_ID = "feature-flags-tick-flag-windows-schedule"
SCORE_SCHEDULE_ID = "feature-flags-score-flag-windows-schedule"
SCHEDULE_INTERVAL = timedelta(minutes=15)


async def create_tick_flag_windows_schedule(client: Client) -> None:
    await _create_or_update(client, SCHEDULE_ID, TICK_FLAG_WINDOWS_WORKFLOW)


async def create_score_flag_windows_schedule(client: Client) -> None:
    await _create_or_update(client, SCORE_SCHEDULE_ID, SCORE_FLAG_WINDOWS_WORKFLOW)


async def _create_or_update(client: Client, schedule_id: str, workflow_name: str) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            workflow_name,
            TickFlagWindowsInputs(),
            id=schedule_id,
            task_queue=settings.GENERAL_PURPOSE_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=SCHEDULE_INTERVAL, offset=timedelta(minutes=2))],
            jitter=timedelta(minutes=2),
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=SCHEDULE_INTERVAL),
    )
    if await a_schedule_exists(client, schedule_id):
        # The update replaces the whole schedule, so without `keep_paused` a deploy resumes a paused schedule.
        await a_update_schedule(client, schedule_id, schedule, keep_paused=True)
    else:
        await a_create_schedule(client, schedule_id, schedule, trigger_immediately=False)
