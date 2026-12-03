"""Metric emitters for the shared alerts platform, as a source adapter sees them.

A source evaluates its own data but runs on the platform's schedule and writes the platform's
rows, so what a check cost and what it decided are the platform's numbers to name. Kept apart
from `facade/temporal.py`, which pulls in the workflow module.
"""

from products.alerts_platform.backend.temporal.metrics import (
    ChartRenderOutcome,
    increment_chart_renders,
    increment_checks,
    increment_checks_deferred,
    increment_checks_skipped,
    increment_checks_unfinished,
    increment_deliveries_deferred,
    increment_groups_over_cap,
    increment_history_rows_dropped,
    increment_instances_reaped,
    increment_notifications_muted,
    increment_state_transition,
    record_batch_duration,
    record_check_completion_lag,
    record_ingestion_checkpoint_lag,
    record_missed_ticks,
    record_pool_free_slots,
    record_scheduler_lag,
    safe_record,
)

__all__ = [
    "ChartRenderOutcome",
    "increment_chart_renders",
    "increment_checks",
    "increment_checks_deferred",
    "increment_checks_skipped",
    "increment_checks_unfinished",
    "increment_deliveries_deferred",
    "increment_groups_over_cap",
    "increment_history_rows_dropped",
    "increment_instances_reaped",
    "increment_notifications_muted",
    "increment_state_transition",
    "record_batch_duration",
    "record_check_completion_lag",
    "record_ingestion_checkpoint_lag",
    "record_missed_ticks",
    "record_pool_free_slots",
    "record_scheduler_lag",
    "safe_record",
]
