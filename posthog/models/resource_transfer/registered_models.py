"""The model behind a resource kind, for the kinds whose product hands its model class to core.

A registration here gives core the product's model class, so core queries and writes the product's
tables without an import that shows it. Hoglint's `model-registrations` rule blocks a new one, and
`hoglint.ledger` keeps the existing ones as debt. For a new kind, put the visitor in the product: a
subclass of `ResourceTransferVisitor` registers itself, so the model stays in its product.
This module stays light: products import it while Django sets up.
"""

from django.db import models

from posthog.models.resource_transfer.types import ResourceKind

_MODELS: dict[ResourceKind, type[models.Model]] = {}


def register_model(kind: ResourceKind, model: type[models.Model]) -> None:
    _MODELS[kind] = model


def registered_model(kind: ResourceKind) -> type[models.Model]:
    try:
        return _MODELS[kind]
    except KeyError:
        raise LookupError(f"No model is registered for the resource kind {kind}") from None
