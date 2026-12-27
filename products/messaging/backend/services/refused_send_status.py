import json
from collections.abc import Sequence
from datetime import UTC, datetime
from time import time
from typing import TypedDict
from uuid import UUID

import structlog

from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_EMAIL_STATUS
from posthog.uuidt import UUIDT

logger = structlog.get_logger(__name__)

_STATUS_AT_BITS = 48
_QUEUED_RANK = 0
_FAILED_RANK = 2


class _StatusRow(TypedDict):
    team_id: int
    message_id: str
    status: str
    version: str
    created_at: str
    status_at: str
    reason: str
    recipient: str
    function_id: str
    sending_domain: str


def record_refused_sends(team_id: int, workflow_id: UUID, recipients: Sequence[str], reason: str) -> None:
    try:
        producer = get_producer(topic=KAFKA_EMAIL_STATUS)
        for recipient in recipients:
            rows = _refused_send_rows(team_id, workflow_id, recipient, reason, now_ms=int(time() * 1000))
            try:
                producer.produce(
                    topic=KAFKA_EMAIL_STATUS,
                    data=rows,
                    key=rows[0]["message_id"],
                    value_serializer=_json_each_row,
                )
            except Exception as e:
                _log_failure(team_id, reason, e)
    except Exception as e:
        _log_failure(team_id, reason, e)


def _refused_send_rows(
    team_id: int, workflow_id: UUID, recipient: str, reason: str, *, now_ms: int
) -> list[_StatusRow]:
    message_id = str(UUIDT(unix_time_ms=now_ms))
    at = _clickhouse_time(now_ms)
    return [
        {
            "team_id": team_id,
            "message_id": message_id,
            "status": status,
            "version": str((rank << _STATUS_AT_BITS) + now_ms),
            "created_at": at,
            "status_at": at,
            "reason": row_reason,
            "recipient": recipient,
            "function_id": str(workflow_id),
            "sending_domain": "",
        }
        for status, rank, row_reason in (("failed", _FAILED_RANK, reason), ("queued", _QUEUED_RANK, ""))
    ]


# ClickHouse reads a JSONEachRow message of two rows as both rows, so a refused send's failed and queued rows land
# together or not at all, and the log never lists a refused send as queued.
def _json_each_row(rows: list[_StatusRow]) -> bytes:
    return b"\n".join(json.dumps(row).encode() for row in rows)


def _log_failure(team_id: int, reason: str, error: Exception) -> None:
    logger.warning(
        "transactional_email_refused_send_rows_failed", team_id=team_id, reason=reason, error=type(error).__name__
    )


def _clickhouse_time(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%d %H:%M:%S") + f".{ms % 1000:03d}000"
