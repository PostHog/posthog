"""How the enterprise definition models carry a definition's metadata, read from the metadata tables.

The metadata tables are the source of truth, and edits write them through `update_definition_metadata`.
An ee instance built from them is only read and serialized, so it can't be saved.
"""

from django.db import models

from products.event_definitions.backend.facade.contracts import DefinitionMetadata


def fill_from_metadata(
    instance: models.Model,
    definition: models.Model,
    metadata: DefinitionMetadata | None,
    fields: tuple[str, ...],
) -> None:
    """Copy the definition's fields and these metadata fields onto an unsaved ee instance.

    A definition nobody edited gets the defaults.
    """
    instance.__dict__.update({key: value for key, value in definition.__dict__.items() if not key.startswith("_")})
    instance._state.adding = False
    instance._state.db = definition._state.db
    values = metadata or DefinitionMetadata(definition_id=definition.pk, description="")
    for name in fields:
        value = getattr(values, name)
        setattr(instance, name, list(value) if isinstance(value, tuple) else value)
    instance.__dict__["_from_metadata"] = True


def refuse_save_from_metadata(instance: models.Model) -> None:
    if instance.__dict__.get("_from_metadata", False):
        raise RuntimeError("Edits to a definition's metadata go through update_definition_metadata")
