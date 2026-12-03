"""Cron schedules for the data catalog workflows, registered on the weekly digest queue."""

from datetime import timedelta

from django.conf import settings

from temporalio import common
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleCalendarSpec,
    ScheduleIntervalSpec,
    ScheduleRange,
    ScheduleSpec,
)

from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from .effectiveness.types import EffectivenessInput
from .effectiveness.workflows import EFFECTIVENESS_WORKFLOW_NAME
from .join_probe.workflows import JOIN_PROBE_WORKFLOW_NAME
from .usage_scan.types import UsageScheduleInput
from .usage_scan.workflows import SCHEDULE_WORKFLOW_NAME as USAGE_SCHEDULE_WORKFLOW_NAME
from .weekly_digest.types import DataCatalogWeeklyDigestInput
from .weekly_digest.workflows import WORKFLOW_NAME

SCHEDULE_ID = "data-catalog-weekly-digest-schedule"
USAGE_SCAN_SCHEDULE_ID = "data-catalog-usage-scan-schedule"
EFFECTIVENESS_SCHEDULE_ID = "data-catalog-effectiveness-schedule"
JOIN_PROBE_SCHEDULE_ID = "data-catalog-join-probe-schedule"


async def create_data_catalog_weekly_digest_schedule(client: Client) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            WORKFLOW_NAME,
            # dry_run defaults to True as a manual-run fail-safe; the schedule is the one
            # caller that must send for real.
            DataCatalogWeeklyDigestInput(dry_run=False),
            id=SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            # Overlap defaults to SKIP, so a run that never closes drops every later Tuesday and
            # the digest stops for good. Nothing inside the workflow caps total duration: the page
            # loop is unbounded and the activities set only start_to_close. A day is far above any
            # expected run and far below the week, so a wedged run dies before the next one is due.
            execution_timeout=timedelta(hours=24),
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    comment="Weekly at Tuesday 9 AM UTC",
                    hour=[ScheduleRange(start=9, end=9)],
                    day_of_week=[ScheduleRange(start=2, end=2)],
                )
            ],
            time_zone_name="UTC",
        ),
    )

    if await a_schedule_exists(client, SCHEDULE_ID):
        await a_update_schedule(client, SCHEDULE_ID, schedule)
    else:
        await a_create_schedule(client, SCHEDULE_ID, schedule, trigger_immediately=False)


async def create_data_catalog_usage_scan_schedule(client: Client) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            USAGE_SCHEDULE_WORKFLOW_NAME,
            UsageScheduleInput(),
            id=USAGE_SCAN_SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            # Bounds the loop over teams, so a wedged run ends before the next Sunday. Each team's
            # scan has its own timeout.
            execution_timeout=timedelta(days=6),
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    # The PostHog-wide weekly digest shares this queue on Monday morning.
                    comment="Weekly at Sunday 6 AM UTC",
                    hour=[ScheduleRange(start=6, end=6)],
                    day_of_week=[ScheduleRange(start=0, end=0)],
                )
            ],
            time_zone_name="UTC",
        ),
    )

    if await a_schedule_exists(client, USAGE_SCAN_SCHEDULE_ID):
        await a_update_schedule(client, USAGE_SCAN_SCHEDULE_ID, schedule)
    else:
        await a_create_schedule(client, USAGE_SCAN_SCHEDULE_ID, schedule, trigger_immediately=False)


async def create_data_catalog_effectiveness_schedule(client: Client) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            EFFECTIVENESS_WORKFLOW_NAME,
            EffectivenessInput(),
            id=EFFECTIVENESS_SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            # Each team's step has its own timeout. This bounds the loop over teams, so a wedged run
            # ends long before the next Monday.
            execution_timeout=timedelta(hours=24),
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    comment="Weekly at Monday 7 AM UTC",
                    hour=[ScheduleRange(start=7, end=7)],
                    day_of_week=[ScheduleRange(start=1, end=1)],
                )
            ],
            time_zone_name="UTC",
        ),
    )

    if await a_schedule_exists(client, EFFECTIVENESS_SCHEDULE_ID):
        await a_update_schedule(client, EFFECTIVENESS_SCHEDULE_ID, schedule)
    else:
        await a_create_schedule(client, EFFECTIVENESS_SCHEDULE_ID, schedule, trigger_immediately=False)


async def create_data_catalog_join_probe_schedule(client: Client) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            JOIN_PROBE_WORKFLOW_NAME,
            id=JOIN_PROBE_SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            # Overlap defaults to SKIP, so a wedged run would hold back every later sweep.
            execution_timeout=timedelta(hours=12),
        ),
        spec=ScheduleSpec(
            # Hourly, off the full hour when the other catalog schedules start.
            intervals=[ScheduleIntervalSpec(every=timedelta(hours=1), offset=timedelta(minutes=35))],
        ),
    )

    if await a_schedule_exists(client, JOIN_PROBE_SCHEDULE_ID):
        await a_update_schedule(client, JOIN_PROBE_SCHEDULE_ID, schedule)
    else:
        await a_create_schedule(client, JOIN_PROBE_SCHEDULE_ID, schedule, trigger_immediately=False)
