"""The workflows and activities the replay vision worker registers, read by the Temporal facade."""

from typing import TYPE_CHECKING

from django.conf import settings

from products.replay_vision.backend.temporal.activities.advance_scanner_watermark import (
    advance_scanner_watermark_activity,
)
from products.replay_vision.backend.temporal.activities.backfill import (
    advance_backfill_cursor_activity,
    delete_backfill_schedule_activity,
    find_backfill_candidates_activity,
    pause_backfill_schedule_activity,
    prepare_backfill_tick_activity,
    reap_backfill_schedules_activity,
)
from products.replay_vision.backend.temporal.activities.benchmark import (
    load_benchmark_cases_activity,
    prepare_benchmark_case_activity,
    record_benchmark_case_activity,
    snapshot_benchmark_labels_activity,
    write_benchmark_manifest_activity,
)
from products.replay_vision.backend.temporal.activities.bump_stuck_counter import (
    bump_stuck_counter_activity,
    legacy_bump_stuck_counter_activity,
)
from products.replay_vision.backend.temporal.activities.call_scanner_provider.provider_activity import (
    call_scanner_provider_activity,
)
from products.replay_vision.backend.temporal.activities.cleanup_gemini_file import cleanup_gemini_file_activity
from products.replay_vision.backend.temporal.activities.complete_observation_requests import (
    complete_observation_requests_activity,
)
from products.replay_vision.backend.temporal.activities.create_observation import create_observation_activity
from products.replay_vision.backend.temporal.activities.list_stale_scanner_estimates import (
    list_stale_scanner_estimates_activity,
)
from products.replay_vision.backend.temporal.activities.meter_scanner_reads import meter_scanner_read_bytes_activity
from products.replay_vision.backend.temporal.activities.observation_media import (
    finalize_observation_media_activity,
    prepare_observation_media_activity,
)
from products.replay_vision.backend.temporal.activities.observation_state import (
    mark_observation_failed_activity,
    mark_observation_ineligible_activity,
)
from products.replay_vision.backend.temporal.activities.observation_steps import (
    finalize_observation_activity,
    prepare_observation_activity,
)
from products.replay_vision.backend.temporal.activities.reap_childless_inline_scanners import (
    reap_childless_inline_scanners_activity,
)
from products.replay_vision.backend.temporal.activities.reap_orphaned_observations import (
    reap_orphaned_observations_activity,
)
from products.replay_vision.backend.temporal.activities.rebuild_highlight_feeds import rebuild_highlight_feeds_activity
from products.replay_vision.backend.temporal.activities.reconciler_activities import (
    delete_scanner_schedule_activity,
    list_enabled_scanners_activity,
    list_scanner_schedules_activity,
    plan_scanner_schedule_ops_activity,
    upsert_scanner_schedule_activity,
)
from products.replay_vision.backend.temporal.activities.refresh_learned_rules import (
    list_due_learned_rules_teams_activity,
    refresh_team_learned_rules_activity,
)
from products.replay_vision.backend.temporal.activities.refresh_scanner_estimate import (
    refresh_scanner_estimate_activity,
)
from products.replay_vision.backend.temporal.activities.start_launched_scanners import start_launched_scanners_activity
from products.replay_vision.backend.temporal.activities.sweep_scanner_tick import sweep_scanner_tick_activity
from products.replay_vision.backend.temporal.activities.upload_video_to_gemini import upload_video_to_gemini_activity
from products.replay_vision.backend.temporal.backfill_workflow import BackfillScannerWorkflow
from products.replay_vision.backend.temporal.benchmark_workflow import BuildBenchmarkWorkflow
from products.replay_vision.backend.temporal.estimates import RefreshScannerEstimatesWorkflow
from products.replay_vision.backend.temporal.gemini_cleanup_sweep import (
    ReplayVisionGeminiCleanupSweepWorkflow,
    sweep_gemini_files_activity,
)
from products.replay_vision.backend.temporal.highlight_rebuild import RebuildHighlightFeedsWorkflow
from products.replay_vision.backend.temporal.learned_rules import RefreshLearnedRulesWorkflow
from products.replay_vision.backend.temporal.media_workflow import ObservationMediaWorkflow
from products.replay_vision.backend.temporal.read_meter import MeterScannerReadsWorkflow
from products.replay_vision.backend.temporal.reconciler import ReconcileScannerSchedulesWorkflow
from products.replay_vision.backend.temporal.sweep_workflow import SweepScannerWorkflow
from products.replay_vision.backend.temporal.vision_alerts import (
    VisionAlertCheckWorkflow,
    cleanup_vision_alert_history_activity,
    discover_due_vision_alerts_activity,
    drain_vision_alert_matches_activity,
    evaluate_vision_alert_batch_activity,
)
from products.replay_vision.backend.temporal.workflow import ApplyScannerWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [
    ApplyScannerWorkflow,
    BackfillScannerWorkflow,
    BuildBenchmarkWorkflow,
    MeterScannerReadsWorkflow,
    ObservationMediaWorkflow,
    ReconcileScannerSchedulesWorkflow,
    RefreshScannerEstimatesWorkflow,
    RefreshLearnedRulesWorkflow,
    RebuildHighlightFeedsWorkflow,
    ReplayVisionGeminiCleanupSweepWorkflow,
    SweepScannerWorkflow,
    VisionAlertCheckWorkflow,
]
ACTIVITIES: list[ActivityDefinition] = [
    # ApplyScannerWorkflow bumps the rasterizer's stuck counter on this queue when a render times out.
    bump_stuck_counter_activity,
    # On a shared queue (DEBUG, single-queue mode) session_replay already serves this name for old histories.
    *(
        [legacy_bump_stuck_counter_activity]
        if settings.REPLAY_VISION_TASK_QUEUE != settings.SESSION_REPLAY_TASK_QUEUE
        else []
    ),
    discover_due_vision_alerts_activity,
    evaluate_vision_alert_batch_activity,
    drain_vision_alert_matches_activity,
    cleanup_vision_alert_history_activity,
    create_observation_activity,
    mark_observation_failed_activity,
    mark_observation_ineligible_activity,
    upload_video_to_gemini_activity,
    call_scanner_provider_activity,
    cleanup_gemini_file_activity,
    prepare_observation_media_activity,
    finalize_observation_media_activity,
    sweep_scanner_tick_activity,
    finalize_observation_activity,
    prepare_observation_activity,
    advance_scanner_watermark_activity,
    prepare_backfill_tick_activity,
    find_backfill_candidates_activity,
    advance_backfill_cursor_activity,
    pause_backfill_schedule_activity,
    delete_backfill_schedule_activity,
    reap_backfill_schedules_activity,
    list_enabled_scanners_activity,
    list_scanner_schedules_activity,
    plan_scanner_schedule_ops_activity,
    upsert_scanner_schedule_activity,
    delete_scanner_schedule_activity,
    list_stale_scanner_estimates_activity,
    refresh_scanner_estimate_activity,
    meter_scanner_read_bytes_activity,
    reap_childless_inline_scanners_activity,
    reap_orphaned_observations_activity,
    start_launched_scanners_activity,
    complete_observation_requests_activity,
    sweep_gemini_files_activity,
    list_due_learned_rules_teams_activity,
    refresh_team_learned_rules_activity,
    rebuild_highlight_feeds_activity,
    snapshot_benchmark_labels_activity,
    load_benchmark_cases_activity,
    prepare_benchmark_case_activity,
    record_benchmark_case_activity,
    write_benchmark_manifest_activity,
]
