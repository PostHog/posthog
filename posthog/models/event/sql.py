from django.conf import settings

from posthog.hogql.escape_sql import escape_clickhouse_identifier, escape_clickhouse_string

from posthog.clickhouse.base_sql import COPY_ROWS_BETWEEN_TEAMS_BASE_SQL
from posthog.clickhouse.cluster import ON_CLUSTER_CLAUSE

# The events-JSON schema declarations (table names, JSON subcolumn types, index DDL) live in the
# Django-free posthog.clickhouse.events_json module so the HogQL engine can use them without
# booting Django; re-exported here for existing callers.
from posthog.clickhouse.events_json import (
    DISTRIBUTED_EVENTS_JSON_TABLE,
    EVENTS_JSON_DATA_TABLE,
    EVENTS_JSON_DATA_TABLE_INDEXES,
    EVENTS_JSON_INDEXED_PROPERTY_NAMES,  # noqa: F401
    EVENTS_JSON_INSERT_SETTINGS,
    EVENTS_JSON_RECENT_MV,
    EVENTS_JSON_RECENT_TABLE,
    EVENTS_PROPERTIES_JSON_MAX_DYNAMIC_PATHS,
    EVENTS_PROPERTIES_JSON_SUBCOLUMNS,
    KAFKA_EVENTS_JSON_RECENT_TABLE,
    KAFKA_EVENTS_NATIVE_JSON_TABLE,
    PERSON_PROPERTIES_JSON_MAX_DYNAMIC_PATHS,
    PERSON_PROPERTIES_JSON_SUBCOLUMNS,
    SHARDED_EVENTS_JSON_RECENT_TABLE,
    TEMPORARY_PROPERTIES_JSON_TYPE,
    UNPARSEABLE_PROPERTIES_KEY,
    WRITABLE_EVENTS_JSON_RECENT_TABLE,
    WRITABLE_EVENTS_JSON_TABLE,
)
from posthog.clickhouse.indexes import index_by_kafka_timestamp
from posthog.clickhouse.kafka_engine import (
    CONSUMER_GROUP_EVENTS_JSON,
    CONSUMER_GROUP_EVENTS_JSON_NATIVE_JSON,
    CONSUMER_GROUP_EVENTS_JSON_RECENT,
    CONSUMER_GROUP_EVENTS_JSON_WS,
    KAFKA_COLUMNS,
    STORAGE_POLICY,
    kafka_engine,
    trim_quotes_expr,
)
from posthog.clickhouse.property_groups import property_groups
from posthog.clickhouse.table_engines import Distributed, ReplacingMergeTree, ReplicationScheme
from posthog.kafka_client.topics import KAFKA_EVENTS_JSON


def EVENTS_DATA_TABLE():
    return "sharded_events"


def WRITABLE_EVENTS_DATA_TABLE():
    return "writable_events"


def _json_column_type(subcolumns: dict[str, str], max_dynamic_paths: int) -> str:
    explicit_paths = ", ".join(
        f"{escape_clickhouse_identifier(name)} {column_type}" for name, column_type in subcolumns.items()
    )
    return f"JSON(max_dynamic_paths = {max_dynamic_paths}, {explicit_paths})"


def EVENTS_PROPERTIES_JSON_TYPE() -> str:
    return _json_column_type(EVENTS_PROPERTIES_JSON_SUBCOLUMNS, EVENTS_PROPERTIES_JSON_MAX_DYNAMIC_PATHS)


def PERSON_PROPERTIES_JSON_TYPE() -> str:
    return _json_column_type(PERSON_PROPERTIES_JSON_SUBCOLUMNS, PERSON_PROPERTIES_JSON_MAX_DYNAMIC_PATHS)


def json_property_presence_expr(column: str, prop: str) -> str:
    """SQL predicate testing whether a (possibly dotted) property path is present in a native-JSON
    events column, for deletion/mutation predicates that run against the JSON events tables.

    Follows the materialized-column rule that an empty value is absent: a path is present when its text is not
    empty. The cleaner stores an object or array as a string of its JSON text, so a key inside one is looked up in
    that text. ClickHouse's JSONHas() cannot be used directly on a JSON-typed column, because it does not see typed
    paths there.
    """
    if column not in ("properties", "person_properties", "temporary_properties"):
        raise ValueError(f"unsupported JSON events column: {column}")
    if column == "properties" and prop.startswith("$feature/"):
        key = escape_clickhouse_string(prop.removeprefix("$feature/"))
        return f"mapContains(properties.`$feature_flags`, {key})"
    head, *tail = prop.split(".")
    path = f"{escape_clickhouse_identifier(column)}.{escape_clickhouse_identifier(head)}"
    is_feature_flags_map = column == "properties" and head == "$feature_flags"
    if not tail:
        return f"notEmpty({path})" if is_feature_flags_map else f"notEmpty(ifNull(toString({path}), ''))"
    document = f"toJSONString({path})" if is_feature_flags_map else f"ifNull(toString({path}), '')"
    return f"JSONHas({document}, {', '.join(escape_clickhouse_string(part) for part in tail)})"


def TRUNCATE_EVENTS_TABLE_SQL():
    return f"TRUNCATE TABLE IF EXISTS {EVENTS_DATA_TABLE()} {ON_CLUSTER_CLAUSE()}"


def TRUNCATE_EVENTS_JSON_TABLE_SQL():
    return f"TRUNCATE TABLE IF EXISTS {EVENTS_JSON_DATA_TABLE} {ON_CLUSTER_CLAUSE()}"


def DROP_EVENTS_TABLE_SQL():
    return f"DROP TABLE IF EXISTS {EVENTS_DATA_TABLE()} {ON_CLUSTER_CLAUSE()}"


DROP_DISTRIBUTED_EVENTS_TABLE_SQL = f"DROP TABLE IF EXISTS events {ON_CLUSTER_CLAUSE()}"

INSERTED_AT_COLUMN = ", inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT NOW64()"
INSERTED_AT_NOT_NULLABLE_COLUMN = ", inserted_at DateTime64(6, 'UTC') DEFAULT NOW64()"
KAFKA_CONSUMER_BREADCRUMBS_COLUMN = ", consumer_breadcrumbs Array(String)"
EVENT_SOURCE_IDENTITY_COLUMNS = ", source_id String, copy_id String"
EVENTS_JSON_SOURCE_IDENTITY_COLUMNS = "\n    , source_id String\n    , copy_id String"

EVENTS_TABLE_BASE_SQL = """
CREATE TABLE IF NOT EXISTS {table_name} {on_cluster_clause}
(
    uuid UUID,
    event VARCHAR,
    properties VARCHAR CODEC(ZSTD(3)),
    timestamp DateTime64(6, 'UTC'),
    team_id Int64,
    distinct_id VARCHAR,
    elements_chain VARCHAR,
    created_at DateTime64(6, 'UTC'),
    person_id UUID,
    person_created_at DateTime64,
    person_properties VARCHAR Codec(ZSTD(3)),
    group0_properties VARCHAR Codec(ZSTD(3)),
    group1_properties VARCHAR Codec(ZSTD(3)),
    group2_properties VARCHAR Codec(ZSTD(3)),
    group3_properties VARCHAR Codec(ZSTD(3)),
    group4_properties VARCHAR Codec(ZSTD(3)),
    group0_created_at DateTime64,
    group1_created_at DateTime64,
    group2_created_at DateTime64,
    group3_created_at DateTime64,
    group4_created_at DateTime64,
    person_mode Enum8('full' = 0, 'propertyless' = 1, 'force_upgrade' = 2),
    historical_migration Bool
    {dynamically_materialized_columns}
    {materialized_columns}
    {extra_fields}
    {indexes}
) ENGINE = {engine}
"""


# Shared per-team allocation: each team picks its slots independently from this range, and
# (team_id, slot_index) → property_name is resolved at write/read time via the dmat dictionary.
# Cap matches MAX_SLOTS_PER_TEAM so every team can fully saturate its slots.
DMAT_STRING_COLUMN_COUNT = 10


def EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS() -> str:
    s = [f"`dmat_string_{i}` Nullable(String)" for i in range(DMAT_STRING_COLUMN_COUNT)]
    return f"    , {'\n    , '.join(s)}"


def ALTER_TABLE_ADD_DYNAMICALLY_MATERIALIZED_COLUMNS(table: str) -> str:
    return ALTER_TABLE_ADD_DMAT_STRING_COLUMNS(table, 0, DMAT_STRING_COLUMN_COUNT)


def ALTER_TABLE_ADD_DMAT_STRING_COLUMNS(table: str, start: int, end_exclusive: int) -> str:
    """ALTER TABLE statement adding dmat_string columns in a half-open index range."""
    pieces = [f"ADD COLUMN IF NOT EXISTS `dmat_string_{i}` Nullable(String)" for i in range(start, end_exclusive)]
    return f"ALTER TABLE {table} \n {',\n'.join(pieces)}"


def MV_DYNAMICALLY_MATERIALIZED_COLUMNS() -> str:
    return ",\n".join(f"dmat_string_{i}" for i in range(DMAT_STRING_COLUMN_COUNT))


EVENTS_TABLE_MATERIALIZED_COLUMNS = f"""
    , $group_0 VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$group_0')")} COMMENT 'column_materializer::$group_0'
    , $group_1 VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$group_1')")} COMMENT 'column_materializer::$group_1'
    , $group_2 VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$group_2')")} COMMENT 'column_materializer::$group_2'
    , $group_3 VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$group_3')")} COMMENT 'column_materializer::$group_3'
    , $group_4 VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$group_4')")} COMMENT 'column_materializer::$group_4'
    , $window_id VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$window_id')")} COMMENT 'column_materializer::$window_id'
    , $session_id VARCHAR MATERIALIZED {trim_quotes_expr("JSONExtractRaw(properties, '$session_id')")} COMMENT 'column_materializer::$session_id'
    , $session_id_uuid Nullable(UInt128) MATERIALIZED toUInt128(JSONExtract(properties, '$session_id', 'Nullable(UUID)'))
    , elements_chain_href String MATERIALIZED extract(elements_chain, '(?::|\")href="(.*?)"')
    , elements_chain_texts Array(String) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?::|\")text="(.*?)"'))
    , elements_chain_ids Array(String) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?::|\")attr_id="(.*?)"'))
    , elements_chain_elements Array(Enum('a', 'button', 'form', 'input', 'select', 'textarea', 'label')) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?:^|;)(a|button|form|input|select|textarea|label)(?:\\.|$|:)'))
    , INDEX `minmax_$group_0` `$group_0` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$group_1` `$group_1` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$group_2` `$group_2` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$group_3` `$group_3` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$group_4` `$group_4` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$window_id` `$window_id` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$session_id` `$session_id` TYPE minmax GRANULARITY 1
    , INDEX `minmax_$session_id_uuid` `$session_id_uuid` TYPE minmax GRANULARITY 1
    , {", ".join(property_groups.get_create_table_pieces("sharded_events"))}
"""

EVENTS_TABLE_PROXY_MATERIALIZED_COLUMNS = f"""
    , $group_0 VARCHAR COMMENT 'column_materializer::$group_0'
    , $group_1 VARCHAR COMMENT 'column_materializer::$group_1'
    , $group_2 VARCHAR COMMENT 'column_materializer::$group_2'
    , $group_3 VARCHAR COMMENT 'column_materializer::$group_3'
    , $group_4 VARCHAR COMMENT 'column_materializer::$group_4'
    , $window_id VARCHAR COMMENT 'column_materializer::$window_id'
    , $session_id VARCHAR COMMENT 'column_materializer::$session_id'
    , $session_id_uuid Nullable(UInt128)
    , elements_chain_href String COMMENT 'column_materializer::elements_chain::href'
    , elements_chain_texts Array(String) COMMENT 'column_materializer::elements_chain::texts'
    , elements_chain_ids Array(String) COMMENT 'column_materializer::elements_chain::ids'
    , elements_chain_elements Array(Enum('a', 'button', 'form', 'input', 'select', 'textarea', 'label')) COMMENT 'column_materializer::elements_chain::elements'
    , {", ".join(property_groups.get_create_table_pieces("events"))}
"""


def EVENTS_DATA_TABLE_ENGINE():
    return ReplacingMergeTree("events", ver="_timestamp", replication_scheme=ReplicationScheme.SHARDED)


def EVENTS_JSON_DATA_TABLE_ENGINE():
    return ReplacingMergeTree("events_json", ver="_timestamp", replication_scheme=ReplicationScheme.SHARDED)


EVENTS_JSON_ELEMENTS_COLUMNS = """
    , elements_chain_href String MATERIALIZED extract(elements_chain, '(?::|\")href="(.*?)"')
    , elements_chain_texts Array(String) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?::|\")text="(.*?)"'))
    , elements_chain_ids Array(String) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?::|\")attr_id="(.*?)"'))
    , elements_chain_elements Array(Enum('a', 'button', 'form', 'input', 'select', 'textarea', 'label')) MATERIALIZED arrayDistinct(extractAll(elements_chain, '(?:^|;)(a|button|form|input|select|textarea|label)(?:\\.|$|:)'))
"""

EVENTS_JSON_TABLE_BASE_SQL = """
CREATE TABLE IF NOT EXISTS {table_name} {on_cluster_clause}
(
    uuid UUID,
    event String,
    properties {properties_json_type},
    temporary_properties {temporary_properties_json_type}{temporary_properties_storage},
    properties_null_keys Array(LowCardinality(String)),
    temporary_properties_null_keys Array(LowCardinality(String)){temporary_properties_storage},
    timestamp DateTime64(6, 'UTC'){gcd_codec},
    team_id Int64,
    distinct_id String,
    created_at DateTime64(6, 'UTC') DEFAULT now(){gcd_codec},
    _timestamp DateTime{t64_codec},
    _offset UInt64{t64_codec},
    elements_chain String,
    person_id UUID,
    person_properties {person_properties_json_type},
    person_properties_null_keys Array(LowCardinality(String)),
    group0_properties String,
    group1_properties String,
    group2_properties String,
    group3_properties String,
    group4_properties String,
    person_created_at DateTime64(3){gcd_codec},
    group0_created_at DateTime64(3),
    group1_created_at DateTime64(3),
    group2_created_at DateTime64(3),
    group3_created_at DateTime64(3),
    group4_created_at DateTime64(3),
    inserted_at DateTime64(6, 'UTC') DEFAULT now64(){gcd_codec},
    person_mode Enum8('full' = 0, 'propertyless' = 1, 'force_upgrade' = 2),
    consumer_breadcrumbs Array(String),
    historical_migration Bool,
    total_event_size UInt32{t64_codec},
    captured_at DateTime64(6, 'UTC') DEFAULT now(){gcd_codec},
    _partition UInt64{t64_codec}{source_identity_columns}
{elements_columns}
{compatibility_columns}
{indexes}
) ENGINE = {engine}
"""


def EVENTS_JSON_TABLE_SQL(on_cluster: bool = False) -> str:
    return (
        EVENTS_JSON_TABLE_BASE_SQL
        + """PARTITION BY clamp(toYYYYMM(timestamp), 202001, 203512)
PRIMARY KEY (team_id, toDate(timestamp), event, cityHash64(distinct_id))
ORDER BY (team_id, toDate(timestamp), event, cityHash64(distinct_id), timestamp, uuid)
SAMPLE BY cityHash64(distinct_id)
SETTINGS index_granularity = 8192, object_serialization_version = 'v3', object_shared_data_serialization_version = 'map_with_buckets', enable_block_offset_column = 1, enable_block_number_column = 1, map_serialization_version = 'with_buckets', string_serialization_version = 'single_stream', propagate_types_serialization_versions_to_nested_types = 1
"""
    ).format(
        table_name=EVENTS_JSON_DATA_TABLE,
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=EVENTS_JSON_DATA_TABLE_ENGINE(),
        properties_json_type=EVENTS_PROPERTIES_JSON_TYPE(),
        person_properties_json_type=PERSON_PROPERTIES_JSON_TYPE(),
        temporary_properties_json_type=TEMPORARY_PROPERTIES_JSON_TYPE,
        temporary_properties_storage=" TTL toDateTime(inserted_at) + INTERVAL 60 DAY",
        gcd_codec=" CODEC(GCD, Default)",
        t64_codec=" CODEC(T64, Default)",
        elements_columns=EVENTS_JSON_ELEMENTS_COLUMNS,
        compatibility_columns="",
        indexes=EVENTS_JSON_DATA_TABLE_INDEXES(),
        source_identity_columns=EVENTS_JSON_SOURCE_IDENTITY_COLUMNS,
    )


def WRITABLE_EVENTS_JSON_TABLE_SQL(on_cluster: bool = False) -> str:
    return EVENTS_JSON_TABLE_BASE_SQL.format(
        table_name=WRITABLE_EVENTS_JSON_TABLE,
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(data_table=EVENTS_JSON_DATA_TABLE, sharding_key="sipHash64(distinct_id)"),
        properties_json_type=EVENTS_PROPERTIES_JSON_TYPE(),
        person_properties_json_type=PERSON_PROPERTIES_JSON_TYPE(),
        temporary_properties_json_type=TEMPORARY_PROPERTIES_JSON_TYPE,
        temporary_properties_storage="",
        gcd_codec="",
        t64_codec="",
        elements_columns="",
        compatibility_columns="",
        indexes="",
        source_identity_columns=EVENTS_JSON_SOURCE_IDENTITY_COLUMNS,
    )


def DISTRIBUTED_EVENTS_JSON_TABLE_SQL(on_cluster: bool = False) -> str:
    return EVENTS_JSON_TABLE_BASE_SQL.format(
        table_name=DISTRIBUTED_EVENTS_JSON_TABLE,
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(data_table=EVENTS_JSON_DATA_TABLE, sharding_key="sipHash64(distinct_id)"),
        properties_json_type=EVENTS_PROPERTIES_JSON_TYPE(),
        person_properties_json_type=PERSON_PROPERTIES_JSON_TYPE(),
        temporary_properties_json_type=TEMPORARY_PROPERTIES_JSON_TYPE,
        temporary_properties_storage="",
        gcd_codec="",
        t64_codec="",
        elements_columns="",
        compatibility_columns="""
    , elements_chain_href String
    , elements_chain_texts Array(String)
    , elements_chain_ids Array(String)
    , elements_chain_elements Array(Enum('a', 'button', 'form', 'input', 'select', 'textarea', 'label'))
""",
        indexes="",
        source_identity_columns=EVENTS_JSON_SOURCE_IDENTITY_COLUMNS,
    )


def EVENTS_TABLE_SQL():
    return (
        EVENTS_TABLE_BASE_SQL
        + """PARTITION BY toYYYYMM(timestamp)
ORDER BY (team_id, toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid))
{sample_by}
{storage_policy}
"""
    ).format(
        table_name=EVENTS_DATA_TABLE(),
        on_cluster_clause=ON_CLUSTER_CLAUSE(),
        engine=EVENTS_DATA_TABLE_ENGINE(),
        extra_fields=KAFKA_COLUMNS
        + INSERTED_AT_COLUMN
        + KAFKA_CONSUMER_BREADCRUMBS_COLUMN
        + EVENT_SOURCE_IDENTITY_COLUMNS,
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns=EVENTS_TABLE_MATERIALIZED_COLUMNS,
        indexes=f"""
    , {index_by_kafka_timestamp(EVENTS_DATA_TABLE())}
    """,
        sample_by="SAMPLE BY cityHash64(distinct_id)",
        storage_policy=STORAGE_POLICY(),
    )


EVENTS_TABLE_INSERTED_AT_INDEX_SQL = """
ALTER TABLE {table_name} ON CLUSTER {cluster}
ADD INDEX IF NOT EXISTS `minmax_inserted_at` COALESCE(`inserted_at`, `_timestamp`)
TYPE minmax
GRANULARITY 1
""".format(table_name=EVENTS_DATA_TABLE(), cluster=settings.CLICKHOUSE_CLUSTER)

EVENTS_TABLE_MATERIALIZE_INSERTED_AT_INDEX_SQL = """
ALTER TABLE {table_name} ON CLUSTER {cluster}
MATERIALIZE INDEX `minmax_inserted_at`
""".format(table_name=EVENTS_DATA_TABLE(), cluster=settings.CLICKHOUSE_CLUSTER)

# we add the settings to prevent poison pills from stopping ingestion
# kafka_skip_broken_messages is an int, not a boolean, so we explicitly set
# the max block size to consume from kafka such that we skip _all_ broken messages
# this is an added safety mechanism given we control payloads to this topic


def KAFKA_EVENTS_TABLE_JSON_SQL(on_cluster: bool = True):
    return (
        EVENTS_TABLE_BASE_SQL
        + """
    SETTINGS kafka_skip_broken_messages = 100
"""
    ).format(
        table_name="kafka_events_json",
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=kafka_engine(topic=KAFKA_EVENTS_JSON, group=CONSUMER_GROUP_EVENTS_JSON),
        extra_fields=EVENT_SOURCE_IDENTITY_COLUMNS,
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns="",
        indexes="",
    )


KAFKA_EVENTS_NATIVE_JSON_EXTRA_FIELDS = ", captured_at Nullable(DateTime64(6, 'UTC'))"


def _kafka_events_native_json_table_sql(
    table_name: str, group: str, on_cluster: bool, extra_fields: str = KAFKA_EVENTS_NATIVE_JSON_EXTRA_FIELDS
) -> str:
    return (
        EVENTS_TABLE_BASE_SQL
        + """
    SETTINGS kafka_skip_broken_messages = 100
"""
    ).format(
        table_name=table_name,
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=kafka_engine(topic=KAFKA_EVENTS_JSON, group=group),
        extra_fields=extra_fields,
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns="",
        indexes="",
    )


def KAFKA_EVENTS_NATIVE_JSON_TABLE_SQL(on_cluster: bool = False) -> str:
    return _kafka_events_native_json_table_sql(
        KAFKA_EVENTS_NATIVE_JSON_TABLE,
        CONSUMER_GROUP_EVENTS_JSON_NATIVE_JSON,
        on_cluster,
        extra_fields=KAFKA_EVENTS_NATIVE_JSON_EXTRA_FIELDS + EVENT_SOURCE_IDENTITY_COLUMNS,
    )


# NOTE: All parameters must have defaults - zero-argument calls must remain valid.
# 8+ frozen migrations and schema.py reference this function without parameters.
#
# Override parameters to create separate pipelines that reuse the events schema:
# - mv_name: unique MV name to avoid conflicts with the main events_json_mv
# - kafka_table: different Kafka table consuming from a different topic
# - target_table: different target table for the MV to write to
# - on_cluster: False when running on specific node roles (e.g., ingestion layer)
#
# Example: error_tracking_events_test uses custom values to create a parallel
# pipeline for validating Node.js ingestion output against the Python pipeline.
def EVENTS_TABLE_JSON_MV_SELECT_SQL(
    kafka_table: str = "kafka_events_json", *, include_source_identity: bool = True
) -> str:
    return """SELECT
uuid,
event,
properties,
timestamp,
team_id,
{source_identity_columns}distinct_id,
elements_chain,
created_at,
person_id,
person_created_at,
person_properties,
group0_properties,
group1_properties,
group2_properties,
group3_properties,
group4_properties,
group0_created_at,
group1_created_at,
group2_created_at,
group3_created_at,
group4_created_at,
person_mode,
historical_migration,
{dynamically_materialized_columns},
_timestamp,
_offset,
arrayMap(
    i -> _headers.value[i],
    arrayFilter(
        i -> _headers.name[i] = 'kafka-consumer-breadcrumbs',
        arrayEnumerate(_headers.name)
    )
) as consumer_breadcrumbs
FROM {database}.{kafka_table}
""".format(
        kafka_table=kafka_table,
        source_identity_columns="source_id,\ncopy_id,\n" if include_source_identity else "",
        dynamically_materialized_columns=MV_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        database=settings.CLICKHOUSE_DATABASE,
    )


def EVENTS_TABLE_JSON_MV_SQL(
    mv_name="events_json_mv",
    kafka_table="kafka_events_json",
    target_table=None,
    on_cluster=True,
    include_source_identity: bool = True,
):
    if target_table is None:
        target_table = WRITABLE_EVENTS_DATA_TABLE()

    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {mv_name} {f"ON CLUSTER '{settings.CLICKHOUSE_CLUSTER}'" if on_cluster else ""}
TO {settings.CLICKHOUSE_DATABASE}.{target_table}
AS {EVENTS_TABLE_JSON_MV_SELECT_SQL(kafka_table, include_source_identity=include_source_identity).rstrip()}
"""


# The subquery alias is computed once per row, so reading six tuple fields costs one process round trip.
EVENTS_JSON_CLEANER = "JSONCleanPostHogEvent"
EVENTS_JSON_EXPORT_CLEANER = "JSONCleanPostHogEventForExport"
EVENTS_JSON_CLEANED_ALIAS = "cleaned"


def _cast_cleaned_properties(field: str, raw_column: str, json_type: str) -> str:
    # The cleaner quarantines bad input itself; this fallback only covers a document the typed JSON column rejects.
    fallback = f"concat('{{\"{UNPARSEABLE_PROPERTIES_KEY}\":', toJSONString({raw_column}), '}}')"
    cleaned = f"{EVENTS_JSON_CLEANED_ALIAS}.{field}"
    escaped_type = escape_clickhouse_string(json_type)
    return f"ifNull(accurateCastOrNull({cleaned}, {escaped_type}), CAST({fallback}, {escaped_type}))"


def _cast_temporary_properties(field: str) -> str:
    # A materialized view converts a String into a JSON column at write time, outside its SELECT, where
    # the SELECT's SETTINGS do not apply. The explicit cast keeps date inference off for this column too.
    escaped_type = escape_clickhouse_string(TEMPORARY_PROPERTIES_JSON_TYPE)
    return (
        f"ifNull(accurateCastOrNull({EVENTS_JSON_CLEANED_ALIAS}.{field}, {escaped_type}), CAST('{{}}', {escaped_type}))"
    )


def _events_json_rows_sql(
    kafka_table: str, *, export_documents: bool = False, include_source_identity: bool = True
) -> str:
    cleaner = EVENTS_JSON_CLEANER
    properties_expr = _cast_cleaned_properties("properties", "source.properties", EVENTS_PROPERTIES_JSON_TYPE())
    temporary_properties_expr = _cast_temporary_properties("temporary_properties")
    person_properties_expr = _cast_cleaned_properties(
        "person_properties", "source.person_properties", PERSON_PROPERTIES_JSON_TYPE()
    )
    if export_documents:
        # The export cleaner writes text that is already the document, so the columns take it without a cast.
        cleaner = EVENTS_JSON_EXPORT_CLEANER
        properties_expr = f"{EVENTS_JSON_CLEANED_ALIAS}.properties"
        temporary_properties_expr = f"{EVENTS_JSON_CLEANED_ALIAS}.temporary_properties"
        person_properties_expr = f"{EVENTS_JSON_CLEANED_ALIAS}.person_properties"
    return """SELECT
*,
accurateCast(byteSize(*) + byteSize(toUInt32(0)), 'UInt32') AS total_event_size
FROM
(
SELECT
uuid,
event,
{properties_expr} AS properties,
{temporary_properties_expr} AS temporary_properties,
{cleaned}.properties_null_keys AS properties_null_keys,
{cleaned}.temporary_properties_null_keys AS temporary_properties_null_keys,
now64() AS inserted_at,
timestamp,
team_id,
{source_identity_columns}distinct_id,
elements_chain,
created_at,
person_id,
{person_properties_expr} AS person_properties,
{cleaned}.person_properties_null_keys AS person_properties_null_keys,
person_created_at,
group0_properties,
group1_properties,
group2_properties,
group3_properties,
group4_properties,
group0_created_at,
group1_created_at,
group2_created_at,
group3_created_at,
group4_created_at,
person_mode,
historical_migration,
coalesce(captured_at, created_at) AS captured_at,
_timestamp,
_offset,
_partition,
consumer_breadcrumbs
FROM
(
SELECT
*,
_timestamp,
_offset,
_partition,
arrayMap(
    i -> _headers.value[i],
    arrayFilter(
        i -> _headers.name[i] = 'kafka-consumer-breadcrumbs',
        arrayEnumerate(_headers.name)
    )
) AS consumer_breadcrumbs,
{cleaner}(properties, person_properties) AS {cleaned}
FROM {database}.{kafka_table}
) AS source
)
""".format(
        kafka_table=kafka_table,
        database=settings.CLICKHOUSE_DATABASE,
        cleaner=cleaner,
        cleaned=EVENTS_JSON_CLEANED_ALIAS,
        temporary_properties_expr=temporary_properties_expr,
        properties_expr=properties_expr,
        person_properties_expr=person_properties_expr,
        source_identity_columns="source_id,\ncopy_id,\n" if include_source_identity else "",
    )


def EVENTS_JSON_TABLE_MV_SELECT_SQL(kafka_table: str = KAFKA_EVENTS_NATIVE_JSON_TABLE) -> str:
    return _events_json_rows_sql(kafka_table)


def EVENTS_JSON_TABLE_MV_SQL(
    mv_name="events_json_table_mv",
    kafka_table=KAFKA_EVENTS_NATIVE_JSON_TABLE,
    target_table=None,
    on_cluster=True,
):
    if target_table is None:
        target_table = WRITABLE_EVENTS_JSON_TABLE
    on_cluster_clause = f"ON CLUSTER '{settings.CLICKHOUSE_CLUSTER}'" if on_cluster else ""
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {mv_name} {on_cluster_clause}
TO {settings.CLICKHOUSE_DATABASE}.{target_table}
AS
{EVENTS_JSON_TABLE_MV_SELECT_SQL(kafka_table)}SETTINGS {EVENTS_JSON_INSERT_SETTINGS}
"""


# WarpStream Kafka engine tables (coexist alongside MSK tables, same target)

KAFKA_EVENTS_JSON_WS_TABLE = "kafka_events_json_ws"
EVENTS_JSON_WS_MV = "events_json_ws_mv"

DROP_KAFKA_EVENTS_JSON_WS_TABLE_SQL = f"DROP TABLE IF EXISTS {KAFKA_EVENTS_JSON_WS_TABLE}"
DROP_EVENTS_JSON_WS_MV_SQL = f"DROP TABLE IF EXISTS {EVENTS_JSON_WS_MV}"


def KAFKA_EVENTS_TABLE_JSON_WS_SQL():
    return (
        EVENTS_TABLE_BASE_SQL
        + """
    SETTINGS kafka_skip_broken_messages = 100, kafka_thread_per_consumer = 1, kafka_num_consumers = 1
"""
    ).format(
        table_name=KAFKA_EVENTS_JSON_WS_TABLE,
        on_cluster_clause=ON_CLUSTER_CLAUSE(False),
        engine=kafka_engine(
            topic=KAFKA_EVENTS_JSON,
            group=CONSUMER_GROUP_EVENTS_JSON_WS,
            named_collection=settings.CLICKHOUSE_KAFKA_WARPSTREAM_INGESTION_NAMED_COLLECTION,
        ),
        extra_fields="",
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns="",
        indexes="",
    )


def EVENTS_TABLE_JSON_WS_MV_SQL():
    return EVENTS_TABLE_JSON_MV_SQL(
        mv_name=EVENTS_JSON_WS_MV,
        kafka_table=KAFKA_EVENTS_JSON_WS_TABLE,
        on_cluster=False,
        include_source_identity=False,
    )


# Events recent tables


def WRITABLE_EVENTS_RECENT_TABLE():
    return "writable_events_recent"


def EVENTS_RECENT_DATA_TABLE():
    return "events_recent"


def SHARDED_EVENTS_RECENT_DATA_TABLE():
    return "sharded_events_recent"


def DROP_KAFKA_EVENTS_RECENT_TABLE_SQL():
    return f"DROP TABLE IF EXISTS kafka_events_recent_json"


def DROP_EVENTS_RECENT_MV_TABLE_SQL():
    return f"DROP TABLE IF EXISTS events_recent_json_mv"


def TRUNCATE_EVENTS_RECENT_TABLE_SQL():
    return f"TRUNCATE TABLE IF EXISTS {EVENTS_RECENT_DATA_TABLE()} {ON_CLUSTER_CLAUSE()}"


def EVENTS_RECENT_TABLE_SQL(on_cluster=False):
    return EVENTS_TABLE_BASE_SQL.format(
        table_name=EVENTS_RECENT_DATA_TABLE(),
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(
            data_table=SHARDED_EVENTS_RECENT_DATA_TABLE(),
            sharding_key="sipHash64(distinct_id)",
            cluster=settings.CLICKHOUSE_PRIMARY_REPLICA_CLUSTER,
        ),
        extra_fields=KAFKA_COLUMNS + INSERTED_AT_NOT_NULLABLE_COLUMN,
        dynamically_materialized_columns="",
        materialized_columns="",
        indexes="",
    )


def DISTRIBUTED_EVENTS_RECENT_TABLE_SQL(on_cluster=False):
    return EVENTS_TABLE_BASE_SQL.format(
        table_name="distributed_events_recent",
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(
            data_table=SHARDED_EVENTS_RECENT_DATA_TABLE(),
            sharding_key="sipHash64(distinct_id)",
            cluster=settings.CLICKHOUSE_PRIMARY_REPLICA_CLUSTER,
        ),
        extra_fields=KAFKA_COLUMNS + INSERTED_AT_NOT_NULLABLE_COLUMN,
        dynamically_materialized_columns="",
        materialized_columns="",
        indexes="",
    )


def WRITABLE_EVENTS_RECENT_TABLE_SQL(on_cluster=False):
    return EVENTS_TABLE_BASE_SQL.format(
        table_name=WRITABLE_EVENTS_RECENT_TABLE(),
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(
            data_table=SHARDED_EVENTS_RECENT_DATA_TABLE(),
            sharding_key="sipHash64(distinct_id)",
            cluster=settings.CLICKHOUSE_WRITABLE_CLUSTER,
        ),
        extra_fields=KAFKA_COLUMNS,
        dynamically_materialized_columns="",
        materialized_columns="",
        indexes="",
    )


def SHARDED_EVENTS_RECENT_TABLE_SQL():
    return (
        EVENTS_TABLE_BASE_SQL
        + """PARTITION BY toStartOfDay(inserted_at)
ORDER BY (team_id, toStartOfHour(inserted_at), event, cityHash64(distinct_id), cityHash64(uuid))
TTL toDate(inserted_at) + INTERVAL 9 DAY
{storage_policy}
SETTINGS ttl_only_drop_parts = 1
"""
    ).format(
        table_name=SHARDED_EVENTS_RECENT_DATA_TABLE(),
        on_cluster_clause=ON_CLUSTER_CLAUSE(False),
        engine=ReplacingMergeTree(
            "sharded_events_recent", ver="_timestamp", replication_scheme=ReplicationScheme.SHARDED
        ),
        extra_fields=KAFKA_COLUMNS + INSERTED_AT_NOT_NULLABLE_COLUMN,
        dynamically_materialized_columns="",
        materialized_columns="",
        indexes="",
        storage_policy=STORAGE_POLICY(),
    )


def SHARDED_EVENTS_RECENT_MV_SQL():
    return """
CREATE MATERIALIZED VIEW IF NOT EXISTS events_recent_json_mv
TO {database}.{target_table}
AS SELECT
uuid,
event,
properties,
timestamp,
team_id,
distinct_id,
elements_chain,
created_at,
person_id,
person_created_at,
person_properties,
group0_properties,
group1_properties,
group2_properties,
group3_properties,
group4_properties,
group0_created_at,
group1_created_at,
group2_created_at,
group3_created_at,
group4_created_at,
person_mode,
_timestamp,
_offset
FROM {database}.{source_table}
""".format(
        source_table=EVENTS_DATA_TABLE(),
        database=settings.CLICKHOUSE_DATABASE,
        target_table=WRITABLE_EVENTS_RECENT_TABLE(),
    )


# Events JSON recent tables: events_json's columns with String in place of JSON, and events_recent's retention


def _events_json_recent_table_sql(table_name: str, engine: Distributed | ReplacingMergeTree) -> str:
    return EVENTS_JSON_TABLE_BASE_SQL.format(
        table_name=table_name,
        on_cluster_clause="",
        engine=engine,
        properties_json_type="String",
        person_properties_json_type="String",
        temporary_properties_json_type="String",
        temporary_properties_storage="",
        gcd_codec="",
        t64_codec="",
        elements_columns="",
        compatibility_columns="",
        indexes="",
        source_identity_columns="",
    )


def TRUNCATE_EVENTS_JSON_RECENT_TABLE_SQL() -> str:
    return f"TRUNCATE TABLE IF EXISTS {SHARDED_EVENTS_JSON_RECENT_TABLE} {ON_CLUSTER_CLAUSE()}"


def SHARDED_EVENTS_JSON_RECENT_TABLE_SQL() -> str:
    engine = ReplacingMergeTree(
        SHARDED_EVENTS_JSON_RECENT_TABLE, ver="_timestamp", replication_scheme=ReplicationScheme.SHARDED
    )
    return (
        _events_json_recent_table_sql(SHARDED_EVENTS_JSON_RECENT_TABLE, engine)
        + f"""PARTITION BY toStartOfDay(inserted_at)
ORDER BY (team_id, toStartOfHour(inserted_at), event, cityHash64(distinct_id), cityHash64(uuid))
TTL toDate(inserted_at) + INTERVAL 9 DAY
{STORAGE_POLICY()}
SETTINGS ttl_only_drop_parts = 1
"""
    )


def WRITABLE_EVENTS_JSON_RECENT_TABLE_SQL() -> str:
    return _events_json_recent_table_sql(
        WRITABLE_EVENTS_JSON_RECENT_TABLE,
        Distributed(
            data_table=SHARDED_EVENTS_JSON_RECENT_TABLE,
            sharding_key="sipHash64(distinct_id)",
            cluster=settings.CLICKHOUSE_WRITABLE_CLUSTER,
        ),
    )


def EVENTS_JSON_RECENT_TABLE_SQL() -> str:
    return _events_json_recent_table_sql(
        EVENTS_JSON_RECENT_TABLE,
        Distributed(
            data_table=SHARDED_EVENTS_JSON_RECENT_TABLE,
            sharding_key="sipHash64(distinct_id)",
            cluster=settings.CLICKHOUSE_PRIMARY_REPLICA_CLUSTER,
        ),
    )


def KAFKA_EVENTS_JSON_RECENT_TABLE_SQL() -> str:
    # Its own consumer group, so events_json_recent and events_json keep ingesting when the other one fails.
    return _kafka_events_native_json_table_sql(
        KAFKA_EVENTS_JSON_RECENT_TABLE, CONSUMER_GROUP_EVENTS_JSON_RECENT, on_cluster=False
    )


def EVENTS_JSON_RECENT_MV_SQL(
    mv_name: str = EVENTS_JSON_RECENT_MV, kafka_table: str = KAFKA_EVENTS_JSON_RECENT_TABLE
) -> str:
    # The export cleaner writes each document as a read of events_json returns it, so a realtime export sends the
    # stored text. `properties` also holds the temporary properties, such as `$set`. events_json drops
    # $feature_flag_called in production. This table keeps those events, so do not copy that filter here.
    return f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {mv_name}
TO {settings.CLICKHOUSE_DATABASE}.{WRITABLE_EVENTS_JSON_RECENT_TABLE}
AS
{_events_json_rows_sql(kafka_table, export_documents=True, include_source_identity=False)}"""


# Distributed engine tables are only created if CLICKHOUSE_REPLICATED


# This table is responsible for writing to sharded_events based on a sharding key.
def WRITABLE_EVENTS_TABLE_SQL():
    return EVENTS_TABLE_BASE_SQL.format(
        table_name="writable_events",
        on_cluster_clause=ON_CLUSTER_CLAUSE(),
        engine=Distributed(data_table=EVENTS_DATA_TABLE(), sharding_key="sipHash64(distinct_id)"),
        extra_fields=KAFKA_COLUMNS + KAFKA_CONSUMER_BREADCRUMBS_COLUMN + EVENT_SOURCE_IDENTITY_COLUMNS,
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns="",
        indexes="",
    )


# This table is responsible for reading from events on a cluster setting


def DISTRIBUTED_EVENTS_TABLE_SQL(on_cluster=True):
    return EVENTS_TABLE_BASE_SQL.format(
        table_name="events",
        on_cluster_clause=ON_CLUSTER_CLAUSE(on_cluster),
        engine=Distributed(data_table=EVENTS_DATA_TABLE(), sharding_key="sipHash64(distinct_id)"),
        extra_fields=KAFKA_COLUMNS
        + INSERTED_AT_COLUMN
        + KAFKA_CONSUMER_BREADCRUMBS_COLUMN
        + EVENT_SOURCE_IDENTITY_COLUMNS,
        dynamically_materialized_columns=EVENTS_TABLE_DYNAMICALLY_MATERIALIZED_COLUMNS(),
        materialized_columns=EVENTS_TABLE_PROXY_MATERIALIZED_COLUMNS,
        indexes="",
    )


def BULK_INSERT_EVENT_SQL(table_name: str | None = None, *, values: str = "") -> str:
    if table_name is None:
        table_name = EVENTS_DATA_TABLE()

    # Native fixtures need ingestion cleanup, and VALUES cannot execute an external UDF. c3 is properties and c9
    # is person_properties in the positional column list below.
    source = (
        f"SELECT * EXCEPT ({EVENTS_JSON_CLEANED_ALIAS}) "
        f"REPLACE ({EVENTS_JSON_CLEANED_ALIAS}.properties AS c3, {EVENTS_JSON_CLEANED_ALIAS}.person_properties AS c9), "
        f"{EVENTS_JSON_CLEANED_ALIAS}.temporary_properties, {EVENTS_JSON_CLEANED_ALIAS}.properties_null_keys, "
        f"{EVENTS_JSON_CLEANED_ALIAS}.temporary_properties_null_keys, {EVENTS_JSON_CLEANED_ALIAS}.person_properties_null_keys "
        f"FROM (SELECT *, {EVENTS_JSON_CLEANER}(c3, c9) AS {EVENTS_JSON_CLEANED_ALIAS} FROM values({values})) AS source "
        f"SETTINGS {EVENTS_JSON_INSERT_SETTINGS}"
        if table_name == EVENTS_JSON_DATA_TABLE
        else f"VALUES{values}"
    )
    return f"""
INSERT INTO {table_name}
(
    uuid,
    event,
    properties,
    timestamp,
    team_id,
    distinct_id,
    elements_chain,
    person_id,
    person_properties,
    person_created_at,
    group0_properties,
    group1_properties,
    group2_properties,
    group3_properties,
    group4_properties,
    group0_created_at,
    group1_created_at,
    group2_created_at,
    group3_created_at,
    group4_created_at,
    person_mode,
    created_at,
    _timestamp,
    _offset{", temporary_properties, properties_null_keys, temporary_properties_null_keys, person_properties_null_keys" if table_name == EVENTS_JSON_DATA_TABLE else ""}
)
{source}
"""


def INSERT_EVENT_SQL(table_name: str | None = None) -> str:
    return BULK_INSERT_EVENT_SQL(
        table_name,
        values="""
(
    %(uuid)s,
    %(event)s,
    %(properties)s,
    %(timestamp)s,
    %(team_id)s,
    %(distinct_id)s,
    %(elements_chain)s,
    %(person_id)s,
    %(person_properties)s,
    %(person_created_at)s,
    %(group0_properties)s,
    %(group1_properties)s,
    %(group2_properties)s,
    %(group3_properties)s,
    %(group4_properties)s,
    %(group0_created_at)s,
    %(group1_created_at)s,
    %(group2_created_at)s,
    %(group3_created_at)s,
    %(group4_created_at)s,
    %(person_mode)s,
    %(created_at)s,
    now(),
    0
)""",
    )


NULL_SQL = """
-- Creates zero values for all date axis ticks for the given date_from, date_to range
SELECT toUInt16(0) AS total, {date_to_truncated} - {interval_func}(number) AS day_start

-- Get the number of `intervals` between date_from and date_to.
--
-- NOTE: for week there is some unusual behavior, see:
--       https://github.com/ClickHouse/ClickHouse/issues/7322
--
--       This actually aligns with what we want, as they are assuming Sunday week starts,
--       and we'd rather have the relative week num difference. Likewise the same for
--       "month" intervals
--
--       To ensure we get all relevant intervals, we add in the truncated "date_from"
--       value.
--
--       This behaviour of dateDiff is different to our handling of "week" and "month"
--       differences we are performing in python, which just considers seconds between
--       date_from and date_to
--
-- TODO: Ths pattern of generating intervals is repeated in several places. Reuse this
--       `ticks` query elsewhere.
FROM numbers(dateDiff(%(interval)s, {date_from_truncated}, toDateTime(%(date_to)s, %(timezone)s)))

UNION ALL

-- Make sure we capture the interval date_from falls into.
SELECT toUInt16(0) AS total, {date_from_truncated}
"""


GET_EVENTS_WITH_PROPERTIES = """
SELECT * FROM events WHERE
team_id = %(team_id)s
{filters}
{order_by}
"""

EXTRACT_TAG_REGEX = "extract(elements_chain, '^(.*?)[.|:]')"
EXTRACT_TEXT_REGEX = "extract(elements_chain, 'text=\"(.*?)\"')"

ELEMENT_TAG_COUNT = """
SELECT concat('<', {tag_regex}, '> ', {text_regex}) AS tag_name,
       events.elements_chain,
       count(*) as tag_count
FROM events
WHERE events.team_id = %(team_id)s AND event = '$autocapture'
GROUP BY tag_name, elements_chain
ORDER BY tag_count desc, tag_name
LIMIT %(limit)s
""".format(tag_regex=EXTRACT_TAG_REGEX, text_regex=EXTRACT_TEXT_REGEX)

GET_CUSTOM_EVENTS = """
SELECT DISTINCT event FROM events where team_id = %(team_id)s AND event NOT IN ['$autocapture', '$pageview', '$identify', '$pageleave', '$screen']
"""

#
# Demo data
#

# The nodes the app queries in cloud have the Distributed read tables but not the writable ones, so both event
# copies insert through the read table. This setting runs the INSERT SELECT on each shard against its local table,
# so a row stays on the shard of its distinct_id and the shard computes its MATERIALIZED columns. Without it the
# Distributed sink sends those columns and the shard rejects the insert.
_SHARD_LOCAL_COPY_SETTINGS = "SETTINGS parallel_distributed_insert_select = 2"

COPY_EVENT_COLUMNS = """uuid, event, properties, timestamp, distinct_id, elements_chain, created_at, person_id, person_created_at,
    person_properties, group0_properties, group1_properties, group2_properties, group3_properties, group4_properties,
    group0_created_at, group1_created_at, group2_created_at, group3_created_at, group4_created_at, person_mode"""

COPY_EVENTS_BETWEEN_TEAMS = (
    COPY_ROWS_BETWEEN_TEAMS_BASE_SQL.format(table_name="events", columns_except_team_id=COPY_EVENT_COLUMNS)
    + _SHARD_LOCAL_COPY_SETTINGS
)

COPY_EVENTS_JSON_BETWEEN_TEAMS = (
    COPY_ROWS_BETWEEN_TEAMS_BASE_SQL.format(
        table_name=DISTRIBUTED_EVENTS_JSON_TABLE,
        columns_except_team_id="""uuid, event, properties, temporary_properties, properties_null_keys,
    temporary_properties_null_keys, timestamp, distinct_id, elements_chain, created_at, captured_at, person_id,
    person_created_at, person_properties, person_properties_null_keys, group0_properties, group1_properties,
    group2_properties, group3_properties, group4_properties, group0_created_at, group1_created_at, group2_created_at,
    group3_created_at, group4_created_at, person_mode, total_event_size, source_id, copy_id""",
    )
    + _SHARD_LOCAL_COPY_SETTINGS
)
