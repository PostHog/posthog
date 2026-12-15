import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin

from posthog.hogql.printer.events_json_document import (
    EVENTS_PROPERTIES_DECLARED_STRING_PATHS,
    json_document_sql,
    person_document_sql,
)

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.event_source_receipts import (
    SourceReceipt,
    SourceReceiptKey,
    SourceReceiptLookupStatus,
    deliver_source_receipts,
    erase_source_receipts,
    lookup_source_receipts,
    resolve_target_generation,
)
from posthog.clickhouse.events_json import is_temporary_event_property
from posthog.models.event.sql import (
    EVENT_SOURCE_IDENTITY_COLUMNS,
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
                + EVENT_SOURCE_IDENTITY_COLUMNS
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


@pytest.mark.parametrize("version", [1.0, True, "1", 2])
def test_source_receipt_rejects_unsupported_version_values(version) -> None:
    with pytest.raises(ValueError):
        SourceReceipt(
            team_id=1,
            target_generation="generation",
            source_id="source",
            copy_id="copy",
            inserted_at=None,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
            source_inserted_at_version=version,
        )


class TestEventSourceReceipts(ClickhouseTestMixin, BaseTest):
    def _insert_legacy_event(
        self,
        *,
        event_uuid,
        source_id: str,
        copy_id: str,
        inserted_at: str,
    ) -> None:
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', %(source_id)s, %(copy_id)s, %(inserted_at)s, now())
            """,
            {
                "uuid": event_uuid,
                "team_id": self.team.pk,
                "source_id": source_id,
                "copy_id": copy_id,
                "inserted_at": inserted_at,
            },
        )

    def _lookup(
        self,
        source_id: str,
        copy_id: str,
        *,
        target_table: str = "sharded_events",
        target_generation: str | None = None,
    ):
        generation = target_generation or resolve_target_generation(target_table)
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=generation,
            source_id=source_id,
            copy_id=copy_id,
        )
        return key, lookup_source_receipts(
            target_generation=generation,
            target_table=target_table,
            keys=[key],
        )[key]

    def test_captures_stored_clock_null_and_explicit_values(self) -> None:
        team_id = self.team.pk
        sync_execute(
            """
            INSERT INTO sharded_events
                (uuid, event, properties, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(default_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-default', 'copy-default', DEFAULT, now()),
                (%(null_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-null', 'copy-null', NULL, now()),
                (%(explicit_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', 'source-explicit', 'copy-explicit', '2026-01-02 03:04:05.123456', now()),
                (%(empty_uuid)s, 'receipt-test', '{}', now64(), %(team_id)s, 'distinct', '', '', now64(), now())
            """,
            {
                "team_id": team_id,
                "default_uuid": uuid4(),
                "null_uuid": uuid4(),
                "explicit_uuid": uuid4(),
                "empty_uuid": uuid4(),
            },
        )

        stored_default = sync_execute(
            """
            SELECT toString(inserted_at)
            FROM sharded_events
            WHERE team_id = %(team_id)s AND source_id = 'source-default'
            """,
            {"team_id": team_id},
        )[0][0]
        _, default_result = self._lookup("source-default", "copy-default")
        assert default_result.status is SourceReceiptLookupStatus.MATCHED
        assert default_result.record is not None
        assert default_result.receipt is not None
        assert default_result.receipt.inserted_at is not None
        assert default_result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == stored_default
        assert default_result.receipt.source_inserted_at_version == 1
        stored_recorded_at = sync_execute(
            """
            SELECT toString(captured_at)
            FROM event_source_receipts
            WHERE target_table = 'sharded_events'
              AND target_generation = %(target_generation)s
              AND team_id = %(team_id)s
              AND source_id = 'source-default'
            """,
            {"team_id": team_id, "target_generation": default_result.key.target_generation},
        )[0][0]
        assert default_result.receipt.recorded_at.strftime("%Y-%m-%d %H:%M:%S.%f") == stored_recorded_at

        _, null_result = self._lookup("source-null", "copy-null")
        assert null_result.status is SourceReceiptLookupStatus.MATCHED
        assert null_result.receipt is not None
        assert null_result.receipt.inserted_at is None

        _, explicit_result = self._lookup("source-explicit", "copy-explicit")
        assert explicit_result.status is SourceReceiptLookupStatus.MATCHED
        assert explicit_result.receipt is not None
        assert explicit_result.receipt.inserted_at is not None
        assert explicit_result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"

        _, stale_generation_result = self._lookup(
            "source-explicit", "copy-explicit", target_generation="stale-generation"
        )
        assert stale_generation_result.status is SourceReceiptLookupStatus.MISSING

        assert (
            sync_execute(
                """
                SELECT count()
                FROM event_source_receipts
                WHERE target_table = 'sharded_events' AND team_id = %(team_id)s
                """,
                {"team_id": team_id},
            )[0][0]
            == 3
        )

    def test_captures_native_events_json_receipt(self) -> None:
        event_uuid = uuid4()
        sync_execute(
            """
            INSERT INTO sharded_events_json
                (uuid, event, timestamp, team_id, distinct_id, source_id, copy_id, inserted_at, _timestamp)
            VALUES
                (%(uuid)s, 'receipt-test', now64(), %(team_id)s, 'distinct', 'source-json', 'copy-json', '2026-01-02 03:04:05.123456', now())
            """,
            {"uuid": event_uuid, "team_id": self.team.pk},
        )

        target_generation = resolve_target_generation("sharded_events_json")
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=target_generation,
            source_id="source-json",
            copy_id="copy-json",
        )
        result = lookup_source_receipts(
            target_generation=target_generation,
            target_table="sharded_events_json",
            keys=[key],
        )[key]
        assert result.status is SourceReceiptLookupStatus.MATCHED
        assert result.event_uuid == event_uuid
        assert result.receipt is not None
        assert result.receipt.inserted_at is not None
        assert result.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"

    def test_conflicting_retry_survives_merge_and_fails_closed(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-retry",
            copy_id="copy-retry",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-retry",
            copy_id="copy-retry",
            inserted_at="2026-01-02 03:04:06.654321",
        )

        key, result = self._lookup("source-retry", "copy-retry")
        assert result.status is SourceReceiptLookupStatus.CONFLICTING
        assert len(result.conflicting_records) == 2
        assert {
            record.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f")
            for record in result.conflicting_records
            if record.receipt.inserted_at is not None
        } == {"2026-01-02 03:04:05.123456", "2026-01-02 03:04:06.654321"}

        sync_execute("OPTIMIZE TABLE sharded_events FINAL")
        after_merge = lookup_source_receipts(
            target_generation=key.target_generation,
            target_table="sharded_events",
            keys=[key],
        )[key]
        assert after_merge.status is SourceReceiptLookupStatus.CONFLICTING
        assert len(after_merge.conflicting_records) == 2

        _, missing_result = self._lookup("source-missing", "copy-missing")
        assert missing_result.status is SourceReceiptLookupStatus.MISSING

    def test_delivers_matched_receipt_with_stored_clock(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-deliver",
            copy_id="copy-deliver",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        generation = resolve_target_generation("sharded_events")
        key = SourceReceiptKey(
            team_id=self.team.pk,
            target_generation=generation,
            source_id="source-deliver",
            copy_id="copy-deliver",
        )

        class Sink:
            def __init__(self) -> None:
                self.records = []

            def record_source_receipts(self, records) -> None:
                self.records.extend(records)

        sink = Sink()
        results = deliver_source_receipts(
            sink,
            target_generation=generation,
            target_table="sharded_events",
            keys=[key],
        )
        assert results[key].status is SourceReceiptLookupStatus.MATCHED
        assert len(sink.records) == 1
        record = sink.records[0]
        assert record.receipt.key == key
        assert record.event_uuid == event_uuid
        assert record.receipt.inserted_at is not None
        assert record.receipt.inserted_at.strftime("%Y-%m-%d %H:%M:%S.%f") == "2026-01-02 03:04:05.123456"
        assert record.receipt.recorded_at > datetime(2020, 1, 1, tzinfo=UTC)

    def test_erases_receipts_only_for_the_stored_generation(self) -> None:
        event_uuid = uuid4()
        self._insert_legacy_event(
            event_uuid=event_uuid,
            source_id="source-erase",
            copy_id="copy-erase",
            inserted_at="2026-01-02 03:04:05.123456",
        )
        generation = resolve_target_generation("sharded_events")
        erase_source_receipts(
            team_id=self.team.pk,
            target_generation="stale-generation",
            target_table="sharded_events",
            event_uuids=[event_uuid],
        )
        _, still_present = self._lookup("source-erase", "copy-erase")
        assert still_present.status is SourceReceiptLookupStatus.MATCHED

        erase_source_receipts(
            team_id=self.team.pk,
            target_generation=generation,
            target_table="sharded_events",
            event_uuids=[event_uuid],
        )
        _, erased = self._lookup("source-erase", "copy-erase")
        assert erased.status is SourceReceiptLookupStatus.MISSING
