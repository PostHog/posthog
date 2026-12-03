from collections.abc import Sequence
from datetime import UTC, datetime
from time import monotonic, time
from typing import Any
from uuid import UUID

import structlog

from posthog.kafka_client.client import ProduceResult
from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_EMAIL_STATUS
from posthog.uuidt import UUIDT

logger = structlog.get_logger(__name__)

_STATUS_AT_BITS = 48
_QUEUED_RANK = 0
_FAILED_RANK = 2
_DELIVERY_WAIT_SECONDS = 1.0


def record_refused_sends(team_id: int, workflow_id: UUID, recipients: Sequence[str], reason: str) -> None:
    def produce(row: dict[str, Any]) -> ProduceResult | None:
        try:
            return producer.produce(topic=KAFKA_EMAIL_STATUS, data=row, key=row["message_id"])
        except Exception as e:
            logger.warning(
                "transactional_email_refused_send_rows_failed", team_id=team_id, reason=reason, error=type(e).__name__
            )
            return None

    try:
        producer = get_producer(topic=KAFKA_EMAIL_STATUS)
        sends = [
            (failed_row, queued)
            for failed, queued in (
                _refused_send_rows(team_id, workflow_id, recipient, reason, now_ms=int(time() * 1000))
                for recipient in recipients
            )
            if (failed_row := produce(failed)) is not None
        ]
        deadline = monotonic() + _DELIVERY_WAIT_SECONDS
        while not all(row.done() for row, _ in sends) and (remaining := deadline - monotonic()) > 0:
            producer.poll(min(remaining, 0.1))
        unconfirmed = 0
        for failed_row, queued in sends:
            if _delivered(failed_row):
                produce(queued)
            else:
                unconfirmed += 1
        if unconfirmed:
            logger.warning(
                "transactional_email_refused_send_rows_unconfirmed", team_id=team_id, reason=reason, count=unconfirmed
            )
    except Exception as e:
        logger.warning(
            "transactional_email_refused_send_rows_failed", team_id=team_id, reason=reason, error=type(e).__name__
        )


def _refused_send_rows(
    team_id: int, workflow_id: UUID, recipient: str, reason: str, *, now_ms: int
) -> list[dict[str, Any]]:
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


def _delivered(result: ProduceResult) -> bool:
    try:
        result.get(timeout=0)
    except Exception:
        return False
    return True


def _clickhouse_time(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%d %H:%M:%S") + f".{ms % 1000:03d}000"
