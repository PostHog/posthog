"""Cron schedule for the weekly pending-review digest, registered on the weekly digest queue."""

from datetime import timedelta

from django.conf import settings

from temporalio import common
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleCalendarSpec,
    ScheduleRange,
    ScheduleSpec,
)

from posthog.cloud_utils import is_cloud
from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from .effectiveness.types import EffectivenessInput
from .effectiveness.workflows import EFFECTIVENESS_WORKFLOW_NAME
from .proposed_metrics.types import ProposedMetricsInput
from .proposed_metrics.workflows import (
    PROPOSED_METRICS_EXECUTION_TIMEOUT,
    PROPOSED_METRICS_EXPIRY_WORKFLOW_NAME,
    PROPOSED_METRICS_WORKFLOW_NAME,
)
from .usage_scan.types import UsageScheduleInput
from .usage_scan.workflows import SCHEDULE_WORKFLOW_NAME as USAGE_SCHEDULE_WORKFLOW_NAME
from .weekly_digest.types import DataCatalogWeeklyDigestInput
from .weekly_digest.workflows import WORKFLOW_NAME

SCHEDULE_ID = "data-catalog-weekly-digest-schedule"
USAGE_SCAN_SCHEDULE_ID = "data-catalog-usage-scan-schedule"
EFFECTIVENESS_SCHEDULE_ID = "data-catalog-effectiveness-schedule"
PROPOSED_METRICS_SCHEDULE_ID = "data-catalog-proposed-metrics-schedule"
PROPOSED_METRICS_EXPIRY_SCHEDULE_ID = "data-catalog-proposed-metrics-expiry-schedule"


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


async def create_data_catalog_proposed_metrics_schedule(client: Client) -> None:
    # The compute list is empty outside cloud and a local DEBUG install, so a run there would take no team. So this
    # schedule registers where the AI schedules in posthog/temporal/schedule.py register.
    if not (settings.DEBUG or is_cloud()):
        return
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            PROPOSED_METRICS_WORKFLOW_NAME,
            ProposedMetricsInput(),
            id=PROPOSED_METRICS_SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            # Bounds the loop over teams, so a wedged run ends before the next Sunday. Each team's step
            # has its own timeout.
            execution_timeout=PROPOSED_METRICS_EXECUTION_TIMEOUT,
        ),
        spec=ScheduleSpec(
            calendars=[
                ScheduleCalendarSpec(
                    # Two hours before the usage scan, which shares this queue on Sunday morning.
                    comment="Weekly at Sunday 4 AM UTC",
                    hour=[ScheduleRange(start=4, end=4)],
                    day_of_week=[ScheduleRange(start=0, end=0)],
                )
            ],
            time_zone_name="UTC",
        ),
    )

    if await a_schedule_exists(client, PROPOSED_METRICS_SCHEDULE_ID):
        # An operator pauses this schedule to stop the model calls of every team, so a deploy must keep the pause.
        await a_update_schedule(client, PROPOSED_METRICS_SCHEDULE_ID, schedule, keep_paused=True)
    else:
        await a_create_schedule(client, PROPOSED_METRICS_SCHEDULE_ID, schedule, trigger_immediately=False)


async def create_data_catalog_proposed_metrics_expiry_schedule(client: Client) -> None:
    if not (settings.DEBUG or is_cloud()):
        return
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            PROPOSED_METRICS_EXPIRY_WORKFLOW_NAME,
            id=PROPOSED_METRICS_EXPIRY_SCHEDULE_ID,
            task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
            retry_policy=common.RetryPolicy(maximum_attempts=1),
            execution_timeout=timedelta(hours=1),
        ),
        spec=ScheduleSpec(
            calendars=[ScheduleCalendarSpec(comment="Daily at 3 AM UTC", hour=[ScheduleRange(start=3, end=3)])],
            time_zone_name="UTC",
        ),
    )

    if await a_schedule_exists(client, PROPOSED_METRICS_EXPIRY_SCHEDULE_ID):
        await a_update_schedule(client, PROPOSED_METRICS_EXPIRY_SCHEDULE_ID, schedule)
    else:
        await a_create_schedule(client, PROPOSED_METRICS_EXPIRY_SCHEDULE_ID, schedule, trigger_immediately=False)
