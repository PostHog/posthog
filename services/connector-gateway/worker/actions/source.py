"""The handler of every `source.*` action. The product reads the args, runs the source and encodes the result."""

from collections.abc import Iterable
from typing import Any

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ConnectorAction,
    GatewayErrorKind,
    JsonValue,
)

from . import ActionFailed, ActionRegistry, Deadline

SOURCE_ACTIONS = [action for action in ConnectorAction if str(action).startswith("source.")]


def run_source_action(request: ActionRequest) -> Any:
    # The Flight process imports this module to fill the registry. This facade loads Django and the source
    # classes, which the Flight process must not load, so it is imported on the first call.
    from products.warehouse_sources.backend.facade.connector_gateway_sources import (  # noqa: PLC0415
        run_source_action as run_in_product,
    )

    return run_in_product(request)


def handle_source_action(request: ActionRequest, deadline: Deadline) -> JsonValue:
    # A call that waited for the process (the product runs one source call at a time per process) can arrive late.
    if deadline.expired() or deadline.is_cancelled():
        raise ActionFailed(
            f"{request.action} did not start before its deadline", kind=GatewayErrorKind.TIMEOUT, expected=True
        )
    outcome = run_source_action(request)
    failure = outcome.failure
    if failure is not None:
        raise ActionFailed(
            failure.message,
            kind=failure.kind,
            expected=failure.expected,
            exception_type=failure.exception_type,
            enum_code=failure.enum_code,
        )
    return outcome.result


def register_source_handlers(registry: ActionRegistry, actions: Iterable[ConnectorAction] = SOURCE_ACTIONS) -> None:
    for action in actions:
        registry.register(action, handle_source_action)
