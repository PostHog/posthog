from collections.abc import Callable

from django.conf import settings

from posthog.clickhouse.kafka_engine import (
    CONSUMER_GROUP_EMAIL_STATUS,
    CONSUMER_GROUP_EMAIL_STATUS_EVENTS,
    KAFKA_COLUMNS_WITH_PARTITION,
    kafka_engine,
    ttl_period,
)
from posthog.clickhouse.table_engines import Distributed, MergeTreeEngine, ReplacingMergeTree, ReplicationScheme
from posthog.kafka_client.topics import KAFKA_EMAIL_STATUS

EMAIL_STATUS_RETENTION_DAYS = 30
EMAIL_STATUS_TTL_DAYS = EMAIL_STATUS_RETENTION_DAYS + 1

EMAIL_STATUS_TABLE = "email_status"
EMAIL_STATUS_DATA_TABLE = f"{EMAIL_STATUS_TABLE}_data"
KAFKA_EMAIL_STATUS_TABLE = f"kafka_{EMAIL_STATUS_TABLE}"
EMAIL_STATUS_MV_TABLE = f"{EMAIL_STATUS_TABLE}_mv"

EMAIL_STATUS_EVENTS_TABLE = "email_status_events"
EMAIL_STATUS_EVENTS_DATA_TABLE = f"{EMAIL_STATUS_EVENTS_TABLE}_data"
EMAIL_STATUS_EVENTS_MV_TABLE = f"{EMAIL_STATUS_EVENTS_TABLE}_mv"
KAFKA_EMAIL_STATUS_EVENTS_TABLE = f"kafka_{EMAIL_STATUS_EVENTS_TABLE}"

EMAIL_ENGAGEMENT_STATUSES = ("opened", "clicked")

EMAIL_UNTRACKED_REASON = "untracked"
EMAIL_CLICKS_UNTRACKED_REASON = "clicks_untracked"
EMAIL_STATUS_SHOWN_REASON = (
    f"if(status = 'sent' AND reason IN ('{EMAIL_UNTRACKED_REASON}', '{EMAIL_CLICKS_UNTRACKED_REASON}'), '', reason)"
)


EMAIL_STATUS_KAFKA_COLUMNS = """
    team_id Int64,
    message_id UUID,
    status LowCardinality(String),
    version UInt64,
    created_at DateTime64(6, 'UTC'),
    status_at DateTime64(6, 'UTC'),
    reason String
""".strip()

_EMAIL_STATUS_EVENTS_KAFKA_COLUMNS_0380 = f"""
    {EMAIL_STATUS_KAFKA_COLUMNS},
    recipient String,
    function_id String,
    sending_domain LowCardinality(String),
    scheduled_at Nullable(DateTime64(6, 'UTC'))
""".strip()
EMAIL_STATUS_EVENTS_KAFKA_COLUMNS = f"""
    {_EMAIL_STATUS_EVENTS_KAFKA_COLUMNS_0380},
    provider_message_id String
""".strip()


EMAIL_STATUS_DATA_TABLE_SQL = lambda: (
    f"""
CREATE TABLE IF NOT EXISTS {EMAIL_STATUS_DATA_TABLE}
(
    {EMAIL_STATUS_KAFKA_COLUMNS}
    {KAFKA_COLUMNS_WITH_PARTITION}
)
ENGINE = {ReplacingMergeTree(EMAIL_STATUS_DATA_TABLE, ver="version", replication_scheme=ReplicationScheme.REPLICATED)}
PARTITION BY toYYYYMMDD(created_at)
ORDER BY (team_id, message_id)
{ttl_period("created_at", EMAIL_STATUS_TTL_DAYS, unit="DAY")}
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1
"""
)


DISTRIBUTED_EMAIL_STATUS_TABLE_SQL = lambda: (
    f"""
CREATE TABLE IF NOT EXISTS {EMAIL_STATUS_TABLE}
(
    {EMAIL_STATUS_KAFKA_COLUMNS}
    {KAFKA_COLUMNS_WITH_PARTITION}
)
ENGINE = {Distributed(data_table=EMAIL_STATUS_DATA_TABLE, cluster=settings.CLICKHOUSE_AUX_CLUSTER)}
"""
)


def _kafka_email_status_table_sql(table: str, columns: str, group: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table}
(
    {columns}
)
ENGINE = {
        kafka_engine(
            topic=KAFKA_EMAIL_STATUS,
            group=group,
            named_collection=settings.CLICKHOUSE_KAFKA_WARPSTREAM_CYCLOTRON_NAMED_COLLECTION,
        )
    }
SETTINGS kafka_skip_broken_messages = 100,
         kafka_num_consumers = 1,
         kafka_thread_per_consumer = 1,
         kafka_poll_timeout_ms = 10000,
         kafka_max_block_size = 100000
"""


KAFKA_EMAIL_STATUS_TABLE_SQL = lambda: _kafka_email_status_table_sql(
    KAFKA_EMAIL_STATUS_TABLE, EMAIL_STATUS_KAFKA_COLUMNS, CONSUMER_GROUP_EMAIL_STATUS
)

KAFKA_EMAIL_STATUS_EVENTS_TABLE_SQL = lambda: _kafka_email_status_table_sql(
    KAFKA_EMAIL_STATUS_EVENTS_TABLE, EMAIL_STATUS_EVENTS_KAFKA_COLUMNS, CONSUMER_GROUP_EMAIL_STATUS_EVENTS
)
KAFKA_EMAIL_STATUS_EVENTS_TABLE_SQL_0380: Callable[[], str] = lambda: _kafka_email_status_table_sql(
    KAFKA_EMAIL_STATUS_EVENTS_TABLE, _EMAIL_STATUS_EVENTS_KAFKA_COLUMNS_0380, CONSUMER_GROUP_EMAIL_STATUS_EVENTS
)


EMAIL_STATUS_MV_QUERY = lambda: (
    f"""
SELECT
    team_id,
    message_id,
    status,
    version,
    created_at,
    status_at,
    reason,
    _timestamp,
    _offset,
    _partition
FROM {KAFKA_EMAIL_STATUS_TABLE}
WHERE status NOT IN {EMAIL_ENGAGEMENT_STATUSES}
"""
)

EMAIL_STATUS_MV_SQL = lambda: (
    f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {EMAIL_STATUS_MV_TABLE}
TO {EMAIL_STATUS_DATA_TABLE}
AS {EMAIL_STATUS_MV_QUERY()}"""
)

ALTER_EMAIL_STATUS_MV_QUERY_SQL = lambda: f"ALTER TABLE {EMAIL_STATUS_MV_TABLE} MODIFY QUERY {EMAIL_STATUS_MV_QUERY()}"


_PROVIDER_MESSAGE_ID_INDEX = "provider_message_id_idx provider_message_id TYPE bloom_filter(0.01) GRANULARITY 4"


EMAIL_STATUS_EVENTS_DATA_TABLE_SQL = lambda: (
    f"""
CREATE TABLE IF NOT EXISTS {EMAIL_STATUS_EVENTS_DATA_TABLE}
(
    {EMAIL_STATUS_EVENTS_KAFKA_COLUMNS}
    {KAFKA_COLUMNS_WITH_PARTITION},
    INDEX {_PROVIDER_MESSAGE_ID_INDEX}
)
ENGINE = {MergeTreeEngine(EMAIL_STATUS_EVENTS_DATA_TABLE, replication_scheme=ReplicationScheme.REPLICATED)}
PARTITION BY toYYYYMMDD(created_at)
ORDER BY (team_id, created_at, message_id, status_at)
{ttl_period("created_at", EMAIL_STATUS_TTL_DAYS, unit="DAY")}
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1
"""
)


DISTRIBUTED_EMAIL_STATUS_EVENTS_TABLE_SQL = lambda: (
    f"""
CREATE TABLE IF NOT EXISTS {EMAIL_STATUS_EVENTS_TABLE}
(
    {EMAIL_STATUS_EVENTS_KAFKA_COLUMNS}
    {KAFKA_COLUMNS_WITH_PARTITION}
)
ENGINE = {Distributed(data_table=EMAIL_STATUS_EVENTS_DATA_TABLE, cluster=settings.CLICKHOUSE_AUX_CLUSTER)}
"""
)


_EMAIL_STATUS_EVENTS_MV_COLUMNS_0380 = (
    "team_id, message_id, status, version, created_at, status_at, reason, recipient, function_id, sending_domain, "
    "scheduled_at"
)


def _email_status_events_mv_sql(columns: str) -> str:
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {EMAIL_STATUS_EVENTS_MV_TABLE}
TO {EMAIL_STATUS_EVENTS_DATA_TABLE}
AS SELECT {columns}, _timestamp, _offset, _partition
FROM {KAFKA_EMAIL_STATUS_EVENTS_TABLE}
"""


EMAIL_STATUS_EVENTS_MV_SQL = lambda: _email_status_events_mv_sql(
    f"{_EMAIL_STATUS_EVENTS_MV_COLUMNS_0380}, provider_message_id"
)
EMAIL_STATUS_EVENTS_MV_SQL_0380: Callable[[], str] = lambda: _email_status_events_mv_sql(
    _EMAIL_STATUS_EVENTS_MV_COLUMNS_0380
)


DROP_EMAIL_STATUS_EVENTS_MV_SQL = lambda: f"DROP TABLE IF EXISTS {EMAIL_STATUS_EVENTS_MV_TABLE}"
DROP_KAFKA_EMAIL_STATUS_EVENTS_TABLE_SQL = lambda: f"DROP TABLE IF EXISTS {KAFKA_EMAIL_STATUS_EVENTS_TABLE}"

_ADD_SCHEDULED_AT_SQL = "ADD COLUMN IF NOT EXISTS scheduled_at Nullable(DateTime64(6, 'UTC')) AFTER sending_domain"
ADD_SCHEDULED_AT_TO_EMAIL_STATUS_EVENTS_DATA_SQL = lambda: (
    f"ALTER TABLE {EMAIL_STATUS_EVENTS_DATA_TABLE} {_ADD_SCHEDULED_AT_SQL}"
)
ADD_SCHEDULED_AT_TO_EMAIL_STATUS_EVENTS_SQL = lambda: f"ALTER TABLE {EMAIL_STATUS_EVENTS_TABLE} {_ADD_SCHEDULED_AT_SQL}"

_ADD_PROVIDER_MESSAGE_ID_SQL = "ADD COLUMN IF NOT EXISTS provider_message_id String AFTER scheduled_at"
ADD_PROVIDER_MESSAGE_ID_TO_EMAIL_STATUS_EVENTS_DATA_SQL = (
    f"ALTER TABLE {EMAIL_STATUS_EVENTS_DATA_TABLE} {_ADD_PROVIDER_MESSAGE_ID_SQL}, "
    f"ADD INDEX IF NOT EXISTS {_PROVIDER_MESSAGE_ID_INDEX} SETTINGS alter_sync = 2"
)
ADD_PROVIDER_MESSAGE_ID_TO_EMAIL_STATUS_EVENTS_SQL = (
    f"ALTER TABLE {EMAIL_STATUS_EVENTS_TABLE} {_ADD_PROVIDER_MESSAGE_ID_SQL}"
)
