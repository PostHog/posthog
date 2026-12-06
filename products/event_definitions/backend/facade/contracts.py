"""Contract types for event_definitions.

Frozen dataclasses that cross the event_definitions boundary. No Django imports.
"""

from dataclasses import field
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic.dataclasses import dataclass

from .enums import PropertyDefinitionType, PropertyType

# The definition tables that have a team-scoped metadata copy
DefinitionKind = Literal["event", "property"]


@dataclass(frozen=True)
class DefinitionMetadata:
    """The fields people edit on a definition. A definition nobody edited has these defaults."""

    definition_id: UUID
    description: str | None = None
    updated_at: datetime | None = None
    updated_by_id: int | None = None
    verified: bool = False
    verified_at: datetime | None = None
    verified_by_id: int | None = None
    hidden: bool | None = False
    # Event definitions only
    owner_id: int | None = None
    default_columns: tuple[str, ...] | None = None


@dataclass(frozen=True)
class DefinitionMetadataChange:
    """One write to a definition's metadata.

    `metadata` maps metadata fields to their new values, with foreign keys by id (`owner_id`).
    `definition` maps fields of the definition row itself: the write sets only those columns.
    """

    metadata: dict[str, object]
    definition: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class DefinitionMetadataWrite:
    """A definition's metadata before and after one write."""

    before: DefinitionMetadata
    after: DefinitionMetadata


@dataclass(frozen=True)
class PlaceholderEventDefinition:
    """An event definition to create before ingestion has seen the event."""

    name: str
    description: str | None = None


@dataclass(frozen=True)
class PropertyDefinition:
    id: UUID
    team_id: int
    project_id: int | None
    name: str
    type: PropertyDefinitionType
    # Set only for `PropertyDefinitionType.GROUP`.
    group_type_index: int | None
    property_type: PropertyType | None
    is_numerical: bool


@dataclass(frozen=True)
class EventMetadataSummary:
    """What people wrote about an event definition."""

    name: str
    description: str
    hidden: bool
