"""Facade for event_definitions.

The only module other products and core may import, besides `contracts`, `enums` and the
`testing` door. Functions accept and return contracts, call `logic/`, and never hand out ORM
instances or querysets.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from uuid import UUID

from ..logic import definition_metadata, event_definitions, event_property_purge, placeholder, property_definitions
from . import contracts
from .enums import PropertyDefinitionType, PropertyType


def create_placeholder_event_definitions(
    *, team_id: int, definitions: Sequence[contracts.PlaceholderEventDefinition]
) -> None:
    """Create event definitions that ingestion can claim when the events are first seen."""
    placeholder.create_placeholder_event_definitions(team_id=team_id, definitions=definitions)


def delete_event_properties_for_team(
    team_id: int, should_stop: Callable[[], bool] | None = None, batch_size: int = 10000
) -> bool:
    """Delete the team's event properties in batches. Return False when `should_stop` ended the purge first."""
    return event_property_purge.delete_event_properties_for_team(
        team_id, should_stop=should_stop, batch_size=batch_size
    )


def upsert_group_property_definition(
    *, team_id: int, project_id: int, group_type_index: int, name: str, property_type: PropertyType
) -> None:
    """Create the project's definition of a group property, or update the type of the existing one."""
    property_definitions.upsert_group_property_definition(
        team_id=team_id,
        project_id=project_id,
        group_type_index=group_type_index,
        name=name,
        property_type=property_type,
    )


def get_property_type(
    *, project_id: int, name: str, type: PropertyDefinitionType, group_type_index: int | None = None
) -> PropertyType | None:
    """The value type the project's definition of a property records.

    Returns None when the project has no such definition, or the definition has no type yet.
    `group_type_index` is read only for `PropertyDefinitionType.GROUP`.
    """
    return property_definitions.get_property_type(
        project_id=project_id, name=name, type=type, group_type_index=group_type_index
    )


def get_property_descriptions(
    *, project_id: int, type: PropertyDefinitionType, names: Sequence[str], group_type_index: int | None = None
) -> dict[str, str]:
    """The descriptions people wrote for the project's properties of this type with these names, keyed by name.

    A property without a description is left out. A `group_type_index` keeps only that group type.
    """
    return property_definitions.get_property_descriptions(
        project_id=project_id, type=type, names=names, group_type_index=group_type_index
    )


def get_event_descriptions(*, project_id: int, names: Sequence[str]) -> dict[str, str]:
    """The descriptions people wrote for the project's events with these names, keyed by name.

    An event without a description is left out.
    """
    return event_definitions.get_event_descriptions(project_id=project_id, names=names)


def get_event_metadata_summaries(
    *, project_id: int, definition_ids: Sequence[UUID], description_length: int, using: str
) -> list[contracts.EventMetadataSummary]:
    """The description and hidden flag of each of these event definitions that people edited.

    The description is cut to `description_length` characters. `using` is the database alias to read
    from, so that a caller can keep the read on the connection its statement timeout covers.
    """
    return event_definitions.get_event_metadata_summaries(
        project_id=project_id, definition_ids=definition_ids, description_length=description_length, using=using
    )


def get_definition_metadata(
    kind: contracts.DefinitionKind, definition_ids: Sequence[UUID | str], *, using: str | None = None
) -> dict[str, contracts.DefinitionMetadata]:
    """The metadata of each of these definitions that people edited, by definition id."""
    return definition_metadata.get_definition_metadata(kind, definition_ids, using=using)


def update_definition_metadata(
    kind: contracts.DefinitionKind,
    definition_ids: Sequence[UUID | str],
    change: Callable[[contracts.DefinitionMetadata], contracts.DefinitionMetadataChange | None],
    *,
    updated_by_id: int | None,
    update_definitions: bool = False,
) -> list[tuple[contracts.DefinitionMetadata, contracts.DefinitionMetadata]]:
    """Write the metadata of these definitions in one transaction, and return (before, after) for each row written.

    `change` gets each definition's current metadata, with its rows locked, and returns what to write or
    None. Pass `update_definitions` when a change also sets fields of the definition row.
    """
    return definition_metadata.update_definition_metadata(
        kind, definition_ids, change, updated_by_id=updated_by_id, update_definitions=update_definitions
    )


def copy_definition_metadata(kind: contracts.DefinitionKind, definition_ids: Sequence[UUID | str]) -> int:
    return definition_metadata.copy_definition_metadata(kind, definition_ids)


def copy_definition_metadata_on_commit(kind: contracts.DefinitionKind, definition_id: UUID | str) -> None:
    definition_metadata.copy_definition_metadata_on_commit(kind, definition_id)


@contextmanager
def batch_definition_metadata_copies() -> Iterator[None]:
    with definition_metadata.batch_definition_metadata_copies():
        yield


@contextmanager
def lock_definition_for_delete(kind: contracts.DefinitionKind, definition_id: UUID | str) -> Iterator[None]:
    """A transaction to delete one definition in, which locks its rows in the order the metadata copy needs."""
    with definition_metadata.lock_definition_for_delete(kind, definition_id):
        yield


def next_enterprise_definition_ids(kind: contracts.DefinitionKind, *, after: str | None, limit: int) -> list[str]:
    return definition_metadata.next_enterprise_definition_ids(kind, after=after, limit=limit)
