import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

import redis.exceptions
from psycopg.pq import TransactionStatus

from posthog.redis import get_client

from products.warehouse_sources_queue.backend.core import batch_stream
from products.warehouse_sources_queue.backend.core.batch_stream import (
    BATCH_STREAM_ENTRIES_TOTAL,
    REDIS_CONNECT_TIMEOUT_SECONDS,
    REDIS_SOCKET_TIMEOUT_SECONDS,
    BatchStreamEntry,
    BatchStreamPublisher,
    error_class_from_response,
    publish_to_batch_stream,
)

STREAM_FIELDS = {
    "batch_id",
    "created_at",
    "team_id",
    "schema_id",
    "source_id",
    "run_uuid",
    "state",
    "attempt",
    "row_count",
    "byte_size",
    "sync_type",
    "ts",
    "error_class",
}


def _entry(**overrides: Any) -> BatchStreamEntry:
    params: dict[str, Any] = {
        "batch_id": "6f1c2a0e-0000-4000-8000-000000000001",
        "created_at": datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=UTC),
        "team_id": 7,
        "schema_id": "schema-1",
        "source_id": "source-1",
        "run_uuid": "run-1",
        "state": "executing",
        "attempt": 2,
        "row_count": 100,
        "byte_size": 2048,
        "sync_type": "incremental",
        "error_class": None,
        **overrides,
    }
    return BatchStreamEntry(**params)


def _conn(status: TransactionStatus = TransactionStatus.IDLE) -> Any:
    return SimpleNamespace(info=SimpleNamespace(transaction_status=status))


def _real_client() -> Any:
    return get_client(
        settings.WAREHOUSE_SOURCES_QUEUE_STREAM_REDIS_URL,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
    )


def _outcome_count(outcome: str) -> float:
    return BATCH_STREAM_ENTRIES_TOTAL.labels(outcome=outcome)._value.get()


@pytest.fixture
def stream() -> Iterator[Any]:
    client = _real_client()
    client.delete(settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME)
    yield client
    client.delete(settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME)


@pytest.fixture
def publisher() -> Iterator[BatchStreamPublisher]:
    fresh = BatchStreamPublisher(error_backoff_initial_seconds=0.0)
    with patch.object(batch_stream, "_publisher", fresh):
        yield fresh


@pytest.fixture
def flag_on() -> Iterator[Any]:
    with patch.object(batch_stream, "feature_enabled_or_false", return_value=True) as flag:
        yield flag


def _entries(publisher: BatchStreamPublisher, client: Any) -> list[dict[str, str]]:
    assert publisher.flush(5)
    return [
        {key.decode(): value.decode() for key, value in fields.items()}
        for _, fields in client.xrange(settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME)
    ]


class _GatedClient:
    """Holds the sender thread inside its first pipeline execute until the test releases it."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.entered = threading.Event()
        self.release = threading.Event()

    def pipeline(self, transaction: bool) -> Any:
        pipe = self._client.pipeline(transaction=transaction)
        real_execute = pipe.execute

        def execute() -> Any:
            self.entered.set()
            assert self.release.wait(5)
            return real_execute()

        pipe.execute = execute
        return pipe


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def pipeline(self, transaction: bool) -> Any:
        error = self._error

        class _Pipe:
            def xadd(self, *args: Any, **kwargs: Any) -> None:
                pass

            def execute(self) -> None:
                raise error

        return _Pipe()


@pytest.mark.parametrize(
    "error_response, expected",
    [
        (None, None),
        ({}, None),
        ({"error": "ReadTimeout on https://customer.example.com/api?token=abc"}, "error"),
        ({"error": "boom", "error_class": "ReadTimeoutError"}, "ReadTimeoutError"),
        ({"error": "boom", "error_class": "deltalake.DeltaError"}, "deltalake.DeltaError"),
        ({"error": "boom", "error_class": "customer@example.com leaked"}, "error"),
        ({"error": "boom", "error_class": "x" * 65}, "error"),
        ({"error": "boom", "error_class": 42}, "error"),
        ({"error": "superseded by newer attempt", "superseded": True}, "superseded"),
        ({"error": "executing interrupted by worker shutdown", "interrupted": True}, "interrupted"),
        ({"shutdown": True}, "shutdown"),
    ],
)
def test_error_class_from_response_publishes_only_short_class_names(
    error_response: dict[str, Any] | None, expected: str | None
) -> None:
    assert error_class_from_response(error_response) == expected


def test_published_entry_has_exactly_the_documented_fields(publisher, flag_on, stream) -> None:
    publish_to_batch_stream(_conn(), lambda: [_entry(error_class="ReadTimeoutError")])

    [entry] = _entries(publisher, stream)

    assert set(entry) == STREAM_FIELDS
    assert int(entry.pop("ts")) > 0
    assert entry == {
        "batch_id": "6f1c2a0e-0000-4000-8000-000000000001",
        "created_at": "2026-12-01T10:00:00.123456+00:00",
        "team_id": "7",
        "schema_id": "schema-1",
        "source_id": "source-1",
        "run_uuid": "run-1",
        "state": "executing",
        "attempt": "2",
        "row_count": "100",
        "byte_size": "2048",
        "sync_type": "incremental",
        "error_class": "ReadTimeoutError",
    }


def test_bulk_transition_publishes_every_entry_in_order(publisher, flag_on, stream) -> None:
    publish_to_batch_stream(_conn(), lambda: [_entry(batch_id=f"batch-{n}", state="failed") for n in range(1200)])

    entries = _entries(publisher, stream)

    assert [entry["batch_id"] for entry in entries] == [f"batch-{n}" for n in range(1200)]
    assert {entry["state"] for entry in entries} == {"failed"}


@pytest.mark.parametrize(
    "flag_value, redis_url",
    [
        (False, "redis://localhost:6379/"),
        (None, "redis://localhost:6379/"),
        (True, ""),
    ],
)
def test_disabled_publisher_publishes_nothing_and_builds_no_entries(
    publisher, stream, flag_value: bool | None, redis_url: str
) -> None:
    built: list[int] = []

    def build() -> list[BatchStreamEntry]:
        built.append(1)
        return [_entry()]

    with (
        override_settings(WAREHOUSE_SOURCES_QUEUE_STREAM_REDIS_URL=redis_url),
        patch.object(batch_stream, "feature_enabled_or_false", return_value=flag_value),
    ):
        publish_to_batch_stream(_conn(), build)

    assert built == []
    assert _entries(publisher, stream) == []


@pytest.mark.parametrize("status", [TransactionStatus.INTRANS, TransactionStatus.INERROR, TransactionStatus.ACTIVE])
def test_write_without_a_commit_publishes_nothing(publisher, flag_on, stream, status: TransactionStatus) -> None:
    publish_to_batch_stream(_conn(status), lambda: [_entry()])

    assert _entries(publisher, stream) == []


def test_flag_is_evaluated_once_per_cache_window() -> None:
    now = [0.0]
    publisher = BatchStreamPublisher(flag_cache_ttl_seconds=30.0, clock=lambda: now[0])

    with patch.object(batch_stream, "feature_enabled_or_false", return_value=True) as flag:
        results = [publisher.is_enabled() for _ in range(1000)]
        assert flag.call_count == 1
        flag.return_value = False
        now[0] = 31.0
        after_expiry = publisher.is_enabled()

    assert all(results)
    assert after_expiry is False
    assert flag.call_count == 2
    assert flag.call_args.kwargs["only_evaluate_locally"] is True


def test_flag_evaluation_error_reads_as_off() -> None:
    publisher = BatchStreamPublisher()

    with patch.object(batch_stream, "feature_enabled_or_false", side_effect=RuntimeError("flags down")):
        assert publisher.is_enabled() is False


@pytest.mark.parametrize(
    "error",
    [
        redis.exceptions.TimeoutError("Timeout reading from socket"),
        redis.exceptions.ConnectionError("Connection refused"),
        redis.exceptions.ResponseError("OOM command not allowed"),
    ],
)
def test_redis_error_drops_the_entries_and_the_sender_recovers(publisher, flag_on, stream, error: Exception) -> None:
    dropped_before = _outcome_count("dropped_redis_error")

    with patch.object(batch_stream, "get_client", return_value=_FailingClient(error)):
        publish_to_batch_stream(_conn(), lambda: [_entry(batch_id="lost-1"), _entry(batch_id="lost-2")])
        assert publisher.flush(5)

    publish_to_batch_stream(_conn(), lambda: [_entry(batch_id="after-recovery")])

    assert _outcome_count("dropped_redis_error") - dropped_before == 2
    assert [entry["batch_id"] for entry in _entries(publisher, stream)] == ["after-recovery"]


def test_failing_entry_builder_does_not_raise(publisher, flag_on, stream) -> None:
    def build() -> list[BatchStreamEntry]:
        raise ValueError("bad row")

    publish_to_batch_stream(_conn(), build)

    assert _entries(publisher, stream) == []


def test_full_buffer_drops_new_entries_without_blocking(flag_on, stream) -> None:
    publisher = BatchStreamPublisher(buffer_max_entries=2)
    gated = _GatedClient(_real_client())
    dropped_before = _outcome_count("dropped_buffer_full")

    with (
        patch.object(batch_stream, "_publisher", publisher),
        patch.object(batch_stream, "get_client", return_value=gated),
    ):
        publish_to_batch_stream(_conn(), lambda: [_entry(batch_id="in-flight")])
        assert gated.entered.wait(5)
        publish_to_batch_stream(_conn(), lambda: [_entry(batch_id=f"queued-{n}") for n in range(5)])
        gated.release.set()
        entries = _entries(publisher, stream)

    assert [entry["batch_id"] for entry in entries] == ["in-flight", "queued-0", "queued-1"]
    assert _outcome_count("dropped_buffer_full") - dropped_before == 3
