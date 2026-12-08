"""Facade re-exports for Temporal wiring.

The worker bootstrap (`start_temporal_worker`) registers catalog workflows and activities through
these re-exports rather than importing ``backend.temporal`` directly.
"""

from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from ..temporal import (
    ACTIVITIES as ACTIVITIES,
    WORKFLOWS as WORKFLOWS,
)
from ..temporal.contracts import RunCheckSuiteInputs as RunCheckSuiteInputs
from ..temporal.schedule import (
    create_cleanup_data_quality_check_runs_schedule as create_cleanup_data_quality_check_runs_schedule,
    create_reconcile_metric_schedules_schedule as create_reconcile_metric_schedules_schedule,
)
from ..temporal.workflows.alert_evaluate import (
    ALERT_EVALUATION_ACTIVITIES as ALERT_EVALUATION_ACTIVITIES,
    ALERT_EVALUATION_WORKFLOWS as ALERT_EVALUATION_WORKFLOWS,
)
from .contracts import CHECK_SUITE_WORKFLOW_NAME as CHECK_SUITE_WORKFLOW_NAME

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(
            queue_setting="DATA_MODELING_TASK_QUEUE", workflows=tuple(WORKFLOWS), activities=tuple(ACTIVITIES)
        ),
        QueueBinding(
            queue_setting="ALERTS_PLATFORM_EVALUATION_TASK_QUEUE",
            workflows=tuple(ALERT_EVALUATION_WORKFLOWS),
            activities=tuple(ALERT_EVALUATION_ACTIVITIES),
        ),
    ),
    schedules=(create_cleanup_data_quality_check_runs_schedule, create_reconcile_metric_schedules_schedule),
)
