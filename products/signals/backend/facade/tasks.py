"""Celery tasks for core's beat schedule and integration callbacks.

Importing this module loads the signals task module. Import it only from code that runs after
``django.setup()``, such as ``posthog/tasks/scheduled.py``.
"""

from products.signals.backend.github_readiness_tasks import resume_github_blocked_reports
from products.signals.backend.tasks import (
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

__all__ = [
    "enqueue_signals_rated_usage",
    "expire_dangling_report_pointers_task",
    "pause_inactive_signal_scouts",
    "prune_expired_scratchpad_entries_task",
    "reconcile_report_inbox_state_cache",
    "recover_incomplete_spend",
    "refresh_signal_repository_activity",
    "refresh_signal_scout_background_bands",
    "sweep_first_report_notifications",
    "resume_github_blocked_reports",
    "sweep_implementation_dispatches",
    "sweep_inactive_reports",
    "sweep_monitoring_research_requests",
    "sweep_monitoring_tracker_issues",
    "sweep_signal_scout_fleet",
    "sweep_stuck_research_reports",
    "sync_pending_signals_refund_credits",
    "warm_signal_project_profiles",
]
