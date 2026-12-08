"""The handler of every `source.*` action. The product reads the args, runs the source and builds the result."""

from collections.abc import Iterable
from typing import Any

from products.warehouse_sources.backend.facade.connector_gateway import ActionRequest, ActionResult, ConnectorAction

from . import ActionRegistry, ClassifiedSourceError, Deadline

SOURCE_ACTIONS = [action for action in ConnectorAction if str(action).startswith("source.")]


def run_in_product(request: ActionRequest) -> Any:
    # The Flight process imports this module to fill the registry. This facade loads Django and the source
    # classes, which the Flight process must not load, so it is imported on the first call.
    from products.warehouse_sources.backend.facade.connector_gateway_sources import run_source_action  # noqa: PLC0415

    return run_source_action(request)


def result_of(request: ActionRequest, outcome: Any) -> ActionResult:
    """The result of a product outcome, or `ClassifiedSourceError` for its error. Every product handler uses it."""
    if outcome.error is not None:
        raise ClassifiedSourceError(outcome.error)
    if outcome.result is None:
        raise ValueError(f"{request.action} gave neither a result nor an error")
    return outcome.result


def handle_source_action(request: ActionRequest, deadline: Deadline) -> ActionResult:
    return result_of(request, run_in_product(request))


def register_source_handlers(registry: ActionRegistry, actions: Iterable[ConnectorAction] = SOURCE_ACTIONS) -> None:
    for action in actions:
        registry.register(action, handle_source_action)
