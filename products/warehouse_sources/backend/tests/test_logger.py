from typing import Any

from unittest import mock

from posthog.kafka_client.topics import KAFKA_LOG_ENTRIES

from products.warehouse_sources.backend.logger import get_customer_logger
from products.warehouse_sources.backend.temporal.data_imports.sources.common.job_context import scoped_job_context


class RecordingProducer:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self._error = error

    def produce(self, topic: str, data: dict[str, Any], **_: Any) -> None:
        if self._error is not None:
            raise self._error
        self.sent.append((topic, data))


def _sync(**overrides: Any):
    return scoped_job_context(
        **{
            "team_id": 7,
            "source_type": "Postgres",
            "external_data_source_id": "source-1",
            "external_data_schema_id": "schema-1",
            "external_data_job_id": "job-1",
            "workflow_run_id": "run-1",
            **overrides,
        }
    )


def _patched(producer: RecordingProducer):
    return mock.patch("products.warehouse_sources.backend.logger.get_producer", return_value=producer)


def test_customer_line_lands_where_the_sync_log_viewer_reads_it() -> None:
    producer = RecordingProducer()

    with _patched(producer), _sync():
        get_customer_logger().warning("Column 'payload' was not synced")

    assert len(producer.sent) == 1
    topic, entry = producer.sent[0]
    assert topic == KAFKA_LOG_ENTRIES
    assert {k: v for k, v in entry.items() if k != "timestamp"} == {
        "team_id": 7,
        "log_source": "external_data_jobs",
        "log_source_id": "schema-1",
        "instance_id": "run-1",
        "level": "warning",
        "message": "Column 'payload' was not synced",
    }


def test_customer_line_without_a_bound_sync_is_not_sent() -> None:
    producer = RecordingProducer()

    with _patched(producer), _sync(workflow_run_id=None):
        get_customer_logger().info("Sync started")
    with _patched(producer):
        get_customer_logger().info("Sync started")

    assert producer.sent == []


def test_failed_send_does_not_raise() -> None:
    with _patched(RecordingProducer(error=BufferError("queue full"))), _sync():
        get_customer_logger().error("Sync failed")
