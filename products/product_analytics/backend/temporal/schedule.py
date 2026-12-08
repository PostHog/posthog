from dataclasses import asdict
from datetime import timedelta

from django.conf import settings

from temporalio.client import Client, Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec

from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule

from products.product_analytics.backend.temporal.upgrade_queries_workflow import UpgradeQueriesWorkflowInputs


async def create_upgrade_queries_schedule(client: Client):
    """Create or update the schedule for the UpgradeQueriesWorkflow.

    This schedule runs every 6 hours.
    """
    upgrade_queries_schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            "upgrade-queries",
            asdict(UpgradeQueriesWorkflowInputs()),
            id="upgrade-queries-schedule",
            task_queue=settings.GENERAL_PURPOSE_TASK_QUEUE,
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=timedelta(hours=6), offset=timedelta(minutes=2))],
            jitter=timedelta(minutes=30),
        ),
    )

    if await a_schedule_exists(client, "upgrade-queries-schedule"):
        await a_update_schedule(client, "upgrade-queries-schedule", upgrade_queries_schedule)
    else:
        await a_create_schedule(client, "upgrade-queries-schedule", upgrade_queries_schedule, trigger_immediately=False)
