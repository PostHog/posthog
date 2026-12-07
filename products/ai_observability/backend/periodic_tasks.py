from celery import Celery
from celery.schedules import crontab

from posthog.tasks.scheduled import add_periodic_task_with_expiry

from .tasks.pattern_focus_retention import schedule_pattern_focus_retention


def register_periodic_tasks(sender: Celery) -> None:
    add_periodic_task_with_expiry(
        sender, crontab(hour=3, minute=17), schedule_pattern_focus_retention.s(), name="expire pattern focus snapshots"
    )
