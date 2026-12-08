"""Exports insight alert check history to S3 as Parquet, one file per UTC day, for PostHog's own data warehouse.

The check history lives only in ClickHouse, so warehouse saved views cannot read it any other way.
"""

from datetime import date, datetime, timedelta

from django.conf import settings

import dagster

from posthog.clickhouse.client.connection import NodeRole
from posthog.clickhouse.cluster import ClickhouseCluster
from posthog.dags.common import JobOwners, skip_on_kill_switch
from posthog.dags.common.clickhouse_s3_export import export_day_to_s3_parquet
from posthog.dags.common.resources import SatelliteClickhouseClusterResource

from products.alerts_platform.backend.facade.api import check_kinds
from products.alerts_platform.backend.facade.clickhouse import PLATFORM_ALERT_EVENTS_TABLE
from products.alerts_platform.backend.facade.contracts import SourceKind

S3_PREFIX = "platform_alert_events"
ONE_GIB = 1024**3

REWRITE_PREVIOUS_DAY_HOURS_UTC = (0, 6)

# breakdown_label, breach_details and the AI rationale stay out: they hold raw breakdown values or text about them.
TRIGGERED_METADATA_KEYS = (
    "detector_type",
    "series_index",
    "insight_id",
    "model",
    "kind",
    "expected",
    "lower",
    "upper",
    "lower_quantile",
    "upper_quantile",
    "actual",
    "side",
    "reason",
    "skipped_reason",
    "evaluation_delay_intervals",
    "firing_not_renotified",
)

daily_partitions = dagster.DailyPartitionsDefinition(
    start_date="2026-09-01",
    timezone="UTC",
    end_offset=1,
)


def _allowed_triggered_metadata() -> str:
    pairs = ",\n        ".join(
        f"if(JSONHas(source_detail, 'triggered_metadata', '{key}'), "
        f"concat('\"{key}\":', JSONExtractRaw(source_detail, 'triggered_metadata', '{key}')), '')"
        for key in TRIGGERED_METADATA_KEYS
    )
    return f"concat('{{', arrayStringConcat(arrayFilter(pair -> notEmpty(pair), [\n        {pairs}\n    ]), ','), '}}')"


def platform_alert_events_select(day: date) -> str:
    # Breaches, labels and grouping_key stay out because they hold raw breakdown values.
    # UUIDs go out as strings, because Parquet stores them as raw bytes the warehouse shows as binary.
    return f"""SELECT
    team_id,
    toString(configuration_id) AS configuration_id,
    toString(alert_id) AS alert_id,
    evaluation_key,
    occurred_at,
    kind,
    previous_state,
    state,
    value,
    error_message,
    consecutive_failures,
    query_duration_ms,
    JSONExtractRaw(source_detail, 'anomaly_scores') AS anomaly_scores,
    JSONExtractRaw(source_detail, 'triggered_points') AS triggered_points,
    JSONExtractRaw(source_detail, 'triggered_dates') AS triggered_dates,
    {_allowed_triggered_metadata()} AS triggered_metadata,
    JSONExtractString(source_detail, 'interval') AS interval,
    JSONExtractString(source_detail, 'error_code') AS error_code
FROM {PLATFORM_ALERT_EVENTS_TABLE}
WHERE source_kind = '{SourceKind.INSIGHT}'
    AND kind IN ({", ".join(f"'{kind}'" for kind in check_kinds())})
    AND occurred_at >= toDateTime64('{day.isoformat()}', 6, 'UTC')
    AND occurred_at < toDateTime64('{(day + timedelta(days=1)).isoformat()}', 6, 'UTC')
LIMIT 1 BY configuration_id, alert_id, evaluation_key"""


class PlatformAlertEventsExportConfig(dagster.Config):
    s3_bucket: str = settings.QUERY_LOG_ARCHIVE_EXPORT_S3_BUCKET


@dagster.op
def export_platform_alert_events_day(
    context: dagster.OpExecutionContext,
    config: PlatformAlertEventsExportConfig,
    cluster: dagster.ResourceParam[ClickhouseCluster],
) -> None:
    day = date.fromisoformat(context.partition_key)
    export_day_to_s3_parquet(
        context,
        cluster,
        node_role=NodeRole.AUX,
        bucket=config.s3_bucket,
        prefix=S3_PREFIX,
        day=day,
        select=platform_alert_events_select(day),
        query_settings={"max_threads": 4},
    )


@dagster.job(
    partitions_def=daily_partitions,
    resource_defs={
        "cluster": SatelliteClickhouseClusterResource(
            satellite_cluster=settings.CLICKHOUSE_AUX_CLUSTER,
            max_execution_time=10 * 60,
            max_memory_usage=4 * ONE_GIB,
        )
    },
    tags={"owner": JobOwners.TEAM_APM.value, "dagster/max_runtime": 20 * 60},
)
def export_platform_alert_events_to_s3() -> None:
    export_platform_alert_events_day()


def run_requests(scheduled_at: datetime) -> list[dagster.RunRequest]:
    today = scheduled_at.date()
    days = [today - timedelta(days=1), today] if scheduled_at.hour in REWRITE_PREVIOUS_DAY_HOURS_UTC else [today]
    return [
        # Dagster drops a request whose run key it has seen, so the key carries the tick.
        dagster.RunRequest(partition_key=day.isoformat(), run_key=f"{day.isoformat()}@{scheduled_at.isoformat()}")
        for day in days
    ]


# No skip_if_already_running: a skipped 00:20 or 06:20 tick would lose the end of the previous day for good.
@dagster.schedule(
    cron_schedule="20 * * * *",
    job=export_platform_alert_events_to_s3,
    execution_timezone="UTC",
    default_status=dagster.DefaultScheduleStatus.RUNNING,
)
@skip_on_kill_switch
def platform_alert_events_export_schedule(context: dagster.ScheduleEvaluationContext) -> list[dagster.RunRequest]:
    assert context.scheduled_execution_time is not None
    return run_requests(context.scheduled_execution_time)
