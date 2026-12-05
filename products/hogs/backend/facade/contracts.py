from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import JsonValue

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum


class HogGoalDirection(LabeledStrEnum):
    UP = "up", "Higher is better"
    DOWN = "down", "Lower is better"


class HogGoalTrendDirection(LabeledStrEnum):
    BETTER = "better", "Better"
    WORSE = "worse", "Worse"
    FLAT = "flat", "Flat"
    UNKNOWN = "unknown", "Unknown"


@frozen
class GoalCheckResult:
    checked: int
    updated: int
    investigations: int


@frozen
class TopicDetails:
    id: UUID
    title: str
    mission: str
    conversation_id: UUID | None
    created_at: datetime


@frozen
class TopicBudget:
    spent_usd: float
    limit_usd: float | None
    complete: bool
    week_start: datetime
    resets_at: datetime


@frozen
class CommandOutcome:
    status: Literal["applied", "retry", "rejected"]
    id: UUID
    topic: UUID | None = None
    revision: int | None = None
    reason: str | None = None


@frozen
class ChangesPage:
    topics: list[dict[str, JsonValue]]
    cursor: int
    more: bool


@frozen
class RuleOptions:
    actions: tuple[str, ...]
    reply_action_pattern: str
    unsupported_message: str


@frozen
class SetupLimits:
    goals: int
    sources: int
    facts: int
    scouts: int


@frozen
class FileData:
    contents: bytes
    revision: int
    competing_with: int | None


@frozen
class RoutineDetails:
    manual_run_allowed: bool
    enabled: bool
    trigger: str


@frozen
class SourceCandidate:
    connection: str
    kind: str
    key: str
    label: str
    detail: str = ""


@frozen
class SourceProvider:
    id: int
    provider: str
    name: str


@frozen
class SourceServer:
    host: str
    name: str
    connection: str
    installation_id: str
    tool: str | None


@frozen
class ServerSearch:
    status: str
    detail: str
    tool: str | None
    items: list[SourceCandidate]
