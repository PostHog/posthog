"""How the Flight server runs a decoded request.

The Flight process stays light: it does not set up Django or import sources. A `Dispatcher` runs the
request somewhere else. `InlineDispatcher` runs the handler in this process, for tests and local runs.
"""

import os
import time
import threading
from collections.abc import Sequence
from typing import Protocol

import structlog

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    GatewayError,
    GatewayErrorKind,
)

from .actions import ActionFailed, ActionRegistry, Deadline

logger = structlog.get_logger(__name__)

DJANGO_SETTINGS_MODULE = "posthog.settings.connector_gateway"
UNEXPECTED_FAILURE_MESSAGE = "the worker failed to run the action"


class Dispatcher(Protocol):
    def actions(self) -> Sequence[ConnectorAction]:
        """The actions this dispatcher can run. The server refuses any other action before dispatch."""
        ...

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        """Run one request and return its response. Never raise: map every failure to an error response."""
        ...


def error_response(
    kind: GatewayErrorKind,
    message: str,
    *,
    retry_safe: bool,
    expected: bool,
    duration_ms: int,
    exception_type: str | None = None,
    enum_code: str | None = None,
) -> ActionResponse:
    return ActionResponse(
        ok=False,
        result=None,
        error=GatewayError(
            kind=kind,
            exception_type=exception_type,
            message=message,
            expected=expected,
            captured=False,
            enum_code=enum_code,
            retry_safe=retry_safe,
        ),
        duration_ms=duration_ms,
    )


class InlineDispatcher:
    def __init__(self, registry: ActionRegistry, *, setup_django: bool = False) -> None:
        self._registry = registry
        self._setup_django = setup_django
        self._django_lock = threading.Lock()
        self._django_ready = threading.Event()

    def actions(self) -> Sequence[ConnectorAction]:
        return self._registry.actions()

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        started = time.monotonic()
        handler = self._registry.get(request.action)
        if handler is None:
            return error_response(
                GatewayErrorKind.BAD_REQUEST,
                f"the worker has no handler for {request.action}",
                retry_safe=True,
                expected=False,
                duration_ms=0,
            )
        try:
            self._ensure_django()
            # Django setup or a wait for the lock can use up the budget. Nothing has run yet, so the caller may retry.
            if deadline.expired() or deadline.is_cancelled():
                return error_response(
                    GatewayErrorKind.TIMEOUT,
                    f"the deadline of {request.action} passed before its handler started",
                    retry_safe=True,
                    expected=True,
                    duration_ms=_elapsed_ms(started),
                )
            result = handler(request, deadline)
        except ActionFailed as failure:
            return error_response(
                failure.kind,
                failure.message,
                retry_safe=False,
                expected=failure.expected,
                exception_type=failure.exception_type,
                enum_code=failure.enum_code,
                duration_ms=_elapsed_ms(started),
            )
        except Exception as error:
            # The message of an unexpected exception can hold config values, so neither the log nor the caller gets
            # it. A handler reports a failure it understands with `ActionFailed`, whose message it controls.
            logger.warning(
                "connector_gateway_handler_failed", action=str(request.action), error_type=type(error).__name__
            )
            return error_response(
                GatewayErrorKind.INTERNAL,
                UNEXPECTED_FAILURE_MESSAGE,
                retry_safe=False,
                expected=False,
                exception_type=type(error).__name__,
                duration_ms=_elapsed_ms(started),
            )
        # An inline handler cannot be stopped, so a late result is dropped. The forkserver dispatcher kills the child.
        if deadline.expired():
            return error_response(
                GatewayErrorKind.TIMEOUT,
                f"{request.action} did not finish before its deadline",
                retry_safe=False,
                expected=True,
                duration_ms=_elapsed_ms(started),
            )
        return ActionResponse(ok=True, result=result, error=None, duration_ms=_elapsed_ms(started))

    def _ensure_django(self) -> None:
        if not self._setup_django or self._django_ready.is_set():
            return
        with self._django_lock:
            if self._django_ready.is_set():
                return
            import django  # noqa: PLC0415 - the Flight process loads Django only when an inline handler needs it

            os.environ.setdefault("DJANGO_SETTINGS_MODULE", DJANGO_SETTINGS_MODULE)
            django.setup()
            self._django_ready.set()


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
