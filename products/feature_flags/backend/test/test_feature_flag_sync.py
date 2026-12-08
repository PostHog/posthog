import json
import uuid
from datetime import datetime, timedelta

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, Mock, patch

from django.core.cache import cache
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone as tz

from clickhouse_driver.errors import UnknownPacketFromServerError
from parameterized import parameterized
from prometheus_client import REGISTRY, CollectorRegistry
from redis.exceptions import ConnectionError as RedisConnectionError

from posthog.clickhouse.client import sync_execute
from posthog.errors import CH_TRANSIENT_ERRORS, CHQueryErrorTooManyBytes, CHQueryErrorUnknownTable
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models.event.sql import EVENTS_RECENT_DATA_TABLE, SHARDED_EVENTS_RECENT_DATA_TABLE
from posthog.models.flag_evaluations.sql import (
    FLAG_EVALUATIONS_DATA_TABLE,
    FLAG_EVALUATIONS_SOURCE_EVENT,
    FLAG_EVALUATIONS_WRITABLE_TABLE,
)
from posthog.tasks.tasks import sync_feature_flag_last_called
from posthog.tasks.test.utils import PushGatewayTaskTestMixin

from products.feature_flags.backend.models.feature_flag import FeatureFlag


def mock_redis_client() -> Mock:
    """Mock Redis client with in-memory storage"""
    mock = Mock()
    mock.storage = {}
    mock.get = lambda k: mock.storage.get(k)
    # redis-py encodes a str value on write, so the real client stores and returns bytes
    mock.set = lambda k, v: mock.storage.update({k: v.encode() if isinstance(v, str) else v}) or None
    return mock


def assert_checkpoint_gauge_matches_stored_checkpoint(registry: CollectorRegistry, stored: bytes) -> None:
    assert (
        registry.get_sample_value("posthog_feature_flag_last_called_at_sync_checkpoint_timestamp_seconds")
        == datetime.fromisoformat(stored.decode()).timestamp()
    )


# Force single-chunk behavior for existing tests so they don't need to handle multiple calls
@override_settings(
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES=1440,
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS=24,
)
class TestSyncFeatureFlagLastCalled(PushGatewayTaskTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Clear Redis cache before each test
        cache.clear()

        # Create test flags
        self.flag1 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-1",
            created_by=self.user,
            last_called_at=None,
        )
        self.flag2 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-2",
            created_by=self.user,
            last_called_at=tz.make_aware(datetime(2024, 1, 1, 0, 0, 0)),
        )
        self.flag3 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-3",
            created_by=self.user,
            last_called_at=tz.make_aware(datetime(2024, 6, 1, 0, 0, 0)),
        )

    def tearDown(self) -> None:
        cache.clear()
        super().tearDown()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_no_events_updates_checkpoint(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """When there are no events, checkpoint should still be updated"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        sync_feature_flag_last_called()

        # Verify checkpoint was updated in Redis
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        assert checkpoint_key in redis_mock.storage
        assert_checkpoint_gauge_matches_stored_checkpoint(self.registry, redis_mock.storage[checkpoint_key])

        # Verify no flags were updated
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_existing_checkpoint_used(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Task should use existing checkpoint if available"""
        redis_mock = mock_redis_client()
        checkpoint_time = tz.make_aware(datetime(2024, 6, 14, 12, 0, 0))
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()

        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        sync_feature_flag_last_called()

        # Verify first chunk query used checkpoint time
        call_args = mock_sync_execute.call_args_list[0]
        params = call_args[0][1]
        assert params["last_sync_timestamp"] == checkpoint_time

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_chunk_queries_refuse_stale_replicas(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        mock_get_client.return_value = mock_redis_client()
        mock_sync_execute.return_value = []

        with self.settings(FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE="flag_evaluations"):
            sync_feature_flag_last_called()

        assert mock_sync_execute.call_args_list
        for call in mock_sync_execute.call_args_list:
            assert call.kwargs["settings"]["fallback_to_stale_replicas_for_distributed_queries"] == 0

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_updates_null_timestamps(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Flags with null last_called_at should be updated"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        latest_timestamp = tz.make_aware(datetime(2024, 6, 15, 11, 0, 0))
        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, latest_timestamp, 100),
        ]

        sync_feature_flag_last_called()

        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at == latest_timestamp

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_updates_only_more_recent_timestamps(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        """Only update timestamps that are more recent than existing ones"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        # flag2 has last_called_at=2024-01-01, flag3 has last_called_at=2024-06-01
        older_timestamp = tz.make_aware(datetime(2023, 12, 1, 0, 0, 0))  # Older than flag2's 2024-01-01
        newer_timestamp = tz.make_aware(datetime(2024, 9, 1, 0, 0, 0))  # Newer than flag3's 2024-06-01

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag2.key, older_timestamp, 50),  # Should NOT update (older)
            (self.team.pk, self.flag3.key, newer_timestamp, 75),  # Should update (newer)
        ]

        sync_feature_flag_last_called()

        self.flag2.refresh_from_db()
        self.flag3.refresh_from_db()

        # flag2 should remain unchanged
        assert self.flag2.last_called_at == tz.make_aware(datetime(2024, 1, 1, 0, 0, 0))

        # flag3 should be updated
        assert self.flag3.last_called_at == newer_timestamp

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_handles_nonexistent_flags(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Should gracefully handle flags that don't exist in database"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, tz.make_aware(datetime(2024, 6, 15, 11, 0, 0)), 100),
            (self.team.pk, "nonexistent-flag", tz.make_aware(datetime(2024, 6, 15, 11, 0, 0)), 50),
        ]

        # Should not raise an exception
        sync_feature_flag_last_called()

        # flag1 should still be updated
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is not None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_skips_flag_keys_with_nul_bytes(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """A ClickHouse-sourced flag key containing a NUL byte must not reach the Postgres query,
        since psycopg rejects NUL bytes in query parameters."""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, tz.make_aware(datetime(2024, 6, 15, 11, 0, 0)), 100),
            (self.team.pk, "bad-flag-\x00-key", tz.make_aware(datetime(2024, 6, 15, 11, 0, 0)), 50),
        ]

        sync_feature_flag_last_called()  # must not raise

        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is not None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    @override_settings(FEATURE_FLAG_LAST_CALLED_AT_SYNC_BATCH_SIZE=2)
    def test_bulk_update_respects_batch_size(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Bulk updates should respect configured batch size"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        # Create additional flags
        flag4 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-4",
            created_by=self.user,
            last_called_at=None,
        )
        flag5 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-5",
            created_by=self.user,
            last_called_at=None,
        )

        timestamp = tz.make_aware(datetime(2024, 6, 15, 11, 0, 0))
        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, timestamp, 100),
            (self.team.pk, self.flag2.key, timestamp, 100),
            (self.team.pk, self.flag3.key, timestamp, 100),
            (self.team.pk, flag4.key, timestamp, 100),
            (self.team.pk, flag5.key, timestamp, 100),
        ]

        sync_feature_flag_last_called()

        # Verify all flags were updated
        self.flag1.refresh_from_db()
        self.flag2.refresh_from_db()
        self.flag3.refresh_from_db()
        flag4.refresh_from_db()
        flag5.refresh_from_db()

        assert self.flag1.last_called_at == timestamp
        assert self.flag2.last_called_at == timestamp
        assert self.flag3.last_called_at == timestamp
        assert flag4.last_called_at == timestamp
        assert flag5.last_called_at == timestamp

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_bulk_update_failure_raises_and_leaves_checkpoint(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 0, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, tz.make_aware(datetime(2024, 6, 15, 11, 30, 0)), 10),
        ]

        with (
            patch.object(FeatureFlag.objects, "bulk_update", side_effect=OperationalError("connection lost")),
            self.assertRaises(OperationalError),
        ):
            sync_feature_flag_last_called()

        # The calls were read but never written, so the next run has to read the same window again
        assert redis_mock.storage[checkpoint_key] == checkpoint_time.isoformat().encode()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_unparseable_checkpoint_falls_back_to_lookback_days(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        """When the stored checkpoint cannot be parsed, fall back to lookback_days"""
        redis_mock = mock_redis_client()
        # A malformed stored value, not a transport failure: those have to raise and retry instead
        redis_mock.storage["posthog:feature_flag_last_called_sync:last_timestamp"] = b"not-a-timestamp"
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        sync_feature_flag_last_called()

        # Verify first chunk query used lookback_days
        call_args = mock_sync_execute.call_args_list[0]
        params = call_args[0][1]
        # Should query back 1 day (default FEATURE_FLAG_LAST_CALLED_AT_SYNC_LOOKBACK_DAYS)
        last_sync = params["last_sync_timestamp"]
        assert last_sync.year == 2024
        assert last_sync.month == 6
        assert last_sync.day == 14

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_checkpoint_read_transport_error_raises_and_keeps_checkpoint(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        checkpoint_time = tz.make_aware(datetime(2024, 6, 13, 12, 0, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        redis_mock.get = Mock(side_effect=RedisConnectionError("redis is down"))
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        with self.assertRaises(RedisConnectionError):
            sync_feature_flag_last_called()

        mock_sync_execute.assert_not_called()
        assert redis_mock.storage[checkpoint_key] == checkpoint_time.isoformat().encode()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.tasks.tasks.get_client")
    def test_concurrent_execution_prevented(self, mock_get_client: MagicMock) -> None:
        """Only one instance should execute at a time due to lock"""
        lock_key = "posthog:feature_flag_last_called_sync:lock"

        # Set lock to prevent execution
        cache.set(lock_key, "locked", timeout=600)

        with patch("posthog.clickhouse.client.sync_execute") as mock_sync_execute:
            sync_feature_flag_last_called()

            # Task should exit early without executing query
            mock_sync_execute.assert_not_called()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_lock_released_after_execution(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Lock should be released after successful execution"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []
        lock_key = "posthog:feature_flag_last_called_sync:lock"

        sync_feature_flag_last_called()

        # Lock should be deleted
        assert cache.get(lock_key) is None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_lock_released_after_exception(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Lock should be released even if task raises exception"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.side_effect = Exception("Database error")
        lock_key = "posthog:feature_flag_last_called_sync:lock"

        # Task should raise exception but still clean up lock
        with self.assertRaises(Exception):
            sync_feature_flag_last_called()

        # Lock should be deleted
        assert cache.get(lock_key) is None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_failed_lock_release_does_not_mask_original_error(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        mock_get_client.return_value = mock_redis_client()
        mock_sync_execute.side_effect = ClickHouseAtCapacity()

        with patch("django.core.cache.cache.delete", side_effect=RedisConnectionError("redis is down")):
            with self.assertRaises(ClickHouseAtCapacity):
                sync_feature_flag_last_called()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_handles_invalid_timestamps(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Should handle None or invalid timestamps from ClickHouse"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, None, 10),  # Invalid timestamp
            (self.team.pk, self.flag2.key, tz.make_aware(datetime(2024, 6, 15, 11, 0, 0)), 20),  # Valid timestamp
        ]

        sync_feature_flag_last_called()

        # flag1 should remain unchanged
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is None

        # flag2 should be updated
        self.flag2.refresh_from_db()
        assert self.flag2.last_called_at is not None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_checkpoint_updated_to_current_sync_timestamp(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        """
        Checkpoint should be updated to the window end, not the max event timestamp
        """
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag1.key, tz.make_aware(datetime(2024, 6, 15, 10, 0, 0)), 10),
            (self.team.pk, self.flag2.key, tz.make_aware(datetime(2024, 6, 15, 11, 30, 0)), 20),
            (self.team.pk, self.flag3.key, tz.make_aware(datetime(2024, 6, 15, 11, 59, 59)), 30),
        ]

        sync_feature_flag_last_called()

        # Checkpoint should be set to the window end, which is the replication buffer (60s)
        # short of the frozen wall clock of 2024-06-15T12:00:00Z
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        stored_timestamp = redis_mock.storage.get(checkpoint_key)
        assert stored_timestamp is not None
        assert b"2024-06-15" in stored_timestamp
        assert b"2024-06-15T11:59:00" in stored_timestamp
        assert_checkpoint_gauge_matches_stored_checkpoint(self.registry, stored_timestamp)

    @parameterized.expand(
        [
            ("below_limit", 1, 0),
            ("at_limit", 2, 1),
        ]
    )
    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    @override_settings(FEATURE_FLAG_LAST_CALLED_AT_SYNC_CLICKHOUSE_LIMIT=2)
    def test_respects_clickhouse_limit(
        self,
        _name: str,
        row_count: int,
        expected_limit_hits: int,
        mock_get_client: MagicMock,
        mock_sync_execute: MagicMock,
    ) -> None:
        mock_get_client.return_value = mock_redis_client()
        called_at = tz.make_aware(datetime(2024, 6, 15, 11, 0, 0))
        flags = [self.flag1, self.flag2, self.flag3]
        mock_sync_execute.return_value = [(self.team.pk, flag.key, called_at, 1) for flag in flags[:row_count]]
        limit_metric = "posthog_feature_flag_last_called_at_sync_limit_reached_total"
        limit_hits_before = REGISTRY.get_sample_value(limit_metric) or 0.0

        sync_feature_flag_last_called()

        params = mock_sync_execute.call_args_list[0][0][1]
        assert params["limit"] == 2
        # A chunk that fills the LIMIT may have dropped older rows, and this counter is the only signal of that
        assert (REGISTRY.get_sample_value(limit_metric) or 0.0) == limit_hits_before + expected_limit_hits

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_handles_naive_datetimes_from_clickhouse(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        """ClickHouse returns naive datetimes - verify they're converted to timezone-aware"""
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock

        # ClickHouse returns naive datetimes (no timezone info) - this is what really happens
        naive_timestamp = datetime(2024, 6, 15, 11, 0, 0)  # No tz.make_aware!

        # flag3 has a timezone-aware last_called_at from Django
        assert self.flag3.last_called_at is not None
        assert self.flag3.last_called_at.tzinfo is not None

        mock_sync_execute.return_value = [
            (self.team.pk, self.flag3.key, naive_timestamp, 100),
        ]

        # Should succeed - naive datetimes are converted to timezone-aware before comparison
        sync_feature_flag_last_called()

        # Flag should be updated with the timezone-aware version of the naive timestamp
        self.flag3.refresh_from_db()
        assert self.flag3.last_called_at is not None
        assert self.flag3.last_called_at.tzinfo is not None  # Must be timezone-aware
        # The stored timestamp should match the naive timestamp when interpreted in default timezone
        assert self.flag3.last_called_at == tz.make_aware(naive_timestamp)


@override_settings(
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES=5,
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS=6,
)
class TestSyncFeatureFlagLastCalledChunking(PushGatewayTaskTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()

        self.flag1 = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag-1",
            created_by=self.user,
            last_called_at=None,
        )

    def tearDown(self) -> None:
        cache.clear()
        super().tearDown()

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_chunking_splits_large_window(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """A 20-minute window with 5-minute chunks should produce 4 ClickHouse queries"""
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 40, 0))  # 20 min ago
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        sync_feature_flag_last_called()

        assert mock_sync_execute.call_count == 4

        # Verify chunk boundaries are correct
        expected_starts = [
            tz.make_aware(datetime(2024, 6, 15, 11, 40, 0)),
            tz.make_aware(datetime(2024, 6, 15, 11, 45, 0)),
            tz.make_aware(datetime(2024, 6, 15, 11, 50, 0)),
            tz.make_aware(datetime(2024, 6, 15, 11, 55, 0)),
        ]
        for i, call in enumerate(mock_sync_execute.call_args_list):
            params = call[0][1]
            assert params["last_sync_timestamp"] == expected_starts[i], f"Chunk {i} start mismatch"

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_checkpoint_stops_at_first_failed_chunk(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        # 15 min ago = 3 chunks
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 45, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock

        called_at = tz.make_aware(datetime(2024, 6, 15, 11, 47, 0))
        # First and third chunks succeed, second one fails
        mock_sync_execute.side_effect = [
            [(self.team.pk, self.flag1.key, called_at, 5)],
            Exception("ClickHouse error"),
            [],
        ]
        failures_metric = "posthog_feature_flag_last_called_at_sync_chunk_failures_total"
        failures_before = REGISTRY.get_sample_value(failures_metric) or 0.0

        sync_feature_flag_last_called()

        # A failed chunk must not abort the remaining chunks, nor discard what was read
        assert mock_sync_execute.call_count == 3
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at == called_at

        # This run does not raise, so the counter is the only signal that a window went unread
        assert (REGISTRY.get_sample_value(failures_metric) or 0.0) == failures_before + 1

        # Checkpoint stops at the end of the first chunk, so the unread window from 11:50
        # onwards is retried next run rather than skipped
        stored = redis_mock.storage.get(checkpoint_key)
        assert stored == tz.make_aware(datetime(2024, 6, 15, 11, 50, 0)).isoformat().encode()
        assert_checkpoint_gauge_matches_stored_checkpoint(self.registry, stored)

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_every_chunk_failing_raises_and_leaves_checkpoint(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        # 10 min ago = 2 chunks
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 50, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.side_effect = CHQueryErrorUnknownTable("Table posthog.events_recent does not exist")

        # Nothing could be read, so the run must fail loudly instead of reporting an empty
        # sync, and it must re-raise the original ClickHouse error rather than a generic one
        # so Celery's autoretry_for sees the real class
        with self.assertRaises(CHQueryErrorUnknownTable):
            sync_feature_flag_last_called()

        # The first chunk failing means no chunk can be committed, so the run stops there
        # instead of querying the rest of the window and discarding the results
        assert mock_sync_execute.call_count == 1
        assert redis_mock.storage.get(checkpoint_key) == checkpoint_time.isoformat().encode()

    @parameterized.expand(
        [
            ("at_capacity", ClickHouseAtCapacity),
            ("unknown_packet", UnknownPacketFromServerError),
        ]
    )
    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_transient_error_propagates_instead_of_being_tolerated(
        self,
        _name: str,
        error_cls: type[Exception],
        mock_get_client: MagicMock,
        mock_sync_execute: MagicMock,
    ) -> None:
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        # 15 min ago = 3 chunks
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 45, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock

        called_at = tz.make_aware(datetime(2024, 6, 15, 11, 47, 0))
        mock_sync_execute.side_effect = [
            [(self.team.pk, self.flag1.key, called_at, 5)],
            error_cls("boom"),
            [],
        ]

        # A cluster shedding load, or a desynced pooled socket, is what autoretry_for handles,
        # so the error has to escape the chunk loop. Tolerating it would report a successful
        # sync and skip the retry.
        with self.assertRaises(error_cls):
            sync_feature_flag_last_called()

        # The run stops at the failing chunk rather than querying the rest of the window
        assert mock_sync_execute.call_count == 2

        # Nothing is committed, so the next run re-reads the whole window
        assert redis_mock.storage.get(checkpoint_key) == checkpoint_time.isoformat().encode()
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is None

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_max_lookback_caps_stale_checkpoint(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """A checkpoint older than max_lookback_hours should be capped"""
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        # 3 days ago — well beyond the 6-hour max lookback
        stale_checkpoint = tz.make_aware(datetime(2024, 6, 12, 12, 0, 0))
        redis_mock.storage[checkpoint_key] = stale_checkpoint.isoformat().encode()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []

        sync_feature_flag_last_called()

        # First chunk should start at max_lookback (6 hours ago = 06:00:00), not 3 days ago
        first_call_params = mock_sync_execute.call_args_list[0][0][1]
        first_start = first_call_params["last_sync_timestamp"]
        expected_cap = tz.make_aware(datetime(2024, 6, 15, 6, 0, 0))
        assert first_start == expected_cap

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_merges_results_across_chunks(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """Same flag appearing in multiple chunks should use the max timestamp"""
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 50, 0))  # 10 min ago = 2 chunks
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock

        earlier_ts = tz.make_aware(datetime(2024, 6, 15, 11, 52, 0))
        later_ts = tz.make_aware(datetime(2024, 6, 15, 11, 58, 0))

        # Chunk 1 returns earlier timestamp, chunk 2 returns later timestamp for same flag
        mock_sync_execute.side_effect = [
            [(self.team.pk, self.flag1.key, earlier_ts, 50)],
            [(self.team.pk, self.flag1.key, later_ts, 30)],
        ]

        sync_feature_flag_last_called()

        # Both chunks should have been queried
        assert mock_sync_execute.call_count == 2

        # Flag should have the later (max) timestamp
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at == later_ts

        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_updated_count") == 1
        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_events_processed") == 80
        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_clickhouse_results") == 2

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_all_none_timestamps_skips_pg_query(self, mock_get_client: MagicMock, mock_sync_execute: MagicMock) -> None:
        """When all CH timestamps are None, flag_updates is empty and PG should not be queried"""
        redis_mock = mock_redis_client()
        checkpoint_key = "posthog:feature_flag_last_called_sync:last_timestamp"
        checkpoint_time = tz.make_aware(datetime(2024, 6, 15, 11, 50, 0))
        redis_mock.storage[checkpoint_key] = checkpoint_time.isoformat().encode()
        mock_get_client.return_value = redis_mock

        # Return rows with None timestamps across two chunks
        mock_sync_execute.side_effect = [
            [(self.team.pk, self.flag1.key, None, 10)],
            [(self.team.pk, self.flag1.key, None, 5)],
        ]

        with patch.object(FeatureFlag.objects, "filter") as mock_filter:
            sync_feature_flag_last_called()
            mock_filter.assert_not_called()

        # Checkpoint should still be updated
        stored = redis_mock.storage.get(checkpoint_key)
        assert stored is not None
        assert b"2024-06-15T11:59:00" in stored
        assert_checkpoint_gauge_matches_stored_checkpoint(self.registry, stored)

        # Flag should remain unchanged
        self.flag1.refresh_from_db()
        assert self.flag1.last_called_at is None

        # ClickHouse still returned rows, unlike a run that found no calls at all
        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_clickhouse_results") == 2
        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_updated_count") == 0
        assert self.registry.get_sample_value("posthog_feature_flag_last_called_at_sync_events_processed") == 0

    def test_autoretry_for_membership(self) -> None:
        autoretry_for = sync_feature_flag_last_called.autoretry_for
        assert CHQueryErrorTooManyBytes not in autoretry_for
        # Transient errors should still be retried
        for error_cls in CH_TRANSIENT_ERRORS:
            assert error_cls in autoretry_for
        # sync_execute wraps capacity errors (code 202) into ClickHouseAtCapacity,
        # so the wrapped form must be retryable too
        assert ClickHouseAtCapacity in autoretry_for
        # The lock and the checkpoint live in Redis. Celery retries the run on a Redis error instead of
        # waiting for the next scheduled run
        assert issubclass(RedisConnectionError, autoretry_for)
        # A desynced pooled socket is retryable for this task, which only reads from ClickHouse,
        # but it has to stay out of the shared tuple: the driver can raise it after the server ran
        # the query, so a write caller retrying it would land the write twice
        assert UnknownPacketFromServerError in autoretry_for
        assert UnknownPacketFromServerError not in CH_TRANSIENT_ERRORS

    @parameterized.expand(
        [
            (
                "unknown_packet",
                UnknownPacketFromServerError,
                "sync_feature_flag_last_called.UnknownPacketFromServerError",
            ),
            ("unknown_table", CHQueryErrorUnknownTable, None),
        ]
    )
    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.tasks.tasks.capture_exception")
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_failure_fingerprint_is_set_only_for_the_desynced_socket(
        self,
        _name: str,
        error_cls: type[Exception],
        expected_fingerprint: str | None,
        mock_get_client: MagicMock,
        mock_sync_execute: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        mock_get_client.return_value = mock_redis_client()
        # The driver names the packet it did not expect, and the number moves between
        # occurrences. Without a fixed fingerprint every occurrence opens its own issue.
        # Every other failure keeps the automatic grouping, so one triaged issue cannot
        # swallow an unrelated one.
        mock_sync_execute.side_effect = error_cls("boom")

        with self.assertRaises(error_cls):
            sync_feature_flag_last_called()

        properties = mock_capture_exception.call_args.kwargs["additional_properties"]
        assert properties.get("$exception_fingerprint") == expected_fingerprint

    @time_machine.travel("2024-06-15 12:00:00", tick=False)
    @patch("posthog.clickhouse.client.sync_execute")
    @patch("posthog.tasks.tasks.get_client")
    def test_run_that_completes_on_a_retry_is_counted(
        self, mock_get_client: MagicMock, mock_sync_execute: MagicMock
    ) -> None:
        redis_mock = mock_redis_client()
        mock_get_client.return_value = redis_mock
        mock_sync_execute.return_value = []
        recoveries_metric = "posthog_feature_flag_last_called_at_sync_retry_recoveries_total"
        recoveries_before = REGISTRY.get_sample_value(recoveries_metric) or 0.0

        sync_feature_flag_last_called()

        # A first attempt that succeeds is not a recovery
        assert (REGISTRY.get_sample_value(recoveries_metric) or 0.0) == recoveries_before

        cache.clear()
        sync_feature_flag_last_called.push_request(retries=1)
        try:
            sync_feature_flag_last_called()
        finally:
            sync_feature_flag_last_called.pop_request()

        assert (REGISTRY.get_sample_value(recoveries_metric) or 0.0) == recoveries_before + 1

        cache.clear()
        # The run before moved the checkpoint to the frozen now. Without a reset, this run has no chunk
        # to query and never reaches the error
        redis_mock.storage.clear()
        mock_sync_execute.side_effect = CHQueryErrorUnknownTable("boom")
        sync_feature_flag_last_called.push_request(retries=1)
        try:
            with self.assertRaises(CHQueryErrorUnknownTable):
                sync_feature_flag_last_called()
        finally:
            sync_feature_flag_last_called.pop_request()

        # A retry that fails is not a recovery
        assert (REGISTRY.get_sample_value(recoveries_metric) or 0.0) == recoveries_before + 1


FLAG_CALL_INSERT_TABLE = {"events": EVENTS_RECENT_DATA_TABLE(), "flag_evaluations": FLAG_EVALUATIONS_WRITABLE_TABLE}


@override_settings(
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES=1440,
    FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS=24,
)
class TestSyncFeatureFlagLastCalledSource(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        redis_patcher = patch("posthog.tasks.tasks.get_client", return_value=mock_redis_client())
        redis_patcher.start()
        self.addCleanup(redis_patcher.stop)

        # The task reads every team, so rows that earlier tests left in these tables compete for the row limit.
        sync_execute(f"TRUNCATE TABLE {SHARDED_EVENTS_RECENT_DATA_TABLE()}")
        sync_execute(f"TRUNCATE TABLE {FLAG_EVALUATIONS_DATA_TABLE}")

        FeatureFlag.objects.create(team=self.team, key="called-in-events", created_by=self.user)
        FeatureFlag.objects.create(team=self.team, key="called-in-flag-evaluations", created_by=self.user)

    def tearDown(self) -> None:
        cache.clear()
        super().tearDown()

    def _insert_flag_call(self, source: str, flag_key: str, called_at: datetime, inserted_at: datetime) -> None:
        sync_execute(
            f"INSERT INTO {FLAG_CALL_INSERT_TABLE[source]} (uuid, event, properties, timestamp, team_id, distinct_id, inserted_at) VALUES",
            [
                (
                    str(uuid.uuid4()),
                    FLAG_EVALUATIONS_SOURCE_EVENT,
                    json.dumps({"$feature_flag": flag_key}),
                    called_at,
                    self.team.pk,
                    "some-distinct-id",
                    inserted_at,
                )
            ],
        )

    def _last_called_at_by_key(self) -> dict[str, datetime | None]:
        return dict(FeatureFlag.objects.filter(team=self.team).values_list("key", "last_called_at"))

    @parameterized.expand(
        [
            ("default_setting", {}, "events"),
            ("flag_evaluations", {"FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE": "flag_evaluations"}, "flag_evaluations"),
            ("unknown_value", {"FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE": "not-a-source"}, "events"),
        ]
    )
    def test_reads_flag_calls_from_the_configured_source(
        self, _name: str, source_settings: dict[str, str], read_source: str
    ) -> None:
        now = tz.now()
        # The call happened before the scan window opened and reached ClickHouse inside it.
        # Only a filter on inserted_at reads it.
        called_at = (now - timedelta(days=2)).replace(microsecond=0)
        inserted_at = now - timedelta(minutes=20)
        self._insert_flag_call("events", "called-in-events", called_at, inserted_at)
        self._insert_flag_call("flag_evaluations", "called-in-flag-evaluations", called_at, inserted_at)

        with self.settings(**source_settings):
            sync_feature_flag_last_called()

        assert self._last_called_at_by_key() == {
            "called-in-events": called_at if read_source == "events" else None,
            "called-in-flag-evaluations": called_at if read_source == "flag_evaluations" else None,
        }

    @parameterized.expand([("events", "called-in-events"), ("flag_evaluations", "called-in-flag-evaluations")])
    def test_call_without_a_flag_key_does_not_take_the_row_limit(self, source: str, flag_key: str) -> None:
        now = tz.now()
        called_at = (now - timedelta(minutes=30)).replace(microsecond=0)
        inserted_at = now - timedelta(minutes=20)
        self._insert_flag_call(source, flag_key, called_at, inserted_at)
        # The query sorts the newest call first. Without the empty-key filter, this call takes the only row.
        self._insert_flag_call(source, "", now - timedelta(minutes=25), inserted_at)

        with self.settings(
            FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE=source,
            FEATURE_FLAG_LAST_CALLED_AT_SYNC_CLICKHOUSE_LIMIT=1,
        ):
            sync_feature_flag_last_called()

        assert self._last_called_at_by_key()[flag_key] == called_at

    @parameterized.expand(
        [("events", "called-in-events", True), ("flag_evaluations", "called-in-flag-evaluations", False)]
    )
    def test_call_inside_the_buffer_waits_for_a_later_run(
        self, source: str, flag_key: str, read_on_first_run: bool
    ) -> None:
        now = tz.now()
        called_at = (now - timedelta(minutes=5)).replace(microsecond=0)
        self._insert_flag_call(source, flag_key, called_at, now - timedelta(minutes=5))

        with self.settings(FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE=source):
            sync_feature_flag_last_called()
            assert self._last_called_at_by_key()[flag_key] == (called_at if read_on_first_run else None)

            with time_machine.travel(now + timedelta(minutes=16)):
                sync_feature_flag_last_called()

        assert self._last_called_at_by_key()[flag_key] == called_at
