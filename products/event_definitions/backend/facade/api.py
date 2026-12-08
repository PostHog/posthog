"""Facade for event_definitions.

The only module other products and core may import, besides `contracts`, `enums` and the
`testing` door. Functions accept and return contracts, call `logic/`, and never hand out ORM
instances or querysets.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

from ..logic import (
    definition_listing,
    definition_metadata,
    event_definitions,
    event_property_purge,
    placeholder,
    property_definitions,
)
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


def get_event_names_with_property(*, team_id: int, property_name: str, limit: int) -> list[str]:
    """Names of up to `limit` of the team's events that have been seen with this property."""
    return event_definitions.get_event_names_with_property(team_id=team_id, property_name=property_name, limit=limit)


def get_event_names_not_seen_since(
    *, team_id: int, cutoff: datetime, exclude_names: Sequence[str], limit: int
) -> list[str]:
    """The names of the team's events that ingestion last saw before `cutoff`, or never saw.

    Ingestion sets the last seen time when it receives an event, so such an event has no data after `cutoff`.
    The names come in name order and leave out `exclude_names`.
    """
    return event_definitions.get_event_names_not_seen_since(
        team_id=team_id, cutoff=cutoff, exclude_names=exclude_names, limit=limit
    )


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
) -> list[contracts.DefinitionMetadataWrite]:
    """Write the metadata of these definitions in one transaction, and return each row written, before and after.

    `change` gets each definition's current metadata, with its rows locked, and returns what to write or
    None. Pass `update_definitions` when a change also sets fields of the definition row.
    """
    return definition_metadata.update_definition_metadata(
        kind, definition_ids, change, updated_by_id=updated_by_id, update_definitions=update_definitions
    )


def definition_list_columns(kind: contracts.DefinitionKind, metadata_fields: Sequence[str]) -> list[str]:
    """The columns a definition list selects, qualified by table and sorted: every column of the definition, and these of its metadata.

    Sorted, so every caller emits the same statement text and pg_stat_statements keeps the list's load
    under one fingerprint.
    """
    return definition_listing.list_select_columns(kind, metadata_fields)


def definition_list_db_alias(kind: contracts.DefinitionKind, replica_opt_in: str | None = None) -> str:
    """The connection a definition list reads from.

    `replica_opt_in` is a name in READ_REPLICA_OPT_IN that sends the list to the replica without opting in
    every read of the definitions.
    """
    return definition_listing.list_read_db_alias(kind, replica_opt_in)


def delete_retained_ee_rows(kind: contracts.DefinitionKind, definition_ids: Sequence[UUID | str]) -> None:
    """Delete these definitions' rows in the retained ee table. Call it in the transaction that deletes them."""
    definition_metadata.delete_retained_ee_rows(kind, definition_ids)


def delete_retained_ee_rows_for_teams(team_ids: Sequence[int]) -> None:
    """Delete the teams' rows in the retained ee definition tables. Call it before the team's definitions are deleted."""
    definition_metadata.delete_retained_ee_rows_for_teams(team_ids)


@contextmanager
def lock_definition_for_delete(kind: contracts.DefinitionKind, definition_id: UUID | str) -> Iterator[None]:
    """A transaction to delete one definition in, which locks its row in the order metadata writes need.

    It also deletes the definition's row in the retained ee table.
    """
    with definition_metadata.lock_definition_for_delete(kind, definition_id):
        yield
