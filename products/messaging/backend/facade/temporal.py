"""Temporal workflows and activities the provider import worker registers."""

from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from products.messaging.backend.temporal.registry import (
    ACTIVITIES as ACTIVITIES,
    WORKFLOWS as WORKFLOWS,
)

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(
            queue_setting="MESSAGING_IMPORT_TASK_QUEUE", workflows=tuple(WORKFLOWS), activities=tuple(ACTIVITIES)
        ),
    ),
)
