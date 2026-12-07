"""Team facts that the connector gateway worker supplies for one call, because it cannot read them from a database.

Outside the worker nothing sets the context, so a source reads each fact from the database as before.

The context is a process global, not a `ContextVar`, because a source can start threads and a thread does
not inherit a `ContextVar`. The worker runs each call in its own process, as it does for the integration
backend that `use_backend` installs.
"""

import contextlib
from collections.abc import Iterator
from typing import TYPE_CHECKING

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    # `mixins` imports this module, and the Temporal worker must not load the managed warehouse product at start.
    from products.managed_warehouse.backend.facade.contracts import ManagedWarehouseTarget


@frozen
class GatewayRequestContext:
    team_id: int
    organization_id: str
    # None means the team has no managed warehouse for this call, so the host guard denies the exemption.
    managed_warehouse_target: "ManagedWarehouseTarget | None"
    managed_warehouse_ingress_ips: tuple[str, ...]


_context: GatewayRequestContext | None = None


def current_gateway_context(team_id: int | None) -> GatewayRequestContext | None:
    """The context of this call, or None outside the worker or when it belongs to another team."""
    context = _context
    if context is None or team_id is None or context.team_id != team_id:
        return None
    return context


@contextlib.contextmanager
def gateway_request_context(context: GatewayRequestContext) -> Iterator[None]:
    global _context
    previous = _context
    _context = context
    try:
        yield
    finally:
        _context = previous
