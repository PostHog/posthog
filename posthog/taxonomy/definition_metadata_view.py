"""A definition together with its metadata, in the shape the definition serializers read.

The serializers read the metadata as attributes of the definition, and the people it names as
users. A single definition gets them from the metadata contract, and a list page gets them from
the columns its query selects from the metadata table.
"""

from collections.abc import Iterable
from typing import Literal, TypeVar

from django.db.models import Model

from posthog.models import User

from products.event_definitions.backend.facade.contracts import DefinitionMetadata

DefinitionKind = Literal["event", "property"]
D = TypeVar("D", bound=Model)

_PROPERTY_FIELDS = ("description", "updated_at", "updated_by_id", "verified", "verified_at", "verified_by_id", "hidden")
METADATA_FIELDS: dict[DefinitionKind, tuple[str, ...]] = {
    "event": (*_PROPERTY_FIELDS, "owner_id", "default_columns"),
    "property": _PROPERTY_FIELDS,
}

_USER_FIELDS = ("owner", "updated_by", "verified_by")


def metadata_select_columns(kind: DefinitionKind, metadata_table: str) -> list[str]:
    """The metadata columns a list query selects, which a raw query sets as attributes of each row.

    A definition nobody edited has no metadata row, so its columns are null.
    """
    return [f'{metadata_table}."{name}"' for name in METADATA_FIELDS[kind]]


def with_metadata(kind: DefinitionKind, definition: D, metadata: DefinitionMetadata | None) -> D:
    """Set the metadata on the definition, and the users it names. A definition nobody edited gets the defaults."""
    values = metadata or DefinitionMetadata(definition_id=definition.pk, description="")
    for name in METADATA_FIELDS[kind]:
        value = getattr(values, name)
        setattr(definition, name, list(value) if isinstance(value, tuple) else value)
    attach_metadata_users([definition])
    return definition


def attach_metadata_users(definitions: Iterable[Model]) -> None:
    """Load the owner, updater and verifier of every definition in one query, and set them on each."""
    definitions = list(definitions)
    user_ids = {
        user_id
        for definition in definitions
        for name in _USER_FIELDS
        if (user_id := getattr(definition, f"{name}_id", None)) is not None
    }
    users = User.objects.in_bulk(user_ids) if user_ids else {}
    for definition in definitions:
        for name in _USER_FIELDS:
            if hasattr(definition, f"{name}_id"):
                setattr(definition, name, users.get(getattr(definition, f"{name}_id")))
