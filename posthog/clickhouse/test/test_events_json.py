import json
from uuid import uuid4

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin

from posthog.hogql.printer.events_json_document import (
    EVENTS_PROPERTIES_DECLARED_STRING_PATHS,
    json_document_sql,
    person_document_sql,
)

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.events_json import is_temporary_event_property
from posthog.models.event.sql import (
    EVENTS_JSON_RECENT_MV_SQL,
    EVENTS_JSON_TABLE_MV_SQL,
    EVENTS_TABLE_BASE_SQL,
    KAFKA_EVENTS_NATIVE_JSON_EXTRA_FIELDS,
)


@pytest.mark.parametrize(
    "key, expected",
    [
        ("$set", True),
        ("$lib_custom_api_host", True),
        ("$sdk_debug_replay_flushed_size", True),
        ("$sdk_debug_current_session_duration.value", True),
        ("$set.foo", False),
        ("$sent_at", False),
        ("$sdk_debug_current_session_duration", False),
        ("custom", False),
    ],
)
def test_is_temporary_event_property(key: str, expected: bool) -> None:
    assert is_temporary_event_property(key) is expected


class TestEventsJsonRecent(ClickhouseTestMixin, BaseTest):
    def test_stores_export_documents_with_temporary_properties_and_keeps_flag_calls(self) -> None:
        # Both MVs read Kafka tables. A Null table with the Kafka columns, virtual ones included with Kafka's types,
        # lets one insert feed both of them.
        source = "test_events_json_recent_source"
        sync_execute(
            EVENTS_TABLE_BASE_SQL.format(
                table_name=source,
                on_cluster_clause="",
                engine="Null",
                extra_fields=KAFKA_EVENTS_NATIVE_JSON_EXTRA_FIELDS
                + ", _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64"
                + ", `_headers.name` Array(String), `_headers.value` Array(String)",
                dynamically_materialized_columns="",
                materialized_columns="",
                indexes="",
            )
        )
        self.addCleanup(sync_execute, f"DROP TABLE IF EXISTS {source}")
        sync_execute(EVENTS_JSON_TABLE_MV_SQL(mv_name=f"{source}_events_json_mv", kafka_table=source, on_cluster=False))
        self.addCleanup(sync_execute, f"DROP TABLE IF EXISTS {source}_events_json_mv")
        sync_execute(EVENTS_JSON_RECENT_MV_SQL(mv_name=f"{source}_recent_mv", kafka_table=source))
        self.addCleanup(sync_execute, f"DROP TABLE IF EXISTS {source}_recent_mv")

        pageview_uuid, flag_call_uuid = uuid4(), uuid4()
        properties = {
            "$browser": "Chrome",
            "$current_url": "https://example.com/a/b?x=1",
            "$feature_flags": {"flag-a": True, "flag-b": "variant"},
            "$set": {"email": "a@example.com"},
            "a.b": 1,
            "nested": {"x.y": [1, 2.5, "s"]},
            "text": 'héllo 🦔 "quoted" /x/y/',
            "key/with/slashes": "v",
        }
        person_properties = {"email": "a@example.com", "$browser": "Firefox"}
        sync_execute(
            f"""
            INSERT INTO {source} (uuid, event, properties, person_properties, timestamp, team_id, distinct_id, _timestamp)
            VALUES
                (%(pageview_uuid)s, '$pageview', %(properties)s, %(person_properties)s, now64(), %(team_id)s, 'd1', now()),
                (%(flag_call_uuid)s, '$feature_flag_called', '{{}}', '{{}}', now64(), %(team_id)s, 'd1', now())
            """,
            {
                "pageview_uuid": pageview_uuid,
                "flag_call_uuid": flag_call_uuid,
                "team_id": self.team.pk,
                "properties": json.dumps(properties),
                "person_properties": json.dumps(person_properties),
            },
        )

        uuids = {"team_id": self.team.pk, "uuids": [pageview_uuid, flag_call_uuid]}
        recent = sync_execute(
            """
            SELECT uuid, properties, person_properties, temporary_properties
            FROM events_json_recent
            WHERE team_id = %(team_id)s AND uuid IN %(uuids)s
            ORDER BY event
            """,
            uuids,
        )
        from_events_json = sync_execute(
            f"""
            SELECT
                uuid,
                {json_document_sql("properties", exclude_empty_key="$feature_flags", declared_string_paths=EVENTS_PROPERTIES_DECLARED_STRING_PATHS)},
                {person_document_sql("person_properties")},
                {json_document_sql("temporary_properties")}
            FROM events_json
            WHERE team_id = %(team_id)s AND uuid IN %(uuids)s
            ORDER BY event
            SETTINGS json_type_escape_dots_in_keys = 1
            """,
            uuids,
        )

        assert [row[0] for row in recent] == [flag_call_uuid, pageview_uuid]
        # events_json keeps the temporary properties in their own column. The recent table also has them in properties.
        assert [(row[0], *(json.loads(document) for document in row[1:])) for row in recent] == [
            (uuid, {**json.loads(stored), **json.loads(temporary)}, json.loads(person), json.loads(temporary))
            for uuid, stored, person, temporary in from_events_json
        ]
        _, stored_properties, stored_person_properties, stored_temporary_properties = recent[1]
        assert {
            "properties": json.loads(stored_properties),
            "person_properties": json.loads(stored_person_properties),
            "temporary_properties": json.loads(stored_temporary_properties),
        } == {
            "properties": {
                "$browser": "Chrome",
                "$current_url": "https://example.com/a/b?x=1",
                "$feature_flags": {"flag-a": "true", "flag-b": "variant"},
                "$set": {"email": "a@example.com"},
                "a.b": 1,
                "nested": {"x.y": [1, 2.5, "s"]},
                "text": 'héllo 🦔 "quoted" /x/y/',
                "key/with/slashes": "v",
            },
            "person_properties": person_properties,
            "temporary_properties": {"$set": {"email": "a@example.com"}},
        }


class TestEventSourceReceiptSchema(ClickhouseTestMixin, BaseTest):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        for table in ("sharded_events", "sharded_events_json"):
            sync_execute(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS source_id String, ADD COLUMN IF NOT EXISTS copy_id String"
            )

    def test_identified_event_inserts_do_not_materialize_receipts(self) -> None:
        team_id = self.team.pk
        default_uuid, explicit_uuid, null_uuid, ordinary_uuid, json_uuid, proxy_uuid = (uuid4() for _ in range(6))
        params = {
            "team_id": team_id,
            "default_uuid": default_uuid,
            "explicit_uuid": explicit_uuid,
            "null_uuid": null_uuid,
            "ordinary_uuid": ordinary_uuid,
            "json_uuid": json_uuid,
            "proxy_uuid": proxy_uuid,
        }
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(default_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-default', 'copy-default', DEFAULT, now()),
                (%(explicit_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-explicit', 'copy-explicit', '2026-01-02 03:04:05.123456', now()),
                (%(null_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-null', 'copy-null', NULL, now()),
                (%(ordinary_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', '', '', now64(), now())
            """,
            params,
        )
        sync_execute(
            """
            INSERT INTO sharded_events_json
                (uuid, event, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(json_uuid)s, 'receipt-test', now64(), %(team_id)s, 'distinct', 'source-json', 'copy-json', '2026-01-02 03:04:05.123456', now())
            """,
            params,
        )
        sync_execute(
            """
            INSERT INTO writable_events (uuid, event, properties, timestamp, team_id, distinct_id)
            VALUES (%(proxy_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct')
            """,
            params,
        )
        rows = sync_execute(
            """
            SELECT source_id, copy_id, ifNull(toString(inserted_at), 'NULL'), isNull(inserted_at)
            FROM sharded_events
            WHERE team_id = %(team_id)s
              AND uuid IN (%(default_uuid)s, %(explicit_uuid)s, %(null_uuid)s)
            ORDER BY source_id
            """,
            params,
        )
        assert rows[0][:2] == ("source-default", "copy-default")
        assert rows[0][3] == 0
        assert rows[1] == ("source-explicit", "copy-explicit", "2026-01-02 03:04:05.123456", 0)
        assert rows[2] == ("source-null", "copy-null", "NULL", 1)
        assert sync_execute(
            """
                SELECT source_id, copy_id
                FROM sharded_events_json
                WHERE team_id = %(team_id)s AND source_id != ''
                """,
            params,
        ) == [("source-json", "copy-json")]
        assert sync_execute(
            """
            SELECT source_id, copy_id
            FROM sharded_events
            WHERE team_id = %(team_id)s AND uuid = %(proxy_uuid)s
            """,
            params,
        ) == [("", "")]
        assert (
            sync_execute(
                "SELECT count() FROM event_source_receipts WHERE team_id = %(team_id)s",
                params,
            )[0][0]
            == 0
        )

    def test_event_retry_keeps_latest_stored_clock_without_materializing_receipts(self) -> None:
        team_id = self.team.pk
        retry_uuid, json_retry_uuid = uuid4(), uuid4()
        insert = """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(retry_uuid)s, 'receipt-test', '{}', toDateTime64(%(event_timestamp)s, 6, 'UTC'), %(team_id)s, 'distinct', 'source-retry', 'copy-retry', toDateTime64(%(inserted_at)s, 6, 'UTC'), toDateTime(%(kafka_timestamp)s))
            """
        for inserted_at, kafka_timestamp in [
            ("2026-01-02 03:04:05.111111", "2026-01-02 03:04:05"),
            ("2026-01-02 03:04:06.222222", "2026-01-02 03:04:06"),
        ]:
            sync_execute(
                insert,
                {
                    "team_id": team_id,
                    "retry_uuid": retry_uuid,
                    "event_timestamp": "2026-01-02 03:04:05",
                    "inserted_at": inserted_at,
                    "kafka_timestamp": kafka_timestamp,
                },
            )
            sync_execute(
                """
                INSERT INTO sharded_events_json
                    (uuid, event, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
                VALUES
                    (%(json_retry_uuid)s, 'receipt-test', toDateTime64(%(event_timestamp)s, 6, 'UTC'), %(team_id)s, 'distinct', 'source-json-retry', 'copy-json-retry', toDateTime64(%(inserted_at)s, 6, 'UTC'), toDateTime(%(kafka_timestamp)s))
                """,
                {
                    "team_id": team_id,
                    "json_retry_uuid": json_retry_uuid,
                    "event_timestamp": "2026-01-02 03:04:05",
                    "inserted_at": inserted_at,
                    "kafka_timestamp": kafka_timestamp,
                },
            )
        sync_execute("OPTIMIZE TABLE sharded_events PARTITION '202601' FINAL")
        sync_execute("OPTIMIZE TABLE sharded_events_json PARTITION '202601' FINAL")
        assert sync_execute(
            """
            SELECT toString(inserted_at)
            FROM sharded_events
            WHERE team_id = %(team_id)s AND source_id = 'source-retry' AND copy_id = 'copy-retry'
            """,
            {"team_id": team_id},
        ) == [("2026-01-02 03:04:06.222222",)]
        assert sync_execute(
            """
            SELECT toString(inserted_at)
            FROM sharded_events_json
            WHERE team_id = %(team_id)s AND source_id = 'source-json-retry' AND copy_id = 'copy-json-retry'
            """,
            {"team_id": team_id},
        ) == [("2026-01-02 03:04:06.222222",)]
        assert (
            sync_execute(
                """
                SELECT count()
                FROM event_source_receipts
                WHERE team_id = %(team_id)s
                  AND source_id IN ('source-retry', 'source-json-retry')
                """,
                {"team_id": team_id},
            )[0][0]
            == 0
        )

    def test_event_retry_does_not_restore_receipt_after_tombstone(self) -> None:
        team_id = self.team.pk
        old_uuid, retry_uuid = uuid4(), uuid4()
        params = {
            "team_id": team_id,
            "old_uuid": old_uuid,
            "retry_uuid": retry_uuid,
            "old_captured_at": "2020-01-01 00:00:00.000000",
        }
        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', 'sharded_events-v1', 'source-tombstone', 'copy-tombstone', %(old_uuid)s,
                 '2026-01-02 03:04:05.123456', 1, toDateTime64(%(old_captured_at)s, 6, 'UTC'))
            """,
            params,
        )
        assert sync_execute(
            """
            SELECT toString(event_uuid) FROM event_source_receipts
            WHERE team_id = %(team_id)s
              AND source_id = 'source-tombstone'
              AND copy_id = 'copy-tombstone'
            """,
            params,
        ) == [(str(old_uuid),)]
        sync_execute(
            """
            ALTER TABLE sharded_event_source_receipts
            DELETE WHERE team_id = %(team_id)s
              AND source_id = 'source-tombstone'
              AND copy_id = 'copy-tombstone'
            SETTINGS mutations_sync = 2
            """,
            params,
        )
        assert (
            sync_execute(
                """
                SELECT count() FROM event_source_receipts
                WHERE team_id = %(team_id)s AND source_id = 'source-tombstone'
                """,
                params,
            )[0][0]
            == 0
        )
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(retry_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-tombstone', 'copy-tombstone',
                 '2026-01-02 03:04:06.654321', now())
            """,
            params,
        )
        assert (
            sync_execute(
                """
                SELECT count() FROM event_source_receipts
                WHERE team_id = %(team_id)s AND source_id = 'source-tombstone'
                """,
                params,
            )[0][0]
            == 0
        )

    def test_event_retry_does_not_restore_receipt_after_ttl(self) -> None:
        team_id = self.team.pk
        old_uuid, retry_uuid = uuid4(), uuid4()
        params = {
            "team_id": team_id,
            "old_uuid": old_uuid,
            "retry_uuid": retry_uuid,
            "old_captured_at": "2020-01-01 00:00:00.000000",
        }
        sync_execute(
            """
            INSERT INTO sharded_event_source_receipts
                (team_id, target_table, target_generation, source_id, copy_id, event_uuid, inserted_at,
                 _source_inserted_at_version, captured_at)
            VALUES
                (%(team_id)s, 'sharded_events', 'sharded_events-v1', 'source-ttl', 'copy-ttl', %(old_uuid)s,
                 '2026-01-02 03:04:05.123456', 1, toDateTime64(%(old_captured_at)s, 6, 'UTC'))
            """,
            params,
        )
        assert sync_execute(
            """
            SELECT toString(event_uuid) FROM event_source_receipts
            WHERE team_id = %(team_id)s
              AND source_id = 'source-ttl'
              AND copy_id = 'copy-ttl'
            """,
            params,
        ) == [(str(old_uuid),)]
        try:
            sync_execute("ALTER TABLE sharded_event_source_receipts MODIFY TTL captured_at + INTERVAL 7 DAY DELETE")
            sync_execute("OPTIMIZE TABLE sharded_event_source_receipts FINAL")
            assert (
                sync_execute(
                    """
                    SELECT count() FROM event_source_receipts
                    WHERE team_id = %(team_id)s AND source_id = 'source-ttl'
                    """,
                    params,
                )[0][0]
                == 0
            )
            sync_execute(
                """
                INSERT INTO sharded_events
                    (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
                VALUES
                    (%(retry_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-ttl', 'copy-ttl',
                     '2026-01-02 03:04:06.654321', now())
                """,
                params,
            )
            assert (
                sync_execute(
                    """
                    SELECT count() FROM event_source_receipts
                    WHERE team_id = %(team_id)s AND source_id = 'source-ttl'
                    """,
                    params,
                )[0][0]
                == 0
            )
        finally:
            sync_execute("ALTER TABLE sharded_event_source_receipts REMOVE TTL")
