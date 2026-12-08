"""The handlers of the `webhook.*`, `cdc.*` and `destination.*` actions.

Each family has one thin handler, like `source.py`: the product reads the args, runs the call and builds the
result. Webhook results can hold a signing secret and destination configs hold credentials, so a handler never
logs a request or a result.
"""

from collections.abc import Iterable
from typing import Any

from products.warehouse_sources.backend.facade.connector_gateway import ActionRequest, ActionResult, ConnectorAction

from . import ActionRegistry, Deadline
from .source import result_of

WEBHOOK_ACTIONS = [action for action in ConnectorAction if str(action).startswith("webhook.")]
CDC_ACTIONS = [action for action in ConnectorAction if str(action).startswith("cdc.")]
DESTINATION_ACTIONS = [action for action in ConnectorAction if str(action).startswith("destination.")]


# The Flight process imports this module to fill the registry. The product facade loads Django and the
# source classes, which the Flight process must not load, so each function imports it on its first call.
def run_webhook_in_product(request: ActionRequest) -> Any:
    from products.warehouse_sources.backend.facade.connector_gateway_sources import run_webhook_action  # noqa: PLC0415

    return run_webhook_action(request)


def run_cdc_in_product(request: ActionRequest) -> Any:
    from products.warehouse_sources.backend.facade.connector_gateway_sources import run_cdc_action  # noqa: PLC0415

    return run_cdc_action(request)


def run_destination_in_product(request: ActionRequest) -> Any:
    from products.warehouse_sources.backend.facade.connector_gateway_sources import (  # noqa: PLC0415
        run_destination_action,
    )

    return run_destination_action(request)


def handle_webhook_action(request: ActionRequest, deadline: Deadline) -> ActionResult:
    return result_of(request, run_webhook_in_product(request))


def handle_cdc_action(request: ActionRequest, deadline: Deadline) -> ActionResult:
    return result_of(request, run_cdc_in_product(request))


def handle_destination_action(request: ActionRequest, deadline: Deadline) -> ActionResult:
    return result_of(request, run_destination_in_product(request))


def register_family_handlers(registry: ActionRegistry, actions: Iterable[ConnectorAction] | None = None) -> None:
    handlers = {
        **dict.fromkeys(WEBHOOK_ACTIONS, handle_webhook_action),
        **dict.fromkeys(CDC_ACTIONS, handle_cdc_action),
        **dict.fromkeys(DESTINATION_ACTIONS, handle_destination_action),
    }
    for action in handlers if actions is None else actions:
        registry.register(action, handlers[action])
