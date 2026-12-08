"""What the definition list endpoints need to know about the definition and metadata tables.

The endpoints write their own SQL, so they take the table names, the columns and the connection from here.
"""

from collections.abc import Sequence

from django.conf import settings
from django.db import router
from django.db.models import Field, Model

from products.event_definitions.backend.facade.contracts import DefinitionKind
from products.event_definitions.backend.models import (
    EventDefinition,
    EventDefinitionMetadata,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)

_DEFINITION_MODELS: dict[DefinitionKind, type[Model]] = {"event": EventDefinition, "property": PropertyDefinition}
_METADATA_MODELS: dict[DefinitionKind, type[Model]] = {
    "event": EventDefinitionMetadata,
    "property": PropertyDefinitionMetadata,
}


def list_select_columns(kind: DefinitionKind, metadata_fields: Sequence[str]) -> list[str]:
    """Every column of the definition and these columns of its metadata, qualified by table and sorted."""
    definition_model = _DEFINITION_MODELS[kind]
    definition_table = definition_model._meta.db_table
    metadata_table = _METADATA_MODELS[kind]._meta.db_table
    definition_columns = [
        f'{definition_table}."{field.column}"'
        for field in definition_model._meta.get_fields()
        if isinstance(field, Field) and field.column is not None
    ]
    return sorted([*definition_columns, *(f'{metadata_table}."{name}"' for name in metadata_fields)])


def list_read_db_alias(kind: DefinitionKind, replica_opt_in: str | None) -> str:
    """The connection a list reads from: the replica when `replica_opt_in` is opted in, else the read router's."""
    if replica_opt_in in settings.READ_REPLICA_OPT_IN and "replica" in settings.DATABASES:
        return "replica"
    return router.db_for_read(_DEFINITION_MODELS[kind])
