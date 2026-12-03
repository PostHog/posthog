import sys
import math
import time
import asyncio
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, NamedTuple, cast

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import OperationalError as DjangoOperationalError
from django.test import override_settings

import psycopg
import structlog

from products.batch_exports.backend.facade.destinations.postgres import PostgreSQLConnectionError
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    SCHEMA_DELETED_JOB_ERROR,
    SYNC_DISABLED_JOB_ERROR,
)
from products.warehouse_sources.backend.self_managed_access import ADOPTION_ACCESS_ERROR
from products.warehouse_sources.backend.temporal.data_imports.metrics import LOCK_TAKEOVER_LATEST_ERROR
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.memory_governor import (
    GovernorConfig,
    MemoryGovernor,
    PodMemory,
    reset_governor_for_tests,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    DestinationConfigurationError,
    DestinationDeliveryError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.postgres import (
    CONNECTION_CLOSED_DETAIL,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.run_completion import (
    INCOMPLETE_RUN_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.table_handles import (
    GROUP_TABLE_HANDLES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue import (
    consumer as consumer_module,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer import (
    JOB_STATUS_CACHE_MAX_ENTRIES,
    BatchConsumer,
    ConsumerConfig,
    DeltaBatchConsumerAdapter,
    _group_by_key,
    _update_job_status_to_failed,
)
from products.warehouse_sources_queue.backend.core import batch_consumer as batch_consumer_module
from products.warehouse_sources_queue.backend.core.batch_consumer import (
    QUEUE_RETRY_MAX_ATTEMPTS,
    CoalescingDeclined,
    OwnershipLostError,
    _is_admin_shutdown_error,
    _is_connect_timeout_error,
    _is_dns_resolution_transient_error,
    _is_executor_shutdown_error,
    _is_retryable_queue_db_error,
    _is_schema_lag_error,
    _is_server_not_ready_error,
    _is_transient_queue_db_error,
)
from products.warehouse_sources_queue.backend.core.health import HealthState
from products.warehouse_sources_queue.backend.core.jobs_db import (
    FRESHNESS_WINDOW_SECONDS,
    ExecutingAttempt,
    FailedRunRef,
    InterruptionHistory,
    OrphanedRunRef,
    PendingBatch,
    QueueDepth,
    QueueFreshness,
    StrandedRunRef,
)
from products.warehouse_sources_queue.backend.core.metrics import (
    BACKLOGGED_GROUPS,
    BLOCKED_BATCHES,
    CLAIMABLE_BATCHES,
    CLAIMABLE_GROUPS,
    DEPTH_PROBE_TIMEOUTS_TOTAL,
    DEPTH_SAMPLE_AGE_SECONDS,
    HEARTBEAT_RECONNECT_FAILURES_TOTAL,
    HEARTBEAT_RECONNECTS_TOTAL,
    OLDEST_SERIALIZED_BATCH_SECONDS,
    OLDEST_UNCLAIMED_BATCH_SECONDS,
    ORPHANED_BATCHES_DRAINED_TOTAL,
    QUEUE_SAMPLE_GAUGES,
    RECOVERY_SWEEP_OUTCOMES,
    RUNS_RECONCILED_TOTAL,
    SERIALIZED_BATCHES,
    SLOT_WAITING_BATCHES,
    TOP_GROUPS_CLAIMABLE_SHARE,
    make_consumer_metrics,
)
from products.warehouse_sources_queue.backend.models import SourceBatchStatus


def _freshness(
    slot_wait_age_seconds: float | None,
    *,
    serialized_age_seconds: float | None = None,
    blocked_batches: int = 0,
    backlogged_groups: int = 0,
) -> QueueFreshness:
    return QueueFreshness(
        slot_wait_age_seconds=slot_wait_age_seconds,
        serialized_age_seconds=serialized_age_seconds,
        blocked_batches=blocked_batches,
        backlogged_groups=backlogged_groups,
    )


def _depth(
    claimable_batches: int,
    *,
    claimable_groups: int = 0,
    top_groups_claimable_share: float = 0.0,
    slot_waiting_batches: int = 0,
    serialized_batches: int = 0,
) -> QueueDepth:
    return QueueDepth(
        claimable_batches=claimable_batches,
        claimable_groups=claimable_groups,
        top_groups_claimable_share=top_groups_claimable_share,
        slot_waiting_batches=slot_waiting_batches,
        serialized_batches=serialized_batches,
    )


def _make_batch(**overrides: Any) -> PendingBatch:
    defaults: dict[str, Any] = {
        "id": "00000000-0000-0000-0000-000000000001",
        "team_id": 1,
        "schema_id": "schema-1",
        "source_id": "source-1",
        "job_id": "job-1",
        "run_uuid": "run-1",
        "batch_index": 0,
        "s3_path": "s3://bucket/path",
        "row_count": 100,
        "byte_size": 1024,
        "is_final_batch": False,
        "total_batches": None,
        "total_rows": None,
        "sync_type": "full_refresh",
        "cumulative_row_count": 0,
        "resource_name": "test_resource",
        "is_resume": False,
        "is_first_ever_sync": False,
        "metadata": {},
        "latest_attempt": 0,
    }
    defaults.update(overrides)
    return PendingBatch(**defaults)


def _make_failed_run_ref(**overrides: Any) -> FailedRunRef:
    defaults: dict[str, Any] = {
        "run_uuid": "run-1",
        "job_id": "job-1",
        "team_id": 1,
        "schema_id": "schema-1",
        "workflow_run_id": "wf-1",
        "reason": "max retries exceeded: the connection is closed",
    }
    defaults.update(overrides)
    return FailedRunRef(**defaults)


def _make_orphaned_run_ref(**overrides: Any) -> OrphanedRunRef:
    defaults: dict[str, Any] = {
        "run_uuid": "run-1",
        "team_id": 1,
        "schema_id": "schema-1",
        "non_terminal_batches": 3,
    }
    defaults.update(overrides)
    return OrphanedRunRef(**defaults)


def _make_consumer(max_attempts: int = 3, **kwargs) -> BatchConsumer:
    config = ConsumerConfig(
        database_url="postgres://unused:unused@localhost/unused",
        max_attempts=max_attempts,
        **kwargs,
    )
    mock_process = AsyncMock()
    consumer = BatchConsumer(config=config, process_batch=mock_process)
    consumer._poll_conn = _make_healthy_conn()
    consumer._recovery_conn = _make_healthy_conn()
    return consumer


def _make_healthy_conn(closed: bool = False, broken: bool = False) -> AsyncMock:
    # closed/broken must be real booleans, otherwise _ensure_*_conn sees a dead conn and dials the fake database_url.
    conn = AsyncMock()
    conn.closed = closed
    conn.broken = broken
    return conn


def _sweep_outcome_counts(consumer: BatchConsumer) -> dict[str, float]:
    return {
        outcome: consumer._metrics.recovery_sweeps_total.labels(outcome=outcome)._value.get()
        for outcome in RECOVERY_SWEEP_OUTCOMES
    }


def _sweep_outcome_delta(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {
        outcome: after[outcome] - before[outcome]
        for outcome in RECOVERY_SWEEP_OUTCOMES
        if after[outcome] != before[outcome]
    }


@pytest.fixture(autouse=True)
def _lease_renewal_succeeds():
    # Group dispatch renews the lease before processing; the real SQL can't run
    # against mock connections. Tests exercising renewal failure re-patch this.
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
        new_callable=AsyncMock,
        return_value=True,
    ):
        yield


@pytest.fixture(autouse=True)
def _gauge_slot_granted():
    # Grant the gauge-sampling slot by default; the real SQL can't run against mock connections.
    with patch.object(
        consumer_module.BatchQueue, "try_acquire_queue_gauges_slot", new_callable=AsyncMock, return_value=True
    ):
        yield


@pytest.fixture(autouse=True)
def interruption_history():
    # No earlier interruptions by default; the real SQL can't run against mock connections.
    with patch.object(
        consumer_module.BatchQueue,
        "get_interruption_history",
        new_callable=AsyncMock,
        return_value=InterruptionHistory(),
    ) as mock_history:
        yield mock_history


class TestProcessSingle:
    @pytest.mark.asyncio
    async def test_success_updates_status_to_executing_then_succeeded(self):
        consumer = _make_consumer()
        batch = _make_batch(latest_attempt=0)
        states: list[str] = []

        async def track_status(conn, *, batch_id, job_state, attempt, **kwargs):
            states.append(job_state)
            return True

        consumer._process_batch = AsyncMock()
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            side_effect=track_status,
        ):
            await consumer._process_single(batch)

        assert states == [SourceBatchStatus.State.EXECUTING, SourceBatchStatus.State.SUCCEEDED]

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("boom"),
            DestinationDeliveryError("Prod", RuntimeError("connection timeout expired")),
        ],
        ids=["generic", "destination_connect_timeout"],
    )
    @pytest.mark.asyncio
    async def test_error_sets_waiting_retry(self, error: Exception):
        consumer = _make_consumer(max_attempts=3)
        batch = _make_batch(latest_attempt=0)
        states: list[str] = []

        async def track_status(conn, *, batch_id, job_state, attempt, **kwargs):
            states.append(job_state)
            return True

        consumer._process_batch = AsyncMock(side_effect=error)
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            side_effect=track_status,
        ):
            await consumer._process_single(batch)

        assert states == [SourceBatchStatus.State.EXECUTING, SourceBatchStatus.State.WAITING_RETRY]

    @pytest.mark.parametrize(
        "message",
        [
            "20009.59457503306999908717 is too large to store in a Decimal128 of precision 24.",
            "Primary key required for incremental syncs",
            "Source column type changed: 'price' has values that no longer fit its stored type int64",
            "[Errno 5] An error occurred (XMinioStorageFull) when calling the CopyObject operation: "
            "Storage backend has reached its minimum free drive threshold. Please delete a few objects to proceed.",
            str(DestinationConfigurationError("Prod", "The host name does not exist.")),
            f"{ADOPTION_ACCESS_ERROR} 'orders', because the access rules of the table or of its source changed",
        ],
    )
    @pytest.mark.asyncio
    async def test_non_retryable_error_fails_run_on_first_attempt(self, message: str):
        # Deterministic data/config errors fail identically every attempt;
        # retrying them wastes all attempts on every scheduled run.
        consumer = _make_consumer(max_attempts=3)
        batch = _make_batch(latest_attempt=0)
        consumer._process_batch = AsyncMock(side_effect=ValueError(message))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
        ):
            await consumer._process_single(batch)

        mock_fail.assert_called_once()
        assert mock_fail.call_args[1]["reason"] == message  # customer-visible error stays actionable
        states = [call[1]["job_state"] for call in mock_status.call_args_list]
        assert SourceBatchStatus.State.WAITING_RETRY not in states

    @pytest.mark.parametrize(
        ("message", "expect_capture"),
        [
            # Expected upstream/customer condition (a source column's type changed and no longer
            # fits the stored type): the run fails with an actionable message but stays out of
            # error tracking.
            ("Source column type changed: 'price' has values that no longer fit its stored type int64", False),
            # The job or schema was deleted mid-sync (e.g. the source was removed) — also an
            # upstream/customer condition, not a pipeline bug.
            ("ExternalDataJob matching query does not exist.", False),
            ("ExternalDataSchema matching query does not exist.", False),
            # A destination the customer configured refuses the connection.
            (str(DestinationConfigurationError("Prod", "The host name does not exist.")), False),
            # A batch aged out of its claim window (IncompleteRunError) — self-healing, and
            # already tracked by its own metric, so it must not also hit error tracking.
            (INCOMPLETE_RUN_ERROR, False),
            # A genuine non-retryable failure must still surface so real bugs aren't hidden.
            ("20009.59 is too large to store in a Decimal128 of precision 24.", True),
            # Storage backend out of disk space is an operational condition operators need to
            # act on, not a customer-caused error — it must keep going to error tracking.
            (
                "[Errno 5] An error occurred (XMinioStorageFull) when calling the CopyObject operation: "
                "Storage backend has reached its minimum free drive threshold. Please delete a few objects to proceed.",
                True,
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_expected_user_error_skips_error_tracking(self, message: str, expect_capture: bool):
        consumer = _make_consumer(max_attempts=3)
        batch = _make_batch(latest_attempt=0)
        consumer._process_batch = AsyncMock(side_effect=ValueError(message))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._process_single(batch)

        mock_fail.assert_called_once()
        assert mock_fail.call_args[1]["reason"] == message  # run still fails with the actionable message
        assert mock_capture.called is expect_capture

    @pytest.mark.parametrize(
        "latest_attempt,recovered_interruptions,expect_fail",
        [
            (3, 0, True),
            # Three shutdowns plus one error: the batch has two retries left.
            (4, 3, False),
            (6, 3, True),
            (13, 10, True),
        ],
        ids=["errors_only", "interruptions_do_not_count", "errors_after_interruptions", "at_interruption_cap"],
    )
    @pytest.mark.asyncio
    async def test_entry_check_counts_only_errors_against_max_attempts(
        self, interruption_history: AsyncMock, latest_attempt: int, recovered_interruptions: int, expect_fail: bool
    ):
        consumer = _make_consumer(max_attempts=3)
        batch = _make_batch(latest_attempt=latest_attempt)
        interruption_history.return_value = InterruptionHistory(recovered=recovered_interruptions)
        consumer._process_batch = AsyncMock()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
        ):
            succeeded = await consumer._process_single(batch)

        assert mock_fail.called is expect_fail
        assert succeeded is not expect_fail
        assert consumer._process_batch.called is not expect_fail
        if expect_fail:
            assert "max retries exceeded" in mock_fail.call_args[1]["reason"]

    @pytest.mark.parametrize(
        "latest_attempt,recovered_interruptions,history_error,expect_fail",
        [
            (1, 0, None, True),
            (2, 1, None, True),
            # Three shutdowns came before this first error, so one retry is left.
            (3, 3, None, False),
            # A failed history read must not fail the run before the hard cap of retries plus interruptions.
            (3, 3, psycopg.OperationalError("server closed the connection"), False),
            (11, 10, psycopg.OperationalError("server closed the connection"), True),
        ],
        ids=[
            "errors_only",
            "errors_after_interruption",
            "interruptions_do_not_count",
            "history_read_fails_below_hard_cap",
            "history_read_fails_at_hard_cap",
        ],
    )
    @pytest.mark.asyncio
    async def test_error_at_max_attempts_fails_run(
        self,
        interruption_history: AsyncMock,
        latest_attempt: int,
        recovered_interruptions: int,
        history_error: Exception | None,
        expect_fail: bool,
    ):
        consumer = _make_consumer(max_attempts=2)
        batch = _make_batch(latest_attempt=latest_attempt)
        consumer._process_batch = AsyncMock(side_effect=RuntimeError("crash"))
        interruption_history.return_value = InterruptionHistory(recovered=recovered_interruptions)
        interruption_history.side_effect = history_error
        states: list[str] = []

        async def track_status(conn, *, batch_id, job_state, attempt, **kwargs):
            states.append(job_state)
            return True

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                side_effect=track_status,
            ),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
        ):
            await consumer._process_single(batch)

        assert mock_fail.called is expect_fail
        assert (SourceBatchStatus.State.WAITING_RETRY in states) is not expect_fail

    @pytest.mark.parametrize(
        "shutdown_during_executing_write,expected_states,expected_marked_attempts",
        [
            (False, [], []),
            # The shutdown snapshot can miss an attempt whose executing write is in flight.
            (True, ["executing"], [2]),
        ],
        ids=["before_executing_write", "during_executing_write"],
    )
    @pytest.mark.asyncio
    async def test_shutdown_stops_a_batch_before_its_load(
        self,
        shutdown_during_executing_write: bool,
        expected_states: list[str],
        expected_marked_attempts: list[int],
    ):
        consumer = _make_consumer()
        batch = _make_batch(latest_attempt=1)
        consumer._process_batch = AsyncMock()
        states: list[str] = []

        async def track_status(conn, *, batch_id, job_state, attempt, **kwargs):
            states.append(job_state)
            if shutdown_during_executing_write:
                consumer._shutdown.set()
            return True

        if not shutdown_during_executing_write:
            consumer._shutdown.set()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                side_effect=track_status,
            ),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(
                consumer_module.BatchQueue, "mark_shutdown_interruptions", new_callable=AsyncMock, return_value=1
            ) as mock_mark,
        ):
            succeeded = await consumer._process_single(batch)

        assert succeeded is False
        consumer._process_batch.assert_not_called()
        assert states == expected_states
        assert [a.attempt for c in mock_mark.call_args_list for a in c.kwargs["attempts"]] == expected_marked_attempts
        assert consumer._executing == {}

    @pytest.mark.parametrize(
        "error",
        [
            # A sustained S3/object-store blip (TransientObjectStoreError, a NonReportableError
            # subclass) is retryable in principle, so it must still reach error tracking only via
            # the classification made further down the stack, not get captured just because this
            # batch's own retry budget ran out.
            TransientObjectStoreError("Generic S3 error"),
            # A destination connect that exhausted its own internal retries without landing on a
            # classified configuration problem (EXPECTED_USER_ERROR_PATTERNS) is also retryable,
            # not a NonReportableError — the max-retries branch must consult is_expected_user_error
            # too, the same as the non-retryable branch already does.
            DestinationDeliveryError(
                "Prod",
                PostgreSQLConnectionError(
                    "Failed to connect after 5 attempts due to an unrecoverable error. "
                    "Please review connection configuration. Error message: connection failed: "
                    'connection to server at "203.0.113.5", port 5432 failed: '
                    "server closed the connection unexpectedly"
                ),
            ),
            # writers/postgres.py's _client() rewrites a connect timeout into
            # PostgreSQLConnectionError(CONNECT_TIMEOUT_DETAIL) before it ever reaches
            # DestinationDeliveryError, so this is the actual text a timed-out destination
            # connect carries here, not the client's raw "Timed-out while trying to connect
            # for..." message.
            DestinationDeliveryError(
                "Prod",
                PostgreSQLConnectionError(
                    "The database did not answer on the host and port given. Check the host and "
                    "port on the destination, and allow PostHog's IP addresses through your firewall."
                ),
            ),
            DestinationDeliveryError("Prod", PostgreSQLConnectionError(CONNECTION_CLOSED_DETAIL)),
        ],
        ids=[
            "non_reportable_s3_blip",
            "destination_connect_exhausted",
            "destination_connect_timeout",
            "destination_connection_closed",
        ],
    )
    @pytest.mark.asyncio
    async def test_non_reportable_error_skips_error_tracking_even_at_max_attempts(self, error: Exception):
        consumer = _make_consumer(max_attempts=2)
        batch = _make_batch(latest_attempt=1)
        consumer._process_batch = AsyncMock(side_effect=error)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._process_single(batch)

        mock_fail.assert_called_once()
        assert "max retries exceeded" in mock_fail.call_args[1]["reason"]
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            # A plain app-DB error, not wrapped at all.
            DjangoOperationalError(
                'connection to server at "10.0.0.5", port 5432 failed: server closed the connection unexpectedly'
            ),
            # deliver_batch_to_destinations wraps every exception it sees as a
            # DestinationDeliveryError, including a Django ORM read against PostHog's own app
            # DB (loading the destination's integration, the S3 writer's Team lookup, ...),
            # not only a failed destination connect — the cause here is a plain
            # django.db OperationalError, not PostgreSQLClient.connect's PostgreSQLConnectionError.
            DestinationDeliveryError(
                "Prod",
                DjangoOperationalError(
                    'connection to server at "10.0.0.5", port 5432 failed: server closed the connection unexpectedly'
                ),
            ),
        ],
        ids=["bare_app_db_error", "destination_delivery_error_wrapping_app_db_error"],
    )
    @pytest.mark.asyncio
    async def test_connection_drop_text_still_reported_when_not_a_destination_error(self, error: Exception):
        # DESTINATION_CONNECT_EXHAUSTED_PATTERNS matches generic libpq wording that an
        # OperationalError against PostHog's own app DB or PgBouncer can carry too, not only a
        # destination connect failure. That must still reach error tracking once retries exhaust.
        consumer = _make_consumer(max_attempts=2)
        batch = _make_batch(latest_attempt=1)
        consumer._process_batch = AsyncMock(side_effect=error)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._process_single(batch)

        mock_fail.assert_called_once()
        mock_capture.assert_called_once()

    @pytest.mark.asyncio
    async def test_non_reportable_error_skips_error_tracking_on_first_attempt_too(self):
        # A NonReportableError can also match a non-retryable message pattern (e.g. a storage
        # backend out of disk space during a maintenance op) and fail on the very first attempt,
        # not just after exhausting retries — that branch needs the same classification check.
        consumer = _make_consumer(max_attempts=3)
        batch = _make_batch(latest_attempt=0)
        consumer._process_batch = AsyncMock(
            side_effect=TransientObjectStoreError(
                "[Errno 5] An error occurred (XMinioStorageFull) when calling the CopyObject operation: "
                "Storage backend has reached its minimum free drive threshold."
            )
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._process_single(batch)

        mock_fail.assert_called_once()
        mock_capture.assert_not_called()


class TestProcessGroup:
    @pytest.mark.asyncio
    async def test_processes_batches_in_order(self):
        consumer = _make_consumer()
        order: list[int] = []

        async def track_batch(batch):
            order.append(batch.batch_index)

        consumer._process_batch = track_batch

        batches = [_make_batch(batch_index=i, id=f"00000000-0000-0000-0000-{i + 1:012d}") for i in range(3)]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        assert order == [0, 1, 2]
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_unlocks_even_on_error(self):
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock(side_effect=RuntimeError("crash"))

        batches = [_make_batch()]
        GROUP_TABLE_HANDLES.retain(
            ExportSignalMessage.from_dict(batches[0].to_export_signal()), MagicMock(), last_batch_index=0
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_fail_run", new_callable=AsyncMock),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        mock_unlock.assert_called_once()
        assert len(GROUP_TABLE_HANDLES) == 0

    @pytest.mark.asyncio
    async def test_halts_group_when_batch_does_not_succeed(self):
        consumer = _make_consumer(max_attempts=3)
        processed: list[int] = []

        async def fail_on_one(batch):
            processed.append(batch.batch_index)
            if batch.batch_index == 1:
                raise RuntimeError("boom")

        consumer._process_batch = fail_on_one

        batches = [_make_batch(batch_index=i, id=f"00000000-0000-0000-0000-{i + 1:012d}") for i in range(3)]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        # batch 2 must not be processed once batch 1 enters waiting_retry
        assert processed == [0, 1]

    @pytest.mark.asyncio
    async def test_stops_on_shutdown(self):
        consumer = _make_consumer()
        processed: list[int] = []

        async def track_and_shutdown(batch):
            processed.append(batch.batch_index)
            if batch.batch_index == 0:
                consumer._shutdown.set()

        consumer._process_batch = track_and_shutdown

        batches = [_make_batch(batch_index=i, id=f"00000000-0000-0000-0000-{i + 1:012d}") for i in range(3)]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        assert processed == [0]

    @pytest.mark.asyncio
    async def test_abandons_group_when_lease_lost_before_dispatch(self):
        consumer = _make_consumer()
        process_mock = AsyncMock()
        consumer._process_batch = process_mock
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), [batch])

        # Another pod owns the group now — processing it here would double-write.
        process_mock.assert_not_called()
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_renews_lease_each_batch_so_short_batch_backlog_drains(self):
        # Regression for the between-batch renewal gap: a group of batches each
        # shorter than the heartbeat's first tick (grace/3) renews only once, at
        # dispatch, so the lease expires at cumulative TTL and the group is
        # abandoned mid-drain even while this pod owns it. Entry renewal keeps it
        # alive. Modeled against the real lease semantics + a logical clock the
        # per-batch work advances; a pure-verify entry check drops the tail.
        consumer = _make_consumer(recovery_grace_seconds=300, lease_ttl_seconds=300)
        clock = {"now": 0.0}
        # The claim that produced these batches already leased the group to this pod.
        lease: dict[str, Any] = {"owner": consumer._owner_token, "expires_at": 300.0}
        order: list[int] = []

        async def fake_renew(conn, *, team_id, schema_id, owner_token, lease_ttl_seconds):
            # Mirrors "UPDATE ... WHERE owner_token = ours AND expires_at > now()":
            # extends a live lease we still hold, fails once it lapses or another
            # pod reclaims it (an expired lease is never resurrected here).
            if lease["owner"] == owner_token and lease["expires_at"] > clock["now"]:
                lease["expires_at"] = clock["now"] + lease_ttl_seconds
                return True
            return False

        async def fake_verify(conn, *, team_id, schema_id, owner_token):
            return lease["owner"] == owner_token and lease["expires_at"] > clock["now"]

        async def process(batch):
            order.append(batch.batch_index)
            clock["now"] += 80.0  # each batch < grace/3 (100s); 5 x 80 = 400 > 300s TTL

        consumer._process_batch = process
        batches = [_make_batch(batch_index=i, id=f"00000000-0000-0000-0000-{i + 1:012d}") for i in range(5)]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
                side_effect=fake_renew,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                side_effect=fake_verify,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        # Whole group drains. With a pure-verify entry check the lease (renewed
        # only at dispatch) expires once cumulative work passes 300s and the group
        # is abandoned, leaving the tail unprocessed.
        assert order == [0, 1, 2, 3, 4]


class TestRecoverySweep:
    @pytest.mark.asyncio
    async def test_retries_stale_below_max(self):
        consumer = _make_consumer(max_attempts=3)
        # The observed state clock must ride into the re-queue as its CAS guard.
        stale_batch = _make_batch(latest_attempt=1, state_changed_at=datetime(2026, 1, 1, tzinfo=UTC))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[stale_batch],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
        ):
            await consumer._recovery_sweep()

        mock_status.assert_called_once_with(
            consumer._recovery_conn,
            batch_id=stale_batch.id,
            job_state=SourceBatchStatus.State.WAITING_RETRY,
            attempt=1,
            error_response={"error": "executing timed out - pod restart or OOM"},
            batch_created_at=stale_batch.created_at,
            supersedable_failed_error=LOCK_TAKEOVER_LATEST_ERROR,
            expected_state_changed_at=stale_batch.state_changed_at,
        )
        mock_unlock.assert_called_once_with(
            consumer._recovery_conn, batches=[stale_batch], owner_token=consumer._owner_token, skip_locked=False
        )

    @pytest.mark.parametrize(
        "latest_attempt,history,expected_error,expected_fail_reason,expected_metric,expected_sweep_outcome",
        [
            (3, InterruptionHistory(), None, "max retries exceeded (likely OOM)", None, "orphans_found"),
            (
                3,
                InterruptionHistory(shutdown_marked=True),
                {"error": "executing interrupted by worker shutdown", "interrupted": True},
                None,
                "recovered",
                "orphans_found_after_shutdown",
            ),
            # Earlier shutdowns do not use the retry budget of a later unmarked loss.
            (
                5,
                InterruptionHistory(recovered=3),
                {"error": "executing timed out - pod restart or OOM"},
                None,
                None,
                "orphans_found",
            ),
            (6, InterruptionHistory(recovered=3), None, "max retries exceeded (likely OOM)", None, "orphans_found"),
            (
                10,
                InterruptionHistory(recovered=9, shutdown_marked=True),
                {"error": "executing interrupted by worker shutdown", "interrupted": True},
                None,
                "recovered",
                "orphans_found_after_shutdown",
            ),
            (
                11,
                InterruptionHistory(recovered=10, shutdown_marked=True),
                None,
                "max interruptions exceeded (loading stopped 11 times by a worker shutdown)",
                "cap_exceeded",
                "orphans_found_after_shutdown",
            ),
        ],
        ids=[
            "unmarked_at_max_retries",
            "shutdown_at_max_retries",
            "unmarked_after_interruptions",
            "unmarked_errors_after_interruptions",
            "shutdown_at_interruption_cap",
            "shutdown_past_interruption_cap",
        ],
    )
    @pytest.mark.asyncio
    async def test_shutdown_interruptions_use_their_own_cap(
        self,
        interruption_history: AsyncMock,
        latest_attempt: int,
        history: InterruptionHistory,
        expected_error: dict[str, Any] | None,
        expected_fail_reason: str | None,
        expected_metric: str | None,
        expected_sweep_outcome: str,
    ):
        consumer = _make_consumer(max_attempts=3)
        stale_batch = _make_batch(latest_attempt=latest_attempt, created_at=datetime(2026, 1, 1, tzinfo=UTC))
        interruption_history.return_value = history
        outcomes = ("recovered", "cap_exceeded")
        before = {o: consumer._metrics.batch_interruptions_total.labels(outcome=o)._value.get() for o in outcomes}
        sweeps_before = _sweep_outcome_counts(consumer)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[stale_batch],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
        ):
            await consumer._recovery_sweep()

        interruption_history.assert_awaited_once_with(
            consumer._recovery_conn,
            batch_id=stale_batch.id,
            attempt=latest_attempt,
        )
        if expected_fail_reason is None:
            mock_fail.assert_not_called()
            assert mock_status.await_count == 1
            # The re-queue keeps the attempt, so the next delivery still runs the redelivery checks.
            assert mock_status.call_args.kwargs["attempt"] == latest_attempt
            assert mock_status.call_args.kwargs["error_response"] == expected_error
        else:
            mock_status.assert_not_called()
            mock_fail.assert_awaited_once()
            assert mock_fail.call_args.kwargs["reason"] == expected_fail_reason
        for outcome in outcomes:
            delta = consumer._metrics.batch_interruptions_total.labels(outcome=outcome)._value.get() - before[outcome]
            assert delta == (1 if outcome == expected_metric else 0)
        assert _sweep_outcome_delta(sweeps_before, _sweep_outcome_counts(consumer)) == {expected_sweep_outcome: 1}
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_each_stale_batch_is_judged_on_its_own_history(self, interruption_history: AsyncMock):
        consumer = _make_consumer(max_attempts=3)
        interrupted = _make_batch(id="00000000-0000-0000-0000-00000000000a", latest_attempt=3)
        crashed = _make_batch(
            id="00000000-0000-0000-0000-00000000000b", schema_id="schema-2", run_uuid="run-2", latest_attempt=3
        )
        histories = {
            interrupted.id: InterruptionHistory(shutdown_marked=True),
            crashed.id: InterruptionHistory(),
        }

        async def history_for(conn, *, batch_id, **kwargs):
            return histories[batch_id]

        interruption_history.side_effect = history_for
        sweeps_before = _sweep_outcome_counts(consumer)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[interrupted, crashed],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch.object(consumer, "_fail_run", new_callable=AsyncMock) as mock_fail,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
        ):
            await consumer._recovery_sweep()

        assert [c.kwargs["batch_id"] for c in mock_status.call_args_list] == [interrupted.id]
        assert [c.args[0].run_uuid for c in mock_fail.call_args_list] == ["run-2"]
        # One unmarked orphan makes the whole sweep unexplained, so a crash next to a deploy still alerts.
        assert _sweep_outcome_delta(sweeps_before, _sweep_outcome_counts(consumer)) == {"orphans_found": 1}

    @pytest.mark.parametrize(
        "failing_call",
        ["history", "requeue"],
    )
    @pytest.mark.asyncio
    async def test_sweep_that_stops_early_counts_as_unexplained(
        self, interruption_history: AsyncMock, failing_call: str
    ):
        consumer = _make_consumer(max_attempts=3)
        stale_batch = _make_batch(latest_attempt=1)
        interruption_history.return_value = InterruptionHistory(shutdown_marked=True)
        if failing_call == "history":
            interruption_history.side_effect = psycopg.OperationalError("connection lost")
        sweeps_before = _sweep_outcome_counts(consumer)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[stale_batch],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
                side_effect=psycopg.OperationalError("connection lost") if failing_call == "requeue" else None,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            pytest.raises(psycopg.OperationalError),
        ):
            await consumer._recovery_sweep()

        assert _sweep_outcome_delta(sweeps_before, _sweep_outcome_counts(consumer)) == {"orphans_found": 1}

    def test_every_sweep_outcome_is_exported_before_the_first_sweep(self):
        metrics = make_consumer_metrics("test_sweep_outcome_export")
        batch_consumer_module.BatchConsumer(
            config=ConsumerConfig(database_url="postgres://unused:unused@localhost/unused"),
            process_batch=AsyncMock(),
            adapter=MagicMock(),
            metrics=metrics,
        )

        exported = {
            sample.labels["outcome"]: sample.value
            for family in metrics.recovery_sweeps_total.collect()
            for sample in family.samples
            if sample.name.endswith("_total")
        }
        assert exported == dict.fromkeys(RECOVERY_SWEEP_OUTCOMES, 0.0)

    @pytest.mark.asyncio
    async def test_sweep_continues_past_terminally_retired_batch(self):
        # A batch failed between the stale scan and the requeue must be skipped,
        # not abort recovery for the rest of the stale list.
        consumer = _make_consumer(max_attempts=3)
        stale_a = _make_batch(id="00000000-0000-0000-0000-00000000000a", latest_attempt=1)
        stale_b = _make_batch(id="00000000-0000-0000-0000-00000000000b", schema_id="schema-2", latest_attempt=1)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[stale_a, stale_b],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
                side_effect=[False, True],  # first batch was retired mid-sweep
            ) as mock_status,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
        ):
            await consumer._recovery_sweep()

        assert mock_status.await_count == 2  # the second batch still gets requeued
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_recovery_sweep_unlocks_on_error(self):
        consumer = _make_consumer(max_attempts=3)
        stale_batch = _make_batch(latest_attempt=1)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[stale_batch],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
                side_effect=Exception("db gone"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            pytest.raises(Exception, match="db gone"),
        ):
            await consumer._recovery_sweep()

        mock_unlock.assert_called_once_with(
            consumer._recovery_conn, batches=[stale_batch], owner_token=consumer._owner_token, skip_locked=False
        )


class TestDnsResolutionTransientErrorClassification:
    @pytest.mark.parametrize(
        "message, expected",
        [
            ("[Errno -3] Temporary failure in name resolution", True),
            ("TEMPORARY FAILURE IN NAME RESOLUTION", True),  # case-insensitive
            ("could not translate host name", False),
            ("connection to server was lost during table metadata discovery", False),
        ],
    )
    def test_classifies_operational_errors(self, message: str, expected: bool) -> None:
        assert _is_dns_resolution_transient_error(psycopg.OperationalError(message)) is expected

    def test_ignores_non_operational_errors(self) -> None:
        # The DNS resolver's EAI_AGAIN only ever surfaces via psycopg.OperationalError;
        # a generic exception carrying the same text must not be misclassified.
        assert _is_dns_resolution_transient_error(RuntimeError("Temporary failure in name resolution")) is False

    @pytest.mark.asyncio
    async def test_recovery_loop_does_not_report_dns_resolution_error(self):
        # Reproduces the reported issue: a resolver hiccup while reconnecting to the queue
        # DB during the periodic recovery sweep must be treated as self-healing (logged,
        # not sent to error tracking) since the sweep already retries every interval.
        consumer = _make_consumer(recovery_interval_seconds=0.01)
        swept = asyncio.Event()

        async def raise_dns_error(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            swept.set()
            raise psycopg.OperationalError("[Errno -3] Temporary failure in name resolution")

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=raise_dns_error,
            ),
            patch.object(consumer, "_reconcile_failed_runs", new_callable=AsyncMock),
            # The bounded retry redials before its last attempt; without this the fake
            # database_url would be dialled for real.
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(swept.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()


class TestSchemaLagErrorClassification:
    def test_classifies_undefined_column_and_table(self) -> None:
        assert _is_schema_lag_error(psycopg.errors.UndefinedColumn("column b.destination_ids does not exist")) is True
        assert _is_schema_lag_error(psycopg.errors.UndefinedTable("relation sourcebatch does not exist")) is True

    def test_ignores_other_programming_errors(self) -> None:
        assert _is_schema_lag_error(psycopg.errors.SyntaxErrorOrAccessRuleViolation("syntax error")) is False

    @pytest.mark.asyncio
    async def test_recovery_loop_does_not_report_schema_lag_error(self):
        # Reproduces the reported issue: a queue-DB migration adding a column and the sweep
        # query reading it ship in the same deploy, but a worker can start polling before the
        # migration finishes applying. The sweep already retries every interval, so this must
        # be treated as self-healing (logged, not sent to error tracking).
        consumer = _make_consumer(recovery_interval_seconds=0.01)
        swept = asyncio.Event()

        async def raise_undefined_column(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            swept.set()
            raise psycopg.errors.UndefinedColumn("column b.destination_ids does not exist")

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=raise_undefined_column,
            ),
            patch.object(consumer, "_reconcile_failed_runs", new_callable=AsyncMock),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(swept.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()


class TestConnectTimeoutErrorClassification:
    def test_classifies_connection_timeout(self) -> None:
        assert _is_connect_timeout_error(psycopg.errors.ConnectionTimeout("connection timeout expired")) is True

    def test_ignores_other_operational_errors(self) -> None:
        # A generic OperationalError carrying similar wording is not the same as psycopg's
        # dedicated connect-time ConnectionTimeout class and must not be misclassified.
        assert _is_connect_timeout_error(psycopg.OperationalError("connection timeout expired")) is False

    @pytest.mark.asyncio
    async def test_recovery_loop_does_not_report_connect_timeout_error(self):
        # Reproduces the reported issue: the recovery connection times out while
        # reconnecting for the periodic reconcile sweep. This is a connect-time-only
        # failure (psycopg never raises ConnectionTimeout mid-query), and the sweep
        # already retries every interval, so it must not be sent to error tracking.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            recovery_interval_seconds=0.01,
            reconcile_interval_seconds=0,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())
        consumer._recovery_conn = _make_healthy_conn()

        second_reconcile_started = asyncio.Event()
        call_count = 0

        async def flaky_reconcile(**kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise psycopg.errors.ConnectionTimeout("connection timeout expired")
            second_reconcile_started.set()

        with (
            patch.object(consumer, "_recovery_sweep_with_timeout", new_callable=AsyncMock),
            patch.object(consumer, "_reconcile_failed_runs", side_effect=flaky_reconcile),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(second_reconcile_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_failure_does_not_report_connect_timeout_error(self):
        # Same self-healing connect-time timeout as above, but hit directly by the main
        # poll loop's own OperationalError branch rather than the recovery loop.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def flaky_fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                raise psycopg.errors.ConnectionTimeout("connection timeout expired")
            second_poll_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=flaky_fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_recovery_sweep_does_not_report_connect_timeout_error(self):
        # Same self-healing connect-time timeout, but hit by the periodic recovery
        # sweep's own OperationalError branch rather than the reconcile sweep.
        consumer = _make_consumer(recovery_interval_seconds=0.01)
        swept = asyncio.Event()

        async def raise_connect_timeout(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            swept.set()
            raise psycopg.errors.ConnectionTimeout("connection timeout expired")

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=raise_connect_timeout,
            ),
            patch.object(consumer, "_reconcile_failed_runs", new_callable=AsyncMock),
            # The bounded retry redials before its last attempt; without this the fake
            # database_url would be dialled for real.
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(swept.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()


class TestAdminShutdownErrorClassification:
    def test_classifies_admin_shutdown(self) -> None:
        assert (
            _is_admin_shutdown_error(
                psycopg.errors.AdminShutdown("terminating connection due to administrator command")
            )
            is True
        )

    def test_ignores_other_operational_errors(self) -> None:
        # A generic OperationalError carrying similar wording is not the same as psycopg's
        # dedicated AdminShutdown class (SQLSTATE 57P01) and must not be misclassified.
        assert (
            _is_admin_shutdown_error(psycopg.OperationalError("terminating connection due to administrator command"))
            is False
        )

    @pytest.mark.asyncio
    async def test_recovery_loop_does_not_report_admin_shutdown_error(self):
        # Reproduces the reported issue: the queue DB terminates the recovery connection
        # via an administrator command (failover, maintenance restart) while the periodic
        # reconcile sweep is running. The sweep already retries every interval, so this
        # self-healing disconnect must not be sent to error tracking.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            recovery_interval_seconds=0.01,
            reconcile_interval_seconds=0,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())
        consumer._recovery_conn = _make_healthy_conn()

        second_reconcile_started = asyncio.Event()
        call_count = 0

        async def flaky_reconcile(**kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise psycopg.errors.AdminShutdown("terminating connection due to administrator command")
            second_reconcile_started.set()

        with (
            patch.object(consumer, "_recovery_sweep_with_timeout", new_callable=AsyncMock),
            patch.object(consumer, "_reconcile_failed_runs", side_effect=flaky_reconcile),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(second_reconcile_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_failure_does_not_report_admin_shutdown_error(self):
        # Same self-healing admin-initiated disconnect as above, but hit directly by the
        # main poll loop's own OperationalError branch — reproduces the reported issue's
        # exact stack (get_unprocessed_and_lock raising mid-query).
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def flaky_fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                raise psycopg.errors.AdminShutdown("terminating connection due to administrator command")
            second_poll_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=flaky_fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_failure_does_not_report_read_only_transaction_error(self):
        # Reproduces the reported issue: a failover leaves the queue DB's connection open
        # but rejects the claim upsert with ReadOnlySqlTransaction (SQLSTATE 25006) instead
        # of dropping it. That isn't a psycopg.OperationalError, so it used to fall through
        # every branch above once the internal retry in _with_queue_conn exhausted its
        # attempts, escape the poll loop uncaught, and crash the whole consumer.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def flaky_fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            # Exhausts _with_queue_conn's own retry budget so the error actually reaches
            # the poll loop's exception handling, rather than resolving internally.
            if fetch_calls <= QUEUE_RETRY_MAX_ATTEMPTS:
                raise psycopg.errors.ReadOnlySqlTransaction("cannot execute DELETE in a read-only transaction")
            second_poll_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=flaky_fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        assert fetch_calls == QUEUE_RETRY_MAX_ATTEMPTS + 1
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_survives_a_read_only_queue_db_and_redials(self):
        # A failover leaves the poll connection on a read-only node for longer than the
        # in-poll retry budget. psycopg raises InternalError, not OperationalError, so the
        # poll loop must still back off and poll again on a new connection.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        read_only_conns: list[Any] = []
        recovered_conns: list[Any] = []
        recovered = asyncio.Event()

        async def fetch(conn: Any, *args: Any, **kwargs: Any) -> list[PendingBatch]:
            if len(read_only_conns) < QUEUE_RETRY_MAX_ATTEMPTS:
                read_only_conns.append(conn)
                raise psycopg.errors.ReadOnlySqlTransaction("cannot execute SELECT in a read-only transaction")
            recovered_conns.append(conn)
            recovered.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch.object(consumer, "_recovery_sweep_with_timeout", new_callable=AsyncMock),
            patch.object(consumer._adapter, "observe_queue_gauges", new_callable=AsyncMock, return_value=False),
            patch(f"{batch_consumer_module.__name__}._queue_retry_delay", return_value=0),
            patch.object(consumer_module.BatchQueue, "get_unprocessed_and_lock", side_effect=fetch),
            patch.object(consumer_module.BatchQueue, "release_all_owned_leases", new_callable=AsyncMock),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(recovered.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_not_called()
        # Every attempt, the last one included, dropped its session, so no later poll reuses a
        # connection that is still on the read-only node.
        assert len({id(conn) for conn in read_only_conns + recovered_conns[:1]}) == QUEUE_RETRY_MAX_ATTEMPTS + 1

    @pytest.mark.asyncio
    async def test_queue_gauges_are_probed_before_the_first_poll(self):
        consumer = _make_consumer()
        calls: list[str] = []

        async def probe(*args: Any, **kwargs: Any) -> bool:
            calls.append("probe")
            return True

        async def first_poll(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            calls.append("poll")
            consumer._shutdown.set()
            return []

        with (
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch.object(consumer, "_install_signal_handlers"),
            patch.object(consumer._adapter, "observe_queue_gauges", side_effect=probe),
            patch.object(consumer, "_recovery_sweep_with_timeout", new_callable=AsyncMock),
            patch.object(consumer_module.BatchQueue, "get_unprocessed_and_lock", side_effect=first_poll),
            patch.object(consumer_module.BatchQueue, "release_all_owned_leases", new_callable=AsyncMock),
        ):
            await asyncio.wait_for(consumer.run(), timeout=5.0)

        assert calls[:2] == ["probe", "poll"]
        assert consumer._holds_gauge_slot is True

    @pytest.mark.parametrize(
        "holds_slot, in_warmup, expect_probe",
        [
            (False, True, True),
            (True, True, False),
            (False, False, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_recovery_loop_retries_the_gauge_slot_only_while_a_new_pod_lacks_it(
        self, holds_slot, in_warmup, expect_probe
    ):
        consumer = _make_consumer(recovery_interval_seconds=0.01)
        consumer._holds_gauge_slot = holds_slot
        consumer._gauge_warmup_deadline = time.monotonic() + (60 if in_warmup else -1)
        second_tick = asyncio.Event()
        sweeps = 0

        async def sweep() -> None:
            nonlocal sweeps
            sweeps += 1
            if sweeps == 2:
                second_tick.set()

        with (
            patch.object(consumer, "_recovery_sweep_with_timeout", side_effect=sweep),
            patch.object(consumer, "_reconcile_failed_runs", new_callable=AsyncMock),
            patch.object(
                consumer._adapter, "observe_queue_gauges", new_callable=AsyncMock, return_value=False
            ) as probe,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(second_tick.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        assert (probe.await_count > 0) is expect_probe

    @pytest.mark.asyncio
    async def test_recovery_sweep_does_not_report_admin_shutdown_error(self):
        # Same self-healing admin-initiated disconnect, but hit by the periodic recovery
        # sweep's own OperationalError branch rather than the reconcile sweep.
        consumer = _make_consumer(recovery_interval_seconds=0.01)
        swept = asyncio.Event()

        async def raise_admin_shutdown(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            swept.set()
            raise psycopg.errors.AdminShutdown("terminating connection due to administrator command")

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=raise_admin_shutdown,
            ),
            patch.object(consumer, "_reconcile_failed_runs", new_callable=AsyncMock),
            # The bounded retry redials before its last attempt; without this the fake
            # database_url would be dialled for real.
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(swept.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error,drops_connection",
        [
            (psycopg.errors.AdminShutdown("terminating connection due to administrator command"), False),
            (
                psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"),
                True,
            ),
            (psycopg.errors.ReadOnlySqlTransaction("cannot execute DELETE in a read-only transaction"), False),
        ],
    )
    async def test_close_does_not_report_expected_lease_release_errors(
        self, error: BaseException, drops_connection: bool
    ) -> None:
        # Queue DB drops the poll connection while _close() tries the best-effort lease
        # release — via an administrator command, or a generic connection drop (e.g. the
        # pod's own network path tearing down concurrently with its graceful shutdown).
        # _close() already notes this path is best-effort; neither shape must reach
        # error tracking.
        consumer = _make_consumer()

        async def raise_error(*args: Any, **kwargs: Any) -> None:
            if drops_connection:
                # `closed` is a read-only property on the real AsyncConnection; swap in a
                # fresh mock with it set, rather than assigning the attribute in place.
                consumer._poll_conn = _make_healthy_conn(closed=True)
            raise error

        with (
            patch.object(consumer._adapter, "release_all_owned", new_callable=AsyncMock, side_effect=raise_error),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._close()

        mock_capture.assert_not_called()


class TestStartupLiveness:
    @pytest.mark.asyncio
    async def test_heartbeat_reports_liveness_while_startup_sweep_runs(self):
        health_reported = asyncio.Event()
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            heartbeat_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock(), health_reporter=health_reported.set)

        release_sweep = asyncio.Event()

        async def blocking_sweep(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            await release_sweep.wait()
            return []

        with (
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=blocking_sweep,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
        ):
            run_task = asyncio.create_task(consumer.run())
            # With the sweep blocked indefinitely, liveness must still be reported.
            await asyncio.wait_for(health_reported.wait(), timeout=1.0)
            consumer._shutdown.set()
            release_sweep.set()
            await asyncio.wait_for(run_task, timeout=5.0)


class TestQueueOperationTimeouts:
    @pytest.mark.asyncio
    async def test_hung_poll_times_out_and_consumer_keeps_polling(self):
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
            poll_timeout_seconds=0.05,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def hung_fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls >= 2:
                second_poll_started.set()
            await asyncio.sleep(3600)
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=hung_fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
        ):
            run_task = asyncio.create_task(consumer.run())
            # A second poll can only start if the first hung one timed out instead of wedging.
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

    @pytest.mark.asyncio
    async def test_hung_startup_sweep_times_out_and_polling_starts(self):
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
            sweep_timeout_seconds=0.05,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        polling_started = asyncio.Event()

        async def hung_sweep(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            await asyncio.sleep(3600)
            return []

        async def fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            polling_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=hung_sweep,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
        ):
            run_task = asyncio.create_task(consumer.run())
            # Polling can only begin if the hung startup sweep was abandoned by the timeout.
            await asyncio.wait_for(polling_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

    @pytest.mark.asyncio
    async def test_startup_sweep_error_does_not_crash_consumer_and_polling_starts(self):
        # Reproduces the reported issue: an unexpected failure during the one-time startup
        # sweep used to propagate out of run() uncaught, crashing the consumer -- even
        # though the periodic _recovery_loop already tolerates the identical failure from
        # the same call. Uses a ProgrammingError that isn't schema lag (that case is
        # covered separately and deliberately isn't reported -- see TestSchemaLagErrorClassification).
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        polling_started = asyncio.Event()

        async def raise_undefined_table(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            raise psycopg.errors.SyntaxErrorOrAccessRuleViolation("unexpected sweep failure")

        async def fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            polling_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                side_effect=raise_undefined_table,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            # Polling can only begin if the startup sweep error was contained instead of crashing run().
            await asyncio.wait_for(polling_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_called_once()

    @pytest.mark.asyncio
    async def test_startup_connect_retries_a_dns_blip_instead_of_crashing(self):
        # Reproduces the reported issue: the queue DB being unreachable for a DNS blip when
        # this process starts used to raise straight out of run() uncaught -- crashing the
        # whole consumer -- even though every other connect path here (the poll loop, the
        # recovery loop, _ensure_poll_conn/_ensure_recovery_conn) already redials through the
        # identical error instead of giving up.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        polling_started = asyncio.Event()
        connect_attempts = 0

        async def flaky_connect(**kwargs: Any) -> Any:
            nonlocal connect_attempts
            connect_attempts += 1
            if connect_attempts == 1:
                raise psycopg.OperationalError("[Errno -3] Temporary failure in name resolution")
            return _make_healthy_conn()

        async def fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            polling_started.set()
            return []

        with (
            patch.object(consumer, "_connect", side_effect=flaky_connect),
            patch(f"{batch_consumer_module.__name__}._queue_retry_delay", return_value=0),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
        ):
            run_task = asyncio.create_task(consumer.run())
            # Polling can only begin if the startup DNS blip was retried instead of crashing run().
            await asyncio.wait_for(polling_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        assert connect_attempts >= 2

    @pytest.mark.asyncio
    async def test_poll_timeout_wrapped_as_operational_error_is_not_reported(self):
        # psycopg's async wait loop can catch the CancelledError that
        # asyncio.timeout() raises on expiry and re-raise it as a generic
        # OperationalError ("consuming input failed: server closed the
        # connection unexpectedly") instead of letting TimeoutError propagate.
        # This is still the designed poll-timeout path, not a queue-DB outage,
        # so it must not be reported to error tracking.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
            poll_timeout_seconds=0.05,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def fetch_wraps_cancellation_as_operational_error(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls >= 2:
                second_poll_started.set()
                return []
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise psycopg.OperationalError(
                    "consuming input failed: server closed the connection unexpectedly"
                ) from None
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=fetch_wraps_cancellation_as_operational_error,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            # A second poll can only start if the wrapped timeout was treated as recoverable.
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_failure_does_not_report_queue_db_starting_up_error(self):
        # Same self-healing "server not ready" refusal as above, but hit directly at
        # connect/query time rather than wrapped by a cancelled poll timeout — the main
        # poll loop's own OperationalError branch must apply the same classification.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        second_poll_started = asyncio.Event()
        fetch_calls = 0

        async def flaky_fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                raise psycopg.OperationalError(
                    'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
                    "FATAL:  the database system is in recovery mode"
                )
            second_poll_started.set()
            return []

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=flaky_fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(second_poll_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_recovery_loop_does_not_report_queue_db_starting_up_error(self):
        # A queue-DB failover/restart can drop the recovery connection; reconnecting while the
        # server is still coming back up raises this exact refusal. It self-heals within seconds
        # (see `_is_server_not_ready_error`), so it must not be reported to error tracking.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            recovery_interval_seconds=0.01,
            reconcile_interval_seconds=0,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())
        consumer._recovery_conn = _make_healthy_conn()

        second_reconcile_started = asyncio.Event()
        call_count = 0

        async def flaky_reconcile(**kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise psycopg.OperationalError(
                    'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
                    "FATAL:  the database system is in recovery mode"
                )
            second_reconcile_started.set()

        with (
            patch.object(consumer, "_recovery_sweep_with_timeout", new_callable=AsyncMock),
            patch.object(consumer, "_reconcile_failed_runs", side_effect=flaky_reconcile),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            loop_task = asyncio.create_task(consumer._recovery_loop())
            await asyncio.wait_for(second_reconcile_started.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(loop_task, timeout=5.0)

        mock_capture.assert_not_called()


@pytest.mark.parametrize(
    "message, expected",
    [
        ("the database system is starting up", True),
        ("the database system is not yet accepting connections", True),
        (
            # Verbatim from the reported error-tracking issue: the refusal arrives with a
            # trailing DETAIL line, so the classifier must match on a substring of a
            # multi-line message rather than the bare phrase.
            'connection failed: connection to server at "172.18.0.8", port 5432 failed: '
            "FATAL:  the database system is not yet accepting connections\n"
            "DETAIL:  Consistent recovery state has not been yet reached.",
            True,
        ),
        (
            'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
            "FATAL:  the database system is in recovery mode",
            True,
        ),
        ("the database system is shutting down", True),
        ("THE DATABASE SYSTEM IS IN RECOVERY MODE", True),  # case-insensitive
        ("connection to server was lost during table metadata discovery", False),
        ("Hot standby mode is disabled", False),
    ],
)
def test_is_server_not_ready_error_classifies_operational_errors(message, expected):
    assert _is_server_not_ready_error(psycopg.OperationalError(message)) is expected


def test_is_server_not_ready_error_ignores_non_operational_errors():
    # A generic exception carrying the same phrase must not be misclassified — the
    # SQLSTATE 57P03 refusal only ever surfaces as psycopg.OperationalError.
    assert _is_server_not_ready_error(RuntimeError("the database system is in recovery mode")) is False


class TestExecutorShutdownErrorClassification:
    def test_classifies_executor_shutdown(self) -> None:
        assert _is_executor_shutdown_error(RuntimeError("cannot schedule new futures after shutdown")) is True

    def test_ignores_other_runtime_errors(self) -> None:
        assert _is_executor_shutdown_error(RuntimeError("some other failure")) is False

    @pytest.mark.asyncio
    async def test_unlock_group_does_not_report_executor_shutdown_error(self) -> None:
        # Reproduces the reported issue: the group's per-group connection is left mid-protocol
        # by the task's own cancellation, so the first unlock attempt fails with an
        # OperationalError and _unlock_group falls back to a fresh connection. If the pod is
        # already mid-teardown, that redial hits the event loop's already-shut-down default
        # executor (used for DNS resolution) instead of a connection error, and must not page
        # anyone — the lease simply expires and a surviving pod reclaims it.
        consumer = _make_consumer()
        batches = [_make_batch()]

        with (
            patch.object(
                consumer._adapter,
                "unlock",
                new_callable=AsyncMock,
                side_effect=psycopg.OperationalError("another command is already in progress"),
            ),
            patch.object(
                consumer,
                "_connect",
                new_callable=AsyncMock,
                side_effect=RuntimeError("cannot schedule new futures after shutdown"),
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._unlock_group(_make_healthy_conn(), batches, team_id=1, schema_id="schema-1")

        mock_capture.assert_not_called()


class TestPollFailureLiveness:
    def test_withholds_liveness_after_threshold_consecutive_failures(self):
        # Without the trip, a pod whose every poll fails passes liveness forever.
        calls: list[int] = []
        consumer = _make_consumer(poll_failure_liveness_threshold=2)
        consumer._health_reporter = lambda: calls.append(1)

        consumer._report_health()
        consumer._note_poll_failure("timeout", duration=1.0)
        consumer._report_health()
        assert len(calls) == 2  # one failure is below the threshold

        consumer._note_poll_failure("timeout", duration=1.0)
        consumer._report_health()
        consumer._report_health()
        assert len(calls) == 2  # tripped: heartbeat and poll-loop reports both withhold

    @pytest.mark.asyncio
    async def test_successful_poll_resets_the_failure_count(self):
        # Only consecutive failures may trip the probe; without the reset a pod
        # restarts after N failures spread across weeks of healthy operation.
        config = ConsumerConfig(
            database_url="postgres://unused:unused@localhost/unused",
            poll_interval_seconds=0.01,
            poll_timeout_seconds=0.05,
        )
        consumer = BatchConsumer(config=config, process_batch=AsyncMock())

        succeeded = asyncio.Event()
        refailed = asyncio.Event()
        fetch_calls = 0
        jitter_windows: list[float] = []

        async def fetch(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls in (1, 2, 4):
                await asyncio.sleep(3600)  # times out
            if fetch_calls == 3:
                succeeded.set()
            if fetch_calls >= 5:
                refailed.set()
            return []

        def record_window(low: float, high: float) -> float:
            jitter_windows.append(high)
            return low

        with (
            patch.object(
                consumer, "_connect", new_callable=AsyncMock, side_effect=lambda **kwargs: _make_healthy_conn()
            ),
            patch.object(consumer, "_install_signal_handlers"),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_unprocessed_and_lock",
                side_effect=fetch,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
                new_callable=AsyncMock,
            ),
            patch(f"{batch_consumer_module.__name__}.random.uniform", side_effect=record_window),
        ):
            run_task = asyncio.create_task(consumer.run())
            await asyncio.wait_for(succeeded.wait(), timeout=2.0)
            assert consumer._consecutive_poll_failures == 0
            await asyncio.wait_for(refailed.wait(), timeout=2.0)
            consumer._shutdown.set()
            await asyncio.wait_for(run_task, timeout=5.0)

        # The failure after the successful poll starts the backoff over at one interval.
        assert jitter_windows == [0.01, 0.02, 0.01]


class TestStatementTimeoutBackstop:
    @pytest.mark.parametrize(
        "client_timeout,expected",
        [
            (180.0, 210000),  # 180s + 30s margin, in ms
            (None, None),  # disabled client ceiling disables the backstop too
            (0, None),
        ],
    )
    def test_timeout_ms_tracks_client_timeout(self, client_timeout, expected):
        consumer = _make_consumer(statement_timeout_margin_seconds=30.0)
        assert consumer._statement_timeout_ms(client_timeout) == expected

    @pytest.mark.asyncio
    async def test_poll_reconnect_applies_statement_timeout(self):
        # A reconnect that drops the backstop lets an abandoned query keep
        # burning queue-DB CPU — the exact failure the timeout guards against.
        # The timeout must arrive as a SET statement after connect, never as a
        # libpq startup option: PgBouncer rejects the latter and the whole
        # loader crash-loops at startup.
        consumer = _make_consumer(poll_timeout_seconds=180.0, statement_timeout_margin_seconds=30.0)
        consumer._poll_conn = _make_healthy_conn(closed=True)  # force the reconnect branch
        fresh = _make_healthy_conn()

        with patch.object(
            psycopg.AsyncConnection, "connect", new_callable=AsyncMock, return_value=fresh
        ) as mock_connect:
            await consumer._ensure_poll_conn()

        assert "options" not in mock_connect.call_args.kwargs
        assert [call.args[0] for call in fresh.execute.await_args_list] == [
            "SET statement_timeout = 210000",
            "SET jit = off",
        ]
        # The queue DB sits behind a transaction pooler: psycopg's default prepare_threshold
        # would server-prepare a statement after 5 identical executions, and a pooler can bind
        # it on a backend that never parsed it ("unable to bind ... cannot get parse message").
        assert fresh.prepare_threshold is None


class TestPollBackoff:
    @pytest.mark.parametrize(
        "failures,window",
        [
            (0, 2.0),  # defensive: a delay asked for before any failure uses the first step
            (1, 2.0),
            (2, 4.0),
            (3, 8.0),
            (5, 32.0),
            (6, 60.0),  # POLL_BACKOFF_MAX_SECONDS
            (20, 60.0),
            # A prolonged outage grows the count without bound; 2 ** (failures - 1) used
            # to overflow float here and crash the consumer instead of returning the cap.
            (5000, 60.0),
        ],
    )
    @pytest.mark.parametrize("draw", ["low", "high"])
    def test_delay_is_the_interval_plus_full_jitter_over_a_doubling_capped_window(self, failures, window, draw):
        # Losing the doubling or the full jitter puts the fleet's retries back in
        # lockstep; losing the cap means unbounded delays; losing the floor lets a
        # failing pod poll faster than a healthy one.
        consumer = _make_consumer(poll_interval_seconds=2.0)
        consumer._consecutive_poll_failures = failures
        with patch(
            f"{batch_consumer_module.__name__}.random.uniform",
            side_effect=lambda low, high: low if draw == "low" else high,
        ) as mock_uniform:
            delay = consumer._poll_retry_delay()

        mock_uniform.assert_called_once_with(0, window)
        assert delay == (2.0 if draw == "low" else 2.0 + window)


class TestFailRun:
    MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer"

    @pytest.mark.parametrize(
        ("reason", "expect_disabled"),
        [
            pytest.param(
                "Source column type changed: 'total_cost' has values that no longer fit its stored type int64",
                True,
                id="column_type_changed",
            ),
            pytest.param("Decimal value is too large to store in a Decimal128", True, id="decimal_overflow"),
            pytest.param("Primary key required for incremental syncs", True, id="missing_primary_key"),
            pytest.param(
                f"{ADOPTION_ACCESS_ERROR} 'orders', because the access rules changed", True, id="adoption_refused"
            ),
            pytest.param(
                "XMinioStorageFull: storage backend has reached its minimum free drive threshold",
                False,
                id="our_storage_full",
            ),
            pytest.param("ExternalDataSchema matching query does not exist", False, id="schema_deleted"),
            pytest.param("ExternalDataJob matching query does not exist", False, id="job_deleted"),
            pytest.param("max retries exceeded: the connection is closed", False, id="transient_exhausted"),
        ],
    )
    @pytest.mark.asyncio
    async def test_only_customer_fixable_failures_disable_the_schema(self, reason, expect_disabled):
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(f"{self.MODULE}.BatchQueue.fail_run", new_callable=AsyncMock),
            patch(f"{self.MODULE}._update_job_status_to_failed"),
            patch(f"{self.MODULE}._auto_widen_reset_is_pending", return_value=False),
            patch(f"{self.MODULE}._disable_schema_after_permanent_failure") as mock_disable,
        ):
            await consumer._fail_run(batch, reason=reason, conn=consumer._poll_conn)

        assert mock_disable.called is expect_disabled

    @pytest.mark.asyncio
    async def test_a_widening_with_a_reset_already_stamped_keeps_its_schedule(self):
        # Disabling pauses the schema's schedule, and the stamped reset only runs on the next
        # scheduled sync — so disabling here strands the recovery the pipeline just promised.
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(f"{self.MODULE}.BatchQueue.fail_run", new_callable=AsyncMock),
            patch(f"{self.MODULE}._update_job_status_to_failed"),
            patch(f"{self.MODULE}._auto_widen_reset_is_pending", return_value=True),
            patch(f"{self.MODULE}._disable_schema_after_permanent_failure") as mock_disable,
        ):
            await consumer._fail_run(
                batch,
                reason="Source column type changed: 'total_cost' has values that no longer fit its stored type int64",
                conn=consumer._poll_conn,
            )

        assert mock_disable.called is False

    @pytest.mark.asyncio
    async def test_disable_failure_does_not_crash_the_consumer(self):
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(f"{self.MODULE}.BatchQueue.fail_run", new_callable=AsyncMock),
            patch(f"{self.MODULE}._update_job_status_to_failed"),
            patch(
                f"{self.MODULE}._disable_schema_after_permanent_failure",
                side_effect=Exception("the connection is closed"),
            ),
            patch(f"{self.MODULE}.capture_exception") as mock_capture,
        ):
            await consumer._fail_run(batch, reason="Source column type changed: 'x'", conn=consumer._poll_conn)

        mock_capture.assert_called_once()

    @pytest.mark.asyncio
    async def test_does_not_raise_when_job_status_update_fails(self):
        # A dropped app-DB connection while marking the job Failed must not propagate out of _fail_run.
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_fail_run,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
                side_effect=Exception("the connection is closed"),
            ),
        ):
            await consumer._fail_run(
                batch, reason="max retries exceeded: the connection is closed", conn=consumer._poll_conn
            )

        mock_fail_run.assert_called_once()  # queue batches still marked failed

    @pytest.mark.asyncio
    async def test_aborting_destinations_gets_a_parsed_export_signal(self):
        # `to_export_signal()` returns a dict. Handing that straight to the abort path made every
        # field access raise, so a destination that failed reported an AttributeError instead of
        # the real error, and its scratch tables were never dropped.
        consumer = _make_consumer()
        batch = _make_batch(destination_ids=["11111111-1111-1111-1111-111111111111"])
        seen: list[Any] = []

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery.abort_destinations",
                side_effect=lambda signal, failure_reason: seen.append((signal, failure_reason)),
            ),
        ):
            await consumer._fail_run(batch, reason="boom", conn=consumer._poll_conn)

        assert len(seen) == 1
        signal, failure_reason = seen[0]
        assert signal.destination_ids == ["11111111-1111-1111-1111-111111111111"]
        assert signal.team_id == 1
        # The abort path reads the reason to skip a destination that failed on its configuration.
        assert failure_reason == "boom"

    @pytest.mark.asyncio
    async def test_attempts_job_status_update_even_when_queue_update_fails(self):
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
                side_effect=Exception("the connection is closed"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
            ) as mock_status,
        ):
            await consumer._fail_run(batch, reason="boom", conn=consumer._poll_conn)

        mock_status.assert_called_once()

    @pytest.mark.parametrize(
        "error_message",
        [
            "server login has been failing, cached error: the database system is in recovery mode (server_login_retry)",
            # The app DB's own host briefly stopping resolving — not a customer source, so
            # this must not be treated like a permanently misconfigured host.
            "[Errno -2] Name or service not known",
        ],
        ids=["pooler_login_retry_cooldown", "app_db_host_dns_blip"],
    )
    @pytest.mark.asyncio
    async def test_does_not_report_app_db_not_ready_error(self, error_message):
        # Same self-healing app-DB refusal as TestReconcileFailedRuns, but hit while
        # fail_run marks the job Failed directly rather than via the reconcile sweep.
        consumer = _make_consumer()
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
                side_effect=DjangoOperationalError(error_message),
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._fail_run(batch, reason="boom", conn=consumer._poll_conn)

        mock_capture.assert_not_called()


_CONSUMER_MODULE = (
    "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer"
)


class TestUpdateJobStatusToFailed:
    def test_swallows_does_not_exist_when_job_deleted_mid_sync(self):
        # The job row can vanish (e.g. its source was removed) between the "not already
        # failed" check and the write below — this must be a no-op, not a second
        # DoesNotExist raised on top of the batch's original failure.
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.close_old_connections"
            ),
            patch(
                "products.warehouse_sources.backend.models.external_data_job.ExternalDataJob.objects.filter",
            ) as mock_filter,
            patch(
                "products.data_warehouse.backend.facade.api.update_external_job_status",
                side_effect=ExternalDataJob.DoesNotExist,
            ) as mock_update,
        ):
            mock_filter.return_value.first.return_value = None
            _update_job_status_to_failed(job_id="job-1", team_id=1, error="boom")

        mock_update.assert_called_once()

    @pytest.mark.parametrize(
        "snapshot,run_ended,cleared",
        [
            # A single-table run keeps its reserve until its next run, as it always has.
            ({}, True, False),
            ({"companion_of": "job-0"}, False, False),
            # The last job of a run that writes several tables clears the run's billing-limit reserve.
            ({"companion_of": "job-0"}, True, True),
        ],
        ids=["single_table_run", "schema_job_still_loading", "last_table_of_the_run"],
    )
    def test_the_last_failed_table_of_a_run_clears_its_billing_reserve(self, snapshot, run_ended, cleared):
        model = MagicMock(schema_snapshot=snapshot, schema_id="schema-1")
        with (
            patch(f"{_CONSUMER_MODULE}.close_old_connections"),
            patch(
                "products.warehouse_sources.backend.models.external_data_job.ExternalDataJob.objects.filter",
            ) as mock_filter,
            patch("products.data_warehouse.backend.facade.api.update_external_job_status", return_value=model),
            patch(f"{_CONSUMER_MODULE}.run_ended_on_every_table", return_value=run_ended),
            patch(f"{_CONSUMER_MODULE}.finish_row_tracking", new_callable=AsyncMock) as finish,
        ):
            mock_filter.return_value.first.return_value = None
            _update_job_status_to_failed(job_id="job-1", team_id=1, error="boom")

        assert [awaited.args for awaited in finish.await_args_list] == ([(1, "schema-1")] if cleared else [])


class TestShouldProcessBatch:
    @pytest.mark.parametrize("job_status", ["Failed", "BillingLimitReached"], ids=["failed", "billing_limited"])
    @pytest.mark.asyncio
    async def test_dead_job_fails_run_and_skips(self, job_status):
        # Cancel (or any failure) marks the job terminal while batches are still queued:
        # the loader must not load them, and must clear the run + release the pipeline lock.
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        batch = _make_batch(metadata={"workflow_run_id": "wf-run-1"})

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                return_value=(job_status, "connection lost"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_queue_fail,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ) as mock_release,
        ):
            result = await consumer._adapter.should_process_batch(conn, batch=batch)

        assert result is False
        mock_queue_fail.assert_awaited_once()
        assert mock_queue_fail.call_args.kwargs["run_uuid"] == batch.run_uuid
        mock_release.assert_called_once_with(team_id=batch.team_id, schema_id=batch.schema_id, token="wf-run-1")

    @pytest.mark.parametrize(
        "sync_type,job_status,latest_error,expect_drained",
        [
            # The case this exists for: extraction died, rows are already staged, and the next
            # run continues from a cursor that only promotes on a Completed job.
            ("incremental", "Failed", "connection lost", True),
            # A decision to stop this run. Finishing the load would override it.
            ("incremental", "Failed", SYNC_DISABLED_JOB_ERROR, False),
            ("incremental", "Failed", SCHEMA_DELETED_JOB_ERROR, False),
            # A permanent, unfixable failure already disabled the schema; loading more
            # writes into a destination the run has already given up on.
            ("incremental", "Failed", "delta-rs: is too large to store in a Decimal128", False),
            ("incremental", "Failed", "Primary key required for incremental syncs", False),
            ("incremental", "Failed", "SchemaColumnTypeChangedException: Source column type changed", False),
            # The schema or job row is gone — nothing left to load into.
            ("incremental", "Failed", "ExternalDataSchema matching query does not exist", False),
            ("incremental", "Failed", "ExternalDataJob matching query does not exist", False),
            # Loading more is the thing a billing limit exists to prevent.
            ("incremental", "BillingLimitReached", "over limit", False),
            ("incremental", "BillingLimitTooLow", "limit too low", False),
            # A full refresh replaces the table, so a partial snapshot is a torn table.
            ("full_refresh", "Failed", "connection lost", False),
            # An append has no primary key, so a re-extracted window duplicates rows.
            ("append", "Failed", "connection lost", False),
            # CDC resolves its position from consumed buffer files; that machinery owns it.
            ("cdc", "Failed", "connection lost", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_only_incremental_runs_drain_after_a_genuine_failure(
        self, sync_type, job_status, latest_error, expect_drained
    ):
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        batch = _make_batch(sync_type=sync_type, metadata={"workflow_run_id": "wf-run-1"})

        with (
            patch(
                f"{consumer_module.__name__}._get_job_status_and_error",
                return_value=(job_status, latest_error),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_queue_fail,
            patch(f"{consumer_module.__name__}._update_job_status_to_failed"),
            patch(f"{consumer_module.__name__}.release_v3_pipeline_lock"),
        ):
            result = await consumer._adapter.should_process_batch(conn, batch=batch)

        assert result is expect_drained
        assert mock_queue_fail.await_count == (0 if expect_drained else 1)

    @pytest.mark.asyncio
    async def test_drain_survives_a_cache_eviction_on_the_same_call(self):
        # The status map is pruned against the dead-verdict map. If this job's status were
        # recorded before that prune it would be dropped on the way through, and the batch
        # would be discarded rather than loaded - silently, and only once the cache is full.
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        # _adapter is typed as the protocol, and the cache is a Delta-adapter detail.
        adapter = cast(DeltaBatchConsumerAdapter, consumer._adapter)
        adapter._job_dead_cache = {f"filler-{i}": (False, 0.0) for i in range(JOB_STATUS_CACHE_MAX_ENTRIES)}
        batch = _make_batch(sync_type="incremental", metadata={"workflow_run_id": "wf-run-1"})

        with (
            patch(
                f"{consumer_module.__name__}._get_job_status_and_error",
                return_value=("Failed", "connection lost"),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_queue_fail,
            patch(f"{consumer_module.__name__}._update_job_status_to_failed"),
            patch(f"{consumer_module.__name__}.release_v3_pipeline_lock"),
        ):
            result = await adapter.should_process_batch(conn, batch=batch)

        assert result is True
        mock_queue_fail.assert_not_awaited()

    @pytest.mark.parametrize(
        "status_row",
        [
            ("Running", None),
            ("Completed", None),
            None,
            # A takeover-failed job stays loadable: the sentinel unseals Failed -> Completed
            # in update_external_job_status, so skipping its batches here would close that
            # deliberate in-flight recovery window.
            ("Failed", LOCK_TAKEOVER_LATEST_ERROR),
        ],
        ids=["running", "completed", "missing", "takeover_failed"],
    )
    @pytest.mark.asyncio
    async def test_loadable_job_is_processed(self, status_row):
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                return_value=status_row,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_queue_fail,
        ):
            result = await consumer._adapter.should_process_batch(conn, batch=batch)

        assert result is True
        mock_queue_fail.assert_not_called()

    @pytest.mark.asyncio
    async def test_status_check_db_error_fails_open(self):
        # An app-DB hiccup must not wedge the loader: process the batch as if the job were alive.
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                side_effect=Exception("db down"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_queue_fail,
        ):
            result = await consumer._adapter.should_process_batch(conn, batch=batch)

        assert result is True
        mock_queue_fail.assert_not_called()

    @pytest.mark.parametrize(
        "error_message",
        [
            "server login has been failing, cached error: the database system is in recovery mode (server_login_retry)",
            # The app DB's own host briefly stopping resolving (infra moving under a
            # long-lived worker) — not a customer source, so this must not be treated
            # like a permanently misconfigured host.
            "[Errno -2] Name or service not known",
        ],
        ids=["pooler_login_retry_cooldown", "app_db_host_dns_blip"],
    )
    @pytest.mark.asyncio
    async def test_status_check_does_not_report_app_db_not_ready_error(self, error_message):
        # Same fail-open behavior as above, but for self-healing app-DB refusals: these
        # must still fail open without paging error tracking, since the app DB accepts
        # connections again within seconds.
        consumer = _make_consumer()
        conn = consumer._poll_conn
        assert conn is not None
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                side_effect=DjangoOperationalError(error_message),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            result = await consumer._adapter.should_process_batch(conn, batch=batch)

        assert result is True
        mock_capture.assert_not_called()


class TestDeadJobSkip:
    @pytest.mark.asyncio
    async def test_dead_job_claim_writes_no_status_and_halts_group(self):
        # Regression: the engine wrote 'executing' + 'succeeded' after a dead-job skip,
        # superseding fail_run's 'failed' rows — un-failing a cancelled run.
        consumer = _make_consumer()
        process_mock = AsyncMock()
        consumer._process_batch = process_mock
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                return_value=("Failed", "connection lost"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
            ) as mock_fail_run,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._update_job_status_to_failed",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), [batch])

        mock_fail_run.assert_awaited_once()
        process_mock.assert_not_awaited()  # no delta write for a dead job
        mock_status.assert_not_called()  # never 'executing', never 'succeeded'
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_refused_status_write_abandons_batch_instead_of_reporting_success(self):
        # A fail_run landing mid-apply must surface as an abandoned batch,
        # never as succeeded.
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()
        batch = _make_batch()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer._get_job_status_and_error",
                return_value=("Running", None),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
                side_effect=[True, False],  # executing lands, succeeded is refused
            ),
            pytest.raises(OwnershipLostError),
        ):
            await consumer._process_single(batch)


class TestReconcileFailedRuns:
    @pytest.fixture(autouse=True)
    def _hold_sweep_slot(self):
        """Grant the fleet-wide sweep slot by default — these tests exercise the sweep body, not the slot."""
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.try_acquire_reconcile_sweep_slot",
                new_callable=AsyncMock,
                return_value=True,
            ),
            # The aged-out pass has its own tests against a real queue in test_jobs_db.py.
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_aged_out_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
        ):
            yield

    @pytest.mark.asyncio
    async def test_slot_held_elsewhere_skips_sweep_but_still_probes_freshness(self):
        # The sweep slot must never silence the freshness gauge: the gauges have
        # their own slot, and only the sweep slot winner runs the sweep body.
        consumer = _make_consumer()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.try_acquire_reconcile_sweep_slot",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(42.0),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(7),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
            ) as mock_failed_runs,
        ):
            await consumer._reconcile_failed_runs()

        assert OLDEST_UNCLAIMED_BATCH_SECONDS._value.get() == 42.0
        mock_failed_runs.assert_not_called()

    @pytest.mark.asyncio
    async def test_reconcile_reports_queue_freshness_gauge(self):
        # The gauge feeds the loader's data-freshness alert; if a reconcile
        # refactor drops the probe, the alert goes silently blind.
        consumer = _make_consumer()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(1234.5, serialized_age_seconds=5678.0, blocked_batches=7, backlogged_groups=3),
            ) as mock_probe,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(
                    321,
                    claimable_groups=12,
                    top_groups_claimable_share=0.75,
                    slot_waiting_batches=20,
                    serialized_batches=300,
                ),
            ) as mock_depth,
        ):
            await consumer._reconcile_failed_runs()
        assert OLDEST_UNCLAIMED_BATCH_SECONDS._value.get() == 1234.5
        assert OLDEST_SERIALIZED_BATCH_SECONDS._value.get() == 5678.0
        assert CLAIMABLE_BATCHES._value.get() == 321
        assert BLOCKED_BATCHES._value.get() == 7
        assert BACKLOGGED_GROUPS._value.get() == 3
        assert CLAIMABLE_GROUPS._value.get() == 12
        assert TOP_GROUPS_CLAIMABLE_SHARE._value.get() == 0.75
        assert SLOT_WAITING_BATCHES._value.get() == 20
        assert SERIALIZED_BATCHES._value.get() == 300

        mock_probe.return_value = _freshness(None)  # empty queue -> gauge resets to 0
        mock_depth.return_value = _depth(0)
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
            new_callable=AsyncMock,
            return_value=[],
        ):
            with (
                patch(
                    "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                    mock_probe,
                ),
                patch(
                    "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_depth",
                    mock_depth,
                ),
            ):
                await consumer._reconcile_failed_runs()
        assert OLDEST_UNCLAIMED_BATCH_SECONDS._value.get() == 0.0
        assert OLDEST_SERIALIZED_BATCH_SECONDS._value.get() == 0.0
        assert CLAIMABLE_BATCHES._value.get() == 0
        assert CLAIMABLE_GROUPS._value.get() == 0
        assert TOP_GROUPS_CLAIMABLE_SHARE._value.get() == 0.0
        assert SLOT_WAITING_BATCHES._value.get() == 0
        assert SERIALIZED_BATCHES._value.get() == 0

    @pytest.mark.asyncio
    async def test_orphan_drain_retires_leftovers_the_newest_first_pass_never_reached(self):
        # get_failed_runs is ORDER BY failed_at DESC LIMIT n inside a 24h lookback, so a run
        # whose failure ages out keeps its non-terminal batches until the retention prune.
        consumer = _make_consumer()
        drained_before = ORPHANED_BATCHES_DRAINED_TOTAL._value.get()

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.try_acquire_reconcile_sweep_slot",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                return_value=[_make_orphaned_run_ref(non_terminal_batches=4)],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.fail_run",
                new_callable=AsyncMock,
                return_value=4,
            ) as mock_fail_run,
        ):
            await consumer._reconcile_failed_runs()

        mock_fail_run.assert_awaited_once()
        assert ORPHANED_BATCHES_DRAINED_TOTAL._value.get() == drained_before + 4

    @pytest.mark.asyncio
    async def test_orphan_drain_failure_does_not_starve_later_runs(self):
        adapter = DeltaBatchConsumerAdapter()
        conn = _make_healthy_conn()
        refs = [_make_orphaned_run_ref(run_uuid="run-1"), _make_orphaned_run_ref(run_uuid="run-2")]
        drained_before = ORPHANED_BATCHES_DRAINED_TOTAL._value.get()

        with (
            patch.object(
                consumer_module.BatchQueue, "get_runs_with_orphaned_batches", new_callable=AsyncMock, return_value=refs
            ),
            patch.object(
                consumer_module.BatchQueue,
                "fail_run",
                new_callable=AsyncMock,
                side_effect=[RuntimeError("bad run"), 2],
            ) as mock_fail_run,
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await adapter._drain_orphaned_batches(conn, limit=2)

        assert [call.kwargs["run_uuid"] for call in mock_fail_run.await_args_list] == ["run-1", "run-2"]
        mock_capture.assert_called_once()
        assert ORPHANED_BATCHES_DRAINED_TOTAL._value.get() == drained_before + 2

    @pytest.mark.asyncio
    async def test_orphan_drain_failure_does_not_stop_the_stranded_sweep(self):
        # Each pass is isolated: the drain is best-effort cleanup, the sweeps are not.
        consumer = _make_consumer()

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.try_acquire_reconcile_sweep_slot",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                side_effect=RuntimeError("queue DB blew up"),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_stranded,
        ):
            await consumer._reconcile_failed_runs()

        mock_stranded.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_only_the_gauge_slot_holder_samples_and_a_former_holder_stops_exporting(self):
        # Every pod used to run both probes on every reconcile. A pod that loses the slot
        # must not keep exporting its old sample: max() across the fleet would pin it.
        consumer = _make_consumer()
        with (
            patch.object(
                consumer_module.BatchQueue,
                "try_acquire_queue_gauges_slot",
                new_callable=AsyncMock,
                side_effect=[True, False],
            ),
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(42.0, blocked_batches=1, backlogged_groups=2),
            ) as mock_freshness,
            patch.object(
                consumer_module.BatchQueue, "get_queue_depth", new_callable=AsyncMock, return_value=_depth(7)
            ) as mock_depth,
            patch.object(consumer_module.BatchQueue, "get_failed_runs", new_callable=AsyncMock, return_value=[]),
        ):
            await consumer._reconcile_failed_runs()
            assert OLDEST_UNCLAIMED_BATCH_SECONDS._value.get() == 42.0
            assert CLAIMABLE_BATCHES._value.get() == 7

            await consumer._reconcile_failed_runs()

        assert mock_freshness.await_count == 1
        assert mock_depth.await_count == 1
        assert all(math.isnan(gauge._value.get()) for gauge in QUEUE_SAMPLE_GAUGES)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "timed_out_probe,expected_age,expected_blocked,expected_claimable,depth_awaited",
        [
            # The age saturates, so a queue DB too slow to measure reads as stale.
            ("get_queue_freshness", FRESHNESS_WINDOW_SECONDS, math.nan, math.nan, False),
            ("get_queue_depth", 42.0, 1.0, math.nan, True),
        ],
    )
    async def test_statement_timeout_skips_the_sample_and_the_sweep_still_runs(
        self, timed_out_probe, expected_age, expected_blocked, expected_claimable, depth_awaited
    ):
        consumer = _make_consumer()
        canceled = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        freshness = _freshness(42.0, blocked_batches=1)
        with (
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_freshness",
                new_callable=AsyncMock,
                side_effect=canceled if timed_out_probe == "get_queue_freshness" else None,
                return_value=freshness,
            ),
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_depth",
                new_callable=AsyncMock,
                side_effect=canceled if timed_out_probe == "get_queue_depth" else None,
                return_value=_depth(7),
            ) as mock_depth,
            patch.object(
                consumer_module.BatchQueue, "get_failed_runs", new_callable=AsyncMock, return_value=[]
            ) as mock_failed_runs,
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._reconcile_failed_runs()

        assert not any(isinstance(call.args[0], psycopg.errors.QueryCanceled) for call in mock_capture.call_args_list)

        def _same(actual: float, expected: float) -> bool:
            return math.isnan(actual) if math.isnan(expected) else actual == expected

        assert _same(OLDEST_UNCLAIMED_BATCH_SECONDS._value.get(), expected_age)
        assert _same(BLOCKED_BATCHES._value.get(), expected_blocked)
        assert _same(CLAIMABLE_BATCHES._value.get(), expected_claimable)
        assert mock_depth.await_count == int(depth_awaited)
        mock_failed_runs.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "second_round_failure",
        ["depth_count_timeout", "depth_breakdown_timeout", "freshness_timeout"],
    )
    async def test_depth_gauges_keep_the_last_good_sample_when_a_probe_times_out(self, second_round_failure):
        consumer = _make_consumer()
        canceled = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        good = _depth(
            12_000,
            claimable_groups=9,
            top_groups_claimable_share=0.5,
            slot_waiting_batches=10_000,
            serialized_batches=2_000,
        )
        no_breakdown = QueueDepth(
            claimable_batches=13_000,
            claimable_groups=None,
            top_groups_claimable_share=None,
            slot_waiting_batches=None,
            serialized_batches=None,
        )
        with (
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_freshness",
                new_callable=AsyncMock,
                side_effect=[
                    _freshness(42.0),
                    canceled if second_round_failure == "freshness_timeout" else _freshness(43.0),
                ],
            ),
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_depth",
                new_callable=AsyncMock,
                side_effect=[
                    good,
                    canceled if second_round_failure == "depth_count_timeout" else no_breakdown,
                ],
            ),
            patch.object(consumer_module.BatchQueue, "get_failed_runs", new_callable=AsyncMock, return_value=[]),
        ):
            await consumer._reconcile_failed_runs()
            assert DEPTH_SAMPLE_AGE_SECONDS._value.get() < 1
            timeouts_before = DEPTH_PROBE_TIMEOUTS_TOTAL.labels(stage="count")._value.get()
            await consumer._reconcile_failed_runs()

        expected_batches = 13_000 if second_round_failure == "depth_breakdown_timeout" else 12_000
        assert CLAIMABLE_BATCHES._value.get() == expected_batches
        assert CLAIMABLE_GROUPS._value.get() == 9
        assert SLOT_WAITING_BATCHES._value.get() == 10_000
        assert SERIALIZED_BATCHES._value.get() == 2_000
        assert TOP_GROUPS_CLAIMABLE_SHARE._value.get() == 0.5
        assert DEPTH_SAMPLE_AGE_SECONDS._value.get() >= 0
        counted = DEPTH_PROBE_TIMEOUTS_TOTAL.labels(stage="count")._value.get() - timeouts_before
        assert counted == (1 if second_round_failure == "depth_count_timeout" else 0)

    @pytest.mark.asyncio
    async def test_a_pod_that_lost_the_gauge_slot_never_exports_a_depth_sample_or_zero(self):
        consumer = _make_consumer()
        canceled = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        with (
            patch.object(
                consumer_module.BatchQueue,
                "try_acquire_queue_gauges_slot",
                new_callable=AsyncMock,
                side_effect=[True, False, True],
            ),
            patch.object(
                consumer_module.BatchQueue, "get_queue_freshness", new_callable=AsyncMock, return_value=_freshness(1.0)
            ),
            patch.object(
                consumer_module.BatchQueue,
                "get_queue_depth",
                new_callable=AsyncMock,
                side_effect=[_depth(12_000, claimable_groups=3), canceled],
            ),
            patch.object(consumer_module.BatchQueue, "get_failed_runs", new_callable=AsyncMock, return_value=[]),
        ):
            await consumer._reconcile_failed_runs()
            await consumer._reconcile_failed_runs()
            assert all(math.isnan(gauge._value.get()) for gauge in QUEUE_SAMPLE_GAUGES)
            await consumer._reconcile_failed_runs()

        # Re-acquired after a gap: the old sample is gone, so a timeout leaves NaN rather than a stale value.
        assert math.isnan(CLAIMABLE_BATCHES._value.get())
        assert math.isnan(DEPTH_SAMPLE_AGE_SECONDS._value.get())

    @pytest.mark.asyncio
    async def test_hung_freshness_probe_saturates_gauge_and_reconcile_still_runs(self):
        # A queue DB too degraded to measure freshness must read as stale, not
        # pin the last good value — and the probe must not eat the sweep's budget.
        consumer = _make_consumer()

        async def hung_probe(*args: Any, **kwargs: Any) -> QueueFreshness:
            await asyncio.sleep(3600)
            return _freshness(0.0)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.FRESHNESS_PROBE_TIMEOUT_SECONDS",
                0.05,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                side_effect=hung_probe,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_failed_runs,
        ):
            await asyncio.wait_for(consumer._reconcile_failed_runs(), timeout=2.0)

        assert OLDEST_UNCLAIMED_BATCH_SECONDS._value.get() == FRESHNESS_WINDOW_SECONDS
        mock_failed_runs.assert_called_once()

    @pytest.mark.asyncio
    async def test_marks_non_terminal_run_failed(self):
        consumer = _make_consumer()
        ref = _make_failed_run_ref()

        reconciled_before = RUNS_RECONCILED_TOTAL._value.get()
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                return_value=True,
            ) as mock_mark,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ) as mock_release,
        ):
            await consumer._reconcile_failed_runs()

        mock_mark.assert_called_once_with(job_id=ref.job_id, team_id=ref.team_id, error=ref.reason)
        mock_release.assert_called_once_with(team_id=ref.team_id, schema_id=ref.schema_id, token=ref.workflow_run_id)
        assert RUNS_RECONCILED_TOTAL._value.get() == reconciled_before + 1

    @pytest.mark.asyncio
    async def test_sweeps_stragglers_even_for_already_terminal_run(self):
        # A batch enqueued into a run after fail_run swept it stays 'pending' forever
        # (unclaimable, but it pins the freshness gauge and holds the CDC backpressure
        # guard down) unless the reconcile sweep re-fails the run — seen in production.
        # The sweep must run before the already-terminal gate, not behind it.
        consumer = _make_consumer()
        ref = _make_failed_run_ref()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
                return_value=1,
            ) as mock_fail_run,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                return_value=False,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ),
        ):
            await consumer._reconcile_failed_runs()

        mock_fail_run.assert_called_once()
        assert mock_fail_run.call_args.kwargs["run_uuid"] == ref.run_uuid
        assert mock_fail_run.call_args.kwargs["team_id"] == ref.team_id
        assert mock_fail_run.call_args.kwargs["schema_id"] == ref.schema_id

    @pytest.mark.parametrize(
        "mark_outcome",
        [False, Exception("db down")],
        ids=["already_terminal", "status_update_raises"],
    )
    @pytest.mark.asyncio
    async def test_releases_lock_even_when_job_not_reconciled(self, mark_outcome):
        # The sweep is the retry for a fail_run whose own lock release failed silently,
        # so the release must be attempted regardless of the reconcile outcome.
        consumer = _make_consumer()
        ref = _make_failed_run_ref()

        reconciled_before = RUNS_RECONCILED_TOTAL._value.get()
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                side_effect=[mark_outcome],
            ) as mock_mark,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ) as mock_release,
        ):
            await consumer._reconcile_failed_runs()

        mock_mark.assert_called_once()
        mock_release.assert_called_once_with(team_id=ref.team_id, schema_id=ref.schema_id, token=ref.workflow_run_id)
        assert RUNS_RECONCILED_TOTAL._value.get() == reconciled_before  # nothing reconciled

    @pytest.mark.asyncio
    async def test_no_release_attempt_without_workflow_run_id(self):
        consumer = _make_consumer()
        ref = _make_failed_run_ref(workflow_run_id=None)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                return_value=True,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ) as mock_release,
        ):
            await consumer._reconcile_failed_runs()

        mock_release.assert_not_called()  # no token means nothing to release

    @pytest.mark.asyncio
    async def test_continues_after_error_on_one_ref(self):
        consumer = _make_consumer()
        ref_a = _make_failed_run_ref(run_uuid="run-a", job_id="job-a")
        ref_b = _make_failed_run_ref(run_uuid="run-b", job_id="job-b")

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref_a, ref_b],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                side_effect=[Exception("db down"), True],
            ) as mock_mark,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ),
        ):
            await consumer._reconcile_failed_runs()

        assert mock_mark.call_count == 2  # error on the first ref does not abort the sweep

    @pytest.mark.parametrize(
        "error_message",
        [
            "server login has been failing, cached error: the database system is in recovery mode (server_login_retry)",
            # The app DB's own host briefly stopping resolving — not a customer source, so
            # this must not be treated like a permanently misconfigured host.
            "[Errno -2] Name or service not known",
        ],
        ids=["pooler_login_retry_cooldown", "app_db_host_dns_blip"],
    )
    @pytest.mark.asyncio
    async def test_does_not_report_app_db_not_ready_error(self, error_message):
        # Reproduces the reported issue: the app DB (read via the Django ORM, not the queue
        # DB) briefly refuses connections during a failover while the reconcile sweep is
        # marking a job Failed. This self-heals within seconds and the sweep already retries
        # every interval, so it must not be sent to error tracking.
        consumer = _make_consumer()
        ref = _make_failed_run_ref()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                side_effect=DjangoOperationalError(error_message),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._reconcile_failed_runs()

        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "error_message",
        [
            "server login has been failing, cached error: the database system is in recovery mode (server_login_retry)",
            # The app DB's own host briefly stopping resolving — not a customer source, so
            # this must not be treated like a permanently misconfigured host.
            "[Errno -2] Name or service not known",
        ],
        ids=["pooler_login_retry_cooldown", "app_db_host_dns_blip"],
    )
    @pytest.mark.asyncio
    async def test_stranded_run_sweep_does_not_report_app_db_not_ready_error(self, error_message):
        # Same self-healing app-DB refusal, but hit by the stranded-run sweep the reconcile
        # sweep runs after the main failed-runs pass, on the same mark_job_failed_if_not_terminal seam.
        consumer = _make_consumer()
        ref = StrandedRunRef(
            run_uuid="run-1",
            job_id="job-1",
            team_id=1,
            schema_id="schema-1",
            workflow_run_id="wf-1",
            non_terminal_batches=2,
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.fail_run",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.mark_job_failed_if_not_terminal",
                side_effect=DjangoOperationalError(error_message),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.release_v3_pipeline_lock",
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._reconcile_failed_runs()

        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "error,conn_closed,expect_capture",
        [
            (psycopg.OperationalError("the connection is closed"), True, False),
            (
                psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"),
                False,
                False,
            ),
            (psycopg.errors.ProtocolViolation("query_wait_timeout"), False, False),
            (psycopg.OperationalError("relation permission denied"), False, True),
        ],
        ids=[
            "closed_conn_suppresses_capture",
            "dropped_conn_suppresses_capture",
            "pooler_wait_timeout_suppresses_capture",
            "real_failure_still_captured",
        ],
    )
    @pytest.mark.asyncio
    async def test_stranded_sweep_connection_drop_not_captured(self, error, conn_closed, expect_capture):
        # A queue-db connection dying under the sweep is a transient drop, because the
        # engine reconnects on the next cycle. The drop is recognized from the error itself, so a
        # pooler that cut the query loose without closing our connection counts too. Only a
        # real unexpected error should reach error tracking.
        consumer = _make_consumer()
        # consumer._recovery_conn starts healthy so _ensure_recovery_conn returns it
        # without reconnecting. The side-effect below simulates the connection closing
        # mid-sweep (as it does in practice when a network blip hits an active query).

        async def raise_with_maybe_closed_conn(*args: object, **kwargs: object) -> None:
            if conn_closed:
                cast(Any, consumer._recovery_conn).closed = True
            raise error

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                side_effect=raise_with_maybe_closed_conn,
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._reconcile_failed_runs()

        assert mock_capture.called is expect_capture

    @pytest.mark.parametrize(
        "error,conn_closed,expect_capture",
        [
            (psycopg.OperationalError("the connection is closed"), True, False),
            (
                psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"),
                False,
                False,
            ),
            (psycopg.errors.ProtocolViolation("query_wait_timeout"), False, False),
            (psycopg.OperationalError("relation permission denied"), False, True),
        ],
        ids=[
            "closed_conn_suppresses_capture",
            "dropped_conn_suppresses_capture",
            "pooler_wait_timeout_suppresses_capture",
            "real_failure_still_captured",
        ],
    )
    @pytest.mark.asyncio
    async def test_straggler_sweep_connection_drop_not_captured(self, error, conn_closed, expect_capture):
        # Reproduces the reported issue: BatchQueue.fail_run for a straggler batch raised
        # an OperationalError because the queue-db connection died mid-query. That's the
        # same transient drop already handled for the stranded-run sweep above; the
        # straggler sweep must treat it the same way instead of always capturing it.
        consumer = _make_consumer()
        ref = _make_failed_run_ref()

        async def raise_with_maybe_closed_conn(*args: object, **kwargs: object) -> None:
            if conn_closed:
                cast(Any, consumer._recovery_conn).closed = True
            raise error

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_freshness",
                new_callable=AsyncMock,
                return_value=_freshness(0.0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_queue_depth",
                new_callable=AsyncMock,
                return_value=_depth(0),
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_failed_runs",
                new_callable=AsyncMock,
                return_value=[ref],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.fail_run",
                new_callable=AsyncMock,
                side_effect=raise_with_maybe_closed_conn,
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_runs_with_orphaned_batches",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_stale_stranded_runs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                f"{consumer_module.__name__}.mark_job_failed_if_not_terminal",
                return_value=False,
            ),
            patch(
                f"{consumer_module.__name__}.release_v3_pipeline_lock",
            ),
            patch(f"{consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._reconcile_failed_runs()

        assert mock_capture.called is expect_capture


class TestConnectionRecovery:
    @pytest.mark.parametrize(
        "closed, broken, expect_reconnect",
        [
            (False, False, False),
            (True, False, True),
            (False, True, True),
        ],
        ids=["healthy", "closed", "broken"],
    )
    @pytest.mark.asyncio
    async def test_ensure_poll_conn_reconnects_only_when_dead(self, closed, broken, expect_reconnect):
        consumer = _make_consumer()
        original = _make_healthy_conn(closed=closed, broken=broken)
        consumer._poll_conn = original
        fresh = _make_healthy_conn()

        with patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh) as mock_connect:
            conn = await consumer._ensure_poll_conn()

        if expect_reconnect:
            mock_connect.assert_awaited_once()
            assert conn is fresh
        else:
            mock_connect.assert_not_awaited()
            assert conn is original

    @pytest.mark.asyncio
    async def test_concurrent_ensure_poll_conn_dials_only_once(self):
        consumer = _make_consumer()
        consumer._poll_conn = _make_healthy_conn(closed=True)
        fresh = _make_healthy_conn()

        async def slow_connect(**kwargs: Any) -> AsyncMock:
            await asyncio.sleep(0)  # yield so the other coroutines reach the check while we're "dialing"
            return fresh

        with patch.object(consumer, "_connect", side_effect=slow_connect) as mock_connect:
            conns = await asyncio.gather(*[consumer._ensure_poll_conn() for _ in range(5)])

        assert mock_connect.call_count == 1
        assert all(conn is fresh for conn in conns)

    @pytest.mark.asyncio
    async def test_ensure_recovery_conn_reconnects_when_dead(self):
        consumer = _make_consumer()
        consumer._recovery_conn = _make_healthy_conn(closed=True)
        fresh = _make_healthy_conn()

        with patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh) as mock_connect:
            conn = await consumer._ensure_recovery_conn()

        mock_connect.assert_awaited_once()
        assert conn is fresh

    @pytest.mark.asyncio
    async def test_process_group_does_not_raise_when_unlock_fails(self):
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
                side_effect=Exception("the connection is closed"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), [_make_batch()])

    @pytest.mark.asyncio
    async def test_process_group_does_not_raise_when_process_single_raises(self):
        consumer = _make_consumer()

        with (
            patch.object(
                consumer,
                "_process_single",
                new_callable=AsyncMock,
                side_effect=psycopg.OperationalError("the connection is closed"),
            ) as mock_single,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), [_make_batch(), _make_batch(batch_index=1)])

        mock_single.assert_awaited_once()  # group halts after the failed batch
        mock_unlock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recovery_sweep_uses_reconnected_conn(self):
        consumer = _make_consumer()
        consumer._recovery_conn = _make_healthy_conn(closed=True)
        fresh = _make_healthy_conn()

        with (
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.get_stale_executing",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_get_stale,
        ):
            await consumer._recovery_sweep()

        mock_get_stale.assert_awaited_once()
        assert mock_get_stale.call_args[0][0] is fresh


class TestQueueDbRetry:
    @pytest.mark.parametrize(
        "error,transient,retryable",
        [
            (psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"), True, True),
            (psycopg.OperationalError("the connection is closed"), True, True),
            (psycopg.errors.ConnectionTimeout("connection timeout expired"), True, True),
            (psycopg.errors.AdminShutdown("terminating connection due to administrator command"), True, True),
            (psycopg.errors.ProtocolViolation("query_wait_timeout"), True, True),
            (
                psycopg.errors.ProtocolViolation(
                    "server login has been failing, cached error: connect failed (server_login_retry)"
                ),
                True,
                True,
            ),
            (psycopg.errors.ReadOnlySqlTransaction("cannot execute UPDATE in a read-only transaction"), True, True),
            (psycopg.errors.DeadlockDetected("deadlock detected"), False, True),
            # Same SQLSTATE class 25 as read-only, but a transaction-handling bug, not a failover.
            (psycopg.errors.InFailedSqlTransaction("current transaction is aborted"), False, False),
            (psycopg.errors.ProtocolViolation("invalid message length"), False, False),
            (psycopg.OperationalError("relation permission denied"), False, False),
            (psycopg.errors.UndefinedColumn("column does not exist"), False, False),
        ],
    )
    def test_classifies_queue_db_errors(self, error, transient, retryable) -> None:
        assert _is_transient_queue_db_error(error) is transient
        assert _is_retryable_queue_db_error(error) is retryable

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly"),
            psycopg.errors.ConnectionTimeout("connection timeout expired"),
            psycopg.errors.ProtocolViolation("query_wait_timeout"),
            psycopg.errors.ReadOnlySqlTransaction("cannot execute SELECT in a read-only transaction"),
        ],
        ids=["dropped_connection", "connect_timeout", "pooler_wait_timeout", "read_only_after_failover"],
    )
    @pytest.mark.asyncio
    async def test_transient_failure_redials_and_succeeds(self, error) -> None:
        consumer = _make_consumer()
        dead = consumer._recovery_conn
        fresh = _make_healthy_conn()
        seen: list[Any] = []

        async def fail_once(conn: Any) -> str:
            seen.append(conn)
            if len(seen) == 1:
                raise error
            return "swept"

        with (
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            assert await consumer._with_queue_conn("_recovery_conn", "sweep", fail_once) == "swept"

        assert seen == [dead, fresh]
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_deadlock_retries_on_the_same_connection(self) -> None:
        # Postgres rolled the statement back but left the session usable, so redialing
        # would throw away a healthy connection for nothing.
        consumer = _make_consumer()
        original = consumer._poll_conn
        seen: list[Any] = []

        async def fail_once(conn: Any) -> str:
            seen.append(conn)
            if len(seen) == 1:
                raise psycopg.errors.DeadlockDetected("deadlock detected")
            return "claimed"

        with patch.object(consumer, "_connect", new_callable=AsyncMock) as mock_connect:
            assert await consumer._with_queue_conn("_poll_conn", "fetch_and_lock", fail_once) == "claimed"

        assert seen == [original, original]
        mock_connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deadlock_outliving_the_budget_still_raises(self) -> None:
        # The budget must not hide a lock-ordering bug: a deadlock on every attempt has to
        # escape so the caller reports it.
        consumer = _make_consumer()
        attempts = 0

        async def always_deadlock(conn: Any) -> None:
            nonlocal attempts
            attempts += 1
            raise psycopg.errors.DeadlockDetected("deadlock detected")

        with (
            patch(f"{batch_consumer_module.__name__}._queue_retry_delay", return_value=0),
            pytest.raises(psycopg.errors.DeadlockDetected),
        ):
            await consumer._with_queue_conn("_poll_conn", "fetch_and_lock", always_deadlock)

        assert attempts == QUEUE_RETRY_MAX_ATTEMPTS

    @pytest.mark.asyncio
    async def test_non_retryable_error_is_not_retried(self) -> None:
        consumer = _make_consumer()
        attempts = 0

        async def always_fail(conn: Any) -> None:
            nonlocal attempts
            attempts += 1
            raise psycopg.errors.UndefinedColumn("column b.destination_ids does not exist")

        with pytest.raises(psycopg.errors.UndefinedColumn):
            await consumer._with_queue_conn("_recovery_conn", "sweep", always_fail)

        assert attempts == 1

    @pytest.mark.asyncio
    async def test_should_abort_stops_retrying_a_retryable_error(self) -> None:
        # A caller's own asyncio.timeout cancels its task exactly once, and psycopg can
        # turn that cancellation into a plain retryable-looking OperationalError. Without
        # should_abort the retry loop would redial and re-run with no further cancellation
        # coming, burning attempts and backoff past a deadline that already expired.
        consumer = _make_consumer()
        attempts = 0

        async def always_transient(conn: Any) -> None:
            nonlocal attempts
            attempts += 1
            raise psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly")

        with (
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            pytest.raises(psycopg.OperationalError),
        ):
            await consumer._with_queue_conn("_poll_conn", "fetch_and_lock", always_transient, should_abort=lambda: True)

        # Raises on the very first attempt instead of exhausting QUEUE_RETRY_MAX_ATTEMPTS.
        assert attempts == 1

    @pytest.mark.asyncio
    async def test_connect_retries_a_transient_refusal(self) -> None:
        consumer = _make_consumer()
        fresh = _make_healthy_conn()
        attempts = 0

        async def flaky_dial(**kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise psycopg.errors.ConnectionTimeout("connection timeout expired")
            return fresh

        with patch.object(consumer, "_connect_once", side_effect=flaky_dial):
            assert await consumer._connect() is fresh

        assert attempts == 2

    @pytest.mark.asyncio
    async def test_connect_does_not_retry_a_real_failure(self) -> None:
        consumer = _make_consumer()
        attempts = 0

        async def always_fail(**kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise psycopg.OperationalError("password authentication failed")

        with patch.object(consumer, "_connect_once", side_effect=always_fail), pytest.raises(psycopg.OperationalError):
            await consumer._connect()

        assert attempts == 1

    @pytest.mark.asyncio
    async def test_recovery_sweep_survives_a_dropped_connection(self) -> None:
        # Reproduces the reported issue end to end: get_stale_executing lost its connection
        # mid-query. Before the retry the whole sweep was skipped and the drop was reported;
        # now the sweep redials and completes.
        consumer = _make_consumer()
        calls = 0

        async def fail_once(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise psycopg.OperationalError("consuming input failed: server closed the connection unexpectedly")
            return []

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_stale_executing",
                side_effect=fail_once,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._recovery_sweep()

        assert calls == 2
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_retries_a_claim_deadlock(self) -> None:
        # The claim upsert is the deadlock-prone statement; one rollback must not cost the
        # pod a whole poll cycle.
        consumer = _make_consumer()
        calls = 0

        async def fail_once(*args: Any, **kwargs: Any) -> list[PendingBatch]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise psycopg.errors.DeadlockDetected("deadlock detected")
            return []

        with (
            patch(
                f"{consumer_module.__name__}.BatchQueue.get_unprocessed_and_lock",
                side_effect=fail_once,
            ),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            batches = await consumer._with_queue_conn(
                "_poll_conn",
                "fetch_and_lock",
                lambda conn: consumer._fetch_batches(conn, available=1),
            )

        assert batches == []
        assert calls == 2
        mock_capture.assert_not_called()


class TestPerGroupConnectionIsolation:
    @pytest.mark.asyncio
    async def test_each_group_gets_distinct_connection(self):
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()
        conns_seen: list[Any] = []

        group_conn_a = _make_healthy_conn()
        group_conn_b = _make_healthy_conn()
        connect_returns = iter([group_conn_a, group_conn_b])

        async def mock_connect():
            return next(connect_returns)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", side_effect=mock_connect),
        ):
            batch_a = _make_batch(team_id=1, schema_id="a")
            batch_b = _make_batch(team_id=1, schema_id="b")

            original_process_single = consumer._process_single

            async def track_conn(batch, lock_conn=None):
                conns_seen.append(lock_conn)
                return await original_process_single(batch, lock_conn=lock_conn)

            consumer._process_single = track_conn  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

            await consumer._process_group((1, "a"), [batch_a])
            await consumer._process_group((1, "b"), [batch_b])

        assert conns_seen[0] is group_conn_a
        assert conns_seen[1] is group_conn_b
        assert conns_seen[0] is not conns_seen[1]

    @pytest.mark.asyncio
    async def test_group_connection_not_shared_with_poll(self):
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()
        group_conn = _make_healthy_conn()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=group_conn),
        ):
            conn_used = None
            original = consumer._process_single

            async def capture_conn(batch, lock_conn=None):
                nonlocal conn_used
                conn_used = lock_conn
                return await original(batch, lock_conn=lock_conn)

            consumer._process_single = capture_conn  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
            await consumer._process_group((1, "schema-1"), [_make_batch()])

        assert conn_used is group_conn
        assert conn_used is not consumer._poll_conn

    @pytest.mark.asyncio
    async def test_group_connection_closed_after_processing(self):
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()
        group_conn = _make_healthy_conn()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=group_conn),
        ):
            await consumer._process_group((1, "schema-1"), [_make_batch()])

        group_conn.close.assert_awaited_once()


class TestUnlockGroup:
    @pytest.mark.asyncio
    async def test_retries_on_fresh_connection_when_group_conn_is_poisoned(self):
        # A heartbeat query cancelled mid-flight can leave the per-group psycopg
        # connection unable to accept another command ("another command is already
        # in progress"). This must retry on a fresh connection instead of just
        # capturing the error and leaving the group's lease dangling until its TTL
        # expires.
        consumer = _make_consumer()
        poisoned_conn = _make_healthy_conn()
        fresh_conn = _make_healthy_conn()
        batches = [_make_batch()]

        mock_unlock = AsyncMock(side_effect=[psycopg.OperationalError("another command is already in progress"), None])

        with (
            patch.object(consumer._adapter, "unlock", mock_unlock),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh_conn) as mock_connect,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._unlock_group(poisoned_conn, batches, team_id=1, schema_id="schema-1")

        mock_connect.assert_awaited_once()
        assert [call.args[0] for call in mock_unlock.await_args_list] == [poisoned_conn, fresh_conn]
        fresh_conn.close.assert_awaited_once()
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_gives_up_and_reports_when_retry_also_fails(self):
        consumer = _make_consumer()
        poisoned_conn = _make_healthy_conn()
        fresh_conn = _make_healthy_conn()
        batches = [_make_batch()]

        # Not a self-healing shape like a dropped connection or a connection refusal, so
        # the retry exhaustion below must still reach error tracking.
        retry_error = psycopg.OperationalError("password authentication failed for user")
        mock_unlock = AsyncMock(
            side_effect=[psycopg.OperationalError("another command is already in progress"), retry_error]
        )

        with (
            patch.object(consumer._adapter, "unlock", mock_unlock),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=fresh_conn),
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._unlock_group(poisoned_conn, batches, team_id=1, schema_id="schema-1")

        mock_capture.assert_called_once_with(retry_error)
        fresh_conn.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_advisory_lock_adapter_does_not_retry_with_a_fresh_connection(self):
        # Advisory locks are session-scoped: releasing on a different connection
        # wouldn't hold the lock, so retrying there would silently leak it.
        consumer = _make_consumer()
        poisoned_conn = _make_healthy_conn()
        batches = [_make_batch()]

        mock_unlock = AsyncMock(side_effect=psycopg.OperationalError("another command is already in progress"))

        with (
            patch.object(consumer._adapter, "unlock", mock_unlock),
            patch.object(consumer._adapter, "per_group_connections", False),
            patch.object(consumer, "_connect", new_callable=AsyncMock) as mock_connect,
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._unlock_group(poisoned_conn, batches, team_id=1, schema_id="schema-1")

        mock_connect.assert_not_called()
        mock_unlock.assert_awaited_once()
        mock_capture.assert_called_once()

    @pytest.mark.asyncio
    async def test_reports_original_error_when_reconnecting_for_retry_fails(self):
        consumer = _make_consumer()
        poisoned_conn = _make_healthy_conn()
        batches = [_make_batch()]

        connect_error = OSError("connection refused")
        mock_unlock = AsyncMock(side_effect=psycopg.OperationalError("another command is already in progress"))

        with (
            patch.object(consumer._adapter, "unlock", mock_unlock),
            patch.object(consumer, "_connect", new_callable=AsyncMock, side_effect=connect_error),
            patch.object(batch_consumer_module, "capture_exception") as mock_capture,
        ):
            await consumer._unlock_group(poisoned_conn, batches, team_id=1, schema_id="schema-1")

        mock_unlock.assert_awaited_once()
        mock_capture.assert_called_once_with(connect_error)


class TestGroupByKey:
    def test_groups_by_team_and_schema(self):
        batches = [
            _make_batch(id="00000000-0000-0000-0000-000000000001", team_id=1, schema_id="a", batch_index=0),
            _make_batch(id="00000000-0000-0000-0000-000000000002", team_id=1, schema_id="b", batch_index=0),
            _make_batch(id="00000000-0000-0000-0000-000000000003", team_id=1, schema_id="a", batch_index=1),
            _make_batch(id="00000000-0000-0000-0000-000000000004", team_id=2, schema_id="a", batch_index=0),
        ]

        groups = _group_by_key(batches)

        assert len(groups) == 3
        assert len(groups[(1, "a")]) == 2
        assert len(groups[(1, "b")]) == 1
        assert len(groups[(2, "a")]) == 1

    def test_preserves_insertion_order(self):
        batches = [
            _make_batch(id="00000000-0000-0000-0000-000000000001", team_id=1, schema_id="a", batch_index=0),
            _make_batch(id="00000000-0000-0000-0000-000000000002", team_id=1, schema_id="a", batch_index=1),
            _make_batch(id="00000000-0000-0000-0000-000000000003", team_id=1, schema_id="a", batch_index=2),
        ]

        groups = _group_by_key(batches)

        assert [b.batch_index for b in groups[(1, "a")]] == [0, 1, 2]

    def test_empty_input(self):
        assert _group_by_key([]) == {}


class TestLogContextBinding:
    """Verify the consumer binds the structlog contextvars `LogMessagesRenderer` needs.

    The CDC Syncs UI panel queries log_entries by `(log_source='external_data_jobs',
    log_source_id=schema_id, instance_id=workflow_run_id)`. The renderer in
    `posthog.temporal.common.logger` reads these from the structlog event_dict, so they
    must be bound via contextvars BEFORE downstream loggers fire.
    """

    @pytest.mark.asyncio
    async def test_process_single_binds_log_context_for_syncs_panel(self):
        consumer = _make_consumer()
        batch = _make_batch(
            latest_attempt=0,
            metadata={"workflow_id": "cdc-extraction-source-123", "workflow_run_id": "wf-run-id-456"},
        )
        seen: dict[str, Any] = {}

        async def capture_context(b):
            seen.update(structlog.contextvars.get_contextvars())

        consumer._process_batch = capture_context

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            new_callable=AsyncMock,
        ):
            await consumer._process_single(batch)

        assert seen.get("workflow_type") == "cdc-extraction"
        assert seen.get("workflow_id") == "cdc-extraction-source-123"
        assert seen.get("workflow_run_id") == "wf-run-id-456"
        assert seen.get("team_id") == batch.team_id
        assert seen.get("log_source_id") == batch.schema_id
        assert seen.get("external_data_schema_id") == batch.schema_id
        assert seen.get("attempt") == 1

        # Cleared after the batch returns so context doesn't leak across batches.
        assert structlog.contextvars.get_contextvars().get("batch_id") is None

    @pytest.mark.asyncio
    async def test_process_single_binds_external_data_job_workflow_type_for_non_cdc(self):
        """Consumer also runs non-CDC syncs (`external-data-job` workflow_id prefix)."""
        consumer = _make_consumer()
        batch = _make_batch(
            latest_attempt=0,
            metadata={
                "workflow_id": "019df430-765a-0000-0523-040f9c48be64-2026-05-21T00:00:00",
                "workflow_run_id": "wf-run",
            },
        )
        seen: dict[str, Any] = {}

        async def capture_context(b):
            seen.update(structlog.contextvars.get_contextvars())

        consumer._process_batch = capture_context

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            new_callable=AsyncMock,
        ):
            await consumer._process_single(batch)

        assert seen.get("workflow_type") == "external-data-job"

    @pytest.mark.asyncio
    async def test_process_single_handles_missing_workflow_ids_in_metadata(self):
        """Old batches enqueued before this change have no workflow ids in metadata -- must not crash."""
        consumer = _make_consumer()
        consumer._process_batch = AsyncMock()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            new_callable=AsyncMock,
        ):
            await consumer._process_single(_make_batch(latest_attempt=0, metadata={}))

        consumer._process_batch.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_single_clears_context_on_error(self):
        consumer = _make_consumer(max_attempts=3)
        consumer._process_batch = AsyncMock(side_effect=ValueError("boom"))

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
            new_callable=AsyncMock,
        ):
            await consumer._process_single(_make_batch(latest_attempt=0))

        assert "batch_id" not in structlog.contextvars.get_contextvars()
        assert "workflow_run_id" not in structlog.contextvars.get_contextvars()


class TestHeartbeatLoop:
    @pytest.mark.asyncio
    async def test_reports_until_shutdown(self):
        consumer = _make_consumer(heartbeat_interval_seconds=0.01)
        calls = 0

        def reporter():
            nonlocal calls
            calls += 1

        consumer._health_reporter = reporter

        task = asyncio.create_task(consumer._heartbeat_loop())
        await asyncio.sleep(0.05)
        consumer._shutdown.set()
        await asyncio.wait_for(task, timeout=1.0)

        assert calls >= 2

    @pytest.mark.asyncio
    async def test_keeps_liveness_healthy_through_long_batch(self):
        # A poll cycle (large final-batch compaction) can run far longer than the
        # health timeout; the dedicated heartbeat must keep liveness green so
        # kubelet doesn't SIGTERM the pod mid-batch.
        health = HealthState(timeout_seconds=0.1)
        consumer = _make_consumer(heartbeat_interval_seconds=0.02)
        consumer._health_reporter = health.report_healthy

        task = asyncio.create_task(consumer._heartbeat_loop())
        await asyncio.sleep(0.3)  # simulate a batch ~3x the health timeout
        assert health.is_healthy() is True

        consumer._shutdown.set()
        await asyncio.wait_for(task, timeout=1.0)

        # Once the heartbeat stops, liveness correctly goes stale again.
        await asyncio.sleep(0.2)
        assert health.is_healthy() is False

    @pytest.mark.asyncio
    async def test_stalled_heartbeat_dumps_stacks_but_shutdown_does_not(self, capfd):
        consumer = _make_consumer(heartbeat_interval_seconds=0.01, stall_dump_after_seconds=0.1)
        consumer._health_reporter = lambda: None

        task = asyncio.create_task(consumer._heartbeat_loop())
        await asyncio.sleep(0.03)
        # nosemgrep: no-fixed-sleeps-in-tests -- blocks the event loop past the stall-dump deadline
        time.sleep(1.0)
        assert "most recent call first" in capfd.readouterr().err

        await asyncio.sleep(0.03)  # the heartbeat resumes and arms the timer again
        consumer._shutdown.set()
        await asyncio.wait_for(task, timeout=1.0)
        await asyncio.sleep(0.3)
        assert "most recent call first" not in capfd.readouterr().err


class TestOwnershipVerification:
    @pytest.mark.asyncio
    async def test_ownership_lost_abandons_group(self):
        consumer = _make_consumer()
        processed: list[int] = []

        # Another pod reclaims the lease during batch 0. The batch-entry renewal is
        # the ownership check now, so batch 1's entry renewal fails and the group is
        # abandoned instead of processing the rest.
        owned = {"held": True}

        async def track_and_lose_lock(batch):
            processed.append(batch.batch_index)
            owned["held"] = False

        consumer._process_batch = track_and_lose_lock

        async def fake_renew(conn, *, team_id, schema_id, owner_token, lease_ttl_seconds):
            return owned["held"]

        batches = [_make_batch(batch_index=i, id=f"00000000-0000-0000-0000-{i + 1:012d}") for i in range(3)]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.unlock_for_batches",
                new_callable=AsyncMock,
            ) as mock_unlock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
                side_effect=fake_renew,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)

        # Only batch 0 runs; batch 1's entry renewal sees the lease gone and abandons.
        assert processed == [0]
        mock_unlock.assert_called_once()

    @pytest.mark.asyncio
    async def test_dead_lock_conn_raises_ownership_lost(self):
        consumer = _make_consumer()
        batch = _make_batch(latest_attempt=0)

        dead_conn = _make_healthy_conn(closed=True)

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            pytest.raises(OwnershipLostError),
        ):
            await consumer._process_single(batch, lock_conn=dead_conn)

    @pytest.mark.asyncio
    async def test_process_single_without_lock_conn_skips_verification(self):
        consumer = _make_consumer()
        batch = _make_batch(latest_attempt=0)
        consumer._process_batch = AsyncMock()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
            ) as mock_verify,
        ):
            result = await consumer._process_single(batch, lock_conn=None)

        assert result is True
        mock_verify.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_batch_receives_working_precommit_ownership_check(self):
        # Guards the wiring: without a working check handed to the processor,
        # a write could start (or post-load run) after a takeover.
        config = ConsumerConfig(database_url="postgres://unused:unused@localhost/unused")
        captured: dict[str, Any] = {}

        async def fake_process(batch, verify_ownership=None):
            captured["check"] = verify_ownership

        consumer = BatchConsumer(config=config, process_batch=fake_process)
        await consumer._process_batch(_make_batch())

        check = captured["check"]
        assert check is not None

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_group_lease_sync",
            return_value=True,
        ):
            check()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_group_lease_sync",
                return_value=False,
            ),
            pytest.raises(OwnershipLostError),
        ):
            check()

        # Fail-closed: an unverifiable lease must not be treated as owned.
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.verify_group_lease_sync",
                side_effect=Exception("queue db unreachable"),
            ),
            pytest.raises(OwnershipLostError),
        ):
            check()

    @pytest.mark.asyncio
    async def test_heartbeat_stops_when_lease_renewal_fails(self):
        # A lost lease (another pod reclaimed the group) must end the heartbeat so the
        # group isn't double-processed while still re-stamping executing.
        consumer = _make_consumer()
        consumer._config.recovery_grace_seconds = 30  # heartbeat interval -> max(30/3, 10) = 10s
        batch = _make_batch()
        lock_conn = _make_healthy_conn()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
                new_callable=AsyncMock,
                return_value=False,
            ) as mock_renew,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch("asyncio.sleep", new_callable=AsyncMock),  # don't wait the real interval
        ):
            await consumer._batch_heartbeat(lock_conn, batch, attempt=1)

        mock_renew.assert_awaited_once()
        # Lease lost -> heartbeat returns before re-stamping executing.
        mock_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_heartbeat_renews_lease_then_restamps_executing(self):
        # The success path: a held lease is renewed and the executing-status grace
        # window is refreshed on the same beat. The lease returning False on the
        # second iteration terminates the loop so we can assert the first cycle ran.
        consumer = _make_consumer()
        consumer._config.recovery_grace_seconds = 30
        batch = _make_batch()
        lock_conn = _make_healthy_conn()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.renew_lease",
                new_callable=AsyncMock,
                side_effect=[True, False],
            ) as mock_renew,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
            ) as mock_status,
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await consumer._batch_heartbeat(lock_conn, batch, attempt=2)

        mock_renew.assert_awaited()
        assert mock_renew.await_count == 2
        # First iteration: lease renewed -> status refreshed; second: lease lost -> exit.
        mock_status.assert_awaited_once()


class TestShutdown:
    @pytest.mark.asyncio
    async def test_close_releases_owned_leases(self):
        consumer = _make_consumer()
        main_conn = _make_healthy_conn()
        consumer._poll_conn = main_conn
        consumer._recovery_conn = _make_healthy_conn()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
            new_callable=AsyncMock,
        ) as mock_release:
            await consumer._close()

        mock_release.assert_awaited_once_with(main_conn, owner_token=consumer._owner_token)
        main_conn.close.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error,conn_closed,expected_calls",
        [
            (None, False, 1),
            (psycopg.OperationalError("server closed the connection unexpectedly"), False, 1),
            (TimeoutError(), False, 1),
            (None, True, 0),
        ],
    )
    async def test_close_releases_gauge_slot_once_and_survives_failure(self, error, conn_closed, expected_calls):
        consumer = _make_consumer()
        recovery_conn = _make_healthy_conn(closed=conn_closed)
        consumer._recovery_conn = recovery_conn

        with (
            patch.object(
                consumer._adapter, "release_queue_gauges_slot", new_callable=AsyncMock, side_effect=error
            ) as mock_release,
            patch.object(consumer._adapter, "release_all_owned", new_callable=AsyncMock),
        ):
            await consumer._close()

        assert mock_release.await_count == expected_calls
        if expected_calls:
            mock_release.assert_awaited_once_with(recovery_conn)

    @pytest.mark.asyncio
    async def test_close_does_not_wait_on_a_slow_gauge_slot_release(self):
        consumer = _make_consumer()

        async def hang(conn):
            await asyncio.Event().wait()

        with (
            patch.object(batch_consumer_module, "GAUGE_SLOT_RELEASE_TIMEOUT_SECONDS", 0.01),
            patch.object(consumer._adapter, "release_queue_gauges_slot", side_effect=hang),
            patch.object(consumer._adapter, "release_all_owned", new_callable=AsyncMock) as mock_release_all,
        ):
            await asyncio.wait_for(consumer._close(), timeout=5.0)

        mock_release_all.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_close_drains_in_flight_tasks(self):
        consumer = _make_consumer()
        consumer._poll_conn = _make_healthy_conn()
        consumer._recovery_conn = _make_healthy_conn()
        drained = asyncio.Event()

        async def slow_group():
            await asyncio.sleep(0.01)
            drained.set()

        task = asyncio.create_task(slow_group())
        consumer._in_flight[(1, "schema-1")] = task
        consumer._metrics.active_groups.inc()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.release_all_owned_leases",
            new_callable=AsyncMock,
        ):
            await consumer._close()

        assert drained.is_set()
        assert len(consumer._in_flight) == 0

    @pytest.mark.asyncio
    async def test_close_marks_the_attempt_of_a_batch_still_loading(self):
        consumer = _make_consumer()
        batch = _make_batch(latest_attempt=1, created_at=datetime(2026, 1, 1, tzinfo=UTC))
        loading = asyncio.Event()

        async def load_forever(*args: Any) -> None:
            loading.set()
            await asyncio.Event().wait()

        consumer._process_batch = load_forever
        mark_conn = _make_healthy_conn()
        before = consumer._metrics.batch_interruptions_total.labels(outcome="marked_on_shutdown")._value.get()

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue.update_status_unless_failed",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer._adapter, "release_all_owned", new_callable=AsyncMock),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=mark_conn),
            patch.object(
                consumer_module.BatchQueue, "mark_shutdown_interruptions", new_callable=AsyncMock, return_value=1
            ) as mock_mark,
            patch.object(batch_consumer_module, "SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.01),
        ):

            async def process_single() -> None:
                await consumer._process_single(batch)

            consumer._in_flight[(1, "schema-1")] = asyncio.create_task(process_single())
            consumer._metrics.active_groups.inc()
            await asyncio.wait_for(loading.wait(), timeout=5.0)
            await consumer._close()

        mock_mark.assert_awaited_once_with(
            mark_conn,
            attempts=[ExecutingAttempt(batch_id=batch.id, batch_created_at=batch.created_at, attempt=2)],
        )
        mark_conn.close.assert_awaited_once()
        assert consumer._executing == {}
        after = consumer._metrics.batch_interruptions_total.labels(outcome="marked_on_shutdown")._value.get()
        assert after - before == 1

    @pytest.mark.parametrize(
        "executing,connect_error,mark_error,expect_mark",
        [
            (False, None, None, False),
            (True, None, None, True),
            (True, psycopg.OperationalError("connection refused"), None, False),
            (True, None, psycopg.OperationalError("server closed the connection"), True),
        ],
        ids=["nothing_executing", "marks", "connect_fails", "mark_fails"],
    )
    @pytest.mark.asyncio
    async def test_close_marking_is_best_effort(
        self,
        executing: bool,
        connect_error: Exception | None,
        mark_error: Exception | None,
        expect_mark: bool,
    ):
        consumer = _make_consumer()
        if executing:
            consumer._executing["batch-a"] = ExecutingAttempt(batch_id="batch-a", batch_created_at=None, attempt=1)

        with (
            patch.object(consumer._adapter, "release_all_owned", new_callable=AsyncMock) as mock_release_all,
            patch.object(
                consumer,
                "_connect",
                new_callable=AsyncMock,
                return_value=_make_healthy_conn(),
                side_effect=connect_error,
            ) as mock_connect,
            patch.object(
                consumer_module.BatchQueue,
                "mark_shutdown_interruptions",
                new_callable=AsyncMock,
                return_value=1,
                side_effect=mark_error,
            ) as mock_mark,
        ):
            await consumer._close()

        assert mock_connect.called is executing
        assert mock_mark.called is expect_mark
        mock_release_all.assert_awaited_once()


class TestDispatchGroups:
    def test_fetch_limit_caps_to_free_slots_and_poll_limit(self):
        consumer = _make_consumer(max_concurrency=16, poll_limit=50)
        # 1 free slot must not lease a whole 50-batch window (orphaned-lease regression).
        assert consumer._fetch_limit(1) == 3
        assert consumer._fetch_limit(4) == 12
        assert consumer._fetch_limit(16) == 48
        wide = _make_consumer(max_concurrency=64, poll_limit=50)
        assert wide._fetch_limit(64) == 50

    @pytest.mark.asyncio
    async def test_undispatched_groups_release_their_leases_in_the_same_cycle(self):
        consumer = _make_consumer(max_concurrency=2)
        consumer._in_flight[(1, "schema-0")] = AsyncMock()

        dispatched = _make_batch(id="00000000-0000-0000-0000-00000000000a", schema_id="schema-1", run_uuid="run-1")
        dropped_1 = _make_batch(id="00000000-0000-0000-0000-00000000000b", schema_id="schema-2", run_uuid="run-2")
        dropped_2 = _make_batch(
            id="00000000-0000-0000-0000-00000000000c", schema_id="schema-2", run_uuid="run-2", batch_index=1
        )

        with patch.object(consumer._adapter, "unlock", new=AsyncMock()) as mock_unlock:
            await consumer._dispatch_groups(_make_healthy_conn(), [dispatched, dropped_1, dropped_2])

            # One free slot: schema-1 dispatched; schema-2's lease must be released now,
            # not left dark until the 300s TTL expires (the fleet-throughput regression).
            assert (1, "schema-1") in consumer._in_flight
            assert (1, "schema-2") not in consumer._in_flight
            released = mock_unlock.call_args.kwargs["batches"]
            assert {b.id for b in released} == {dropped_1.id, dropped_2.id}
            assert mock_unlock.call_args.kwargs["skip_locked"] is True

        task = consumer._in_flight.pop((1, "schema-1"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


_CONSUMER_MODULE = (
    "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer"
)


class _ReconnectCounts(NamedTuple):
    reconnects: float
    failures: float


def _reconnect_counts() -> _ReconnectCounts:
    return _ReconnectCounts(
        reconnects=HEARTBEAT_RECONNECTS_TOTAL._value.get(),
        failures=HEARTBEAT_RECONNECT_FAILURES_TOTAL._value.get(),
    )


def _bounded_sleep(limit: int = 10) -> Any:
    calls = 0

    async def fast_sleep(_seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls > limit:
            raise AssertionError("heartbeat loop did not exit after lease loss")

    return fast_sleep


class TestBatchHeartbeat:
    @pytest.mark.parametrize(
        "error,closed,broken,per_group_connections,expect_reconnect",
        [
            pytest.param(
                psycopg.OperationalError("the connection is closed"), True, False, True, True, id="closed_connection"
            ),
            pytest.param(
                psycopg.OperationalError("server closed the connection unexpectedly"),
                False,
                False,
                True,
                True,
                id="dropped_mid_query",
            ),
            pytest.param(
                psycopg.InterfaceError("connection already closed"), False, False, True, True, id="interface_error"
            ),
            pytest.param(psycopg.OperationalError("broken pipe"), False, True, True, True, id="broken_connection"),
            pytest.param(psycopg.errors.AdminShutdown("terminating"), False, False, True, True, id="admin_shutdown"),
            pytest.param(
                psycopg.errors.ReadOnlySqlTransaction("cannot execute UPDATE in a read-only transaction"),
                False,
                False,
                True,
                True,
                id="read_only_after_failover",
            ),
            pytest.param(ConnectionError("blip"), False, False, True, False, id="non_psycopg_blip"),
            pytest.param(psycopg.errors.DeadlockDetected("deadlock"), False, False, True, False, id="deadlock"),
            pytest.param(
                psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
                False,
                False,
                True,
                False,
                id="statement_timeout",
            ),
            pytest.param(
                psycopg.OperationalError("the connection is closed"),
                True,
                False,
                False,
                False,
                id="advisory_lock_adapter_keeps_its_session",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_renewal_failure_reconnects_only_for_a_dead_connection(
        self, error, closed, broken, per_group_connections, expect_reconnect
    ):
        consumer = _make_consumer()
        old_conn = _make_healthy_conn(closed=closed, broken=broken)
        new_conn = _make_healthy_conn()
        renew = AsyncMock(side_effect=[error, True, False])
        refresh = AsyncMock()
        before = _reconnect_counts()

        with (
            patch.object(consumer._adapter, "renew_lease", renew),
            patch.object(consumer._adapter, "update_status", refresh),
            patch.object(consumer._adapter, "per_group_connections", per_group_connections),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=new_conn) as mock_connect,
            patch.object(batch_consumer_module.asyncio, "sleep", _bounded_sleep()),
        ):
            await consumer._batch_heartbeat(old_conn, _make_batch(), attempt=1)

        after = _reconnect_counts()
        renew_conns = [call.args[0] for call in renew.await_args_list]
        refresh.assert_awaited_once()
        if expect_reconnect:
            # The failed tick renews once on the new connection, and every later tick stays on it.
            assert renew_conns == [old_conn, new_conn, new_conn]
            assert refresh.await_args_list[-1].args[0] is new_conn
            mock_connect.assert_awaited_once()
            old_conn.close.assert_awaited_once()
            assert consumer._group_conns[(1, "schema-1")] is new_conn
            assert after == _ReconnectCounts(before.reconnects + 1, before.failures)
        else:
            assert renew_conns == [old_conn, old_conn, old_conn]
            assert refresh.await_args_list[-1].args[0] is old_conn
            mock_connect.assert_not_awaited()
            old_conn.close.assert_not_awaited()
            assert consumer._group_conns == {}
            assert after == before

    @pytest.mark.parametrize(
        "connect_side_effect,renew_side_effect,expected_renew_conns",
        [
            pytest.param(
                [psycopg.OperationalError("connection refused"), "new"],
                ["dropped", "dropped", True, False],
                ["old", "old", "new", "new"],
                id="dial_fails_then_succeeds_next_tick",
            ),
            pytest.param(
                ["new"],
                ["dropped", psycopg.OperationalError("server closed the connection unexpectedly"), True, False],
                ["old", "new", "new", "new"],
                id="renew_on_new_connection_fails_then_succeeds_next_tick",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_failed_reconnect_counts_a_failure_and_retries_next_tick(
        self, connect_side_effect, renew_side_effect, expected_renew_conns
    ):
        consumer = _make_consumer()
        conns = {"old": _make_healthy_conn(closed=True), "new": _make_healthy_conn()}
        dropped = psycopg.OperationalError("the connection is closed")
        renew = AsyncMock(side_effect=[dropped if item == "dropped" else item for item in renew_side_effect])
        refresh = AsyncMock()
        before = _reconnect_counts()

        with (
            patch.object(consumer._adapter, "renew_lease", renew),
            patch.object(consumer._adapter, "update_status", refresh),
            patch.object(
                consumer,
                "_connect",
                new_callable=AsyncMock,
                side_effect=[conns[item] if isinstance(item, str) else item for item in connect_side_effect],
            ),
            patch.object(batch_consumer_module.asyncio, "sleep", _bounded_sleep()),
        ):
            await consumer._batch_heartbeat(conns["old"], _make_batch(), attempt=1)

        assert [call.args[0] for call in renew.await_args_list] == [conns[name] for name in expected_renew_conns]
        refresh.assert_awaited_once()
        assert refresh.await_args_list[-1].args[0] is conns["new"]
        assert _reconnect_counts() == _ReconnectCounts(before.reconnects + 1, before.failures + 1)


class TestHeartbeatReconnectInGroup:
    @staticmethod
    def _make_consumer_with_sink(process_batch: Any) -> BatchConsumer:
        config = ConsumerConfig(database_url="postgres://unused:unused@localhost/unused", recovery_grace_seconds=30)
        consumer = BatchConsumer(config=config, process_batch=process_batch)
        consumer._poll_conn = _make_healthy_conn()
        consumer._recovery_conn = _make_healthy_conn()
        return consumer

    @pytest.mark.parametrize("lease_kept", [True, False], ids=["lease_kept", "lease_lost_during_outage"])
    @pytest.mark.asyncio
    async def test_connection_drop_mid_batch(self, lease_kept):
        old_conn = _make_healthy_conn()
        new_conn = _make_healthy_conn()
        renewed_on_new_conn = asyncio.Event()
        sink_writes: list[str] = []
        lease = {"held": True}
        real_sleep = asyncio.sleep

        async def fake_renew(conn, *, team_id, schema_id, owner_token, lease_ttl_seconds):
            if conn is old_conn and old_conn.closed:
                raise psycopg.OperationalError("the connection is closed")
            if conn is new_conn:
                renewed_on_new_conn.set()
            return lease["held"]

        async def fake_process(batch, verify_ownership):
            # A pooler restart kills the group connection while the sink write runs. When the
            # lease is lost, another worker reclaimed the batch while the connection was down.
            old_conn.closed = True
            lease["held"] = lease_kept
            await asyncio.wait_for(renewed_on_new_conn.wait(), timeout=5)
            verify_ownership()
            sink_writes.append(batch.id)

        async def fast_sleep(_seconds: float) -> None:
            await real_sleep(0)

        consumer = self._make_consumer_with_sink(fake_process)

        with (
            patch(f"{_CONSUMER_MODULE}.BatchQueue.renew_lease", side_effect=fake_renew) as mock_renew,
            patch(f"{_CONSUMER_MODULE}.BatchQueue.verify_group_lease_sync", side_effect=lambda *a, **k: lease["held"]),
            patch(
                f"{_CONSUMER_MODULE}.BatchQueue.verify_advisory_lock",
                new_callable=AsyncMock,
                side_effect=lambda conn, **k: lease["held"],
            ) as mock_verify,
            patch(f"{_CONSUMER_MODULE}.BatchQueue.update_status_unless_failed", new_callable=AsyncMock) as mock_status,
            patch(f"{_CONSUMER_MODULE}.BatchQueue.unlock_for_batches", new_callable=AsyncMock) as mock_unlock,
            patch.object(consumer._adapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_connect", new_callable=AsyncMock, side_effect=[old_conn, new_conn]),
            patch.object(batch_consumer_module.asyncio, "sleep", fast_sleep),
        ):
            await consumer._process_group((1, "schema-1"), [_make_batch()])

        assert any(call.args[0] is new_conn for call in mock_renew.await_args_list)
        written_states = [
            (call.args[0], call.kwargs["job_state"])
            for call in mock_status.await_args_list
            if call.kwargs["job_state"] != SourceBatchStatus.State.EXECUTING.value
        ]
        if lease_kept:
            assert sink_writes == [_make_batch().id]
            assert written_states == [(new_conn, SourceBatchStatus.State.SUCCEEDED.value)]
            assert mock_verify.await_args_list[-1].args[0] is new_conn
        else:
            # The pre-commit check fences the write, so only the worker that reclaimed the batch writes it.
            assert sink_writes == []
            assert written_states == []
        assert mock_unlock.await_args_list[-1].args[0] is new_conn
        new_conn.close.assert_awaited()
        assert consumer._group_conns == {}


class TestIsRetryableError:
    # A dropped pattern silently reverts a permanent error (deleted schema/job,
    # data that can never fit) to burning all retry attempts before failing.

    @pytest.mark.parametrize(
        ("message", "retryable"),
        [
            ("value is too large to store in a Decimal128 of precision 24", False),
            ("Primary key required for incremental syncs", False),
            ("ExternalDataSchema matching query does not exist.", False),
            ("ExternalDataJob matching query does not exist.", False),
            (
                "Role-based AWS access is not available: BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN is not set.",
                False,
            ),
            ("connection reset by peer", True),
            # A destination's own server dropping the connection mid-handshake — the
            # customer's infrastructure being briefly unreachable, not a bug — must stay
            # retryable so the next scheduled run tries again.
            ("server closed the connection unexpectedly", True),
        ],
    )
    def test_pattern_classification(self, message: str, retryable: bool):
        assert DeltaBatchConsumerAdapter().is_retryable_error(Exception(message)) is retryable


def _run_batches(count: int, *, run_uuid: str = "run-1", start: int = 0, **overrides: Any) -> list[PendingBatch]:
    return [
        _make_batch(
            **{
                "id": f"00000000-0000-0000-0000-{run_uuid[-1]}{start + offset:011d}",
                "job_id": f"job-{run_uuid[-1]}",
                "run_uuid": run_uuid,
                "batch_index": start + offset,
                "sync_type": "incremental",
                **overrides,
            }
        )
        for offset in range(count)
    ]


_MIB = 1024 * 1024


class _UnlimitedPod(PodMemory):
    def limit_mb(self) -> float | None:
        return None


def _use_pod_slot(slot_mb: float | None) -> None:
    # One upsert per pod with no safety margin or reserve, so the slice equals the pod limit.
    config = GovernorConfig(max_concurrent=1, safety=1.0, reserve_mb=0.0, rss_sample_ms=0.0)
    pod = _UnlimitedPod() if slot_mb is None else PodMemory(limit_override_mb=slot_mb)
    reset_governor_for_tests(MemoryGovernor(config=config, pod=pod))


def _sized_batches(sizes: list[tuple[object, int]], **overrides: Any) -> list[PendingBatch]:
    batches = _run_batches(len(sizes), **overrides)
    return [
        dataclasses.replace(
            batch,
            byte_size=byte_size,
            metadata={} if arrow_bytes is None else {"arrow_bytes": arrow_bytes},
        )
        for batch, (arrow_bytes, byte_size) in zip(batches, sizes)
    ]


class TestCoalesceGroup:
    """Which consecutive batches the Delta sink may load as one write. A set that crosses a run, skips
    an index or grows past the caps would merge rows the writer must never see together."""

    @pytest.fixture(autouse=True)
    def _restore_governor(self) -> Iterator[None]:
        yield
        reset_governor_for_tests(None)

    def _sets(self, batches: list[PendingBatch]) -> list[list[int]]:
        return [[b.batch_index for b in s] for s in DeltaBatchConsumerAdapter().coalesce_group(batches)]

    def test_consecutive_batches_of_one_run_form_one_set(self):
        assert self._sets(_run_batches(3)) == [[0, 1, 2]]

    def test_a_gap_in_the_indexes_splits_the_set(self):
        batches = _run_batches(2) + _run_batches(1, start=3)
        assert self._sets(batches) == [[0, 1], [3]]

    @pytest.mark.parametrize(
        "second_run,expected",
        [
            # A resume attempt continues the same load, so its rows follow the first run's in one write.
            ({"is_resume": True}, [[0, 1, 0, 1]]),
            ({"is_resume": True, "start": 7}, [[0, 1, 7, 8]]),
            ({"is_resume": True, "sync_type": "append"}, [[0, 1, 0, 1]]),
            # Batch 0 of a fresh run may overwrite the table, so it heads its own write.
            ({}, [[0, 1], [0, 1]]),
            # A full refresh replaces the table run by run.
            ({"is_resume": True, "sync_type": "full_refresh"}, [[0, 1], [0, 1]]),
            # Rows merged under the head's keys or partitioning would land wrong for a run configured differently.
            ({"is_resume": True, "metadata": {"primary_keys": ["other"]}}, [[0, 1], [0, 1]]),
            ({"is_resume": True, "metadata": {"partition_keys": ["id"], "partition_count": 4}}, [[0, 1], [0, 1]]),
            # The writer takes the head's first-sync flag, which decides between an append and a merge.
            ({"is_resume": True, "is_first_ever_sync": True}, [[0, 1], [0, 1]]),
        ],
        ids=[
            "resume_joins",
            "resume_from_later_index_joins",
            "append_joins",
            "fresh_batch_zero_splits",
            "full_refresh_splits",
            "other_primary_keys_split",
            "other_partitioning_splits",
            "first_sync_flag_splits",
        ],
    )
    def test_consecutive_runs(self, second_run: dict[str, Any], expected: list[list[int]]):
        first_sync_type = second_run.get("sync_type", "incremental")
        batches = _run_batches(2, run_uuid="run-1", sync_type=first_sync_type) + _run_batches(
            2, run_uuid="run-2", **second_run
        )
        assert self._sets(batches) == expected

    def test_members_keep_the_claim_order_and_a_run_never_reappears_in_a_set(self):
        # The claim query orders a group by (created_at, batch_index) and the loader takes that order
        # one batch at a time; a set that reordered members, or folded a run back in after another
        # run, would merge rows in an order the serial loader never produced.
        batches = (
            _run_batches(2, run_uuid="run-1", start=5)
            + _run_batches(1, run_uuid="run-2", is_resume=True)
            + _run_batches(1, run_uuid="run-1", start=7)
        )
        sets = DeltaBatchConsumerAdapter().coalesce_group(batches)
        assert [batch.id for batch_set in sets for batch in batch_set] == [batch.id for batch in batches]
        assert [[(b.run_uuid, b.batch_index) for b in s] for s in sets] == [
            [("run-1", 5), ("run-1", 6), ("run-2", 0)],
            [("run-1", 7)],
        ]

    @pytest.mark.parametrize(
        "destination_ids",
        [["warehouse-1"], ["warehouse-1", "warehouse-2"]],
        ids=["warehouse_only", "two_warehouse_rows"],
    )
    def test_batches_bound_only_for_the_warehouse_still_share_a_write(self, destination_ids: list[str]):
        # Every run now snapshots the PostHog warehouse, which delta writes rather than a
        # destination writer delivers. Reading a non-empty snapshot as "has destinations" would
        # stop the whole fleet coalescing.
        batches = [
            _make_batch(
                id=f"00000000-0000-0000-0000-{i:012d}",
                run_uuid="run-1",
                batch_index=i,
                sync_type="incremental",
                destination_ids=destination_ids,
                metadata={"external_destination_ids": []},
            )
            for i in range(3)
        ]
        assert self._sets(batches) == [[0, 1, 2]]

    def test_batches_for_different_destinations_never_share_a_write(self):
        # The external set is a key, not a flag: one write cannot deliver to two different places.
        batches = [
            _make_batch(
                id=f"00000000-0000-0000-0000-{i:012d}",
                run_uuid="run-1",
                batch_index=i,
                sync_type="incremental",
                destination_ids=["warehouse-1", dest],
                metadata={"external_destination_ids": [dest]},
            )
            for i, dest in enumerate(["dest-a", "dest-a", "dest-b"])
        ]
        assert self._sets(batches) == [[0], [1], [2]]

    def test_a_final_only_marker_row_stays_alone(self):
        # An older producer repeats the last batch's index as a final-only row; it is not a new batch.
        batches = _run_batches(2)
        marker = _make_batch(
            id="00000000-0000-0000-0000-999999999999",
            run_uuid="run-1",
            batch_index=1,
            is_final_batch=True,
            sync_type="incremental",
        )
        assert self._sets([*batches, marker]) == [[0, 1], [1]]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"sync_type": "cdc"},
            {"metadata": {"cdc_write_mode": "scd2_append"}},
            {"destination_ids": ["dest-1"], "metadata": {"external_destination_ids": ["dest-1"]}},
            # Queued before the producer recorded the subset, so every id counts as external.
            {"destination_ids": ["dest-1"]},
            {"latest_attempt": 1},
        ],
        ids=["cdc", "scd2_companion", "external_destinations", "unknown_subset", "redelivery"],
    )
    def test_batches_the_sink_loads_one_at_a_time(self, overrides: dict[str, Any]):
        batches = [
            _make_batch(
                id=f"00000000-0000-0000-0000-{i:012d}",
                run_uuid="run-1",
                batch_index=i,
                **({"sync_type": "incremental"} | overrides),
            )
            for i in range(3)
        ]
        assert self._sets(batches) == [[0], [1], [2]]

    @pytest.mark.parametrize(
        "count,overrides,settings_overrides,expected",
        [
            (3, {"row_count": 300_000, "byte_size": 1}, {}, [[0], [1], [2]]),
            (3, {"row_count": 1, "byte_size": 40 * 1024 * 1024}, {}, [[0], [1], [2]]),
            # The row cap binds long before the count backstop for batches of ordinary size.
            (60, {"row_count": 10_000, "byte_size": 1}, {}, [list(range(50)), list(range(50, 60))]),
            (9, {"row_count": 1, "byte_size": 1}, {"DATA_WAREHOUSE_V3_COALESCE_MAX_BATCHES": 8}, [list(range(8)), [8]]),
            (3, {"row_count": 10, "byte_size": 1}, {"DATA_WAREHOUSE_V3_COALESCE_MAX_ROWS": 20}, [[0, 1], [2]]),
            (3, {"row_count": 1, "byte_size": 10}, {"DATA_WAREHOUSE_V3_COALESCE_MAX_BYTES": 20}, [[0, 1], [2]]),
        ],
        ids=["rows", "bytes", "rows_bind_before_count", "count_setting", "rows_setting", "bytes_setting"],
    )
    def test_sets_are_capped(
        self, count: int, overrides: dict[str, Any], settings_overrides: dict[str, Any], expected: list[list[int]]
    ):
        with override_settings(**settings_overrides):
            assert self._sets(_run_batches(count, **overrides)) == expected

    @pytest.mark.parametrize(
        "slot_mb,sizes,expected",
        [
            # A 32 MiB slice at share 1.0 leaves 32 MiB of Arrow for the one copy the loader holds.
            (32, [(10 * _MIB, 1)] * 5, [[0, 1, 2], [3, 4]]),
            # Wide rows that compress badly join past the parquet cap while they fit the memory budget.
            (32, [(10 * _MIB, 30 * _MIB)] * 4, [[0, 1, 2], [3]]),
            # A batch bigger than the whole budget still loads, on its own.
            (32, [(1 * _MIB, 1), (100 * _MIB, 1), (1 * _MIB, 1)], [[0], [1], [2]]),
            # A large slice is still bounded by the hard ceiling.
            (100_000, [(10 * _MIB, 1)] * 5, [[0, 1, 2, 3], [4]]),
            # Narrow batches still coalesce until the row cap.
            (32, [(1024, 1)] * 60, [list(range(50)), list(range(50, 60))]),
            # One batch queued before the producer recorded its size puts the set back on the parquet cap.
            (32, [(10 * _MIB, 30 * _MIB), (None, 30 * _MIB), (10 * _MIB, 30 * _MIB)], [[0, 1], [2]]),
            # The metadata is free-form JSON, so any other shape counts as unknown.
            (32, [("10", 30 * _MIB), (True, 30 * _MIB), (-1, 30 * _MIB)], [[0, 1], [2]]),
            # An unreadable pod limit gives no slice to size against.
            (None, [(10 * _MIB, 30 * _MIB)] * 3, [[0, 1], [2]]),
            # A slice that leaves no memory gives no Arrow budget.
            (0, [(10 * _MIB, 30 * _MIB)] * 3, [[0, 1], [2]]),
        ],
        ids=[
            "wide_stops_at_memory_budget",
            "wide_joins_past_parquet_cap",
            "oversized_batch_alone",
            "ceiling_binds",
            "narrow_stops_at_row_cap",
            "unknown_batch_size_falls_back",
            "invalid_batch_size_falls_back",
            "unknown_slot_falls_back",
            "empty_slot_falls_back",
        ],
    )
    def test_sets_are_capped_by_arrow_memory(
        self, slot_mb: float | None, sizes: list[tuple[object, int]], expected: list[list[int]]
    ):
        _use_pod_slot(slot_mb)
        with override_settings(
            DATA_WAREHOUSE_V3_COALESCE_SLOT_SHARE=1.0, DATA_WAREHOUSE_V3_COALESCE_MAX_ARROW_BYTES=45 * _MIB
        ):
            assert self._sets(_sized_batches(sizes, row_count=10_000)) == expected

    @pytest.mark.parametrize(
        "batches,expected",
        [
            (_sized_batches([(_MIB, 1)] * 2) + _run_batches(1, start=3, metadata={"arrow_bytes": _MIB}), [[0, 1], [3]]),
            (
                _sized_batches([(_MIB, 1)] * 2) + _run_batches(2, run_uuid="run-2", metadata={"arrow_bytes": _MIB}),
                [[0, 1], [0, 1]],
            ),
            (
                _sized_batches([(_MIB, 1)] * 2)
                + _run_batches(2, run_uuid="run-2", is_resume=True, metadata={"arrow_bytes": _MIB}),
                [[0, 1, 0, 1]],
            ),
        ],
        ids=["gap_splits", "fresh_run_splits", "resume_joins"],
    )
    def test_arrow_budget_keeps_the_join_rules(self, batches: list[PendingBatch], expected: list[list[int]]):
        _use_pod_slot(1024)
        assert self._sets(batches) == expected


class _BatchStatus(NamedTuple):
    batch_id: str
    job_state: str
    attempt: int


class TestProcessGroupCoalescing:
    _CONSUMER_QUEUE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer.BatchQueue"

    def _consumer(self, process_batches: Any, process_batch: Any) -> BatchConsumer:
        config = ConsumerConfig(database_url="postgres://unused:unused@localhost/unused", max_attempts=3)
        consumer = BatchConsumer(config=config, process_batch=process_batch, process_batches=process_batches)
        consumer._poll_conn = _make_healthy_conn()
        consumer._recovery_conn = _make_healthy_conn()
        return consumer

    async def _run_group(self, consumer: BatchConsumer, batches: list[PendingBatch]) -> list[_BatchStatus]:
        statuses: list[_BatchStatus] = []

        async def record_status(conn, *, batch_id, job_state, attempt, **kwargs):
            statuses.append(_BatchStatus(batch_id, job_state, attempt))
            return True

        with (
            patch(f"{self._CONSUMER_QUEUE}.update_status_unless_failed", side_effect=record_status),
            patch(f"{self._CONSUMER_QUEUE}.unlock_for_batches", new_callable=AsyncMock),
            patch(f"{self._CONSUMER_QUEUE}.verify_advisory_lock", new_callable=AsyncMock, return_value=True),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
        ):
            await consumer._process_group((1, "schema-1"), batches)
        return statuses

    @pytest.mark.asyncio
    async def test_a_set_is_loaded_once_and_every_member_gets_its_statuses(self):
        # Recovery, the claim gates and the reconcile sweeps all read per-batch status rows, so a
        # member left without them would look unclaimed or stranded.
        loaded: list[list[int]] = []

        async def process_batches(batches, verify_ownership=None):
            loaded.append([b.batch_index for b in batches])

        process_batch = AsyncMock()
        consumer = self._consumer(process_batches, process_batch)
        batches = _run_batches(3)

        statuses = await self._run_group(consumer, batches)

        assert loaded == [[0, 1, 2]]
        process_batch.assert_not_called()
        assert statuses == [*[(b.id, "executing", 1) for b in batches], *[(b.id, "succeeded", 1) for b in batches]]

    @pytest.mark.asyncio
    async def test_every_member_of_a_loading_set_is_marked_on_shutdown(self):
        # A shutdown cuts off every member of the set, so each one must carry the marker.
        executing_while_loading: list[ExecutingAttempt] = []
        process_batch = AsyncMock()

        async def process_batches(batches, verify_ownership=None):
            executing_while_loading.extend(consumer._executing.values())

        consumer = self._consumer(process_batches, process_batch)
        batches = _run_batches(3)

        await self._run_group(consumer, batches)

        assert executing_while_loading == [
            ExecutingAttempt(batch_id=b.id, batch_created_at=b.created_at, attempt=1) for b in batches
        ]
        assert consumer._executing == {}

    @pytest.mark.parametrize(
        "error,expected_latest_attempt,expected_status_attempt",
        [
            # Declined before writing: the members are loaded as they are.
            (CoalescingDeclined("schemas differ"), 0, 1),
            # Failed after the write may have landed: each member is a redelivery, so its own
            # idempotency check scans the commit history for the set's write.
            (RuntimeError("merge blew up"), 1, 2),
        ],
        ids=["declined", "failed"],
    )
    @pytest.mark.asyncio
    async def test_a_set_that_cannot_load_falls_back_to_its_members(
        self, error: Exception, expected_latest_attempt: int, expected_status_attempt: int
    ):
        process_batches = AsyncMock(side_effect=error)
        seen: list[tuple[str, int, int]] = []

        async def process_batch(batch, verify_ownership=None):
            seen.append((batch.run_uuid, batch.batch_index, batch.latest_attempt))

        consumer = self._consumer(process_batches, process_batch)
        # A set that spans runs falls back run by run, each member under its own identity.
        batches = _run_batches(1, run_uuid="run-1", start=4) + _run_batches(1, run_uuid="run-2", is_resume=True)

        statuses = await self._run_group(consumer, batches)

        assert seen == [("run-1", 4, expected_latest_attempt), ("run-2", 0, expected_latest_attempt)]
        # The set's own executing rows come first; each member then goes through the single-batch
        # transitions, at the same attempt when nothing was written and at the next one otherwise.
        assert statuses == [
            (batches[0].id, "executing", 1),
            (batches[1].id, "executing", 1),
            (batches[0].id, "executing", expected_status_attempt),
            (batches[0].id, "succeeded", expected_status_attempt),
            (batches[1].id, "executing", expected_status_attempt),
            (batches[1].id, "succeeded", expected_status_attempt),
        ]

    @pytest.mark.parametrize(
        "error",
        [CoalescingDeclined("schemas differ"), RuntimeError("merge blew up")],
        ids=["declined", "failed"],
    )
    @pytest.mark.asyncio
    async def test_a_set_that_cannot_load_during_shutdown_starts_no_new_attempts(self, error: Exception):
        # The shutdown marker covers only the set's own attempts, so a fallback delivery that
        # started in the drain would use a retry when the drain cancels it.
        process_batch = AsyncMock()

        async def process_batches(batches, verify_ownership=None):
            consumer._shutdown.set()
            raise error

        consumer = self._consumer(process_batches, process_batch)
        batches = _run_batches(2)

        statuses = await self._run_group(consumer, batches)

        process_batch.assert_not_called()
        assert statuses == [(b.id, "executing", 1) for b in batches]

    @pytest.mark.asyncio
    async def test_a_set_whose_post_write_status_update_fails_falls_back_to_its_members(self):
        # The set's write (process_batches) already landed; only the bookkeeping status update
        # after it crashes (e.g. a dropped queue-DB connection). This must not bubble out of the
        # group unhandled — it falls back to the single-batch path, same as a set that never
        # wrote in the first place, so the already-established retry classification applies
        # instead of an unconditional captured exception.
        loaded: list[list[int]] = []

        async def process_batches(batches, verify_ownership=None):
            loaded.append([b.batch_index for b in batches])

        process_batch = AsyncMock()
        consumer = self._consumer(process_batches, process_batch)
        batches = _run_batches(2)

        statuses: list[_BatchStatus] = []
        raised = False

        async def record_status(conn, *, batch_id, job_state, attempt, **kwargs):
            nonlocal raised
            if job_state == "succeeded" and not raised:
                raised = True
                raise psycopg.errors.ProtocolViolation("server conn crashed?")
            statuses.append(_BatchStatus(batch_id, job_state, attempt))
            return True

        with (
            patch(f"{self._CONSUMER_QUEUE}.update_status_unless_failed", side_effect=record_status),
            patch(f"{self._CONSUMER_QUEUE}.unlock_for_batches", new_callable=AsyncMock),
            patch(f"{self._CONSUMER_QUEUE}.verify_advisory_lock", new_callable=AsyncMock, return_value=True),
            patch.object(DeltaBatchConsumerAdapter, "should_process_batch", new_callable=AsyncMock, return_value=True),
            patch.object(consumer, "_connect", new_callable=AsyncMock, return_value=_make_healthy_conn()),
            patch(f"{batch_consumer_module.__name__}.capture_exception") as mock_capture,
        ):
            await consumer._process_group((1, "schema-1"), batches)

        assert loaded == [[0, 1]]  # the set loaded exactly once despite the later crash
        # Every batch still reaches a terminal "succeeded" status via the single-batch fallback.
        assert [s.job_state for s in statuses if s.batch_id == batches[0].id][-1] == "succeeded"
        assert [s.job_state for s in statuses if s.batch_id == batches[1].id][-1] == "succeeded"
        # A transient queue-DB blip during bookkeeping must not reach error tracking.
        mock_capture.assert_not_called()

    @pytest.mark.asyncio
    async def test_without_a_set_loader_every_batch_is_single(self):
        process_batch = AsyncMock()
        consumer = self._consumer(None, process_batch)

        await self._run_group(consumer, _run_batches(3))

        assert process_batch.await_count == 3


class TestBatchPhaseTracking:
    def test_phase_gauges_follow_the_batch_bound_to_the_processing_context(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase
        from products.warehouse_sources_queue.backend.core.batch_phase import (
            BATCH_PHASE_AGE_SECONDS_MAX,
            BATCHES_IN_PHASE,
        )

        consumer = _make_consumer()
        consumer._health_reporter = lambda: None
        batch = _make_batch()

        with consumer._batch_log_context(batch, attempt=1):
            report_phase("read")
            consumer._report_health()
            assert BATCHES_IN_PHASE.labels(phase="read")._value.get() == 1
            assert BATCHES_IN_PHASE.labels(phase="claimed")._value.get() == 0
            assert BATCH_PHASE_AGE_SECONDS_MAX.labels(phase="read")._value.get() >= 0

        consumer._report_health()
        assert BATCHES_IN_PHASE.labels(phase="read")._value.get() == 0
        assert BATCH_PHASE_AGE_SECONDS_MAX.labels(phase="read")._value.get() == 0

        report_phase("write")
        consumer._report_health()
        assert BATCHES_IN_PHASE.labels(phase="write")._value.get() == 0

    @pytest.mark.parametrize(
        "ticks, expected_dumps",
        [
            pytest.param(["a"], 1, id="first_trip_dumps"),
            pytest.param(["a", "a", "a"], 1, id="same_batch_dumps_once"),
            pytest.param(["a", "b"], 2, id="different_batch_dumps_again"),
        ],
    )
    def test_watchdog_trip_dumps_thread_stacks_once_per_stuck_batch(
        self, ticks: list[str], expected_dumps: int
    ) -> None:
        consumer = _make_consumer(stuck_batch_timeout_seconds=0.0)
        consumer._health_reporter = lambda: None

        with patch.object(batch_consumer_module.faulthandler, "dump_traceback") as dump:
            for batch_id in ticks:
                consumer._inflight_started = {batch_id: time.monotonic() - 10}
                consumer._report_health()

        assert dump.call_count == expected_dumps
        for call in dump.call_args_list:
            assert call.kwargs == {"file": sys.stderr, "all_threads": True}

    def test_watchdog_trip_names_the_phase_the_batch_stopped_in(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase

        consumer = _make_consumer(stuck_batch_timeout_seconds=0.0)
        calls: list[int] = []
        consumer._health_reporter = lambda: calls.append(1)
        batch = _make_batch()

        with consumer._batch_log_context(batch, attempt=1), patch.object(batch_consumer_module, "logger") as logger:
            report_phase("write")
            consumer._report_health()

        assert calls == []  # tripped: liveness withheld
        tripped = [c for c in logger.error.call_args_list if "stuck_batch_watchdog_tripped" in c.args[0]]
        assert len(tripped) == 1
        kwargs = tripped[0].kwargs
        assert kwargs.get("batch_id") == batch.id
        assert kwargs.get("phase") == "write"
        assert kwargs.get("phase_seconds") is not None
