from django.conf import settings

from posthog.clickhouse.kafka_engine import kafka_engine, kafka_num_consumers
from posthog.clickhouse.table_engines import Distributed, MergeTreeEngine, ReplicationScheme

from .log_attributes3 import TABLE_NAME as LOG_ATTRIBUTES3_TABLE_NAME

TABLE_NAME = "logs34"
KAFKA_TABLE_NAME = "kafka_logs_avro"
KAFKA_NAMED_COLLECTION = "warpstream_logs"
KAFKA_TOPIC = "clickhouse_logs"
KAFKA_GROUP = "clickhouse-logs-avro-new"


def LOGS34_TABLE_SQL() -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{TABLE_NAME}
(
    `time_bucket` DateTime MATERIALIZED toStartOfDay(timestamp),
    `original_expiry_timestamp` DateTime64(6),
    `uuid` String,
    `team_id` Int32,
    `trace_id` String,
    `span_id` String,
    `trace_flags` Int32,
    `timestamp` DateTime64(6) CODEC(DoubleDelta),
    `observed_timestamp` DateTime64(6),
    `created_at` DateTime64(6) MATERIALIZED now(),
    `body` String,
    `severity_text` LowCardinality(String),
    `severity_number` Int32,
    `service_name` LowCardinality(String),
    `resource_attributes` Map(LowCardinality(String), String),
    `resource_fingerprint` UInt64 MATERIALIZED cityHash64(resource_attributes),
    `instrumentation_scope` String,
    `event_name` String,
    `attributes_map_str` Map(LowCardinality(String), String),
    `level` String ALIAS severity_text,
    `mat_body_ipv4_matches` Array(String) ALIAS extractAll(body, '(\\d\\.((25[0-5]|(2[0-4]|1{0, 1}[0-9]){0, 1}[0-9])\\.){2, 2}([0-9]))'),
    `time_minute` DateTime ALIAS toStartOfMinute(timestamp),
    `attributes` Map(LowCardinality(String), String) ALIAS mapApply((k, v) -> (left(k, -5), v), attributes_map_str),
    `attributes_map_float` Map(LowCardinality(String), Float64) MATERIALIZED mapFilter((k, v) -> (v IS NOT NULL), mapApply((k, v) -> (concat(left(k, -5), '__float'), toFloat64OrNull(v)), attributes_map_str)),
    `attributes_map_datetime` Map(LowCardinality(String), DateTime64(6)) MATERIALIZED mapFilter((k, v) -> (v IS NOT NULL), mapApply((k, v) -> (concat(left(k, -5), '__datetime'), parseDateTimeBestEffortOrNull(v, 6)), attributes_map_str)),
    `_partition` UInt32,
    `_topic` String,
    `_offset` UInt64,
    `_bytes_uncompressed` UInt64,
    `_bytes_compressed` UInt64,
    `_record_count` UInt64,
    `pattern` String,
    `pattern_version` UInt8,
    `internal_source` LowCardinality(String) DEFAULT '',
    `auth_type` LowCardinality(String) DEFAULT '',
    `_source_topic` String,
    `_source_partition` UInt32,
    INDEX idx_severity_text_set severity_text TYPE set(10) GRANULARITY 1,
    INDEX idx_attributes_str_keys mapKeys(attributes_map_str) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_attributes_str_values mapValues(attributes_map_str) TYPE bloom_filter(0.001) GRANULARITY 1,
    INDEX idx_mat_body_ipv4_matches mat_body_ipv4_matches TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_body_ngram3 lower(body) TYPE ngrambf_v1(3, 25000, 2, 0) GRANULARITY 1,
    INDEX idx_uuid_bloom uuid TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_observed_minmax observed_timestamp TYPE minmax GRANULARITY 1,
    INDEX idx_timestamp_minmax timestamp TYPE minmax GRANULARITY 1,
    PROJECTION projection_aggregate_counts
    (
        SELECT
            team_id,
            time_bucket,
            toStartOfMinute(timestamp),
            service_name,
            severity_text,
            resource_fingerprint,
            count() AS event_count
        GROUP BY
            team_id,
            time_bucket,
            toStartOfMinute(timestamp),
            service_name,
            severity_text,
            resource_fingerprint
    )
)
ENGINE = {MergeTreeEngine(TABLE_NAME, replication_scheme=ReplicationScheme.REPLICATED)}
PARTITION BY toDate(original_expiry_timestamp)
PRIMARY KEY (team_id, time_bucket, service_name, resource_fingerprint, severity_text, timestamp)
ORDER BY (team_id, time_bucket, service_name, resource_fingerprint, severity_text, timestamp)
TTL original_expiry_timestamp
SETTINGS
    allow_experimental_reverse_key = 1,
    index_granularity_bytes = 104857600,
    index_granularity = 8192,
    ttl_only_drop_parts = 1,
    add_minmax_index_for_numeric_columns = 1,
    map_serialization_version = 'with_buckets'
"""


def LOGS_DISTRIBUTED_TABLE_SQL():
    return """
CREATE OR REPLACE TABLE {database}.logs_distributed AS {database}.{table_name} ENGINE = {engine}
""".format(
        engine=Distributed(
            data_table=TABLE_NAME,
            cluster=settings.CLICKHOUSE_LOGS_CLUSTER,
        ),
        database=settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE,
        table_name=TABLE_NAME,
    )


def WRITABLE_LOGS34_TABLE_SQL() -> str:
    # The write path for the Kafka MV, hosted on the ingestion nodes: a Distributed table over
    # the logs cluster's `logs34`. The columns are spelled out (rather than `AS logs34`) because
    # `logs34` is not local on the ingestion nodes — only this Distributed front is. Keep the column list
    # byte-identical to `LOGS34_TABLE_SQL` (indexes/projection are storage-only and omitted here).
    # `CLICKHOUSE_LOGS_WRITE_CLUSTER`, not `CLICKHOUSE_LOGS_CLUSTER`: the ingestion node reaches the logs
    # cluster under its own name, and the latter's default resolves to the data node from there.
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    return f"""
CREATE TABLE IF NOT EXISTS {db}.writable_logs34
(
    `time_bucket` DateTime MATERIALIZED toStartOfDay(timestamp),
    `original_expiry_timestamp` DateTime64(6),
    `uuid` String,
    `team_id` Int32,
    `trace_id` String,
    `span_id` String,
    `trace_flags` Int32,
    `timestamp` DateTime64(6) CODEC(DoubleDelta),
    `observed_timestamp` DateTime64(6),
    `created_at` DateTime64(6) MATERIALIZED now(),
    `body` String,
    `severity_text` LowCardinality(String),
    `severity_number` Int32,
    `service_name` LowCardinality(String),
    `resource_attributes` Map(LowCardinality(String), String),
    `resource_fingerprint` UInt64 MATERIALIZED cityHash64(resource_attributes),
    `instrumentation_scope` String,
    `event_name` String,
    `attributes_map_str` Map(LowCardinality(String), String),
    `level` String ALIAS severity_text,
    `mat_body_ipv4_matches` Array(String) ALIAS extractAll(body, '(\\d\\.((25[0-5]|(2[0-4]|1{0, 1}[0-9]){0, 1}[0-9])\\.){2, 2}([0-9]))'),
    `time_minute` DateTime ALIAS toStartOfMinute(timestamp),
    `attributes` Map(LowCardinality(String), String) ALIAS mapApply((k, v) -> (left(k, -5), v), attributes_map_str),
    `attributes_map_float` Map(LowCardinality(String), Float64) MATERIALIZED mapFilter((k, v) -> (v IS NOT NULL), mapApply((k, v) -> (concat(left(k, -5), '__float'), toFloat64OrNull(v)), attributes_map_str)),
    `attributes_map_datetime` Map(LowCardinality(String), DateTime64(6)) MATERIALIZED mapFilter((k, v) -> (v IS NOT NULL), mapApply((k, v) -> (concat(left(k, -5), '__datetime'), parseDateTimeBestEffortOrNull(v, 6)), attributes_map_str)),
    `_partition` UInt32,
    `_topic` String,
    `_offset` UInt64,
    `_bytes_uncompressed` UInt64,
    `_bytes_compressed` UInt64,
    `_record_count` UInt64,
    `pattern` String,
    `pattern_version` UInt8,
    `internal_source` LowCardinality(String) DEFAULT '',
    `auth_type` LowCardinality(String) DEFAULT '',
    `_source_topic` String,
    `_source_partition` UInt32
)
ENGINE = {Distributed(data_table=TABLE_NAME, cluster=settings.CLICKHOUSE_LOGS_WRITE_CLUSTER)}
SETTINGS background_insert_batch = 1
"""


def LOGS34_TO_LOG_ATTRIBUTES3_MV():
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{TABLE_NAME}_to_log_attributes3 TO {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{LOG_ATTRIBUTES3_TABLE_NAME}
(
    `team_id` Int32,
    `time_bucket` DateTime64(0),
    `original_expiry_time_bucket` DateTime64(0),
    `service_name` LowCardinality(String),
    `resource_fingerprint` UInt64,
    `attribute_key` LowCardinality(String),
    `attribute_value` String,
    `attribute_type` LowCardinality(String),
    `severity_text` LowCardinality(String),
    `attribute_count` SimpleAggregateFunction(sum, UInt64)
)
AS SELECT
    team_id,
    time_bucket,
    original_expiry_time_bucket,
    service_name,
    resource_fingerprint,
    attribute_key,
    attribute_value,
    attribute_type,
    severity_text,
    attribute_count
FROM
(
    SELECT
        team_id AS team_id,
        toStartOfInterval(timestamp, toIntervalMinute(10)) AS time_bucket,
        toStartOfInterval(original_expiry_timestamp, toIntervalMinute(10)) AS original_expiry_time_bucket,
        service_name AS service_name,
        resource_fingerprint,
        severity_text AS severity_text,
        mapFilter((k, v) -> ((length(k) < 256) AND (length(v) < 256)), attributes) AS attributes,
        arrayJoin(attributes) AS attribute,
        'log' AS attribute_type,
        attribute.1 AS attribute_key,
        attribute.2 AS attribute_value,
        sumSimpleState(1) AS attribute_count
    FROM {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{TABLE_NAME}
    GROUP BY
        team_id,
        time_bucket,
        original_expiry_time_bucket,
        service_name,
        resource_fingerprint,
        severity_text,
        attributes
)
"""


def LOGS34_TO_RESOURCE_ATTRIBUTES3_MV():
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{TABLE_NAME}_to_resource_attributes3 TO {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{LOG_ATTRIBUTES3_TABLE_NAME}
(
    `team_id` Int32,
    `time_bucket` DateTime64(0),
    `original_expiry_time_bucket` DateTime64(0),
    `service_name` LowCardinality(String),
    `resource_fingerprint` UInt64,
    `attribute_key` LowCardinality(String),
    `attribute_value` String,
    `attribute_type` LowCardinality(String),
    `severity_text` LowCardinality(String),
    `attribute_count` SimpleAggregateFunction(sum, UInt64)
)
AS SELECT
    team_id,
    time_bucket,
    original_expiry_time_bucket,
    service_name,
    resource_fingerprint,
    attribute_key,
    attribute_value,
    attribute_type,
    severity_text,
    attribute_count
FROM
(
    SELECT
        team_id AS team_id,
        toStartOfInterval(timestamp, toIntervalMinute(10)) AS time_bucket,
        toStartOfInterval(original_expiry_timestamp, toIntervalMinute(10)) AS original_expiry_time_bucket,
        service_name AS service_name,
        resource_fingerprint,
        severity_text AS severity_text,
        arrayJoin(resource_attributes) AS attribute,
        'resource' AS attribute_type,
        attribute.1 AS attribute_key,
        attribute.2 AS attribute_value,
        sumSimpleState(1) AS attribute_count
    FROM {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{TABLE_NAME}
    GROUP BY
        team_id,
        time_bucket,
        original_expiry_time_bucket,
        service_name,
        resource_fingerprint,
        severity_text,
        resource_attributes
)
"""


def KAFKA_LOGS_AVRO_TABLE_SQL():
    return f"""
CREATE TABLE IF NOT EXISTS {settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.{KAFKA_TABLE_NAME}
(
    `uuid` String,
    `trace_id` String,
    `span_id` String,
    `trace_flags` Int32,
    `timestamp` DateTime64(6),
    `observed_timestamp` DateTime64(6),
    `body` String,
    `severity_text` String,
    `severity_number` Int32,
    `service_name` String,
    `resource_attributes` Map(LowCardinality(String), String),
    `instrumentation_scope` String,
    `event_name` String,
    `attributes` Map(LowCardinality(String), String),
    `retention_days` Nullable(Int32),
    `pattern` Nullable(String),
    `pattern_version` Nullable(Int32)
)
ENGINE = {kafka_engine(topic=KAFKA_TOPIC, group=KAFKA_GROUP, serialization="Avro", named_collection=KAFKA_NAMED_COLLECTION)}
SETTINGS
    kafka_skip_broken_messages = 100,
    kafka_num_consumers = {kafka_num_consumers(4)},
    kafka_poll_timeout_ms = 3000,
    kafka_poll_max_batch_size = 1000,
    kafka_thread_per_consumer = 1,
    input_format_avro_allow_missing_fields = 1
"""


# Migrations before 0361 pass `internal_source=False`, because the column does not exist yet on a
# database that upgrades through them. 0361 adds it to every table and then rebuilds each view.
_INTERNAL_SOURCE_TYPE = "    `internal_source` LowCardinality(String)"
# Migrations before 0394 pass `auth_type=False` for the same reason.
_AUTH_TYPE_TYPE = "    `auth_type` LowCardinality(String)"
# Migrations before 0403 pass `source_partition=False` for the same reason. 0403 adds the columns.
_SOURCE_PARTITION_TYPES = "    `_source_topic` String,\n    `_source_partition` UInt32"


def KAFKA_LOGS34_AVRO_MV_SELECT(
    *, internal_source: bool = True, auth_type: bool = True, source_partition: bool = True
) -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    # The logs consumer removes any incoming `internal-source` or `auth-type` header, so each column holds only a value the consumer set.
    internal_source_column = (
        ",\n    _headers.value[indexOf(_headers.name, 'internal-source')] AS internal_source" if internal_source else ""
    )
    auth_type_column = ",\n    _headers.value[indexOf(_headers.name, 'auth-type')] AS auth_type" if auth_type else ""
    source_partition_columns = (
        ",\n    _headers.value[indexOf(_headers.name, 'source_topic')] AS _source_topic,"
        "\n    toUInt32OrZero(_headers.value[indexOf(_headers.name, 'source_partition')]) AS _source_partition"
        if source_partition
        else ""
    )
    return f"""SELECT
    uuid,
    trace_id,
    span_id,
    trace_flags,
    timestamp,
    observed_timestamp,
    body,
    severity_text,
    severity_number,
    service_name,
    instrumentation_scope,
    event_name,
    mapSort(mapApply((k, v) -> (concat(k, '__str'), JSONExtractString(v)), attributes)) AS attributes_map_str,
    mapSort(mapApply((k, v) -> (k, JSONExtractString(v)), resource_attributes)) AS resource_attributes,
    toInt32OrZero(_headers.value[indexOf(_headers.name, 'team_id')]) AS team_id,
    timestamp + toIntervalDay(if((retention_days IS NOT NULL) AND (retention_days > 0), retention_days, toInt32OrDefault(_headers.value[indexOf(_headers.name, 'retention-days')], toInt32(15)))) AS original_expiry_timestamp,
    _partition,
    _topic,
    _offset,
    toInt64OrDefault(_headers.value[indexOf(_headers.name, 'record_count')], toInt64(1)) AS _record_count,
    toInt64OrNull(_headers.value[indexOf(_headers.name, 'bytes_uncompressed')]) / _record_count AS _bytes_uncompressed,
    toInt64OrNull(_headers.value[indexOf(_headers.name, 'bytes_compressed')]) / _record_count AS _bytes_compressed,
    ifNull(pattern, '') AS pattern,
    toUInt8(ifNull(pattern_version, 0)) AS pattern_version{internal_source_column}{auth_type_column}{source_partition_columns}
FROM {db}.{KAFKA_TABLE_NAME}"""


def KAFKA_LOGS34_AVRO_MV(
    to_table: str = TABLE_NAME, *, internal_source: bool = True, auth_type: bool = True, source_partition: bool = True
) -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    # `to_table` defaults to `logs34` so the historical migration 0280 (which creates this MV on the
    # logs nodes, where `logs34` is local) keeps working when replayed. Migrations 0305, 0359 and 0361 pass
    # `writable_logs34` — the Distributed(logs, posthog, logs34) table on the ingestion nodes —
    # because `logs34` itself is not local there.
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.kafka_logs34_avro_mv TO {db}.{to_table}
(
    `uuid` String,
    `trace_id` String,
    `span_id` String,
    `trace_flags` Int32,
    `timestamp` DateTime64(6),
    `observed_timestamp` DateTime64(6),
    `body` String,
    `severity_text` String,
    `severity_number` Int32,
    `service_name` String,
    `instrumentation_scope` String,
    `event_name` String,
    `attributes_map_str` Map(String, String),
    `resource_attributes` Map(String, String),
    `team_id` Int32,
    `original_expiry_timestamp` DateTime64(6),
    `_partition` UInt64,
    `_topic` LowCardinality(String),
    `_offset` UInt64,
    `_record_count` Int64,
    `_bytes_uncompressed` Nullable(Int64),
    `_bytes_compressed` Nullable(Int64),
    `pattern` String,
    `pattern_version` UInt8{"," + chr(10) + _INTERNAL_SOURCE_TYPE if internal_source else ""}{"," + chr(10) + _AUTH_TYPE_TYPE if auth_type else ""}{"," + chr(10) + _SOURCE_PARTITION_TYPES if source_partition else ""}
)
AS {KAFKA_LOGS34_AVRO_MV_SELECT(internal_source=internal_source, auth_type=auth_type, source_partition=source_partition)}
"""


# Bucket and series columns shared by the volume and pattern rollups, so their
# series stay comparable one to one. They group rows exactly like _rollup_sql in
# products/logs/backend/temporal/volume_tick/aggregation.py, which carries the
# reasoning for the environment fallback and severity lowercasing. The 300s grid
# literal is frozen into each MV's DDL at migration time; BUCKET_SECONDS there
# must stay equal to it or the detector reads buckets these MVs never write.
_LOGS34_SERIES_KEY_COLUMNS = """        team_id,
        toStartOfInterval(timestamp, toIntervalSecond(300), 'UTC') AS time_bucket,
        service_name,
        if(
            resource_attributes['k8s.namespace.name'] != '',
            resource_attributes['k8s.namespace.name'],
            resource_attributes['service.namespace']
        ) AS namespace,
        if(
            resource_attributes['deployment.environment.name'] != '',
            resource_attributes['deployment.environment.name'],
            if(
                resource_attributes['deployment.environment'] != '',
                resource_attributes['deployment.environment'],
                resource_attributes['env']
            )
        ) AS environment,
        lower(severity_text) AS severity_text"""


# `retention_days` is a measure folded into each rollup group, not a dimension.
# It rounds the lifetime from the bucket to the raw expiry up to whole days, so
# event-time skew and bucket rounding cannot expire the rollup before its logs.
# Microseconds preserve fractional-second expiries. The 3650-day guard sits above
# the product's retention ceiling and bounds corrupt expiries. Max keeps mixed
# retentions as long as the latest expiry.
_LOGS34_RETENTION_DAYS_COLUMN = """        toUInt16(least(intDiv(greatest(dateDiff('microsecond', time_bucket, original_expiry_timestamp), 0) + 86399999999, 86400000000), 3650)) AS retention_days"""


def LOGS34_TO_VOLUME_BUCKETS_MV_SELECT(*, internal_source: bool = True):
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    outer = "\n    internal_source," if internal_source else ""
    inner = "\n        internal_source," if internal_source else ""
    group = ", internal_source" if internal_source else ""
    return f"""SELECT
    team_id,
    time_bucket,
    service_name,
    namespace,
    environment,
    severity_text,{outer}
    maxSimpleState(retention_days) AS retention_days,
    sumSimpleState(1) AS log_count
FROM
(
    SELECT
{_LOGS34_SERIES_KEY_COLUMNS},{inner}
{_LOGS34_RETENTION_DAYS_COLUMN}
    FROM {db}.{TABLE_NAME}
)
GROUP BY team_id, time_bucket, service_name, namespace, environment, severity_text{group}"""


def LOGS34_TO_VOLUME_BUCKETS_MV(*, internal_source: bool = True):
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.logs34_to_volume_buckets TO {db}.logs_volume_buckets
(
    `team_id` Int32,
    `time_bucket` DateTime('UTC'),
    `service_name` LowCardinality(String),
    `namespace` LowCardinality(String),
    `environment` LowCardinality(String),
    `severity_text` LowCardinality(String),{chr(10) + _INTERNAL_SOURCE_TYPE + "," if internal_source else ""}
    `retention_days` SimpleAggregateFunction(max, UInt16),
    `log_count` SimpleAggregateFunction(sum, UInt64)
)
AS {LOGS34_TO_VOLUME_BUCKETS_MV_SELECT(internal_source=internal_source)}
"""


def LOGS34_TO_PATTERN_BUCKETS_MV_SELECT(*, internal_source: bool = True) -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    outer = "\n    internal_source," if internal_source else ""
    inner = "\n        internal_source," if internal_source else ""
    group = ", internal_source" if internal_source else ""
    # `pattern_version = 0` marks a row the ingestion consumer never stamped. Those
    # rows would all collapse into one empty-pattern bucket per series, so they are
    # dropped. The filter is on the version, not on `pattern != ''`, because a
    # stamped empty body also yields an empty pattern, and that is a real shape.
    return f"""SELECT
    team_id,
    time_bucket,
    service_name,
    namespace,
    environment,
    severity_text,
    pattern_version,
    pattern,{outer}
    maxSimpleState(retention_days) AS retention_days,
    sumSimpleState(1) AS log_count
FROM
(
    SELECT
{_LOGS34_SERIES_KEY_COLUMNS},
        pattern_version,
        pattern,{inner}
{_LOGS34_RETENTION_DAYS_COLUMN}
    FROM {db}.{TABLE_NAME}
    WHERE pattern_version != 0
)
GROUP BY team_id, time_bucket, service_name, namespace, environment, severity_text, pattern_version, pattern{group}"""


def LOGS34_TO_PATTERN_BUCKETS_MV(*, internal_source: bool = True) -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.logs34_to_pattern_buckets TO {db}.logs_pattern_buckets
(
    `team_id` Int32,
    `time_bucket` DateTime('UTC'),
    `service_name` LowCardinality(String),
    `namespace` LowCardinality(String),
    `environment` LowCardinality(String),
    `severity_text` LowCardinality(String),
    `pattern_version` UInt8,
    `pattern` String,{chr(10) + _INTERNAL_SOURCE_TYPE + "," if internal_source else ""}
    `retention_days` SimpleAggregateFunction(max, UInt16),
    `log_count` SimpleAggregateFunction(sum, UInt64)
)
AS {LOGS34_TO_PATTERN_BUCKETS_MV_SELECT(internal_source=internal_source)}
"""


def KAFKA_LOGS_AVRO_KAFKA_METRICS_MV_SELECT() -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    # Each row counts toward the clickhouse_logs partition and the logs_ingestion partition it came
    # from, because both topics use random partitioning and the lag checkpoint needs both. A row
    # without the source header has an empty source topic, and the WHERE skips it. The source
    # offset is not known, so it counts as 0.
    return f"""SELECT
    kafka_partition AS _partition,
    kafka_topic AS _topic,
    maxSimpleState(kafka_offset) AS max_offset,
    maxSimpleState(observed_timestamp) AS max_observed_timestamp,
    maxSimpleState(timestamp) AS max_timestamp,
    maxSimpleState(now()) AS max_created_at,
    maxSimpleState(now() - observed_timestamp) AS max_lag
FROM
(
    SELECT
        kafka_source.1 AS kafka_topic,
        kafka_source.2 AS kafka_partition,
        kafka_source.3 AS kafka_offset,
        observed_timestamp,
        timestamp
    FROM {db}.{TABLE_NAME}
    ARRAY JOIN [(_topic, _partition, _offset), (_source_topic, _source_partition, 0)] AS kafka_source
    WHERE kafka_topic != ''
)
GROUP BY kafka_partition, kafka_topic"""


def KAFKA_LOGS_AVRO_KAFKA_METRICS_MV() -> str:
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.kafka_logs_avro_kafka_metrics_mv TO {db}.logs_kafka_metrics
(
    `_partition` UInt32,
    `_topic` String,
    `max_offset` SimpleAggregateFunction(max, UInt64),
    `max_observed_timestamp` SimpleAggregateFunction(max, DateTime64(6)),
    `max_timestamp` SimpleAggregateFunction(max, DateTime64(6)),
    `max_created_at` SimpleAggregateFunction(max, DateTime),
    `max_lag` SimpleAggregateFunction(max, Decimal(18, 6))
)
AS {KAFKA_LOGS_AVRO_KAFKA_METRICS_MV_SELECT()}
"""


def KAFKA_LOGS_AVRO_BILLING_METRICS_MV():
    db = settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.kafka_logs_avro_billing_metrics_mv TO {db}.logs_billing_metrics
(
    `team_id` Int32,
    `time_bucket` DateTime,
    `service_name` LowCardinality(String),
    `bytes_uncompressed` SimpleAggregateFunction(sum, Float64),
    `bytes_compressed` SimpleAggregateFunction(sum, Float64),
    `record_count` SimpleAggregateFunction(sum, UInt64)
)
AS SELECT
    team_id,
    time_bucket,
    service_name,
    sumSimpleState(_bytes_uncompressed) AS bytes_uncompressed,
    sumSimpleState(_bytes_compressed) AS bytes_compressed,
    sumSimpleState(1) AS record_count
FROM
(
    SELECT
        team_id,
        toStartOfInterval(timestamp, toIntervalMinute(1)) AS time_bucket,
        service_name AS service_name,
        _bytes_uncompressed,
        _bytes_compressed
    FROM {db}.{TABLE_NAME}
)
GROUP BY team_id, time_bucket, service_name
"""
