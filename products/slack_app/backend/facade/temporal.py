"""Temporal wiring: the worker registers ``TEMPORAL`` on ``settings.TASKS_TASK_QUEUE``.

Kept apart from ``facade/api.py`` so ``temporalio`` stays off the light data-surface import path.
"""

from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from products.slack_app.backend.temporal.registry import (
    ACTIVITIES as _ACTIVITIES,
    WORKFLOWS as _WORKFLOWS,
)
from products.slack_app.backend.temporal.schedule import create_slack_app_daily_focus_sweep_schedule
from products.slack_app.backend.temporal.sync_weak_member_links import (
    SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS,
    SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME,
    SyncWeakSlackMemberLinksInputs,
    SyncWeakSlackMemberLinksResult,
    a_start_weak_slack_member_sync,
    start_weak_slack_member_sync,
    weak_slack_member_sync_workflow_id,
)

__all__ = [
    "SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS",
    "SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME",
    "SyncWeakSlackMemberLinksInputs",
    "SyncWeakSlackMemberLinksResult",
    "TEMPORAL",
    "a_start_weak_slack_member_sync",
    "start_weak_slack_member_sync",
    "weak_slack_member_sync_workflow_id",
]

TEMPORAL = TemporalRegistration(
    queues=(
        # PostHog Desktop Slack workflows share this queue with ProcessTaskWorkflow,
        # which they hand off to once a repo is picked.
        QueueBinding(queue_setting="TASKS_TASK_QUEUE", workflows=tuple(_WORKFLOWS), activities=tuple(_ACTIVITIES)),
    ),
    schedules=(create_slack_app_daily_focus_sweep_schedule,),
)
