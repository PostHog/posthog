"""Temporal workflows, activities and schedule builders that core registers."""

from posthog.temporal.common.registration import QueueBinding, TemporalRegistration

from products.signals.backend.activity_summary.schedule import create_activity_summary_tick_schedule
from products.signals.backend.anomaly_scores.schedule import (
    create_anomaly_scoring_due_list_refresh_schedule,
    create_anomaly_scoring_tick_schedule,
)
from products.signals.backend.emission.conversations_schedule import create_conversations_signals_coordinator_schedule
from products.signals.backend.emission.temporal_settings import EMIT_SIGNALS_ACTIVITIES, EMIT_SIGNALS_WORKFLOWS
from products.signals.backend.personal_ranking.schedule import create_personal_inbox_ranking_tick_schedule
from products.signals.backend.ranking.schedule import create_inbox_ranking_scoring_schedule
from products.signals.backend.temporal import ACTIVITIES, SELF_DRIVING_ACTIVITIES, SELF_DRIVING_WORKFLOWS, WORKFLOWS
from products.signals.backend.temporal.agentic.schedule import (
    create_scout_suggestions_coordinator_schedule,
    create_signals_scout_coordinator_schedule,
)
from products.signals.backend.temporal.emit_eval_signal import (
    EmitEvalSignalInputs,
    EmitEvalSignalWorkflow,
    emit_eval_signal_activity,
)
from products.signals.backend.temporal.grouping_record_cleanup import create_signal_grouping_record_cleanup_schedule
from products.signals.backend.temporal.slack_member_sync import create_slack_member_sync_sweep_schedule
from products.signals.backend.temporal.spend_cleanup import create_signal_spend_cleanup_schedule

__all__ = [
    "ACTIVITIES",
    "EMIT_SIGNALS_ACTIVITIES",
    "EMIT_SIGNALS_WORKFLOWS",
    "SELF_DRIVING_ACTIVITIES",
    "SELF_DRIVING_WORKFLOWS",
    "WORKFLOWS",
    "EmitEvalSignalInputs",
    "EmitEvalSignalWorkflow",
    "create_activity_summary_tick_schedule",
    "create_anomaly_scoring_due_list_refresh_schedule",
    "create_anomaly_scoring_tick_schedule",
    "create_conversations_signals_coordinator_schedule",
    "create_inbox_ranking_scoring_schedule",
    "create_personal_inbox_ranking_tick_schedule",
    "create_scout_suggestions_coordinator_schedule",
    "create_signal_grouping_record_cleanup_schedule",
    "create_signal_spend_cleanup_schedule",
    "create_signals_scout_coordinator_schedule",
    "create_slack_member_sync_sweep_schedule",
    "emit_eval_signal_activity",
]

TEMPORAL = TemporalRegistration(
    queues=(
        QueueBinding(
            queue_setting="VIDEO_EXPORT_TASK_QUEUE",
            workflows=(*WORKFLOWS, *EMIT_SIGNALS_WORKFLOWS),
            activities=(*ACTIVITIES, *EMIT_SIGNALS_ACTIVITIES),
        ),
        QueueBinding(
            queue_setting="SELF_DRIVING_TASK_QUEUE",
            workflows=tuple(SELF_DRIVING_WORKFLOWS),
            activities=tuple(SELF_DRIVING_ACTIVITIES),
        ),
    ),
    schedules=(
        create_conversations_signals_coordinator_schedule,
        create_signals_scout_coordinator_schedule,
        create_signal_grouping_record_cleanup_schedule,
        create_signal_spend_cleanup_schedule,
        create_inbox_ranking_scoring_schedule,
        create_activity_summary_tick_schedule,
        create_personal_inbox_ranking_tick_schedule,
        create_anomaly_scoring_tick_schedule,
        create_anomaly_scoring_due_list_refresh_schedule,
        create_scout_suggestions_coordinator_schedule,
        create_slack_member_sync_sweep_schedule,
    ),
)
