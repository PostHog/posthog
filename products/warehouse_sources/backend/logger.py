"""Loggers for warehouse sources: internal lines for us, and customer lines for the sync's log.

Neither depends on how the pod configured structlog, so both behave the same in Temporal workers and in
the queue consumers.
"""

import logging
import datetime as dt
from typing import Any

import structlog
from structlog.types import EventDict, FilteringBoundLogger, WrappedLogger

from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_LOG_ENTRIES

from products.warehouse_sources.backend.temporal.data_imports.sources.common.job_context import current_job_context

# The sync log viewer reads `log_entries` by this source, the schema id and the workflow run id.
SYNC_LOG_SOURCE = "external_data_jobs"
# The end of a sync waits at most this long for its customer lines to reach Kafka.
FLUSH_TIMEOUT_SECONDS = 5.0


def get_internal_logger(name: str) -> FilteringBoundLogger:
    """A logger whose lines go to stdout only, so they never reach a customer."""
    # The flags select a write-only logger under the Temporal logger factory. Django's stdlib factory ignores them.
    return structlog.get_logger(name, True, False)


_internal = get_internal_logger(__name__)


def copy_to_stdout(_logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    getattr(_internal, method_name)(event_dict["event"], customer_log=True)
    return event_dict


def _with_batch_marker(message: str) -> str:
    # Parallel CDC batches of one sync write the same lines, so the sync log tells them apart by resource and batch.
    # Kept in step with the marker that `LogMessagesRenderer` in posthog/temporal/common/logger.py appends.
    bound = structlog.contextvars.get_contextvars()
    resource = bound.get("resource_name") or bound.get("resource")
    if resource:
        message = f"{message} [{resource}]"
    batch_index = bound.get("batch_index")
    if batch_index is not None:
        message = f"{message} #{batch_index}"
    return message


def to_log_entry(_logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Turns a customer line into the `log_entries` row of the sync bound to the current context."""
    job = current_job_context()
    if job is None or job.workflow_run_id is None:
        raise structlog.DropEvent
    return {
        "team_id": job.team_id,
        "log_source": SYNC_LOG_SOURCE,
        "log_source_id": job.external_data_schema_id,
        "instance_id": job.workflow_run_id,
        "timestamp": dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
        "level": method_name,
        "message": _with_batch_marker(event_dict["event"]),
    }


class _LogEntriesSink:
    """Queues each row in the Kafka client's buffer, which a background thread of the client sends."""

    def _produce(self, **entry: Any) -> None:
        try:
            get_producer(topic=KAFKA_LOG_ENTRIES).produce(topic=KAFKA_LOG_ENTRIES, data=entry)
        except Exception:
            _internal.exception("Failed to send a customer sync log line")

    info = warning = error = _produce


_sync_log: FilteringBoundLogger = structlog.wrap_logger(
    _LogEntriesSink(),
    processors=[copy_to_stdout, to_log_entry],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
)


class CustomerLogger:
    """Writes lines to the customer's sync log, and a copy to stdout.

    Write each line so the customer can act on it or follow the sync. Diagnostics go on the internal logger.
    A line is attributed to the `JobContext` bound for the current sync, and is only written to stdout when
    no sync is bound.
    """

    def info(self, message: str) -> None:
        _sync_log.info(message)

    def warning(self, message: str) -> None:
        _sync_log.warning(message)

    def error(self, message: str) -> None:
        _sync_log.error(message)


def get_customer_logger() -> CustomerLogger:
    return CustomerLogger()


def flush_customer_log(timeout_seconds: float = FLUSH_TIMEOUT_SECONDS) -> None:
    """Waits for buffered customer lines to reach Kafka. Call it when a sync's work ends, so a shutdown loses none."""
    try:
        undelivered = get_producer(topic=KAFKA_LOG_ENTRIES).flush(timeout=timeout_seconds)
    except Exception:
        _internal.exception("Failed to flush customer sync log lines")
        return
    if undelivered:
        _internal.warning("Customer sync log lines were not delivered before the flush timed out", count=undelivered)
