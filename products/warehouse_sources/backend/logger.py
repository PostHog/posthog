"""Loggers for warehouse sources: internal lines for us, and customer lines for the sync's log.

Neither depends on how the pod configured structlog, so both behave the same in Temporal workers and in
the queue consumers.
"""

import datetime as dt
from typing import Any, Literal

import structlog

from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_LOG_ENTRIES

from products.warehouse_sources.backend.temporal.data_imports.sources.common.job_context import current_job_context

# The sync log viewer reads `log_entries` by this source, the schema id and the workflow run id.
SYNC_LOG_SOURCE = "external_data_jobs"

Level = Literal["info", "warning", "error"]


def get_internal_logger(name: str) -> Any:
    """A logger whose lines go to stdout only, so they never reach a customer."""
    # The flags select a write-only logger under the Temporal logger factory. Django's stdlib factory ignores them.
    return structlog.get_logger(name, True, False)


class CustomerLogger:
    """Writes lines to the customer's sync log, and a copy to stdout.

    Write each line so the customer can act on it or follow the sync. Diagnostics go on the internal logger.
    A line is attributed to the `JobContext` bound for the current sync, and is only written to stdout when
    no sync is bound.
    """

    def __init__(self) -> None:
        self._stdout = get_internal_logger(__name__)

    def info(self, message: str) -> None:
        self._log("info", message)

    def warning(self, message: str) -> None:
        self._log("warning", message)

    def error(self, message: str) -> None:
        self._log("error", message)

    def _log(self, level: Level, message: str) -> None:
        sent = self._send(level, message)
        getattr(self._stdout, level)(message, customer_log=True, customer_log_sent=sent)

    def _send(self, level: Level, message: str) -> bool:
        job = current_job_context()
        if job is None or job.workflow_run_id is None:
            return False

        entry = {
            "team_id": job.team_id,
            "log_source": SYNC_LOG_SOURCE,
            "log_source_id": job.external_data_schema_id,
            "instance_id": job.workflow_run_id,
            "timestamp": dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
            "level": level,
            "message": message,
        }
        try:
            get_producer(topic=KAFKA_LOG_ENTRIES).produce(topic=KAFKA_LOG_ENTRIES, data=entry)
        except Exception:
            self._stdout.exception("Failed to send a customer sync log line")
            return False
        return True


def get_customer_logger() -> CustomerLogger:
    return CustomerLogger()
