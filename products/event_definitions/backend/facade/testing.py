"""Test-support facade for event_definitions.

Suites outside this product plant and read definition rows through here instead of importing the
models.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from ..logic.definition_metadata import update_definition_metadata
from ..models.event_definition import EventDefinition as EventDefinitionModel
from ..models.event_property import EventProperty as EventPropertyModel
from ..models.property_definition import PropertyDefinition as PropertyDefinitionModel
from . import contracts
from .enums import PropertyDefinitionType, PropertyType

__all__ = [
    "create_event_definition",
    "create_property_definition",
    "find_property_definitions",
    "property_definition_exists",
    "set_definition_metadata",
    "set_property_type",
]


def _to_property_definition(instance: PropertyDefinitionModel) -> contracts.PropertyDefinition:
    return contracts.PropertyDefinition(
        id=instance.id,
        team_id=instance.team_id,
        project_id=instance.project_id,
        name=instance.name,
        type=PropertyDefinitionType(instance.type),
        group_type_index=instance.group_type_index,
        property_type=PropertyType(instance.property_type) if instance.property_type else None,
        is_numerical=instance.is_numerical,
    )


def create_property_definition(
    *,
    team_id: int,
    name: str,
    type: PropertyDefinitionType = PropertyDefinitionType.EVENT,
    property_type: PropertyType | None = None,
    group_type_index: int | None = None,
    is_numerical: bool = False,
    project_id: int | None = None,
) -> contracts.PropertyDefinition:
    """Create a property definition. `project_id` stays empty unless given, as ingestion leaves it on older rows."""
    instance = PropertyDefinitionModel.objects.create(
        team_id=team_id,
        project_id=project_id,
        name=name,
        type=type,
        property_type=property_type,
        group_type_index=group_type_index,
        is_numerical=is_numerical,
    )
    return _to_property_definition(instance)


def create_event_definition(
    *, team_id: int, name: str, project_id: int | None = None, last_seen_at: datetime | None = None
) -> UUID:
    """Create an event definition and return its id."""
    return EventDefinitionModel.objects.create(
        team_id=team_id, project_id=project_id, name=name, last_seen_at=last_seen_at
    ).id


def property_definition_exists(*, team_id: int, name: str) -> bool:
    """Whether the team has a definition of any type with this name."""
    return PropertyDefinitionModel.objects.filter(team_id=team_id, name=name).exists()


def set_property_type(*, team_id: int, name: str, property_type: PropertyType | None) -> None:
    """Change the value type of the team's only definition with this name."""
    instance = PropertyDefinitionModel.objects.get(team_id=team_id, name=name)
    instance.property_type = property_type
    instance.save()


def find_property_definitions(
    *,
    team_id: int | None = None,
    project_id: int | None = None,
    name: str | None = None,
    type: PropertyDefinitionType | None = None,
    group_type_index: int | None = None,
) -> list[contracts.PropertyDefinition]:
    """The definitions that match every filter given, ordered by name. A filter left as None matches anything."""
    filters = {
        "team_id": team_id,
        "project_id": project_id,
        "name": name,
        "type": type,
        "group_type_index": group_type_index,
    }
    queryset = PropertyDefinitionModel.objects.filter(
        **{field: value for field, value in filters.items() if value is not None}
    )
    return [_to_property_definition(instance) for instance in queryset.order_by("name", "id")]


def set_definition_metadata(
    kind: contracts.DefinitionKind, definition_id: UUID | str, *, updated_by_id: int | None = None, **fields: Any
) -> contracts.DefinitionMetadata:
    """Write these metadata fields of one definition, as an edit would. Users go by id, e.g. `verified_by_id`."""
    written = update_definition_metadata(
        kind,
        [definition_id],
        lambda _current: contracts.DefinitionMetadataChange(metadata=fields),
        updated_by_id=updated_by_id,
    )
    return written[0].after


def create_event_property(*, team_id: int, event: str, property: str) -> None:
    """Records that the team's `event` has been seen with `property`."""
    EventPropertyModel.objects.create(team_id=team_id, event=event, property=property)
