import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.errors import InternalCHQueryError
from posthog.exceptions import ClickHouseAtCapacity, ClickHouseQueryMemoryLimitExceeded, ClickHouseQueryTimeOut
from posthog.models.person.util import create_person, create_person_distinct_id
from posthog.temporal.ingestion_acceptance_test.client import CapturedEvent, Person, PostHogClient
from posthog.temporal.ingestion_acceptance_test.config import Config


@pytest.fixture
def config() -> Config:
    return Config(
        api_host="https://test.posthog.com",
        project_api_key="phc_test_key",
        team_id=12345,
        event_timeout_seconds=5,
        poll_interval_seconds=0.1,
    )


@pytest.fixture
def mock_posthog_sdk() -> MagicMock:
    return MagicMock()


@pytest.fixture
def client(config: Config, mock_posthog_sdk: MagicMock) -> Generator[PostHogClient]:
    client = PostHogClient(config, mock_posthog_sdk)
    yield client
    client.shutdown()


class TestCaptureEvent:
    def test_calls_sdk_with_correct_arguments(self, client: PostHogClient, mock_posthog_sdk: MagicMock) -> None:
        properties = {"key": "value", "$set": {"email": "test@example.com"}}

        event_uuid = client.capture_event(
            event_name="test_event",
            distinct_id="user_123",
            properties=properties,
        )

        mock_posthog_sdk.capture.assert_called_once_with(
            distinct_id="user_123",
            event="test_event",
            properties={"$ignore_sent_at": True, **properties},
            uuid=event_uuid,
        )

    def test_captured_events_are_tracked_per_test_and_cleared_when_taken(
        self, client: PostHogClient, mock_posthog_sdk: MagicMock
    ) -> None:
        event_uuid = client.capture_event(event_name="$test", distinct_id="user_1")
        alias_uuid = client.alias("alias_1", "user_1")
        merge_uuid = client.merge_dangerously("user_1", "user_2")

        captured = client.take_captured_events()

        assert [(c.uuid, c.event, c.distinct_id) for c in captured] == [
            (event_uuid, "$test", "user_1"),
            (alias_uuid, "$create_alias", "user_1"),
            (merge_uuid, "$merge_dangerously", "user_1"),
        ]
        assert client.take_captured_events() == []

    def test_uses_empty_dict_when_no_properties(self, client: PostHogClient, mock_posthog_sdk: MagicMock) -> None:
        client.capture_event(event_name="test_event", distinct_id="user_123")

        call_kwargs = mock_posthog_sdk.capture.call_args[1]
        assert call_kwargs["properties"] == {"$ignore_sent_at": True}


class TestFetchEventByUuid:
    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_sends_correct_clickhouse_query(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = []

        client._fetch_event_by_uuid("test-uuid-123")

        mock_sync_execute.assert_called_once()
        query = mock_sync_execute.call_args[0][0]
        params = mock_sync_execute.call_args[0][1]

        assert "WHERE team_id = %(team_id)s" in query
        assert "uuid = %(event_uuid)s" in query
        assert "timestamp >= %(min_timestamp)s" in query
        assert params["team_id"] == 12345
        assert params["event_uuid"] == "test-uuid-123"
        assert params["min_timestamp"] == client._test_start_date.isoformat()
        assert mock_sync_execute.call_args[1]["team_id"] == 12345

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_captured_event_when_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = [
            (
                uuid.UUID("00000000-0000-0000-0000-000000000123"),
                "test_event",
                "user_456",
                {"key": "value"},
                datetime(2024, 1, 1),
            )
        ]

        result = client._fetch_event_by_uuid("uuid-123")

        assert result is not None
        assert isinstance(result, CapturedEvent)
        assert result.uuid == "00000000-0000-0000-0000-000000000123"
        assert result.event == "test_event"
        assert result.distinct_id == "user_456"
        assert result.properties == {"key": "value"}

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_none_when_not_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = []

        result = client._fetch_event_by_uuid("nonexistent-uuid")

        assert result is None

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_parses_json_string_properties(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = [
            (
                uuid.UUID("00000000-0000-0000-0000-000000000123"),
                "test_event",
                "user_456",
                '{"key": "value"}',
                datetime(2024, 1, 1),
            )
        ]

        result = client._fetch_event_by_uuid("uuid-123")

        assert result is not None
        assert result.properties == {"key": "value"}


class TestFetchPersonByDistinctId:
    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_sends_correct_clickhouse_query(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = []

        client._fetch_person_by_distinct_id("user_123")

        mock_sync_execute.assert_called_once()
        query = mock_sync_execute.call_args[0][0]
        params = mock_sync_execute.call_args[0][1]

        assert "distinct_id = %(distinct_id)s" in query
        assert params["team_id"] == 12345
        assert params["distinct_id"] == "user_123"

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_person_when_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = [
            (
                uuid.UUID("00000000-0000-0000-0000-000000000abc"),
                {"email": "test@example.com", "name": "Test"},
                datetime(2024, 1, 1),
            )
        ]

        result = client._fetch_person_by_distinct_id("user_123")

        assert result is not None
        assert isinstance(result, Person)
        assert result.id == "00000000-0000-0000-0000-000000000abc"
        assert result.properties == {"email": "test@example.com", "name": "Test"}

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_none_when_not_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = []

        result = client._fetch_person_by_distinct_id("nonexistent-user")

        assert result is None


class TestFetchPersonByDistinctIdInClickHouse(ClickhouseTestMixin, BaseTest):
    PERSON_A = "00000000-0000-0000-0000-00000000000a"
    PERSON_B = "00000000-0000-0000-0000-00000000000b"

    @parameterized.expand(
        [
            (
                "latest_person_version_wins",
                [(PERSON_A, 0, {"v": 1}, False), (PERSON_A, 1, {"v": 2}, False)],
                [(PERSON_A, 0, False)],
                (PERSON_A, {"v": 2}),
            ),
            (
                "distinct_id_moved_by_merge",
                [(PERSON_A, 0, {"p": "a"}, False), (PERSON_B, 0, {"p": "b"}, False)],
                [(PERSON_A, 0, False), (PERSON_B, 1, False)],
                (PERSON_B, {"p": "b"}),
            ),
            (
                "deleted_distinct_id",
                [(PERSON_A, 0, {}, False)],
                [(PERSON_A, 0, False), (PERSON_A, 1, True)],
                None,
            ),
            (
                "deleted_person",
                [(PERSON_A, 0, {}, False), (PERSON_A, 1, {}, True)],
                [(PERSON_A, 0, False)],
                None,
            ),
        ]
    )
    def test_resolves_the_current_person(
        self,
        _name: str,
        person_rows: list[tuple[str, int, dict, bool]],
        distinct_id_rows: list[tuple[str, int, bool]],
        expected: tuple[str, dict] | None,
    ) -> None:
        for person_id, version, properties, is_deleted in person_rows:
            create_person(
                team_id=self.team.pk, uuid=person_id, version=version, properties=properties, is_deleted=is_deleted
            )
        for person_id, version, is_deleted in distinct_id_rows:
            create_person_distinct_id(self.team.pk, "user_123", person_id, version=version, is_deleted=is_deleted)
        config = Config(api_host="https://test.posthog.com", project_api_key="phc_test_key", team_id=self.team.pk)

        result = PostHogClient(config, MagicMock())._fetch_person_by_distinct_id("user_123")

        assert (None if result is None else (result.id, result.properties)) == expected


class TestFetchEventsByPersonId:
    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_resolves_via_person_distinct_id2_final(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = []

        client._fetch_events_by_person_id("test-person-id", expected_event_uuids={"some-uuid"})

        mock_sync_execute.assert_called_once()
        query = mock_sync_execute.call_args[0][0]
        params = mock_sync_execute.call_args[0][1]

        assert "person_distinct_id2 FINAL" in query
        assert "distinct_id IN" in query
        assert "timestamp >= %(min_timestamp)s" in query
        assert params["person_id"] == "test-person-id"
        assert params["min_timestamp"] == client._test_start_date.isoformat()

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_none_when_not_all_uuids_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        mock_sync_execute.return_value = [
            (uuid.UUID("00000000-0000-0000-0000-000000000001"), "ev", "u", {}, datetime(2024, 1, 1))
        ]

        result = client._fetch_events_by_person_id(
            "person-1", expected_event_uuids={"00000000-0000-0000-0000-000000000001", "missing-uuid"}
        )

        assert result is None

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_returns_events_when_all_uuids_found(self, mock_sync_execute: MagicMock, client: PostHogClient) -> None:
        uuid1 = uuid.UUID("00000000-0000-0000-0000-000000000001")
        uuid2 = uuid.UUID("00000000-0000-0000-0000-000000000002")
        mock_sync_execute.return_value = [
            (uuid1, "ev1", "u1", {"k": "v1"}, datetime(2024, 1, 1)),
            (uuid2, "ev2", "u2", {"k": "v2"}, datetime(2024, 1, 2)),
        ]

        result = client._fetch_events_by_person_id("person-1", expected_event_uuids={str(uuid1), str(uuid2)})

        assert result is not None
        assert len(result) == 2
        assert result[0].uuid == str(uuid1)
        assert result[1].uuid == str(uuid2)


class TestPollUntilFoundRetries:
    """_poll_until_found must retry on transient ClickHouse errors instead of crashing."""

    @pytest.mark.parametrize(
        "exception",
        [
            pytest.param(ClickHouseAtCapacity(), id="TOO_MANY_SIMULTANEOUS_QUERIES"),
            pytest.param(ClickHouseQueryTimeOut(), id="TIMEOUT_EXCEEDED"),
            pytest.param(ClickHouseQueryMemoryLimitExceeded(), id="MEMORY_LIMIT_EXCEEDED"),
        ],
    )
    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_retries_transient_clickhouse_errors(
        self, mock_sync_execute: MagicMock, exception: Exception, client: PostHogClient
    ) -> None:
        event_row = (
            uuid.UUID("00000000-0000-0000-0000-000000000001"),
            "test_event",
            "user_1",
            {"key": "value"},
            datetime(2024, 1, 1),
        )
        mock_sync_execute.side_effect = [exception, [event_row]]

        result = client.query_event_by_uuid("00000000-0000-0000-0000-000000000001")

        assert result is not None
        assert result.uuid == "00000000-0000-0000-0000-000000000001"
        assert mock_sync_execute.call_count == 2

    @patch("posthog.temporal.ingestion_acceptance_test.client.sync_execute")
    def test_raises_on_non_retryable_clickhouse_error(
        self, mock_sync_execute: MagicMock, client: PostHogClient
    ) -> None:
        mock_sync_execute.side_effect = InternalCHQueryError("server error", code=999, code_name="UNKNOWN")

        with pytest.raises(InternalCHQueryError):
            client.query_event_by_uuid("00000000-0000-0000-0000-000000000001")
        assert mock_sync_execute.call_count == 1


class TestTimestampFiltering:
    def test_client_stores_test_start_date(self, client: PostHogClient) -> None:
        today = datetime.now(UTC).date()
        yesterday = today - timedelta(days=1)

        assert client._test_start_date == yesterday
