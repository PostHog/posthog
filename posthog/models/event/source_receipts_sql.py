from django.conf import settings

from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE
from posthog.clickhouse.event_source_receipts_schema import (
    EVENT_SOURCE_RECEIPT_TTL_DAYS,
    EVENT_SOURCE_RECEIPTS_TABLE,
    SHARDED_EVENT_SOURCE_RECEIPTS_TABLE,
)
from posthog.clickhouse.table_engines import Distributed, MergeTreeEngine, ReplicationScheme


def _event_source_receipts_columns() -> str:
    return f"""
    team_id Int64,
    target_table LowCardinality(String),
    target_generation String,
    source_id String,
    copy_id String,
    event_uuid UUID,
    inserted_at Nullable(DateTime64(6, 'UTC')),
    _source_inserted_at_version Int16,
    captured_at DateTime64(6, 'UTC') DEFAULT now64()
"""


def _event_source_receipt_ttl_sql() -> str:
    if settings.TEST:
        return ""
    return f"TTL captured_at + INTERVAL {EVENT_SOURCE_RECEIPT_TTL_DAYS} DAY DELETE"


def EVENT_SOURCE_RECEIPTS_TABLE_SQL() -> str:
    engine = MergeTreeEngine(SHARDED_EVENT_SOURCE_RECEIPTS_TABLE, replication_scheme=ReplicationScheme.SHARDED)
    return f"""
CREATE TABLE IF NOT EXISTS {SHARDED_EVENT_SOURCE_RECEIPTS_TABLE}
(
{_event_source_receipts_columns()})
ENGINE = {engine}
PARTITION BY toYYYYMMDD(captured_at)
ORDER BY (target_table, target_generation, team_id, source_id, copy_id)
{_event_source_receipt_ttl_sql()}
SETTINGS ttl_only_drop_parts = 1
"""


def EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL() -> str:
    engine = Distributed(
        data_table=SHARDED_EVENT_SOURCE_RECEIPTS_TABLE,
        sharding_key="sipHash64(team_id, source_id, copy_id)",
    )
    return f"""
CREATE TABLE IF NOT EXISTS {EVENT_SOURCE_RECEIPTS_TABLE}
(
{_event_source_receipts_columns()})
ENGINE = {engine}
"""


def TRUNCATE_EVENT_SOURCE_RECEIPTS_TABLE_SQL() -> str:
    return f"TRUNCATE TABLE IF EXISTS {SHARDED_EVENT_SOURCE_RECEIPTS_TABLE} {ON_CLUSTER_CLAUSE()}"
