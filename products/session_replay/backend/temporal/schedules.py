from datetime import timedelta

from django.conf import settings

from temporalio import common
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleCalendarSpec,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleRange,
    ScheduleSpec,
)

from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from products.session_replay.backend.temporal.enforce_max_replay_retention.types import EnforceMaxReplayRetentionInput


async def create_enforce_max_replay_retention_schedule(client: Client) -> None:
    """Create or update the schedule for the enforce max replay retention workflow.

    This schedule runs daily at 1 AM UTC.
    """
    enforce_max_replay_retention_schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            "enforce-max-replay-retention",
            EnforceMaxReplayRetentionInput(dry_run=False),
            id="enforce-max-replay-retention-schedule",
            task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
            retry_policy=common.RetryPolicy(
                maximum_attempts=1,
            ),
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    comment="Daily at 1 AM UTC",
                    hour=[ScheduleRange(start=1, end=1)],
                )
            ]
        ),
    )

    if await a_schedule_exists(client, "enforce-max-replay-retention-schedule"):
        await a_update_schedule(client, "enforce-max-replay-retention-schedule", enforce_max_replay_retention_schedule)
    else:
        await a_create_schedule(
            client,
            "enforce-max-replay-retention-schedule",
            enforce_max_replay_retention_schedule,
            trigger_immediately=False,
        )


async def create_count_all_playlists_schedule(client: Client) -> None:
    """Create or update the schedule for the playlist counting workflow.

    This schedule runs hourly at minute 30, matching the previous Celery schedule.
    Uses SKIP overlap policy to prevent overlapping runs.
    """
    count_all_playlists_schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            "count-all-playlists",
            None,
            id="count-all-playlists-schedule",
            task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
            retry_policy=common.RetryPolicy(
                maximum_attempts=3,
            ),
        ),
        spec=ScheduleSpec(
            intervals=[
                ScheduleIntervalSpec(every=timedelta(hours=1), offset=timedelta(minutes=30)),
            ],
        ),
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.SKIP,
        ),
    )

    if await a_schedule_exists(client, "count-all-playlists-schedule"):
        await a_update_schedule(client, "count-all-playlists-schedule", count_all_playlists_schedule)
    else:
        await a_create_schedule(
            client,
            "count-all-playlists-schedule",
            count_all_playlists_schedule,
            trigger_immediately=False,
        )
