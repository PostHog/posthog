from typing import TYPE_CHECKING

from products.signals.backend.activity_summary.tick import (
    ActivitySummaryTickWorkflow,
    capture_activity_summary_tick_activity,
    plan_activity_summary_tick_activity,
    update_activity_summary_pair_activity,
)
from products.signals.backend.anomaly_scores.refresh import (
    AnomalyScoringDueListRefreshWorkflow,
    refresh_anomaly_scoring_due_list_activity,
)
from products.signals.backend.anomaly_scores.tick import (
    AnomalyScoringTickWorkflow,
    capture_anomaly_scoring_tick_activity,
    plan_anomaly_scoring_tick_activity,
    score_anomaly_insight_activity,
)
from products.signals.backend.github_readiness import check_report_github_readiness_activity
from products.signals.backend.personal_ranking.tick import (
    PersonalRankingTickWorkflow,
    build_personal_ranking_pair_activity,
    capture_personal_ranking_tick_activity,
    plan_personal_ranking_tick_activity,
)
from products.signals.backend.ranking.sweep import InboxRankingScoringWorkflow, score_inbox_reports_activity
from products.signals.backend.temporal.agentic.report import run_agentic_report_activity
from products.signals.backend.temporal.agentic.scout_coordinator import (
    SignalsScoutCoordinatorWorkflow,
    drain_pending_workflow_triggers_activity,
    fetch_enabled_signals_scout_runs_activity,
    run_due_signal_report_checks_activity,
    stamp_dispatched_signals_scout_runs_activity,
)
from products.signals.backend.temporal.agentic.scout_rubrics import (
    GenerateScoutRubricsWorkflow,
    fail_scout_rubrics_activity,
    generate_scout_rubrics_activity,
)
from products.signals.backend.temporal.agentic.scout_scheduler import (
    RunSignalsScoutWorkflow,
    cancel_failed_scout_trial_activity,
    check_signals_scout_config_runnable_activity,
    evaluate_signals_scout_precheck_activity,
    finalize_monitoring_scout_run_activity,
    resume_signals_scout_workflow_step,
    run_signals_scout_activity,
)
from products.signals.backend.temporal.agentic.scout_suggestions import (
    RunScoutSuggestionsWorkflow,
    ScoutSuggestionsCoordinatorWorkflow,
    plan_scout_suggestion_runs_activity,
    run_scout_suggestions_activity,
    stamp_requested_scout_suggestions_activity,
)
from products.signals.backend.temporal.agentic.scout_trial_comparison import (
    RunScoutTrialComparisonWorkflow,
    dispatch_scout_trial_comparison_activity,
    fail_scout_trial_comparison_activity,
    finish_scout_trial_comparison_activity,
    prepare_scout_trial_comparison_evaluation_activity,
)
from products.signals.backend.temporal.agentic.scout_trial_evaluation import (
    RunScoutTrialEvaluationWorkflow,
    RunScoutTrialJudgeWorkflow,
    finish_scout_trial_evaluation_activity,
    judge_scout_trial_run_activity,
    load_scout_trial_evaluation_activity,
    poll_scout_trial_judge_activity,
)
from products.signals.backend.temporal.agentic.select_repository import (
    github_optional_pilot_activity,
    select_repository_activity,
)
from products.signals.backend.temporal.backfill_error_tracking import (
    BackfillErrorTrackingWorkflow,
    emit_backfill_signal_activity,
    fetch_error_tracking_issues_activity,
)
from products.signals.backend.temporal.buffer import (
    BufferSignalsWorkflow,
    check_signals_quota_limited_activity,
    flush_signals_to_s3_activity,
    signal_with_start_grouping_v2_activity,
    submit_signal_to_buffer_activity,
)
from products.signals.backend.temporal.buffer_backlog import (
    can_replay_signal_backlog_activity,
    check_signal_backlog_activity,
    delete_signal_backlog_activity,
    enabled_backlog_signals_activity,
    store_signal_backlog_activity,
)
from products.signals.backend.temporal.custom_agent import CustomSignalAgentWorkflow, run_custom_signal_agent_activity
from products.signals.backend.temporal.deletion import SignalReportDeletionWorkflow
from products.signals.backend.temporal.drop_telemetry import capture_signal_dropped_activity
from products.signals.backend.temporal.emit_eval_signal import EmitEvalSignalWorkflow, emit_eval_signal_activity
from products.signals.backend.temporal.emitter import SignalEmitterWorkflow
from products.signals.backend.temporal.grouping import (
    TeamSignalGroupingWorkflow,
    assign_and_emit_signal_activity,
    complete_signal_grouping_activity,
    fetch_report_contexts_activity,
    generate_search_queries_activity,
    get_embedding_activity,
    match_signal_to_report_activity,
    verify_match_specificity_activity,
)
from products.signals.backend.temporal.grouping_record_cleanup import (
    SignalGroupingRecordCleanupWorkflow,
    delete_expired_grouping_records_activity,
)
from products.signals.backend.temporal.grouping_v2 import (
    TeamSignalGroupingV2Workflow,
    assigned_signal_ids_activity,
    check_signals_ai_consent_activity,
    discard_signal_batches_activity,
    read_signals_from_s3_activity,
)
from products.signals.backend.temporal.inbox_notification import (
    SignalReportInboxNotificationWorkflow,
    get_inbox_notification_state_activity,
    send_report_github_comments_activity,
    send_report_inbox_notifications_activity,
)
from products.signals.backend.temporal.monitor_pr import (
    MonitorPRWorkflow,
    fail_monitored_pr_activity,
    research_monitored_pr_activity,
)
from products.signals.backend.temporal.monitoring_assessment import (
    MonitoringAssessmentWorkflow,
    exhaust_monitoring_assessment_activity,
    poll_monitoring_assessment_activity,
)
from products.signals.backend.temporal.reingestion import (
    SignalReportReingestionWorkflow,
    TeamSignalReingestionWorkflow,
    delete_report_activity,
    delete_team_reports_activity,
    get_grouping_paused_state_activity,
    pause_grouping_until_activity,
    process_team_signals_batch_activity,
    reingest_signals_activity,
    restore_grouping_pause_activity,
    soft_delete_report_signals_activity,
)
from products.signals.backend.temporal.report_safety_judge import report_safety_judge_activity
from products.signals.backend.temporal.safety_filter import safety_filter_activity
from products.signals.backend.temporal.signal_queries import (
    fetch_signal_type_examples_activity,
    fetch_signals_for_report_activity,
    run_signal_semantic_search_activity,
    wait_for_signal_in_clickhouse_activity,
)
from products.signals.backend.temporal.spend import (
    UpdateSignalSpendWorkflow,
    confirm_signal_spend_activity,
    update_signal_spend_activity,
)
from products.signals.backend.temporal.spend_cleanup import SignalSpendCleanupWorkflow, delete_expired_spend_activity
from products.signals.backend.temporal.summary import (
    SignalReportSummaryWorkflow,
    check_report_quota_gate_activity,
    check_report_task_settlement_activity,
    dispatch_inbox_slack_notifications_activity,
    implementation_buffer_seconds_activity,
    mark_report_failed_activity,
    mark_report_in_progress_activity,
    mark_report_pending_input_activity,
    mark_report_ready_activity,
    maybe_autostart_implementation_activity,
    notify_research_startup_failure_activity,
    publish_report_completed_activity,
    publish_report_spend_activity,
    report_has_assigned_signals_activity,
    report_is_candidate_activity,
    report_spend_owner_activity,
    reset_report_to_potential_activity,
    revert_report_to_candidate_activity,
)

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    MonitorPRWorkflow,
    MonitoringAssessmentWorkflow,
    UpdateSignalSpendWorkflow,
    GenerateScoutRubricsWorkflow,
    BackfillErrorTrackingWorkflow,
    TeamSignalGroupingWorkflow,
    TeamSignalGroupingV2Workflow,
    SignalGroupingRecordCleanupWorkflow,
    SignalSpendCleanupWorkflow,
    BufferSignalsWorkflow,
    SignalEmitterWorkflow,
    SignalReportSummaryWorkflow,
    SignalReportReingestionWorkflow,
    TeamSignalReingestionWorkflow,
    SignalReportDeletionWorkflow,
    EmitEvalSignalWorkflow,
    CustomSignalAgentWorkflow,
    RunSignalsScoutWorkflow,
    RunScoutTrialEvaluationWorkflow,
    RunScoutTrialJudgeWorkflow,
    RunScoutTrialComparisonWorkflow,
    SignalsScoutCoordinatorWorkflow,
    RunScoutSuggestionsWorkflow,
    ScoutSuggestionsCoordinatorWorkflow,
    SignalReportInboxNotificationWorkflow,
]

ACTIVITIES: list[ActivityDefinition] = [
    research_monitored_pr_activity,
    fail_monitored_pr_activity,
    assigned_signal_ids_activity,
    delete_expired_grouping_records_activity,
    delete_expired_spend_activity,
    check_signals_ai_consent_activity,
    discard_signal_batches_activity,
    poll_monitoring_assessment_activity,
    exhaust_monitoring_assessment_activity,
    update_signal_spend_activity,
    confirm_signal_spend_activity,
    load_scout_trial_evaluation_activity,
    dispatch_scout_trial_comparison_activity,
    fail_scout_trial_comparison_activity,
    prepare_scout_trial_comparison_evaluation_activity,
    finish_scout_trial_comparison_activity,
    judge_scout_trial_run_activity,
    poll_scout_trial_judge_activity,
    finish_scout_trial_evaluation_activity,
    generate_scout_rubrics_activity,
    fail_scout_rubrics_activity,
    dispatch_inbox_slack_notifications_activity,
    get_inbox_notification_state_activity,
    send_report_github_comments_activity,
    send_report_inbox_notifications_activity,
    emit_backfill_signal_activity,
    fetch_error_tracking_issues_activity,
    fetch_enabled_signals_scout_runs_activity,
    stamp_dispatched_signals_scout_runs_activity,
    drain_pending_workflow_triggers_activity,
    run_due_signal_report_checks_activity,
    assign_and_emit_signal_activity,
    complete_signal_grouping_activity,
    capture_signal_dropped_activity,
    check_signals_quota_limited_activity,
    delete_report_activity,
    emit_eval_signal_activity,
    fetch_report_contexts_activity,
    flush_signals_to_s3_activity,
    can_replay_signal_backlog_activity,
    check_signal_backlog_activity,
    enabled_backlog_signals_activity,
    store_signal_backlog_activity,
    delete_signal_backlog_activity,
    signal_with_start_grouping_v2_activity,
    submit_signal_to_buffer_activity,
    fetch_signal_type_examples_activity,
    fetch_signals_for_report_activity,
    generate_search_queries_activity,
    get_embedding_activity,
    match_signal_to_report_activity,
    mark_report_failed_activity,
    notify_research_startup_failure_activity,
    read_signals_from_s3_activity,
    check_report_quota_gate_activity,
    check_report_task_settlement_activity,
    mark_report_in_progress_activity,
    mark_report_pending_input_activity,
    mark_report_ready_activity,
    maybe_autostart_implementation_activity,
    implementation_buffer_seconds_activity,
    report_is_candidate_activity,
    publish_report_completed_activity,
    publish_report_spend_activity,
    report_spend_owner_activity,
    report_has_assigned_signals_activity,
    revert_report_to_candidate_activity,
    delete_team_reports_activity,
    get_grouping_paused_state_activity,
    pause_grouping_until_activity,
    process_team_signals_batch_activity,
    reingest_signals_activity,
    reset_report_to_potential_activity,
    restore_grouping_pause_activity,
    run_agentic_report_activity,
    run_custom_signal_agent_activity,
    run_signal_semantic_search_activity,
    run_signals_scout_activity,
    finalize_monitoring_scout_run_activity,
    evaluate_signals_scout_precheck_activity,
    check_signals_scout_config_runnable_activity,
    cancel_failed_scout_trial_activity,
    plan_scout_suggestion_runs_activity,
    resume_signals_scout_workflow_step,
    run_scout_suggestions_activity,
    stamp_requested_scout_suggestions_activity,
    report_safety_judge_activity,
    safety_filter_activity,
    select_repository_activity,
    github_optional_pilot_activity,
    check_report_github_readiness_activity,
    soft_delete_report_signals_activity,
    verify_match_specificity_activity,
    wait_for_signal_in_clickhouse_activity,
]

# The temporal-worker-self-driving fleet runs these, not video-export.
SELF_DRIVING_WORKFLOWS = [
    InboxRankingScoringWorkflow,
    ActivitySummaryTickWorkflow,
    PersonalRankingTickWorkflow,
    AnomalyScoringTickWorkflow,
    AnomalyScoringDueListRefreshWorkflow,
]
SELF_DRIVING_ACTIVITIES: list[ActivityDefinition] = [
    score_inbox_reports_activity,
    plan_activity_summary_tick_activity,
    update_activity_summary_pair_activity,
    capture_activity_summary_tick_activity,
    plan_personal_ranking_tick_activity,
    build_personal_ranking_pair_activity,
    capture_personal_ranking_tick_activity,
    plan_anomaly_scoring_tick_activity,
    score_anomaly_insight_activity,
    capture_anomaly_scoring_tick_activity,
    refresh_anomaly_scoring_due_list_activity,
]
