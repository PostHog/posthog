from django.conf import settings

from posthog.hogql.escape_sql import escape_clickhouse_string

from posthog.clickhouse.event_source_receipts_schema import (
    EVENT_SOURCE_RECEIPT_GUARDS_MV,
    EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
    EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS,
    EVENT_SOURCE_RECEIPT_TTL_DAYS,
    EVENT_SOURCE_RECEIPTS_MV,
    EVENT_SOURCE_RECEIPTS_TABLE,
    EVENTS_JSON_SOURCE_RECEIPTS_MV,
    SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
    SHARDED_EVENT_SOURCE_RECEIPTS_TABLE,
    SOURCE_INSERTED_AT_VERSION,
)
from posthog.clickhouse.events_json import EVENTS_JSON_DATA_TABLE
from posthog.clickhouse.table_engines import Distributed, MergeTreeEngine, ReplacingMergeTree, ReplicationScheme

_EVENTS_DATA_TABLE = "sharded_events"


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
ORDER BY (target_table, target_generation, team_id, source_id, copy_id)
{_event_source_receipt_ttl_sql()}
"""


def EVENT_SOURCE_RECEIPTS_DISTRIBUTED_TABLE_SQL() -> str:
    engine = Distributed(data_table=SHARDED_EVENT_SOURCE_RECEIPTS_TABLE)
    return f"""
CREATE TABLE IF NOT EXISTS {EVENT_SOURCE_RECEIPTS_TABLE}
(
{_event_source_receipts_columns()})
ENGINE = {engine}
"""


def _event_source_receipt_guards_columns() -> str:
    return """
    team_id Int64,
    target_table LowCardinality(String),
    target_generation String,
    key_hash String,
    captured_at DateTime64(6, 'UTC') DEFAULT now64(),
    erased UInt8 DEFAULT 0,
    _version Int64
"""


# Guards retain only the hashed copy key and earliest capture time so a retry
# after TTL expiry or erasure cannot extend retention or restore a link.
def EVENT_SOURCE_RECEIPT_GUARDS_TABLE_SQL() -> str:
    engine = ReplacingMergeTree(
        SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE,
        ver="_version",
        replication_scheme=ReplicationScheme.SHARDED,
    )
    return f"""
CREATE TABLE IF NOT EXISTS {SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE}
(
{_event_source_receipt_guards_columns()})
ENGINE = {engine}
ORDER BY (target_table, target_generation, team_id, key_hash)
"""


def EVENT_SOURCE_RECEIPT_GUARDS_DISTRIBUTED_TABLE_SQL() -> str:
    engine = Distributed(data_table=SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE)
    return f"""
CREATE TABLE IF NOT EXISTS {EVENT_SOURCE_RECEIPT_GUARDS_TABLE}
(
{_event_source_receipt_guards_columns()})
ENGINE = {engine}
"""


def EVENT_SOURCE_RECEIPT_GUARDS_MV_SQL() -> str:
    database = settings.CLICKHOUSE_DATABASE
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {EVENT_SOURCE_RECEIPT_GUARDS_MV}
TO {database}.{SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE}
AS SELECT
    team_id,
    target_table,
    target_generation,
    hex(sipHash128(source_id, copy_id)) AS key_hash,
    captured_at,
    0 AS erased,
    -toInt64(toUnixTimestamp64Micro(captured_at)) AS _version
FROM {database}.{SHARDED_EVENT_SOURCE_RECEIPTS_TABLE}
"""


def _event_source_receipt_mv_sql(target_table: str, mv_name: str) -> str:
    database = settings.CLICKHOUSE_DATABASE
    target_generation = EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS[target_table]
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {mv_name}
TO {database}.{SHARDED_EVENT_SOURCE_RECEIPTS_TABLE}
AS SELECT
    team_id,
    {escape_clickhouse_string(target_table)} AS target_table,
    {escape_clickhouse_string(target_generation)} AS target_generation,
    source_id,
    copy_id,
    uuid AS event_uuid,
    inserted_at,
    {SOURCE_INSERTED_AT_VERSION} AS _source_inserted_at_version,
    now64() AS captured_at
FROM {database}.{target_table}
WHERE notEmpty(source_id) AND notEmpty(copy_id) AND team_id > 0
"""


def EVENT_SOURCE_RECEIPTS_MV_SQL() -> str:
    return _event_source_receipt_mv_sql(_EVENTS_DATA_TABLE, EVENT_SOURCE_RECEIPTS_MV)


def EVENTS_JSON_SOURCE_RECEIPTS_MV_SQL() -> str:
    return _event_source_receipt_mv_sql(EVENTS_JSON_DATA_TABLE, EVENTS_JSON_SOURCE_RECEIPTS_MV)
