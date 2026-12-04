import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import redis
from parameterized import parameterized

from posthog.temporal.common.errors import NonReportableError

from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency import (
    get_idempotency_key,
    get_redis_client,
    is_batch_already_processed,
    mark_batch_as_processed,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    IDENTITY_PROJECTION,
    SCD2_PROJECTION,
    Projection,
)

_IDEMPOTENCY_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency"
REDIS_CLIENT_PATH = f"{_IDEMPOTENCY_MODULE}.get_redis_client"


def _redis_client(exists_value: int | None) -> MagicMock | None:
    """Build a MagicMock Redis client whose `exists` returns `exists_value`.

    `exists_value=None` represents the "Redis unavailable" case (the contextmanager
    yields `None`).
    """
    if exists_value is None:
        return None
    client = MagicMock()
    client.exists = MagicMock(return_value=exists_value)
    return client


def _delta_helper(committed: bool | Exception | None) -> MagicMock | None:
    """Build a `DeltaTableRef`-shaped mock.

    - `True`  → `has_batch_been_committed` returns True
    - `False` → returns False
    - Exception instance → raises that exception
    - `None`  → no helper (caller passes None)
    """
    if committed is None:
        return None
    helper = MagicMock()
    if isinstance(committed, Exception):
        helper.has_batch_been_committed = AsyncMock(side_effect=committed)
    else:
        helper.has_batch_been_committed = AsyncMock(return_value=committed)
    return helper


class TestGetIdempotencyKey:
    @parameterized.expand(
        [
            # The table keeps the keys written before projections existed, so a deploy mid-run writes nothing twice.
            ("warehouse_identity", None, IDENTITY_PROJECTION, "warehouse_pipelines:processed:1:schema-abc:run-123:5"),
            (
                "destination_identity",
                "dest-1",
                "identity",
                "warehouse_pipelines:processed:1:schema-abc:run-123:5:dest-1",
            ),
            ("warehouse_history", None, SCD2_PROJECTION, "warehouse_pipelines:processed:1:schema-abc:run-123:5:scd2"),
            (
                "destination_history",
                "dest-1",
                "scd2",
                "warehouse_pipelines:processed:1:schema-abc:run-123:5:dest-1:scd2",
            ),
        ]
    )
    def test_key_format(self, _name: str, destination_id: str | None, projection: Projection, expected: str):
        key = get_idempotency_key(
            team_id=1,
            schema_id="schema-abc",
            run_uuid="run-123",
            batch_index=5,
            destination_id=destination_id,
            projection=projection,
        )
        assert key == expected


class TestIsBatchAlreadyProcessed:
    @pytest.fixture(autouse=True)
    def _writer_wraps_helper(self):
        # The slow path wraps the helper in DeltaWriter(helper).has_batch_been_committed; an identity
        # stand-in keeps the helper-shaped mocks below driving the same decision matrix.
        with patch(f"{_IDEMPOTENCY_MODULE}.DeltaWriter", side_effect=lambda helper: helper):
            yield

    @parameterized.expand(
        [
            # (name, redis_exists, helper_state, is_first_attempt, expected_result)
            ("redis_hit_no_helper", 1, None, False, True),
            ("redis_hit_short_circuits_helper", 1, False, False, True),
            ("redis_miss_no_helper", 0, None, False, False),
            ("redis_miss_helper_hit", 0, True, False, True),
            ("redis_miss_helper_miss", 0, False, False, False),
            ("redis_unavailable_no_helper", None, None, False, False),
            ("redis_unavailable_helper_hit", None, True, False, True),
            # A first delivery has no half-finished predecessor, so the scan is skipped even
            # though the helper would have reported a commit. Contrast redis_miss_helper_hit.
            ("first_attempt_skips_helper", 0, True, True, False),
            # The Redis flag still wins on a first attempt — a batch redelivered after its
            # flag was written must not be loaded twice.
            ("first_attempt_redis_hit", 1, None, True, True),
            # Redis down leaves the fast path inconclusive, so the scan is the only check
            # left and must run whatever the attempt number says.
            ("first_attempt_redis_unavailable_still_scans", None, True, True, True),
        ]
    )
    def test_decision_matrix(
        self,
        _name: str,
        redis_exists: int | None,
        helper_state: bool | None,
        is_first_attempt: bool,
        expected_result: bool,
    ):
        client = _redis_client(redis_exists)
        helper = _delta_helper(helper_state)

        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = client
            result = is_batch_already_processed(
                team_id=1,
                schema_id="s",
                run_uuid="r",
                batch_index=0,
                delta_table_ref=helper,
                is_first_attempt=is_first_attempt,
            )

        assert result is expected_result

    def test_redis_hit_uses_correct_key(self):
        client = _redis_client(1)
        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = client
            is_batch_already_processed(team_id=1, schema_id="s", run_uuid="r", batch_index=0)

        assert client is not None  # for mypy
        client.exists.assert_called_once_with("warehouse_pipelines:processed:1:s:r:0")

    def test_redis_hit_short_circuits_delta_helper_call(self):
        client = _redis_client(1)
        helper = _delta_helper(False)

        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = client
            is_batch_already_processed(team_id=1, schema_id="s", run_uuid="r", batch_index=0, delta_table_ref=helper)

        assert helper is not None  # for mypy
        helper.has_batch_been_committed.assert_not_called()

    def test_helper_called_with_run_uuid_and_batch_index(self):
        client = _redis_client(0)
        helper = _delta_helper(True)

        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = client
            is_batch_already_processed(
                team_id=1,
                schema_id="s",
                run_uuid="run-abc",
                batch_index=3,
                delta_table_ref=helper,
            )

        assert helper is not None
        helper.has_batch_been_committed.assert_called_once_with("run-abc", 3)

    def test_propagates_errors_from_delta_fallback(self):
        """If the delta history check errors, we must not fail open — doing so would
        re-enable the duplicate-write race the fallback is supposed to fix. The error
        is surfaced so Kafka can redeliver later."""
        client = _redis_client(0)
        helper = _delta_helper(RuntimeError("delta blew up"))

        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = client
            with pytest.raises(RuntimeError, match="delta blew up"):
                is_batch_already_processed(
                    team_id=1, schema_id="s", run_uuid="r", batch_index=0, delta_table_ref=helper
                )

    @parameterized.expand(
        [
            # (name, error, expect_captured)
            ("non_transient_error_is_reported", RuntimeError("delta blew up"), True),
            ("non_reportable_error_is_not_reported", NonReportableError("transient object-store blip"), False),
        ]
    )
    def test_capture_exception_respects_non_reportable_errors(self, _name, error, expect_captured):
        """get_delta_table already classifies transient object-store blips as NonReportableError
        and skips reporting them itself; this call site must not undo that by reporting again."""
        client = _redis_client(0)
        helper = _delta_helper(error)

        with (
            patch(REDIS_CLIENT_PATH) as mock_get_client,
            patch(f"{_IDEMPOTENCY_MODULE}.capture_exception") as mock_capture,
        ):
            mock_get_client.return_value.__enter__.return_value = client
            with pytest.raises(type(error)):
                is_batch_already_processed(
                    team_id=1, schema_id="s", run_uuid="r", batch_index=0, delta_table_ref=helper
                )

        assert mock_capture.called is expect_captured


class TestMarkBatchAsProcessed:
    def test_sets_key_with_ttl(self):
        redis_client = MagicMock()

        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = redis_client
            mark_batch_as_processed(team_id=1, schema_id="s", run_uuid="r", batch_index=0)

        redis_client.set.assert_called_once_with("warehouse_pipelines:processed:1:s:r:0", "1", ex=72 * 60 * 60)

    def test_noop_when_redis_client_unavailable(self):
        with patch(REDIS_CLIENT_PATH) as mock_get_client:
            mock_get_client.return_value.__enter__.return_value = None
            mark_batch_as_processed(team_id=1, schema_id="s", run_uuid="r", batch_index=0)
            # No exception — the function logs a warning and returns


class TestGetRedisClient:
    """A bare connection blip previously fell through to the delta history scan on
    every batch with no retry (see `sync_lock.TestGetRedisClient` for the sibling
    fix this mirrors)."""

    @patch(f"{_IDEMPOTENCY_MODULE}.get_client")
    def test_recovers_from_transient_connection_error(self, mock_get_client: MagicMock) -> None:
        mock_redis = MagicMock()
        mock_redis.ping.side_effect = [redis.exceptions.TimeoutError("Timeout connecting to server"), None]
        mock_get_client.return_value = mock_redis

        with get_redis_client() as client:
            assert client is mock_redis
        assert mock_redis.ping.call_count == 2

    @patch(f"{_IDEMPOTENCY_MODULE}.get_client")
    def test_fails_closed_after_exhausting_retries(self, mock_get_client: MagicMock) -> None:
        mock_redis = MagicMock()
        mock_redis.ping.side_effect = redis.exceptions.TimeoutError("Timeout connecting to server")
        mock_get_client.return_value = mock_redis

        with get_redis_client() as client:
            assert client is None
        assert mock_redis.ping.call_count == 3
