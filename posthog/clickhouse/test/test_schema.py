import re
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from django.conf import settings as django_settings
from django.test import override_settings

from posthog.hogql.database.models import DatabaseField, ExpressionField, Table
from posthog.hogql.database.schema.flag_evaluations import FLAG_EVALUATIONS_CLICKHOUSE_TABLE, FlagEvaluationsTable

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.kafka_engine import CONSUMER_GROUP_EVENTS_JSON_NATIVE_JSON, KAFKA_COLUMNS_WITH_PARTITION
from posthog.clickhouse.logs import (
    KAFKA_LOGS_AVRO_KAFKA_METRICS_MV_SELECT,
    LOGS34_TO_PATTERN_BUCKETS_MV_SELECT,
    LOGS34_TO_VOLUME_BUCKETS_MV_SELECT,
)
from posthog.clickhouse.metrics import METRICS4_INPUT_TO_METRICS_KAFKA_METRICS_MV_SELECT
from posthog.clickhouse.property_groups import flag_evaluations_property_group_definitions, iter_groups
from posthog.clickhouse.schema import (
    CREATE_KAFKA_TABLE_QUERIES,
    CREATE_MERGETREE_TABLE_QUERIES,
    CREATE_TABLE_QUERIES,
    KAFKA_EVENTS_TABLE_JSON_SQL,
    build_query,
    get_table_name,
)
from posthog.dags.flag_evaluations_backfill import _COPIED_COLUMNS
from posthog.models.event.sql import (
    EVENTS_JSON_TABLE_MV_SQL,
    KAFKA_EVENTS_NATIVE_JSON_TABLE,
    KAFKA_EVENTS_NATIVE_JSON_TABLE_SQL,
)
from posthog.models.flag_evaluations.sql import (
    _FLAG_EVALUATIONS_TYPED_COLUMNS,
    DISTRIBUTED_FLAG_EVALUATIONS_JSON_TABLE_SQL,
    DISTRIBUTED_FLAG_EVALUATIONS_TABLE_SQL,
    DROP_FLAG_EVALUATIONS_JSON_PROXY_TABLES_SQL,
    DROP_FLAG_EVALUATIONS_JSON_TABLE_SQL,
    FLAG_EVALUATIONS_JSON_MV_SELECT_SQL,
    FLAG_EVALUATIONS_JSON_TABLE,
    FLAG_EVALUATIONS_JSON_TABLE_SQL,
    FLAG_EVALUATIONS_JSON_WRITABLE_TABLE,
    FLAG_EVALUATIONS_KAFKA_COLUMNS,
    FLAG_EVALUATIONS_MV_SELECT_SQL,
    FLAG_EVALUATIONS_MV_SQL,
    FLAG_EVALUATIONS_TABLE,
    FLAG_EVALUATIONS_TABLE_SQL,
    KAFKA_FLAG_EVALUATIONS_JSON_TABLE,
    KAFKA_FLAG_EVALUATIONS_TABLE,
    WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL,
)
from posthog.models.ingestion_warnings.sql_v2 import INGESTION_WARNINGS_V2_DATA_TABLE_SQL


@pytest.mark.parametrize("query", CREATE_TABLE_QUERIES, ids=get_table_name)
def test_create_table_query(query, snapshot, settings):
    settings.CLICKHOUSE_DATABASE = "posthog_test"
    settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA = False

    assert build_query(query) == snapshot


@pytest.mark.parametrize("query", CREATE_MERGETREE_TABLE_QUERIES, ids=get_table_name)
def test_create_table_query_replicated_and_storage(query, snapshot, settings):
    settings.CLICKHOUSE_DATABASE = "posthog_test"
    settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA = False
    settings.CLICKHOUSE_ENABLE_STORAGE_POLICY = True

    assert build_query(query) == snapshot


def test_ingestion_warnings_v2_keeps_ttl_outside_tests() -> None:
    with override_settings(TEST=False):
        query = INGESTION_WARNINGS_V2_DATA_TABLE_SQL()

    assert "\nTTL " in query


@pytest.mark.parametrize("query", CREATE_KAFKA_TABLE_QUERIES, ids=get_table_name)
def test_create_kafka_table_with_different_kafka_host(query, snapshot):
    # Historical name; the override that used to drive `KAFKA_HOSTS_FOR_CLICKHOUSE`
    # was removed because every Kafka table now renders via a named collection.
    assert build_query(query) == snapshot


def test_create_kafka_events_with_disabled_protobuf(snapshot, settings):
    assert KAFKA_EVENTS_TABLE_JSON_SQL() == snapshot


def test_events_json_table_uses_dedicated_kafka_consumer_group(settings):
    kafka_table_query = KAFKA_EVENTS_NATIVE_JSON_TABLE_SQL(on_cluster=False)
    mv_query = EVENTS_JSON_TABLE_MV_SQL(on_cluster=False)

    assert f"CREATE TABLE IF NOT EXISTS {KAFKA_EVENTS_NATIVE_JSON_TABLE}" in kafka_table_query
    assert f"kafka_group_name = '{CONSUMER_GROUP_EVENTS_JSON_NATIVE_JSON}'" in kafka_table_query
    assert f"FROM {settings.CLICKHOUSE_DATABASE}.{KAFKA_EVENTS_NATIVE_JSON_TABLE}" in mv_query
    assert mv_query.count("JSONCleanPostHogEvent(properties, person_properties) AS cleaned") == 1
    assert "JSONCleanPostHogEventProperties(" not in mv_query
    assert "accurateCastOrNull(cleaned.properties," in mv_query
    assert "accurateCastOrNull(cleaned.temporary_properties," in mv_query
    assert "accurateCastOrNull(cleaned.person_properties," in mv_query
    assert "cleaned.properties_null_keys AS properties_null_keys" in mv_query
    assert "cleaned.temporary_properties_null_keys AS temporary_properties_null_keys" in mv_query
    assert "cleaned.person_properties_null_keys AS person_properties_null_keys" in mv_query


@pytest.mark.parametrize(
    "timestamp_offset,observed_delay,retentions,expected_days",
    [
        (timedelta(), timedelta(), [90], 90),
        (timedelta(), timedelta(hours=23), [90], 91),
        (timedelta(), timedelta(hours=-23), [90], 90),
        (timedelta(minutes=4, seconds=59), timedelta(), [90], 91),
        (timedelta(microseconds=1), timedelta(), [90], 91),
        (timedelta(), timedelta(), [14], 14),
        (timedelta(), timedelta(), [30, 90], 90),
        (timedelta(), timedelta(), [-7], 0),
        (timedelta(), timedelta(), [5000], 3650),
    ],
    ids=["aligned", "backdated", "future", "bucket_rounding", "subsecond", "floor", "mixed", "negative", "clamp"],
)
@pytest.mark.usefixtures("clickhouse_database")
def test_logs_volume_bucket_retention_covers_raw_expiry(
    timestamp_offset: timedelta,
    observed_delay: timedelta,
    retentions: list[int],
    expected_days: int,
) -> None:
    bucket_start = datetime(2026, 1, 2, 12, tzinfo=UTC)
    timestamp = bucket_start + timestamp_offset
    observed_timestamp = timestamp + observed_delay
    select = LOGS34_TO_VOLUME_BUCKETS_MV_SELECT().replace(
        f"FROM {django_settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.logs34", "FROM retention_input"
    )
    rows = sync_execute(
        """
        WITH retention_input AS (
            SELECT
                42 AS team_id,
                toDateTime64(%(timestamp)s, 6, 'UTC') AS timestamp,
                toDateTime64(%(observed_timestamp)s, 6, 'UTC') AS observed_timestamp,
                observed_timestamp + toIntervalDay(arrayJoin(%(retentions)s)) AS original_expiry_timestamp,
                'checkout' AS service_name,
                'INFO' AS severity_text,
                CAST(map(), 'Map(String, String)') AS resource_attributes,
                '' AS internal_source
        )
        SELECT retention_days, log_count FROM ("""
        + select
        + ")",
        {
            "timestamp": timestamp.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "observed_timestamp": observed_timestamp.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "retentions": retentions,
        },
    )
    assert rows == [(expected_days, len(retentions))]
    if max(retentions) <= 2580:
        assert bucket_start + timedelta(days=max(42, rows[0][0])) >= observed_timestamp + timedelta(
            days=max(retentions)
        )


@pytest.mark.usefixtures("clickhouse_database")
def test_logs_pattern_buckets_keep_stamped_empty_patterns_and_drop_unstamped_rows() -> None:
    select = LOGS34_TO_PATTERN_BUCKETS_MV_SELECT().replace(
        f"FROM {django_settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.logs34", "FROM pattern_input"
    )
    rows = sync_execute(
        """
        WITH pattern_input AS (
            SELECT
                42 AS team_id,
                toDateTime64('2026-01-02 12:01:00', 6, 'UTC') AS timestamp,
                timestamp + toIntervalDay(row.3) AS original_expiry_timestamp,
                'checkout' AS service_name,
                'INFO' AS severity_text,
                CAST(map(), 'Map(String, String)') AS resource_attributes,
                toUInt8(row.1) AS pattern_version,
                row.2 AS pattern,
                row.4 AS internal_source
            FROM (
                SELECT arrayJoin([
                    (0, '', 14, ''),
                    (5, '', 14, ''),
                    (5, 'GET <N>', 14, ''),
                    (5, 'GET <N>', 30, ''),
                    (5, 'GET <N>', 14, 'hog_flow')
                ]) AS row
            )
        )
        SELECT pattern_version, pattern, internal_source, retention_days, log_count FROM ("""
        + select
        + ") ORDER BY pattern, internal_source"
    )
    assert rows == [(5, "", "", 15, 1), (5, "GET <N>", "", 31, 2), (5, "GET <N>", "hog_flow", 15, 1)]


@pytest.mark.usefixtures("clickhouse_database")
def test_metrics_kafka_metrics_counts_rows_toward_both_hops() -> None:
    select = METRICS4_INPUT_TO_METRICS_KAFKA_METRICS_MV_SELECT().replace(
        f"FROM {django_settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.metrics4_input", "FROM checkpoint_input"
    )
    rows = sync_execute(
        """
        WITH checkpoint_input AS (
            SELECT
                row.1 AS _topic,
                toUInt32(row.2) AS _partition,
                toUInt64(row.3) AS _offset,
                row.4 AS _source_topic,
                toUInt32(row.5) AS _source_partition,
                toDateTime64(row.6, 6, 'UTC') AS observed_timestamp
            FROM (
                SELECT arrayJoin([
                    ('clickhouse_metrics', 3, 10, 'ingestion_metrics', 7, '2026-01-02 12:00:00'),
                    ('clickhouse_metrics', 4, 20, 'ingestion_metrics', 7, '2026-01-02 12:00:30'),
                    ('clickhouse_metrics', 5, 11, '', 0, '2026-01-02 12:01:00')
                ]) AS row
            )
        )
        SELECT _topic, _partition, max_offset, toString(max_observed_timestamp) FROM ("""
        + select
        + ") ORDER BY _topic, _partition",
    )
    assert rows == [
        ("clickhouse_metrics", 3, 10, "2026-01-02 12:00:00.000000"),
        ("clickhouse_metrics", 4, 20, "2026-01-02 12:00:30.000000"),
        ("clickhouse_metrics", 5, 11, "2026-01-02 12:01:00.000000"),
        ("ingestion_metrics", 7, 0, "2026-01-02 12:00:30.000000"),
    ]


@pytest.mark.usefixtures("clickhouse_database")
def test_logs_kafka_metrics_counts_rows_toward_source_partition() -> None:
    select = KAFKA_LOGS_AVRO_KAFKA_METRICS_MV_SELECT().replace(
        f"FROM {django_settings.CLICKHOUSE_LOGS_CLUSTER_DATABASE}.logs34", "FROM metrics_input"
    )
    rows = sync_execute(
        """
        WITH metrics_input AS (
            SELECT
                source_row.1 AS _topic,
                toUInt32(source_row.2) AS _partition,
                toUInt64(source_row.3) AS _offset,
                source_row.4 AS _source_topic,
                toUInt32(source_row.5) AS _source_partition,
                toDateTime64('2026-01-02 12:00:00', 6, 'UTC') AS observed_timestamp,
                observed_timestamp AS timestamp
            FROM (
                SELECT arrayJoin([
                    ('clickhouse_logs', 3, 10, 'logs_ingestion', 7),
                    ('clickhouse_logs', 5, 11, '', 0)
                ]) AS source_row
            )
        )
        SELECT _topic, _partition, max_offset FROM ("""
        + select
        + ") ORDER BY _topic, _partition",
    )
    assert rows == [("clickhouse_logs", 3, 10), ("clickhouse_logs", 5, 11), ("logs_ingestion", 7, 0)]


def _column_definition_lines(block: str) -> Iterator[str]:
    for raw_line in block.splitlines():
        line = raw_line.strip().lstrip(",").strip()
        if not line or line.startswith("--") or line.startswith("INDEX "):
            continue
        yield line


def _declared_column_names(block: str) -> list[str]:
    return [line.split()[0] for line in _column_definition_lines(block)]


# Cuts a column definition down to its name and type, so a parenthesized type
# survives intact while a MATERIALIZED expression or a COMMENT is dropped.
_COLUMN_MODIFIER = re.compile(r"\s+(?:MATERIALIZED|DEFAULT|ALIAS|COMMENT|CODEC|TTL)\b")


def _flag_evaluations_table_columns(create_sql: str) -> list[str]:
    # Fail closed: without the anchor, the split would hand back the whole
    # statement and every caller would compare the same junk list, passing while
    # checking nothing.
    parts = re.split(r"\)\s*ENGINE\b", create_sql.split("(", 1)[1], maxsplit=1)
    assert len(parts) == 2, f"no column list found in {create_sql[:60]!r}"
    return [_COLUMN_MODIFIER.split(line, maxsplit=1)[0].rstrip(",") for line in _column_definition_lines(parts[0])]


def _mv_projected_names(mv_sql: str) -> list[str]:
    projection = mv_sql.split("AS SELECT", 1)[1].split("\nFROM ", 1)[0]
    names: list[str] = []
    for raw_line in projection.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--"):
            continue
        names.append(line.rstrip(",").rsplit(" AS ", 1)[-1].strip())
    return names


def test_flag_evaluations_mv_projection_matches_column_template():
    # Every flag_evaluations table renders from one column template, but the MV
    # hand-writes its SELECT projection. Order matters as much as membership: the
    # MV writes to writable_flag_evaluations positionally, so a dropped or
    # reordered column lands data in the wrong column without raising.
    template_columns = _declared_column_names(FLAG_EVALUATIONS_KAFKA_COLUMNS)
    assert template_columns

    kafka_meta_columns = _declared_column_names(KAFKA_COLUMNS_WITH_PARTITION)
    assert _mv_projected_names(FLAG_EVALUATIONS_MV_SQL()) == template_columns + kafka_meta_columns


@pytest.mark.usefixtures("clickhouse_database")
def test_flag_evaluations_mv_overrides_producer_values() -> None:
    select = FLAG_EVALUATIONS_MV_SELECT_SQL().replace(
        f"FROM {django_settings.CLICKHOUSE_DATABASE}.{KAFKA_FLAG_EVALUATIONS_TABLE}", "FROM mv_input"
    )
    rows = sync_execute(
        """
        WITH mv_input AS (
            SELECT
                generateUUIDv4() AS uuid,
                '$feature_flag_called' AS event,
                '{}' AS properties,
                toDateTime64('2020-01-01 00:00:00', 6, 'UTC') AS timestamp,
                1 AS team_id,
                'user' AS distinct_id,
                timestamp AS created_at,
                generateUUIDv4() AS person_id,
                arrayJoin(['', '{"email": "a@example.com"}']) AS person_properties,
                timestamp AS person_created_at,
                timestamp AS inserted_at,
                'full' AS person_mode,
                toDateTime('2020-01-01 00:00:00', 'UTC') AS _timestamp,
                0 AS _offset,
                0 AS _partition
        )
        SELECT inserted_at > timestamp, person_properties FROM ("""
        + select
        + ") ORDER BY person_properties"
    )
    assert rows == [(1, '{"email": "a@example.com"}'), (1, "{}")]


def test_flag_evaluations_read_table_declares_every_stored_column():
    # The typed property columns carry their DEFAULT expression on
    # sharded_flag_evaluations, which computes them, and are repeated as plain
    # columns on the Distributed read table, which computes nothing. Those two
    # lists are maintained by hand, so a column or a type changed in one and not
    # the other stays invisible until a query asks flag_evaluations for
    # something only the shards have.
    stored_columns = _flag_evaluations_table_columns(FLAG_EVALUATIONS_TABLE_SQL())
    assert stored_columns

    assert _flag_evaluations_table_columns(DISTRIBUTED_FLAG_EVALUATIONS_TABLE_SQL()) == stored_columns


# The comment above _COPIED_COLUMNS gives the reason the backfill leaves out each of these columns.
_FLAG_EVALUATIONS_COLUMNS_THE_BACKFILL_LEAVES_OUT = {"inserted_at", "_offset", "_partition"}

# MATERIALIZED, so no insert can name them, and every shard computes them from the JSON.
_FLAG_EVALUATIONS_PROPERTY_GROUP_COLUMN_NAMES = {
    group.definition.get_column_name(group.source_column, group.group_name)
    for group in iter_groups(flag_evaluations_property_group_definitions)
}


def test_flag_evaluations_backfill_copies_every_stored_column():
    # A column that the backfill does not copy gets its DEFAULT on every backfilled row. No error
    # reports this. The typed columns compute their DEFAULT from properties, so the copy leaves them
    # out by design. Any other new column fails here until the copy or the set above names it.
    stored = {column.split()[0] for column in _flag_evaluations_table_columns(FLAG_EVALUATIONS_TABLE_SQL())}
    typed = set(_declared_column_names(_FLAG_EVALUATIONS_TYPED_COLUMNS))

    assert typed
    assert stored == (
        set(_COPIED_COLUMNS)
        | typed
        | _FLAG_EVALUATIONS_COLUMNS_THE_BACKFILL_LEAVES_OUT
        | _FLAG_EVALUATIONS_PROPERTY_GROUP_COLUMN_NAMES
    )


def _hogql_column_names(table: Table) -> set[str]:
    names: set[str] = set()
    for field in table.fields.values():
        if isinstance(field, Table):
            names |= _hogql_column_names(field)
        elif isinstance(field, DatabaseField) and not isinstance(field, ExpressionField):
            names.add(field.name)
    return names


# _timestamp, _offset and _partition are Kafka metadata, deliberately not exposed to customers.
_FLAG_EVALUATIONS_COLUMNS_HIDDEN_FROM_HOGQL = {
    "_timestamp",
    "_offset",
    "_partition",
    *_FLAG_EVALUATIONS_PROPERTY_GROUP_COLUMN_NAMES,
}


def test_flag_evaluations_hogql_table_matches_the_read_table():
    # The HogQL table spells its column names by hand, and spells the read table's name again
    # because it cannot import this module (posthog/hogql/test/test_no_django_imports.py). Both
    # copies drift silently: a query naming a column the shards lack fails only when someone runs
    # it. Asserting the difference rather than a subset means a column added to the read table has
    # to be either exposed or named here, instead of staying invisible to HogQL by default.
    declared = {
        column.split()[0] for column in _flag_evaluations_table_columns(DISTRIBUTED_FLAG_EVALUATIONS_TABLE_SQL())
    }
    exposed = _hogql_column_names(FlagEvaluationsTable())

    assert FLAG_EVALUATIONS_CLICKHOUSE_TABLE == FLAG_EVALUATIONS_TABLE
    assert declared - exposed == _FLAG_EVALUATIONS_COLUMNS_HIDDEN_FROM_HOGQL
    assert exposed - declared == set()


# The flag topic does not carry these columns. The MV leaves them out, so each takes its type default on insert.
_FLAG_EVALUATIONS_JSON_COLUMNS_NOT_IN_TOPIC = {
    "elements_chain",
    "consumer_breadcrumbs",
    "historical_migration",
    *(f"group{n}_{suffix}" for n in range(5) for suffix in ("properties", "created_at")),
}


def test_flag_evaluations_json_read_table_declares_every_stored_column():
    stored_columns = _flag_evaluations_table_columns(FLAG_EVALUATIONS_JSON_TABLE_SQL())
    assert stored_columns

    assert _flag_evaluations_table_columns(DISTRIBUTED_FLAG_EVALUATIONS_JSON_TABLE_SQL()) == stored_columns


def test_flag_evaluations_json_writable_table_omits_only_the_derived_columns():
    stored = _flag_evaluations_table_columns(FLAG_EVALUATIONS_JSON_TABLE_SQL())
    writable = _flag_evaluations_table_columns(WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL())

    assert [column.split()[0] for column in stored if column not in writable] == [
        "elements_chain_href",
        "elements_chain_texts",
        "elements_chain_ids",
        "elements_chain_elements",
        "flag_key",
        "response",
        "request_id",
    ]


@pytest.mark.usefixtures("clickhouse_database")
def test_flag_evaluations_json_fills_typed_columns_from_the_cleaned_json() -> None:
    for drop_sql in (
        *DROP_FLAG_EVALUATIONS_JSON_PROXY_TABLES_SQL(),
        DROP_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
    ):
        sync_execute(drop_sql)
    for create_sql in (
        FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
        DISTRIBUTED_FLAG_EVALUATIONS_JSON_TABLE_SQL(),
    ):
        sync_execute(create_sql)

    select = FLAG_EVALUATIONS_JSON_MV_SELECT_SQL().replace(
        f"FROM {django_settings.CLICKHOUSE_DATABASE}.{KAFKA_FLAG_EVALUATIONS_JSON_TABLE}", "FROM mv_input"
    )
    team_id = time.time_ns()
    mv_input = """
        SELECT
            generateUUIDv4() AS uuid,
            '$feature_flag_called' AS event,
            row.2 AS properties,
            toDateTime64('2020-01-01 00:00:00', 6, 'UTC') AS timestamp,
            toInt64({team_id}) AS team_id,
            row.1 AS distinct_id,
            timestamp AS created_at,
            generateUUIDv4() AS person_id,
            '' AS person_properties,
            timestamp AS person_created_at,
            timestamp AS inserted_at,
            'full' AS person_mode,
            toDateTime('2020-01-01 00:00:00', 'UTC') AS _timestamp,
            toUInt64(0) AS _offset,
            toUInt64(0) AS _partition
        FROM (
            SELECT arrayJoin([
                ('true', '{{"$feature_flag":"f","$feature_flag_response":true,"$feature_flag_request_id":"r1"}}'),
                ('false', '{{"$feature_flag":"f","$feature_flag_response":false,"$feature_flag_request_id":"r2"}}'),
                ('variant', '{{"$feature_flag":"f","$feature_flag_response":"variant-a","$feature_flag_request_id":"r3"}}'),
                ('null', '{{"$feature_flag":"f","$feature_flag_response":null}}'),
                ('absent', '{{"$feature_flag":"f"}}')
            ]) AS row
        )
    """.format(team_id=team_id)
    columns = [
        name
        for name, _ in sync_execute(
            f"WITH mv_input AS ({mv_input}) SELECT * FROM ({select}) LIMIT 0", with_column_types=True
        )[1]
    ]
    writable_columns = [
        column.split()[0] for column in _flag_evaluations_table_columns(WRITABLE_FLAG_EVALUATIONS_JSON_TABLE_SQL())
    ]
    assert set(columns) <= set(writable_columns)
    assert set(writable_columns) - set(columns) == _FLAG_EVALUATIONS_JSON_COLUMNS_NOT_IN_TOPIC

    column_list = ", ".join(f"`{column}`" for column in columns)
    sync_execute(
        f"INSERT INTO {FLAG_EVALUATIONS_JSON_WRITABLE_TABLE} ({column_list}) "
        f"WITH mv_input AS ({mv_input}) SELECT {column_list} FROM ({select}) "
        "SETTINGS distributed_foreground_insert = 1"
    )

    rows = sync_execute(
        "SELECT distinct_id, flag_key, response, request_id, inserted_at > timestamp, captured_at = created_at "
        f"FROM {FLAG_EVALUATIONS_JSON_TABLE} "
        "WHERE team_id = %(team_id)s ORDER BY distinct_id",
        {"team_id": team_id},
    )
    assert rows == [
        ("absent", "f", "", "", 1, 1),
        ("false", "f", "false", "r2", 1, 1),
        ("null", "f", "null", "", 1, 1),
        ("true", "f", "true", "r1", 1, 1),
        ("variant", "f", "variant-a", "r3", 1, 1),
    ]


@pytest.fixture(autouse=True)
def mock_uuid4(mocker):
    mock_uuid4 = mocker.patch("uuid.uuid4")
    mock_uuid4.return_value = uuid.UUID("77f1df52-4b43-11e9-910f-b8ca3a9b9f3e")
    yield mock_uuid4
