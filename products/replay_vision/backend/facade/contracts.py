"""Data and error types that cross the replay vision boundary. No Django imports."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from posthog.dataclasses import frozen

# Capped so `replay-vision-apply-scanner-{scanner_uuid:36}-{session_id}` fits the 255-char `ReplayObservation.workflow_id` column.
MAX_SESSION_ID_LENGTH = 128

RejectionKind = Literal["not_found", "consent", "invalid", "forbidden", "rate_limited"]

NoteWriteRejection = Literal["forbidden", "not_finished"]

type JsonValue = str | int | float | bool | None | Sequence[JsonValue] | Mapping[str, JsonValue]


@dataclass(frozen=True, kw_only=True)
class StartedObservationRequest:
    request_id: UUID
    # "completed" when the session already settled, for example because it was scanned before.
    status: Literal["running", "completed"]
    # False when the idempotency key matched an earlier request and nothing new started.
    created: bool
    # The step's answer, set only when the session was already scanned, so the caller has nothing to wait for.
    result: dict[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class WorkflowInlineScan:
    scanner_type: str
    # The type's `scanner_config`, prompt included, as a saved scanner of that type carries it.
    scanner_config: dict[str, Any]


class ObservationRequestRejected(Exception):
    def __init__(self, detail: str, kind: RejectionKind) -> None:
        super().__init__(detail)
        self.detail = detail
        self.kind = kind


@frozen
class TeamTotal:
    team_id: int
    total: int


@frozen
class UnreportedSpend:
    """An org's spend that a usage report has not counted yet, through to the period end."""

    # Credits, not a rate, so billing needs no clock.
    scanner_credits: int
    backfill_credits: int
