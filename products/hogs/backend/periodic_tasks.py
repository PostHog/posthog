from typing import Any

from celery import Celery
from celery.schedules import crontab

from products.hogs.backend.tasks import schedule_delegated_task_recovery


def register_periodic_tasks(sender: Celery, **kwargs: Any) -> None:
    # Import the beat schedules after Django startup.
    from posthog.tasks.scheduled import add_periodic_task_with_expiry  # noqa: PLC0415

    add_periodic_task_with_expiry(
        sender, crontab(minute="*"), schedule_delegated_task_recovery.s(), name="recover-hogs-delegated-tasks"
    )
