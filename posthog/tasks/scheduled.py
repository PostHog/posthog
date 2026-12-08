import zlib
from typing import Any

from django.conf import settings

from celery import Celery
from celery.canvas import Signature
from celery.schedules import crontab

from posthog.caching.warming import schedule_warming_for_teams_task
from posthog.clickhouse.client.execute_async import QueryStatusManager
from posthog.cloud_utils import is_hobby
from posthog.integrations.mirror.reconcile import reconcile_enrolled_integration_kinds
from posthog.models.async_deletion.celery_fallback import celery_sweeps_enabled
from posthog.tasks.ai_observability_usage_report import send_ai_observability_usage_reports
from posthog.tasks.auth_token_cache_verification import verify_and_fix_auth_token_cache_task
from posthog.tasks.calculate_cohort import (
    dispatch_static_cohort_reconciliations,
    finalize_cohort_backfill_runs,
    publish_cohort_backfill_run_gauges,
)
from posthog.tasks.email import EXTERNAL_DATA_DIGEST_DAY_BOUNDARY_HOUR_UTC, send_hog_functions_daily_digest
from posthog.tasks.gateway_credential import drain_gateway_credential_last_used_task, refresh_gateway_credentials
from posthog.tasks.hypercache_verification import (
    verify_and_fix_flag_definitions_cache_task,
    verify_and_fix_flags_cache_task,
    verify_and_fix_team_metadata_cache_task,
)
from posthog.tasks.integrations import expire_unverified_email_senders, refresh_integrations
from posthog.tasks.js_snippet_versioning import sync_js_snippet_manifest
from posthog.tasks.proxy import reconcile_managed_proxies
from posthog.tasks.quota_migration import schedule_quota_redis_comparison
from posthog.tasks.remote_config import (
    cleanup_stale_remote_config_expiry_tracking_task,
    refresh_expiring_remote_config_cache_entries,
    sync_all_remote_configs,
)
from posthog.tasks.surveys import sync_all_surveys_cache
from posthog.tasks.tasks import (
    calculate_cohort,
    calculate_decide_usage,
    capture_task_run_state_metrics,
    capture_task_status_shadow_metrics,
    clean_stale_partials,
    clear_clickhouse_deleted_person,
    clear_expired_sessions,
    clickhouse_clear_removed_data,
    clickhouse_errors_count,
    clickhouse_materialize_columns,
    clickhouse_mutation_count,
    clickhouse_part_count,
    clickhouse_row_count,
    delete_expired_delegation_invites,
    delete_expired_exported_assets,
    delete_scheduled_event_definitions,
    fail_stuck_video_exports,
    find_flags_with_enriched_analytics,
    ingestion_lag,
    kill_stale_queued_task_runs,
    pg_plugin_server_query_timing,
    pg_table_cache_hit_rate,
    process_scheduled_changes,
    redis_celery_queue_depth,
    redis_heartbeat,
    redispatch_orphaned_queued_task_runs,
    refresh_activity_log_fields_cache,
    report_upcoming_events_deletions,
    send_delayed_org_usage_reports,
    send_org_usage_reports,
    start_poll_query_performance,
    stop_surveys_reached_target,
    sync_all_organization_available_product_features,
    sync_feature_flag_last_called,
    update_event_partitions,
    update_survey_adaptive_sampling,
    update_survey_iteration,
)
from posthog.tasks.team_event_volume import update_team_event_volumes
from posthog.tasks.team_llm_gateway_policy import refresh_expiring_llm_gateway_policy_cache_entries
from posthog.tasks.team_llm_gateway_quota import reconcile_llm_gateway_quota_projection
from posthog.tasks.team_metadata import cleanup_stale_expiry_tracking_task, refresh_expiring_team_metadata_cache_entries
from posthog.tasks.uploaded_media import sweep_abandoned_media_uploads_task
from posthog.tasks.wizard_blocklist import revoke_blocklisted_gateway_credentials
from posthog.utils import get_crontab, get_instance_region

from products.account_audits.backend.facade.tasks import reconcile_account_audits
from products.aeo.backend.facade.tasks import (
    run_aeo_citation_checks_task,
    score_aeo_sentiment_backlog_task,
    start_pending_aeo_passes_task,
)
from products.ai_gateway.backend.facade.tasks import sweep_ineligible_dev_token_owners
from products.ai_observability.backend.facade.tasks import expire_datasets, expire_offline_evaluation_payloads
from products.ai_training.backend.facade.api import privacy_enabled
from products.ai_training.backend.facade.tasks import process_ai_training_privacy_requests
from products.approvals.backend.tasks import (
    expire_old_change_requests,
    sync_experiment_approval_policies,
    validate_pending_change_requests,
)
from products.canvas.backend.facade.tasks import cleanup_canvas_builds, sweep_canvas_builds
from products.conversations.backend.tasks.email import cleanup_mailgun_domains, flush_pending_email_replies
from products.conversations.backend.tasks.maintenance import (
    purge_deleted_tickets,
    sweep_abandoned_widget_uploads_task,
    wake_snoozed_tickets,
)
from products.conversations.backend.tasks.slack import sweep_delivery_parts, sweep_inbound_events
from products.conversations.backend.tasks.teams import poll_teams_shared_channels
from products.customer_analytics.backend.facade.tasks import schedule_task_digests
from products.data_modeling.backend.facade.tasks import (
    cleanup_deleted_saved_query_nodes,
    cleanup_expired_test_saved_queries,
    send_matview_failure_digest,
)
from products.data_warehouse.backend.facade.tasks import (
    reconcile_all_managed_warehouse_tables_task,
    send_external_data_failure_digest_catchup,
)
from products.endpoints.backend.facade.tasks import deactivate_stale_materializations
from products.engineering_analytics.backend.facade.tasks import TEST_CENSUS_CRONTAB, emit_test_ownership_census
from products.feature_flags.backend.tasks import (
    cleanup_stale_flag_definitions_expiry_tracking_task,
    cleanup_stale_flags_expiry_tracking_task,
    compute_feature_flag_metrics,
    drain_flag_definitions_rebuild_requests,
    feature_flags_local_eval_canary_task,
    maintain_flag_definitions_v2_cache_entries,
    refresh_expiring_flag_definitions_cache_entries,
    refresh_expiring_flags_cache_entries,
    repair_missing_flag_definitions_v2_cache_entries,
    report_django_local_evaluation_usage_task,
    sync_cross_region_flags_task,
)
from products.legal_documents.backend.facade.tasks import reconcile_pending_legal_documents
from products.logs.backend.facade.tasks import logs_alert_events_cleanup_task
from products.managed_warehouse.backend.facade.tasks import (
    check_managed_warehouse_budgets,
    push_all_warehouse_member_teams,
)
from products.messaging.backend.facade.tasks import close_stale_provider_import_runs
from products.metrics.backend.facade.tasks import schedule_metrics_precompute_fills
from products.notebooks.backend.facade.tasks import cleanup_widget_snapshots
from products.product_analytics.backend.facade.tasks import expire_agent_insight_reads
from products.pulse.backend.tasks import mark_stale_pulse_briefs_failed
from products.reminders.backend.tasks import process_due_reminders
from products.signals.backend.facade.tasks import (
    enqueue_signals_rated_usage,
    expire_dangling_report_pointers_task,
    pause_inactive_signal_scouts,
    prune_expired_scratchpad_entries_task,
    reconcile_report_inbox_state_cache,
    recover_incomplete_spend,
    refresh_signal_repository_activity,
    refresh_signal_scout_background_bands,
    sweep_first_report_notifications,
    sweep_implementation_dispatches,
    sweep_inactive_reports,
    sweep_monitoring_research_requests,
    sweep_monitoring_tracker_issues,
    sweep_signal_scout_fleet,
    sweep_stuck_research_reports,
    sync_pending_signals_refund_credits,
    warm_signal_project_profiles,
)
from products.skills.backend.tasks import sync_community_skills
from products.stamphog.backend.facade.tasks import DAILY_DIGEST_CRONTAB, send_daily_digests
from products.streamlit_apps.backend.facade.api import (
    auto_restart_crashed_streamlit_sandboxes,
    cleanup_deleted_streamlit_app_zips,
    cleanup_expired_streamlit_oauth_tokens,
    prune_old_streamlit_app_versions,
    stop_idle_streamlit_sandboxes,
)
from products.surveys.backend.facade.tasks import sweep_expired_desktop_feedback_media_task
from products.tasks.backend.facade.tasks import (
    bake_dev_stack_image_task,
    refresh_dev_stack_image_task,
    refresh_stale_sandbox_custom_images_task,
    settle_overdue_sandbox_compute_task,
    sweep_inactive_tasks_task,
    sweep_queued_gateway_usage,
)
from products.ui_customization.backend.facade.tasks import delete_orphaned_fragments
from products.visual_review.backend.facade.tasks import (
    reconcile_visual_review_baseline_ledgers,
    send_visual_review_debt_digests,
    sweep_visual_review_artifacts,
    sweep_visual_review_runs,
)
from products.warehouse_sources.backend.facade.tasks import (
    sweep_stalled_schema_schedules,
    sweep_stopped_schema_syncs,
    sweep_unfinished_first_syncs,
)
from products.web_analytics.backend.tasks.heatmap_screenshot import (
    reap_stale_prewarm_heatmaps,
    report_stuck_heatmap_screenshots,
)
from products.wizard.backend.facade.tasks import reconcile_wizard_runs
from products.workflows.backend.facade.tasks import (
    autoship_workflow_ab_tests_task,
    capture_workflow_first_real_sends,
    check_ses_sender_health,
    notify_unusable_workflow_email_senders,
    poll_ses_account_enforcement,
    poll_ses_reputation_findings,
    recheck_pending_email_senders,
    recompute_workflows_email_sending_tiers,
    reconcile_ses_tenant_states,
    send_messaging_failure_digests,
    sweep_failing_workflow_runs,
    sweep_workflow_email_deliverability,
    sync_sandbox_sender_tenant_state,
)

TWENTY_FOUR_HOURS = 24 * 60 * 60


def estimate_crontab_interval_seconds(schedule: crontab) -> int:
    """
    Estimate interval between crontab executions from the expanded time sets.

    Works by analyzing the crontab's minute/hour/day sets to find the smallest
    gap between consecutive executions. Handles wrap-around (e.g., minute 50 to 0).
    """
    minutes = sorted(schedule.minute)
    hours = sorted(schedule.hour)
    days_of_week = sorted(schedule.day_of_week)
    days_of_month = sorted(schedule.day_of_month)

    all_hours = len(hours) == 24
    all_days = len(days_of_week) == 7 and len(days_of_month) == 31

    if all_hours and all_days:
        # Interval is based on minutes
        if len(minutes) == 60:
            return 60  # every minute
        elif len(minutes) > 1:
            # Find smallest gap between consecutive minutes (including wrap-around)
            gaps = [minutes[i + 1] - minutes[i] for i in range(len(minutes) - 1)]
            gaps.append(60 - minutes[-1] + minutes[0])
            return min(gaps) * 60
        else:
            return 3600  # single minute = hourly

    if all_days:
        # Check hour-based intervals
        if len(hours) > 1:
            gaps = [hours[i + 1] - hours[i] for i in range(len(hours) - 1)]
            gaps.append(24 - hours[-1] + hours[0])
            return min(gaps) * 3600
        else:
            return 86400  # daily

    # Weekly or more complex - default to daily for safety
    return 86400


def instance_spread_minute(key: str, window_minutes: int) -> str:
    """Pick a minute inside the window that holds still for this installation.

    Beat rebuilds its schedule every time a beat process starts, and the new
    schedule has no record of what already ran. A minute that comes from a random
    draw therefore changes on every restart: a restart inside the scheduled hour
    runs the task a second time that day, and a restart that draws an earlier
    minute skips the day. This is why no periodic schedule in this file draws its
    time at random, and why the beat-schedule-must-not-be-random semgrep rule
    blocks it.

    Use this helper only where separate installations must not share a minute,
    such as a task that calls an endpoint PostHog hosts. A minute derived from
    SITE_URL holds still across restarts and still differs between
    installations. Installations that leave SITE_URL at its default share a
    minute with each other. SECRET_KEY would serve as well but is deliberately
    not used: `.agents/security.md` keeps new code off it, and this value ends
    up observable in the schedule.

    Every other task takes a fixed minute written at the call site, because a
    reader can then tell when it runs. Pick an odd minute that is not a multiple
    of 5 and that no other task in the same hour holds, which keeps it off both
    the */2 and */5 entries and off its neighbours.
    """
    return str(zlib.crc32(f"{settings.SITE_URL}:{key}".encode()) % window_minutes)


def add_periodic_task_with_expiry(
    sender: Celery,
    schedule: crontab,
    task_signature: Signature,
    name: str,
    expires_seconds: float | None = None,
) -> None:
    """
    Schedule a periodic task with expiry to prevent duplicate processing when workers fall behind.

    Expiry defaults to 1.5x the estimated interval from the crontab schedule, but can be overridden.

    ⚠️  WARNING: DO NOT USE sender.add_periodic_task() DIRECTLY FOR INTERVALS >= 60 SECONDS  ⚠️

    Celery beat resets interval countdowns on every restart. With beat pods restarting every
    5-10 minutes, any interval-based schedule longer than that will NEVER run. Always use this
    helper with a crontab schedule instead. Sub-minute intervals are okay since they run more
    frequently than beat restarts.
    """
    if expires_seconds is None:
        expires_seconds = estimate_crontab_interval_seconds(schedule) * 1.5
    sender.add_periodic_task(
        schedule,
        task_signature,
        name=name,
        expires=expires_seconds,
    )


def setup_periodic_tasks(sender: Celery, **kwargs: Any) -> None:
    if settings.QUOTA_LIMITING_REDIS_URL:
        add_periodic_task_with_expiry(
            sender,
            crontab(minute="*/10"),
            schedule_quota_redis_comparison.s(),
            name="compare-quota-redis",
            expires_seconds=300,
        )
    add_periodic_task_with_expiry(
        sender, crontab(minute="11"), delete_orphaned_fragments.s(), name="delete-orphaned-ui-customization"
    )
    add_periodic_task_with_expiry(sender, crontab(minute="37"), expire_datasets.s(), name="expire unused datasets")
    add_periodic_task_with_expiry(
        sender, crontab(minute="41"), close_stale_provider_import_runs.s(), name="close stale provider import runs"
    )
    # Precomputed metrics for dashboard tiles: fill forward, backfill a day, drop what is past retention.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        schedule_metrics_precompute_fills.s(),
        name="fill metrics precomputed metrics",
        expires_seconds=5 * 60,
    )
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="23"),
        expire_offline_evaluation_payloads.s(),
        name="expire offline evaluation payloads",
    )
    add_periodic_task_with_expiry(
        sender, crontab(minute="*"), reconcile_account_audits.s(), name="reconcile-account-audits"
    )
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/15"),
        sweep_ineligible_dev_token_owners.s(),
        name="ai-gateway-revoke-ineligible-dev-tokens",
    )
    if privacy_enabled():
        sender.add_periodic_task(30.0, process_ai_training_privacy_requests.s(), name="process-ai-training-privacy")

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        reconcile_wizard_runs.s(),
        name="reconcile wizard runs",
    )

    # The preflight page reports Celery offline when this heartbeat is more than 300 seconds old.
    # Hobby has no monitoring that needs a fresher value, so it writes the heartbeat less often.
    sender.add_periodic_task(60 if is_hobby() else 10, redis_heartbeat.s(), name="10 sec heartbeat")

    # Just after the hour. The task then starts each team at its own point in the next ten minutes.
    sender.add_periodic_task(
        crontab(hour="*", minute="2"),
        schedule_warming_for_teams_task.s(),
        name="schedule warming for largest teams",
    )

    # Team metadata cache sync - hourly
    sender.add_periodic_task(
        crontab(hour="*", minute="13"),
        refresh_expiring_team_metadata_cache_entries.s(),
        name="team metadata cache sync",
    )

    # Team metadata expiry tracking cleanup - daily at 3 AM
    sender.add_periodic_task(
        crontab(hour="3", minute="0"),
        cleanup_stale_expiry_tracking_task.s(),
        name="team metadata expiry tracking cleanup",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="4", minute="0"),
        update_team_event_volumes.s(),
        name="team event volume update",
        expires_seconds=12 * 3600,
    )

    # Workflow email trust tiers - daily at 7:15 AM UTC, after the tenant reconciliation above.
    # Promotion is intentionally slow (a team must hold a tier for days), so a daily pass is enough.
    # Demotions do not wait for it: the staff suspension action recomputes the team directly.
    sender.add_periodic_task(
        crontab(hour="7", minute="15"),
        recompute_workflows_email_sending_tiers.s(),
        name="workflows email sending tier recomputation",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="7", minute="45"),
        capture_workflow_first_real_sends.s(),
        name="workflows first real send capture",
    )

    # Stale QUEUED task run cleanup - hourly
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="19"),
        kill_stale_queued_task_runs.s(),
        name="kill stale queued task runs",
    )

    # Re-dispatch orphaned QUEUED task runs whose on_commit dispatch was lost - every 2 minutes
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        redispatch_orphaned_queued_task_runs.s(),
        name="redispatch orphaned queued task runs",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        sweep_implementation_dispatches.s(),
        name="recover pending signals implementation starts",
        expires_seconds=5 * 60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        sweep_monitoring_tracker_issues.s(),
        name="complete verified signals tracker issues",
        expires_seconds=60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        sweep_monitoring_research_requests.s(),
        name="emit signals monitoring research requests",
        expires_seconds=60,
    )

    # Return reports whose research run timed out or was terminated to CANDIDATE - every 15 minutes
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/15"),
        sweep_stuck_research_reports.s(),
        name="recover signals reports stuck in research",
        expires_seconds=15 * 60,
    )

    # Close signals inbox reports with no activity for two weeks, and their pull requests - hourly at minute 35
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="35"),
        sweep_inactive_reports.s(),
        name="close inactive signals reports",
        expires_seconds=60 * 60,
    )

    # Recompute the activity bands the background scout lane samples from - daily at 5:50 AM
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="5", minute="50"),
        refresh_signal_scout_background_bands.s(),
        name="refresh signals scout background bands",
    )

    # Correct signals cached implementation PR flags that drifted - daily at 4:40 AM
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="4", minute="40"),
        reconcile_report_inbox_state_cache.s(),
        name="reconcile signals report inbox state",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        recover_incomplete_spend.s(),
        name="recover signals spend",
        expires_seconds=10 * 60,
    )

    # Sync canonical signals scout fleet changes to projects nobody visits - every 10 minutes
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        sweep_signal_scout_fleet.s(),
        name="sweep signals scout fleet",
        expires_seconds=10 * 60,
    )

    # Build signals project profiles for active teams after a profile schema bump - every 10 minutes
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        warm_signal_project_profiles.s(),
        name="warm signals project profiles",
        expires_seconds=10 * 60,
    )

    # Warn, then pause signals scouts that produce nothing anyone uses - daily at 6:15 AM
    sender.add_periodic_task(
        crontab(hour="6", minute="15"),
        pause_inactive_signal_scouts.s(),
        name="pause inactive signals scouts",
    )

    # Hard-delete signals scratchpad entries long past their expiry - daily at 6:45 AM
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="6", minute="45"),
        prune_expired_scratchpad_entries_task.s(),
        name="prune expired signals scratchpad entries",
    )

    # Expire signals scratchpad report pointers whose report is gone - daily at 6:30 AM
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="6", minute="30"),
        expire_dangling_report_pointers_task.s(),
        name="expire dangling signals scratchpad report pointers",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="15"),
        sweep_inactive_tasks_task.s(),
        name="archive inactive tasks",
    )

    # Flags cache sync - hourly
    sender.add_periodic_task(
        crontab(hour="*", minute="15"),
        refresh_expiring_flags_cache_entries.s(),
        name="refresh expiring flags cache entries",
    )

    # Flags cache expiry tracking cleanup - daily at 3:15 AM
    sender.add_periodic_task(
        crontab(hour="3", minute="15"),
        cleanup_stale_flags_expiry_tracking_task.s(),
        name="flags cache expiry tracking cleanup",
    )

    # Flag definitions cache refresh - hourly at minute 35
    sender.add_periodic_task(
        crontab(hour="*", minute="35"),
        refresh_expiring_flag_definitions_cache_entries.s(),
        name="refresh expiring flag definitions cache entries",
    )

    # Flag definitions cache expiry tracking cleanup - daily at 3:30 AM
    sender.add_periodic_task(
        crontab(hour="3", minute="30"),
        cleanup_stale_flag_definitions_expiry_tracking_task.s(),
        name="flag definitions cache expiry tracking cleanup",
    )

    # Remote config (array/config.json) cache refresh - hourly at minute 45
    sender.add_periodic_task(
        crontab(hour="*", minute="45"),
        refresh_expiring_remote_config_cache_entries.s(),
        name="refresh expiring remote config cache entries",
    )

    # Remote config cache expiry tracking cleanup - daily at 3:45 AM
    sender.add_periodic_task(
        crontab(hour="3", minute="45"),
        cleanup_stale_remote_config_expiry_tracking_task.s(),
        name="remote config cache expiry tracking cleanup",
    )

    # Abandoned presigned media uploads cleanup - daily at 4:15 AM
    sender.add_periodic_task(
        crontab(hour="4", minute="15"),
        sweep_abandoned_media_uploads_task.s(),
        name="sweep abandoned media uploads",
    )

    # Team metadata cache verification - hourly at minute 20
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="*", minute="20"),
        verify_and_fix_team_metadata_cache_task.s(),
        name="verify and fix team metadata cache",
        expires_seconds=60 * 60,
    )

    # Flags cache verification - every 30 minutes
    # Task takes ~8-10 minutes with 250-team batch size
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/30"),
        verify_and_fix_flags_cache_task.s(),
        name="verify and fix flags cache",
        expires_seconds=30 * 60,
    )

    # Flag definitions cache verification - hourly at minute 50
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="*", minute="50"),
        verify_and_fix_flag_definitions_cache_task.s(),
        name="verify and fix flag definitions cache",
        expires_seconds=60 * 60,
    )

    # Flag definitions v2 cache upkeep - hourly at minute 5
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="*", minute="5"),
        maintain_flag_definitions_v2_cache_entries.s(),
        name="maintain flag definitions v2 cache entries",
        expires_seconds=60 * 60,
    )

    # Flag definitions v2 miss repair - every 5 minutes, off the hourly upkeep's minute 5.
    # A missing v2 entry is invisible to the self-heal queue below, which only hears about legacy misses.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="2-59/5"),
        repair_missing_flag_definitions_v2_cache_entries.s(),
        name="repair missing flag definitions v2 cache entries",
        expires_seconds=5 * 60,
    )

    # Flag definitions self-heal - every minute. Drains the queue the Rust
    # /flags/definitions endpoint fills on cache miss and rebuilds those caches,
    # so a missing entry heals in ~1 min instead of waiting for the hourly verifier.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        drain_flag_definitions_rebuild_requests.s(),
        name="drain flag definitions rebuild requests",
        expires_seconds=60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        reap_stale_prewarm_heatmaps.s(),
        name="reap stale prewarm heatmap screenshots",
        expires_seconds=10 * 60,
    )

    # Auth token cache verification - every 6 hours at minute 40
    # Verifies per-token auth cache entries against the database,
    # deleting stale entries that signal-based invalidation may have missed.
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="*/6", minute="40"),
        verify_and_fix_auth_token_cache_task.s(),
        name="verify and fix auth token cache",
        # expires_seconds omitted — defaults to 1.5x interval (9 h) so the safety-net
        # task survives moderate worker downtime without being dropped.
    )

    # Update events table partitions twice a week
    sender.add_periodic_task(
        crontab(day_of_week="mon,fri", hour="0", minute="0"),
        update_event_partitions.s(),  # check twice a week
    )

    # Send all instance usage to the Billing service
    sender.add_periodic_task(
        crontab(hour="3", minute="45"),
        send_org_usage_reports.s(),
        name="send instance usage report",
    )

    # Send usage reports for specific orgs with delayed data ingestion
    if get_instance_region() in ("US", "EU"):
        sender.add_periodic_task(
            crontab(hour="12", minute="00"),
            send_delayed_org_usage_reports.s(),
            name="send delayed org usage reports",
        )

    # Send AI observability usage reports daily at 4:15 AM UTC
    sender.add_periodic_task(
        crontab(hour="4", minute="15"),
        send_ai_observability_usage_reports.s(),
        name="send llm analytics usage reports",
    )

    # Sync the community skills catalog from GitHub hourly
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="20"),
        sync_community_skills.s(),
        name="sync community skills catalog",
    )

    # Send HogFunctions daily digest at 9:30 AM UTC (good for US and EU)
    sender.add_periodic_task(
        crontab(hour="9", minute="30"),
        send_hog_functions_daily_digest.s(),
        name="send HogFunctions daily digest",
    )

    # Send materialized view failure digest daily at morning local time per region
    cloud_deployment = (settings.CLOUD_DEPLOYMENT or "").upper()
    if cloud_deployment == "EU":
        matview_digest_hour = "8"
    elif cloud_deployment == "US":
        matview_digest_hour = "14"
    else:
        matview_digest_hour = "9"

    sender.add_periodic_task(
        crontab(hour=matview_digest_hour, minute="0"),
        send_matview_failure_digest.s(),
        name="send matview failure digest",
    )

    # Just after the digest day rolls over (EXTERNAL_DATA_DIGEST_DAY_BOUNDARY_HOUR_UTC),
    # when the date-keyed campaign block resets.
    sender.add_periodic_task(
        crontab(hour=str(EXTERNAL_DATA_DIGEST_DAY_BOUNDARY_HOUR_UTC), minute="15"),
        send_external_data_failure_digest_catchup.s(),
        name="send external data failure digest catch-up",
    )

    # Backstop for the write-time teardown dispatch: Running import jobs whose schema
    # stopped syncing (disabled or deleted) get the same teardown on the next tick.
    sender.add_periodic_task(
        crontab(hour="*", minute="25"),
        sweep_stopped_schema_syncs.s(),
        name="sweep stopped schema syncs",
    )

    # Sync feature flag last_called_at timestamps from ClickHouse every 30 minutes
    sender.add_periodic_task(
        crontab(minute="*/30"),
        sync_feature_flag_last_called.s(),
        name="sync feature flag last_called_at timestamps",
        expires=1800,  # 30 minutes - prevents stale tasks from running
    )

    # Reset master project data every Monday at Thursday at 5 AM UTC. Mon and Thu because doing this every day
    # would be too hard on ClickHouse, and those days ensure most users will have data at most 3 days old.
    # sender.add_periodic_task(crontab(day_of_week="mon,thu", hour="5", minute="0"), demo_reset_master_team.s())

    sender.add_periodic_task(crontab(day_of_week="fri", hour="0", minute="0"), clean_stale_partials.s())

    # Clear expired Django sessions daily at 4 AM
    sender.add_periodic_task(
        crontab(hour="4", minute="0"),
        clear_expired_sessions.s(),
        name="clear expired sessions",
    )

    # Sync all Organization.available_product_features every hour, only for billing v1 orgs
    sender.add_periodic_task(crontab(minute="30", hour="*"), sync_all_organization_available_product_features.s())

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="15", minute="0"),
        report_upcoming_events_deletions.s(),
        name="report upcoming events deletions",
    )

    sender.add_periodic_task(
        get_crontab(settings.CALCULATE_COHORTS_DAY_SCHEDULE),
        calculate_cohort.s(),
        name="recalculate cohorts day",
        expires=120 * 1.5,
        args=(settings.CALCULATE_X_PARALLEL_COHORTS_DURING_DAY,),
    )

    sender.add_periodic_task(
        get_crontab(settings.CALCULATE_COHORTS_NIGHT_SCHEDULE),
        calculate_cohort.s(),
        name="recalculate cohorts night",
        expires=60 * 1.5,
        args=(settings.CALCULATE_X_PARALLEL_COHORTS_DURING_NIGHT,),
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        process_scheduled_changes.s(),
        name="process scheduled changes",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        process_due_reminders.s(),
        name="process due reminders",
    )

    # Reconcile pulse briefs stranded in GENERATING by an externally-terminated workflow.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/15"),
        mark_stale_pulse_briefs_failed.s(),
        name="mark stale pulse briefs failed",
    )

    # Self-hosted only; cloud runs clickhouse_deletion_sweep_job instead.
    if celery_sweeps_enabled():
        if clear_clickhouse_crontab := get_crontab(settings.CLEAR_CLICKHOUSE_REMOVED_DATA_SCHEDULE_CRON):
            sender.add_periodic_task(
                clear_clickhouse_crontab,
                clickhouse_clear_removed_data.s(),
                name="clickhouse clear removed data",
            )

        if clear_clickhouse_deleted_person_crontab := get_crontab(
            settings.CLEAR_CLICKHOUSE_DELETED_PERSON_SCHEDULE_CRON
        ):
            sender.add_periodic_task(
                clear_clickhouse_deleted_person_crontab,
                clear_clickhouse_deleted_person.s(),
                name="clickhouse clear deleted person data",
            )

    sender.add_periodic_task(
        crontab(hour="*", minute="37"),
        stop_surveys_reached_target.s(),
        name="stop surveys that reached responses limits",
    )

    sender.add_periodic_task(
        crontab(hour="*/12", minute="41"),
        refresh_activity_log_fields_cache.s(),
        name="refresh activity log fields cache for large orgs",
    )

    sender.add_periodic_task(
        crontab(hour="*/12", minute="26"),
        update_survey_iteration.s(),
        name="update survey iteration based on date",
    )

    sender.add_periodic_task(
        crontab(hour="*/12", minute="28"),
        update_survey_adaptive_sampling.s(),
        name="update survey's sampling feature flag rollout  based on date",
    )

    sender.add_periodic_task(
        crontab(hour="8", minute="15"),
        logs_alert_events_cleanup_task.s(),
        name="clean up old logs alert events",
    )

    if settings.EE_AVAILABLE:
        materialize_columns_crontab = get_crontab(settings.MATERIALIZE_COLUMNS_SCHEDULE_CRON)

        if materialize_columns_crontab:
            sender.add_periodic_task(
                materialize_columns_crontab,
                clickhouse_materialize_columns.s(),
                name="clickhouse materialize columns",
            )

        sender.add_periodic_task(
            crontab(minute="10", hour="*/12"),
            find_flags_with_enriched_analytics.s(),
            name="find feature flags with enriched analytics",
        )

        sender.add_periodic_task(
            crontab(hour="0", minute="7"),
            delete_expired_exported_assets.s(),
            name="delete expired exported assets",
        )

        # Hourly rather than daily: until this runs, a dead video export still reads as in progress
        # to whoever is waiting on it.
        sender.add_periodic_task(
            crontab(minute="33"),
            fail_stuck_video_exports.s(),
            name="fail stuck video exports",
        )

        add_periodic_task_with_expiry(
            sender,
            crontab(minute="*/15"),
            delete_scheduled_event_definitions.s(),
            name="delete scheduled event definitions",
        )

        # Daily cleanup of expired onboarding delegation invites. `pre_delete` re-enables
        # the delegator's onboarding, so a missed sweep strands delegators on the "waiting
        # for teammate" screen forever.
        sender.add_periodic_task(
            crontab(hour="1", minute="9"),
            delete_expired_delegation_invites.s(),
            name="delete expired delegation invites",
        )

        from posthog.tasks.scim_request_log_cleanup import cleanup_old_scim_request_logs

        add_periodic_task_with_expiry(
            sender,
            crontab(minute="43"),
            cleanup_old_scim_request_logs.s(),
            name="clean up old SCIM request logs",
        )

    # Check integrations to refresh every minute
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        refresh_integrations.s(),
        name="refresh integrations",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="37"),
        expire_unverified_email_senders.s(),
        name="expire unverified email senders",
    )

    sender.add_periodic_task(
        crontab(hour="0", minute="13"),
        sync_all_remote_configs.s(),
        name="sync all remote configs",
    )

    sender.add_periodic_task(
        crontab(hour="0", minute="19"),
        sync_all_surveys_cache.s(),
        name="sync all surveys cache",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="1", minute="27"),
        cleanup_canvas_builds.s(),
        name="apply canvas build artifact retention",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="3", minute="43"),
        expire_agent_insight_reads.s(),
        name="expire agent insight reads past their window",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="2", minute="17"),
        cleanup_widget_snapshots.s(),
        name="remove unreferenced notebook widget snapshots",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        sweep_canvas_builds.s(),
        name="recover stuck canvas builds",
    )

    sender.add_periodic_task(
        crontab(hour="*", minute="3"),
        validate_pending_change_requests.s(),
        name="validate pending change requests",
    )

    sender.add_periodic_task(
        crontab(hour="*", minute="5"),
        expire_old_change_requests.s(),
        name="expire old change requests",
    )

    # TODO(experiment-approval-policies): temporary. See products/approvals/backend/experiment_policy_sync.py.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="15"),
        sync_experiment_approval_policies.s(),
        name="sync experiment approval policies",
    )

    # Deactivate endpoint materializations that haven't been used in 30+ days
    sender.add_periodic_task(
        crontab(hour="5", minute="0"),
        deactivate_stale_materializations.s(),
        name="deactivate stale endpoint materializations",
    )

    # Hard-delete expired test saved queries and their downstream objects
    sender.add_periodic_task(
        crontab(hour="3", minute="30"),
        cleanup_expired_test_saved_queries.s(),
        name="cleanup expired test saved queries",
    )

    sender.add_periodic_task(
        crontab(hour="5", minute="30"),
        cleanup_deleted_saved_query_nodes.s(),
        name="cleanup deleted saved query nodes",
    )

    # Reopen snoozed conversation tickets whose snooze period has expired
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        wake_snoozed_tickets.s(),
        name="wake snoozed conversation tickets",
    )
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="4", minute="15"),
        purge_deleted_tickets.s(),
        name="purge soft-deleted conversation tickets",
    )
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="35"),
        sweep_abandoned_widget_uploads_task.s(),
        name="sweep abandoned conversation widget uploads",
    )

    # Re-drive queued outbound support email replies (survives a multi-day email provider outage)
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        flush_pending_email_replies.s(),
        name="flush pending conversation email replies",
    )

    # Mailgun caps the account's domain count. Free the slots that unused support domains hold.
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="4", minute="45"),
        cleanup_mailgun_domains.s(),
        name="cleanup unused conversation mailgun domains",
    )

    # Re-drive due Slack ingress receipts. Celery on_commit is only a wake-up hint.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        sweep_inbound_events.s(),
        name="sweep conversation inbound events",
    )

    # Re-drive due Slack outbound delivery parts. Celery on_commit is only a wake-up hint.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        sweep_delivery_parts.s(),
        name="sweep conversation delivery parts",
    )

    # Pull ambient messages from MS Teams shared channels (which never push them
    # over the bot webhook) into the ticket pipeline via Graph messages/delta.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        poll_teams_shared_channels.s(),
        name="poll teams shared channels",
    )
    # Delete expired Streamlit bridge OAuth tokens.
    sender.add_periodic_task(
        # Hourly because tokens have a 1-hour TTL and every connect_info
        # call mints a fresh one.
        crontab(hour="*", minute="55"),
        cleanup_expired_streamlit_oauth_tokens.s(),
        name="cleanup expired streamlit oauth tokens",
    )

    # Hard-delete S3 zips for Streamlit apps past their soft-delete retention.
    sender.add_periodic_task(
        crontab(hour="4", minute="10"),
        cleanup_deleted_streamlit_app_zips.s(),
        name="cleanup deleted streamlit app zips",
    )

    # Stop streamlit sandboxes left idle past their inactivity window.
    sender.add_periodic_task(
        crontab(minute="*/5"),
        stop_idle_streamlit_sandboxes.s(),
        name="stop idle streamlit sandboxes",
    )

    # Restart streamlit sandboxes that died on their own (Modal TTL timeout).
    sender.add_periodic_task(
        crontab(minute="*"),
        auto_restart_crashed_streamlit_sandboxes.s(),
        name="auto restart crashed streamlit sandboxes",
    )

    # Prune non-active streamlit app versions past their retention window.
    sender.add_periodic_task(
        crontab(hour="3", minute="0"),
        prune_old_streamlit_app_versions.s(),
        name="prune old streamlit app versions",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="2", minute="23"),
        sweep_visual_review_runs.s(),
        name="sweep visual review runs",
    )

    # An hour after the run sweep, which frees most of the artifacts this sweep deletes.
    add_periodic_task_with_expiry(
        sender,
        crontab(hour="3", minute="23"),
        sweep_visual_review_artifacts.s(),
        name="sweep visual review artifacts",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(day_of_week="mon", hour="7", minute="30"),
        send_visual_review_debt_digests.s(),
        name="send visual review debt digests",
        expires_seconds=60 * 60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        reconcile_visual_review_baseline_ledgers.s(),
        name="advance visual review baseline ledgers",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="17"),
        reconcile_visual_review_baseline_ledgers.s(reconcile_approvals=True),
        name="reconcile visual review baseline approvals",
    )

    sender.add_periodic_task(
        TEST_CENSUS_CRONTAB,
        emit_test_ownership_census.s(),
        name="engineering analytics daily test ownership census",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        schedule_task_digests.s(),
        name="schedule customer task digests",
        expires_seconds=300,
    )

    # Lazy pre-aggregation reads the query heartbeat this poller writes to tell a running INSERT from a dead one.
    sender.add_periodic_task(
        QueryStatusManager.POLL_INTERVAL_SECONDS,
        start_poll_query_performance.s(),
        name="query performance heartbeat",
    )

    # Everything below runs on PostHog Cloud and in local development, and not on self-hosted hobby
    # installs. These tasks only report metrics or drive infrastructure that exists only in PostHog
    # Cloud. Schedule a new task above this line only if a hobby install needs it.
    if is_hobby():
        return

    # Short-interval heartbeat tasks (<60s) use intervals since cron minimum is 1 minute.
    # These are fine because they run more frequently than beat restarts.
    if not settings.DEBUG:
        sender.add_periodic_task(10, redis_celery_queue_depth.s(), name="10 sec queue probe")

    sender.add_periodic_task(
        60,
        capture_task_run_state_metrics.s(),
        name="tasks run state metrics",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        capture_task_status_shadow_metrics.s(),
        name="tasks status shadow metrics",
    )

    # Backstop for a gateway callback whose Celery kick was lost: the run's usage workflow only
    # starts from that kick, so nothing would drain the intake table otherwise.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/4"),
        sweep_queued_gateway_usage.s(),
        name="tasks queued gateway usage sweep",
    )

    # Wizard abuse blocklist sweep - every 10 minutes. Consent already refuses a
    # banned user a new gateway-scoped grant; this is what reaches the credentials
    # issued before the ban, which is the only thing the legacy gateway reads.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        revoke_blocklisted_gateway_credentials.s(),
        name="wizard blocklist gateway credential revoke",
    )

    # SES tenant reputation reconciliation - daily at 6:30 AM UTC. EventBridge events are the
    # real-time path; this sweep catches missed deliveries. Sequential SES API calls per team
    # with an SES email integration, so kept daily to stay well inside SES API rate limits.
    sender.add_periodic_task(
        crontab(hour="6", minute="30"),
        reconcile_ses_tenant_states.s(),
        name="ses tenant reputation reconciliation",
    )

    sender.add_periodic_task(
        crontab(hour="7", minute="0"),
        recheck_pending_email_senders.s(),
        name="workflows pending email sender recheck",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="23"),
        check_ses_sender_health.s(),
        name="workflows ses sender health check",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="37"),
        autoship_workflow_ab_tests_task.s(),
        name="workflows a/b test auto-ship",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(hour="9", minute="51"),
        notify_unusable_workflow_email_senders.s(),
        name="workflows unusable email sender notices",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        sync_sandbox_sender_tenant_state.s(),
        name="workflows sandbox sender tenant state",
    )

    # Activation hooks can miss broker delivery, so reconcile retained proxies independently.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="17"),
        reconcile_managed_proxies.s(),
        name="managed proxy activation reconciliation",
    )

    # LLM gateway policy cache sync - hourly at :05 to stagger from team_metadata at :13
    sender.add_periodic_task(
        crontab(hour="*", minute="5"),
        refresh_expiring_llm_gateway_policy_cache_entries.s(),
        name="llm-gateway policy cache sync",
    )

    # Gateway credential cache sync - hourly at :10 to stagger from the others
    sender.add_periodic_task(
        crontab(hour="*", minute="10"),
        refresh_gateway_credentials.s(),
        name="gateway credential cache sync",
    )

    # Gateway quota projection reconcile - every 15 min, offset from the quota-limiting run and
    # the :05/:10 gateway cache refreshes, so a missed signal or an expiring blob heals within a tick
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="7,22,37,52"),
        reconcile_llm_gateway_quota_projection.s(),
        name="llm-gateway quota projection reconcile",
    )

    # Gateway credential last-used drain - every 5 min; the only writer of last_used_at for gateway keys.
    sender.add_periodic_task(
        crontab(minute="*/5"),
        drain_gateway_credential_last_used_task.s(),
        name="gateway credential last-used drain",
    )

    # Refresh custom sandbox images after the VM base image digest changes.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        refresh_stale_sandbox_custom_images_task.s(),
        name="refresh stale sandbox custom images",
        expires_seconds=10 * 60,
    )

    # Rebake the prebaked dev-stack VM image nightly so the baked migration state
    # stays close to master. No-ops unless the tasks-dev-stack-image-bake flag
    # enables this deployment's region.
    sender.add_periodic_task(
        crontab(hour="6", minute="45"),
        bake_dev_stack_image_task.s(),
        name="bake prebaked dev-stack VM image",
    )

    # Fast lane mirroring the custom-image refresh above: rebake the prebaked
    # dev-stack image when the VM base image digest changes (e.g. a new
    # agent-server release), at most once per new digest.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        refresh_dev_stack_image_task.s(),
        name="refresh prebaked dev-stack VM image on base change",
        expires_seconds=2 * 60,
    )

    if settings.CLOUD_DEPLOYMENT:
        add_periodic_task_with_expiry(
            sender,
            crontab(hour="3", minute="17"),
            enqueue_signals_rated_usage.s(),
            name="report self-driving rated usage",
        )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        sweep_first_report_notifications.s(),
        name="send first self-driving report emails",
        expires_seconds=5 * 60,
    )

    # Re-enqueue signals PR refunds whose billing credit sync hasn't landed - hourly at minute 25
    sender.add_periodic_task(
        crontab(hour="*", minute="25"),
        sync_pending_signals_refund_credits.s(),
        name="sync pending signals refund credits",
    )

    # Keep the signals repository area-activity cache warm - weekly, Monday early morning
    sender.add_periodic_task(
        crontab(day_of_week="mon", hour="5", minute="35"),
        refresh_signal_repository_activity.s(),
        name="refresh signals repository activity",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="47"),
        settle_overdue_sandbox_compute_task.s(),
        name="settle overdue sandbox compute",
    )

    # AWS SES account reputation → gauges for team-facing alerting (charts alerts/specs/ses.yaml)
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        poll_ses_account_enforcement.s(),
        name="poll SES account enforcement status",
        expires_seconds=10 * 60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="20"),
        poll_ses_reputation_findings.s(),
        name="poll SES reputation findings",
        expires_seconds=30 * 60,
    )

    # Pause the email of any workflow whose complaint or hard bounce rate breaches a threshold
    # Hourly rather than a tight poll: the tier system's hourly send bucket bounds how much a
    # breaching workflow can send between runs, and the detection windows are 1h and 24h anyway.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="35"),
        sweep_workflow_email_deliverability.s(),
        name="sweep workflow email deliverability",
        expires_seconds=30 * 60,
    )

    # Both return at once until the messaging-failure-sweep flag is on. Each report and each digest then checks the
    # messaging-failure-notices flag per team.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="45"),
        sweep_failing_workflow_runs.s(),
        name="sweep failing workflow runs",
        expires_seconds=30 * 60,
    )

    # Hourly, so a digest a report still held at the cutoff goes out on the next run.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="7"),
        send_messaging_failure_digests.s(),
        name="send messaging failure digests",
        expires_seconds=30 * 60,
    )

    # Feature flag metrics for Grafana dashboards - hourly at minute 30
    sender.add_periodic_task(
        crontab(hour="*", minute="30"),
        compute_feature_flag_metrics.s(),
        name="compute feature flag metrics",
    )

    # Desktop feedback attachments are private diagnostic data with a fixed retention period.
    sender.add_periodic_task(
        crontab(hour="4", minute="20"),
        sweep_expired_desktop_feedback_media_task.s(),
        name="sweep expired desktop feedback media",
    )

    # Feature flags local-eval canary - every 5 minutes
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        feature_flags_local_eval_canary_task.s(),
        name="feature flags local-eval canary",
        expires_seconds=5 * 60,
    )

    # Cross-region flags sync (EU only) - every 30s, matching the SDK's
    # own default poll_interval so EU's local-eval freshness matches what a
    # customer backend gets. Raw interval is safe here (sub-minute; see the
    # warning on add_periodic_task_with_expiry above). Registered only in EU so
    # US beat schedules don't carry a permanently-no-op entry. expires sheds
    # queued ticks older than one interval, so a backed-up queue doesn't replay
    # a burst of stale polls on recovery.
    if get_instance_region() == "EU":
        sender.add_periodic_task(
            30,
            sync_cross_region_flags_task.s(),
            name="cross-region flags sync",
            expires=30,
        )

    # Every minute, send the local evaluation requests that Django counted to usage ingestion.
    # The interval sets only how fresh the records are, because unsent counts wait in Redis.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*"),
        report_django_local_evaluation_usage_task.s(),
        name="report django local evaluation usage",
        expires_seconds=60,
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/5"),
        report_stuck_heatmap_screenshots.s(),
        name="report stuck heatmap screenshots",
        expires_seconds=5 * 60,
    )

    # The mirror of the sweep above: schemas that should be syncing but get no runs at all.
    # A schedule paused out of band produces no job row and no error, so this sweep is the
    # only thing that reports it.
    sender.add_periodic_task(
        crontab(hour="*", minute="40"),
        sweep_stalled_schema_schedules.s(),
        name="sweep stalled schema schedules",
    )

    # The sweep above skips a schema with no completed sync, so a first sync that restarts on every
    # attempt and never finishes is reported by this one.
    sender.add_periodic_task(
        crontab(hour="*/6", minute="50"),
        sweep_unfinished_first_syncs.s(),
        name="sweep unfinished first syncs",
    )

    # Background net for tables created while nobody visits the warehouse status page. Each
    # reconcile opens a real warehouse session (one worker pod, billed compute), so the sweep is
    # deliberately infrequent — the 60s-coalesced status-read path is the interactive fast path.
    sender.add_periodic_task(
        crontab(minute="17,47"),
        reconcile_all_managed_warehouse_tables_task.s(),
        name="reconcile managed warehouse SQL editor tables",
        expires=1800,
    )

    # The full push of member teams to hogtower: the net under the change signals, for team-scoped
    # hoglake tokens. A no-op unless HOGTOWER_MEMBER_TEAMS_PUSH_ENABLED.
    sender.add_periodic_task(
        crontab(minute="23"),
        push_all_warehouse_member_teams.s(),
        name="push managed warehouse member teams to hogtower",
        expires=3000,
    )

    # Emails org admins once per 50, 80 and 100 percent of the monthly warehouse budget.
    sender.add_periodic_task(
        crontab(minute="11"),
        check_managed_warehouse_budgets.s(),
        name="check managed warehouse budgets",
        expires=3000,
    )

    # Every 30 minutes, send decide request counts to the main posthog instance
    sender.add_periodic_task(
        crontab(minute="*/30"),
        calculate_decide_usage.s(),
        name="calculate decide usage",
    )

    if settings.INGESTION_LAG_METRIC_TEAM_IDS:
        sender.add_periodic_task(60, ingestion_lag.s(), name="ingestion lag")

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        clickhouse_row_count.s(),
        name="clickhouse events table row count",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        clickhouse_part_count.s(),
        name="clickhouse table parts count",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        clickhouse_mutation_count.s(),
        name="clickhouse table mutations count",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        clickhouse_errors_count.s(),
        name="clickhouse instance errors count",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        pg_table_cache_hit_rate.s(),
        name="PG table cache hit rate",
    )

    sender.add_periodic_task(
        crontab(minute="23", hour="*"),
        pg_plugin_server_query_timing.s(),
        name="PG plugin server query timing",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        finalize_cohort_backfill_runs.s(),
        name="finalize cohort backfill runs",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/2"),
        publish_cohort_backfill_run_gauges.s(),
        name="publish cohort backfill run gauges",
    )

    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/30"),
        dispatch_static_cohort_reconciliations.s(),
        name="dispatch static cohort reconciliations",
    )

    # Poll PandaDoc for legal documents we still think are unsigned and archive
    # any signed PDFs that missed their webhook — the safety net that recovers
    # dropped completion webhooks and the current signed-but-stuck backlog.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/15"),
        reconcile_pending_legal_documents.s(),
        name="reconcile pending legal documents",
    )

    sender.add_periodic_task(
        crontab(hour="*", minute="*/5"),
        sync_js_snippet_manifest.s(),
        name="sync posthog-js snippet manifest",
    )

    # Stamphog daily merged-PR digest fan-out.
    sender.add_periodic_task(
        DAILY_DIGEST_CRONTAB,
        send_daily_digests.s(),
        name="stamphog daily merged-pr digests",
    )

    # AEO citation-tracking POC: daily citation checks for allowlisted, flag-enabled teams.
    add_periodic_task_with_expiry(
        sender,
        # Hourly through the morning: the first dispatch starts the day's run and the later
        # ones resume it if a worker rollout killed it. The runner skips the prompts already
        # checked that day and the per-team lease makes a dispatch during a live run a no-op.
        crontab(hour="7-15", minute="30"),
        run_aeo_citation_checks_task.s(),
        name="AEO citation checks",
        # Under the dispatch interval, so a backed-up queue drops the stale dispatch
        # instead of the next one finding it still queued.
        expires_seconds=50 * 60,
    )
    # A pass still scoring absorbs the next dispatch, so passes never overlap.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        score_aeo_sentiment_backlog_task.s(),
        name="AEO sentiment backlog",
        expires_seconds=9 * 60,
    )
    # Starts a pass whose enqueue failed, such as the one after a brand edit. It computes no stored result.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="*/10"),
        start_pending_aeo_passes_task.s(),
        name="AEO pending passes",
        expires_seconds=9 * 60,
    )
    # Counts only. A repair runs from `reconcile_integrations_with_service --repair`.
    add_periodic_task_with_expiry(
        sender,
        crontab(minute="29"),
        reconcile_enrolled_integration_kinds.s(),
        name="reconcile integrations with the credentials service",
        expires_seconds=50 * 60,
    )
