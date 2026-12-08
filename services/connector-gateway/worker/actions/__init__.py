"""The handlers the worker runs, one for each `ConnectorAction` it supports.

A handler gets the decoded request and the call's deadline, and returns a JSON-serializable result. It
raises `ActionFailed` for a failure it understands, such as a source that refuses the credentials. Any other
exception becomes an `internal` error. `REGISTRY` is the worker's registry: the source actions register
into it.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ConnectorAction,
    GatewayErrorKind,
    JsonValue,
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


Handler = Callable[[ActionRequest, Deadline], JsonValue]


class ActionFailed(Exception):
    def __init__(
        self,
        message: str,
        *,
        kind: GatewayErrorKind = GatewayErrorKind.SOURCE_ERROR,
        expected: bool = True,
        exception_type: str | None = None,
        enum_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.expected = expected
        self.exception_type = exception_type
        self.enum_code = enum_code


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


# The source handler registers after the registry exists, because it imports `ActionRegistry` from this module.
# nosemgrep: no-init-reexports -- registration boundary, not a re-export of names
from .source import register_source_handlers  # noqa: E402

register_source_handlers(REGISTRY)
