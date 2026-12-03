from datetime import timedelta
from typing import Literal

from products.warehouse_sources.sources.sdk import frozen, incremental_field


@frozen
class BillingTable:
    resolution: Literal["d", "h"]
    default_lookback: timedelta
    window_size: timedelta
    # Modal's billing docs say report data usually lands within minutes, but collection delays
    # can occur. `modal_source` already re-reads the watermark's own interval every sync to pick
    # up its latest cost, but that only covers the single most recent interval. This shifts the
    # watermark used for the source query back further, so each incremental run re-reads a
    # trailing overlap window and also catches a delayed interval older than the last one synced.
    # Merge dedupes the re-read rows on the primary key.
    default_incremental_lookback: timedelta


BILLING_REPORT_TABLES = {
    "billing_report_daily": BillingTable(
        resolution="d",
        default_lookback=timedelta(days=365),
        window_size=timedelta(days=30),
        default_incremental_lookback=timedelta(days=3),
    ),
    "billing_report_hourly": BillingTable(
        resolution="h",
        default_lookback=timedelta(days=30),
        window_size=timedelta(days=2),
        default_incremental_lookback=timedelta(hours=6),
    ),
}
BILLING_SUMMARY = "billing_summary"
APPS = "apps"
SANDBOXES = "sandboxes"
APP_DEPLOYMENTS = "app_deployments"
WORKSPACE_MEMBERS = "workspace_members"
FUNCTION_STATS = "function_stats"
APP_LOGS = "app_logs"
ENDPOINTS = (
    *BILLING_REPORT_TABLES,
    BILLING_SUMMARY,
    APPS,
    SANDBOXES,
    APP_DEPLOYMENTS,
    WORKSPACE_MEMBERS,
    FUNCTION_STATS,
    APP_LOGS,
)
MERGE_ONLY_ENDPOINTS = (*BILLING_REPORT_TABLES, BILLING_SUMMARY, FUNCTION_STATS, APP_LOGS)
# Log volume can be large, so users opt in to this table.
SHOULD_SYNC_DEFAULT = {APP_LOGS: False}
BILLING_SUMMARY_DEFAULT_CYCLES = 12

FUNCTION_STATS_DEFAULT_LOOKBACK = timedelta(days=7)
FUNCTION_STATS_WINDOW = timedelta(days=1)
APP_LOGS_DEFAULT_LOOKBACK = timedelta(days=7)
# The SDK splits a fetch by log density, and a short window keeps that split under its fetch limits.
APP_LOGS_WINDOW = timedelta(hours=1)
APP_LOGS_MIN_WINDOW = timedelta(minutes=1)
APP_LOGS_WINDOW_LINE_BUDGET = 50_000
# Modal keeps stats and logs for about 30 days and rejects older ranges.
MAX_HISTORY = timedelta(days=30)

INCREMENTAL_FIELDS = {
    **{name: [incremental_field("interval_start")] for name in BILLING_REPORT_TABLES},
    BILLING_SUMMARY: [incremental_field("cycle_start")],
    FUNCTION_STATS: [incremental_field("interval_start")],
    APP_LOGS: [incremental_field("timestamp")],
}
DEFAULT_INCREMENTAL_LOOKBACK_SECONDS = {
    **{name: int(table.default_incremental_lookback.total_seconds()) for name, table in BILLING_REPORT_TABLES.items()},
    # Stats and logs can arrive late, so each run reads a short overlap again.
    FUNCTION_STATS: int(timedelta(days=1).total_seconds()),
    APP_LOGS: int(timedelta(hours=1).total_seconds()),
}
BILLING_REPORT_PRIMARY_KEYS = ["object_id", "interval_start", "environment_name"]
BILLING_REPORT_PARTITION_KEY = "interval_start"
