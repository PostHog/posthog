"""The values that the space services hand to the API layer, and the errors they raise.

The API layer turns each value into a response and each error into a status code. The services
never build a response themselves.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.models import User


@frozen
class GoalDraft:
    """A goal as a caller writes it. The insight is named by its short ID."""

    text: str
    insight_short_id: str | None = None


@frozen
class GoalInsight:
    short_id: str
    name: str
    url: str


@frozen
class Goal:
    id: UUID
    text: str
    position: int
    # None when the goal has no insight, or when the reader cannot view the insight.
    insight: GoalInsight | None


@frozen
class SpaceCounts:
    open_reports: int = 0
    scouts: int = 0
    open_specs: int = 0


@frozen
class Space:
    id: UUID
    name: str
    description: str
    collection_id: UUID
    collection_path: str
    context_notebook_short_id: str | None
    goals: list[Goal]
    counts: SpaceCounts
    created_by: User | None
    created_at: datetime
    updated_at: datetime


@frozen
class SpaceContext:
    notebook_short_id: str
    markdown: str
    version: int
    updated_at: datetime
    updated_by: User | None


@frozen
class MemoryEntry:
    key: str
    content: str
    kind: Literal["learned", "other"]
    scout_name: str | None
    updated_at: datetime


@frozen
class SpecProposer:
    kind: Literal["person", "scout"]
    name: str


@frozen
class SpecEvidence:
    report_id: UUID
    title: str | None
    status: str


@frozen
class Spec:
    id: UUID
    title: str
    state: str
    owner: User | None
    proposed_by: SpecProposer
    evidence: list[SpecEvidence]
    notebook_short_id: str
    body_version: int
    created_at: datetime
    updated_at: datetime
    # Set on a read of one spec. None in a list.
    body_markdown: str | None = None

    @property
    def evidence_count(self) -> int:
        return len(self.evidence)


@frozen
class SpecChanges:
    """The fields of a spec that one update sets. A field left as None keeps its value."""

    title: str | None = None
    body_markdown: str | None = None
    # Required with `body_markdown`: the body version the caller read.
    base_version: int | None = None
    state: str | None = None
    evidence_report_ids: list[UUID] | None = None
    owner_id: int | None = None
    # `owner_id` cannot tell "keep the owner" from "remove the owner", so removal has its own flag.
    clear_owner: bool = False


@frozen
class OpenSpec:
    id: UUID
    title: str
    state: str


@frozen
class ScoutSpace:
    """A space as the scout that runs in it reads it: the whole context document, not a link to it."""

    id: UUID
    name: str
    description: str
    goals: list[Goal]
    context_markdown: str
    context_version: int
    open_specs: list[OpenSpec]


@frozen
class ScoutDraft:
    """A scout that the first-space setup creates and puts in the new space."""

    display_name: str
    instructions: str
    tags: list[str]


@frozen
class FirstSpaceSetup:
    """Everything the first-space scout decided, written in one call."""

    name: str
    description: str
    goals: list[GoalDraft]
    context_markdown: str
    attach_scouts: list[str]
    create_scouts: list[ScoutDraft]
    report_ids: list[UUID]


@frozen
class FirstSpaceRequest:
    """Who asked for a first space, whether their credential may create scouts, and whether the scout could write.

    The dispatch carries it into the run's metadata, so it stays fixed for the run whatever
    happens to the shared scout config later.
    """

    requester_id: int
    may_create_scouts: bool
    emit: bool


@frozen
class SetupStatus:
    status: Literal["none", "running", "done", "failed"]
    run_id: UUID | None = None
    space_id: UUID | None = None


class SpaceError(Exception):
    """Base class of the errors a space service raises for the API layer to report."""


class NoSpace(SpaceError):
    """The scout that the run belongs to is in no space."""


class VersionConflict(SpaceError):
    """A document changed after the caller read it. Carries the version to read again."""

    def __init__(self, current_version: int) -> None:
        super().__init__(f"The document is at version {current_version}.")
        self.current_version = current_version


class ContextConflict(VersionConflict):
    pass


class SpecConflict(VersionConflict):
    pass


class InvalidSpecTransition(SpaceError):
    def __init__(self, current: str, requested: str) -> None:
        super().__init__(f"A spec cannot move from {current} to {requested}.")
        self.current = current
        self.requested = requested


class SetupRefused(SpaceError):
    """A first-space setup cannot start or cannot be written. The message says why."""

    def __init__(self, message: str, *, code: str = "setup_refused") -> None:
        super().__init__(message)
        self.code = code
