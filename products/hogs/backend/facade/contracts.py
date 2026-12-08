from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import JsonValue

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum


class HogGoalDirection(LabeledStrEnum):
    UP = "up", "Higher is better"
    DOWN = "down", "Lower is better"


class HogReportStep(LabeledStrEnum):
    LOOK_DEEPER = "look_deeper", "Check the report"
    CHANGE_PRODUCT = "change_product", "Propose a product change"
    ASK_PERSON = "ask_person", "Ask a question"


class HogGoalTrendDirection(LabeledStrEnum):
    BETTER = "better", "Better"
    WORSE = "worse", "Worse"
    FLAT = "flat", "Flat"
    LEARNING = "learning", "Learning"
    UNKNOWN = "unknown", "Unknown"


class HogGoalTrendUnit(LabeledStrEnum):
    COUNT = "count", "Count"
    PERCENT = "percent", "Percent"


class HogGoalRole(LabeledStrEnum):
    PRIMARY = "primary", "Primary"
    SECONDARY = "secondary", "Secondary"


class HogGoalPeriod(LabeledStrEnum):
    DAY = "day", "Day"
    WEEK = "week", "Week"
    MONTH = "month", "Month"


class HogGoalRhythmSource(LabeledStrEnum):
    DERIVED = "derived", "Derived"
    PERSON = "person", "Person"


class HogGoalResearchMode(LabeledStrEnum):
    RECOVER = "recover", "Recover"
    EXPLAIN = "explain", "Explain"
    OPPORTUNITY = "opportunity", "Opportunity"
    MEASURE = "measure", "Measure"


class HogGoalResearchStatus(LabeledStrEnum):
    PENDING = "pending", "Pending"
    SUBMITTED = "submitted", "Submitted"
    NO_FINDING = "no_finding", "No finding"
    FAILED = "failed", "Failed"
    STOPPED = "stopped", "Stopped"
    RECORD_REFUSED = "record_refused", "Record refused"


class HogGoalProductEffect(LabeledStrEnum):
    MOVES_MEASURE = "moves_measure", "Moves the measure"
    FIXES_TRACKING = "fixes_tracking", "Restores missing events"
    ADDS_DATA = "adds_data", "Adds data for a later check"


@frozen
class HogReportProductChange:
    text: str
    effect: HogGoalProductEffect
    basis_id: str


@frozen
class HogReportNextStep:
    next_step: HogReportStep
    text: str | None = None
    product_change: HogReportProductChange | None = None


class HogFactOrigin(LabeledStrEnum):
    OWNER_SAID = "owner_said", "Stated by the owner"
    DATA = "data", "Found in data"


class HogResearchBasis(LabeledStrEnum):
    DATA = "data", "Data"
    OWNER_STATEMENT = "owner_statement", "Owner statement"
    BOTH = "both", "Data and an owner statement"


class HogPermissionValue(LabeledStrEnum):
    ALLOW = "Allow", "Allow"
    ASK = "Ask", "Ask"
    DENY = "Deny", "Deny"


class HogChatEditKind(LabeledStrEnum):
    MISSION = "SetMission", "Save an ongoing mission"
    EDIT_GOAL = "EditGoal", "Edit a goal"
    SET_GOAL_ROLE = "SetGoalRole", "Set a goal role"
    SET_GOAL_RHYTHM = "SetGoalRhythm", "Set a goal rhythm"
    REMOVE_GOAL = "RemoveGoal", "Remove a goal"
    DISMISS_GOAL_RHYTHM = "DismissGoalRhythm", "Dismiss a rhythm suggestion"
    ACCEPT_GOAL_BASELINE = "AcceptGoalBaseline", "Accept a goal baseline"
    REMOVE_FACT = "RemoveFact", "Remove a fact"
    RESTORE_FACT = "RestoreFact", "Restore a fact"
    REMOVE_SOURCE = "RemoveContextSource", "Unlink a source"
    RENAME = "RenameTopic", "Rename the Hog"
    ICON = "SetTopicIcon", "Set the Hog's portrait"
    BUDGET = "SetBudget", "Set a lower weekly budget"
    PERMISSION = "SetPermission", "Make a permission stricter"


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
    scout_cost_known: bool = True


@frozen
class CommandOutcome:
    status: Literal["applied", "retry", "rejected", "closed"]
    id: UUID
    topic: UUID | None = None
    revision: int | None = None
    reason: str | None = None
    closure: dict[str, JsonValue] | None = None


@frozen
class ChangesPage:
    topics: list[dict[str, JsonValue]]
    cursor: int
    more: bool
    live_scouts: dict[str, list[str]]


@frozen
class RuleOptions:
    actions: tuple[str, ...]
    reply_action_pattern: str
    unsupported_message: str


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
