"""The handlers the worker runs, one for each `ConnectorAction` it supports.

A handler gets the decoded request and the call's deadline, and returns the action's result model
(`ACTIONS[action].result_model`). It raises `ClassifiedSourceError` for a failure in the customer's system
that it has classified, or `TokenRefreshRequired` when a connector needs a new access token. Any other
exception becomes a `SourceError` with code `unexpected`. `REGISTRY` is the worker's registry: the source,
webhook, CDC and destination actions register into it.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ActionResult,
    ConnectorAction,
    SourceError,
)


@dataclass(frozen=True, kw_only=True, slots=True)
class Deadline:
    # A `time.monotonic()` value.
    expires_at: float
    # True when the caller went away, so the result will never be read.
    is_cancelled: Callable[[], bool]

    def remaining_seconds(self) -> float:
        return max(0.0, self.expires_at - time.monotonic())

    def expired(self) -> bool:
        return time.monotonic() >= self.expires_at


Handler = Callable[[ActionRequest, Deadline], ActionResult]


class ClassifiedSourceError(Exception):
    """A failure in the customer's system that a handler has classified. The caller gets `error` as it is."""

    def __init__(self, error: SourceError) -> None:
        super().__init__(error.code.value)
        self.error = error


class ActionRegistry:
    def __init__(self, handlers: Iterable[tuple[ConnectorAction, Handler]] = ()) -> None:
        self._handlers: dict[ConnectorAction, Handler] = {}
        for action, handler in handlers:
            self.register(action, handler)

    def register(self, action: ConnectorAction, handler: Handler) -> None:
        if action in self._handlers:
            raise ValueError(f"a handler for {action} is already registered")
        self._handlers[action] = handler

    def get(self, action: ConnectorAction) -> Handler | None:
        return self._handlers.get(action)

    def actions(self) -> list[ConnectorAction]:
        return sorted(self._handlers)


REGISTRY = ActionRegistry()


# The handlers register after the registry exists, because they import `ActionRegistry` from this module.
# nosemgrep: no-init-reexports -- registration boundary, not a re-export of names
from .families import register_family_handlers  # noqa: E402

# nosemgrep: no-init-reexports -- registration boundary, not a re-export of names
from .source import register_source_handlers  # noqa: E402

register_source_handlers(REGISTRY)
register_family_handlers(REGISTRY)
