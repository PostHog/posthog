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
    ActionResult,
    ConnectorAction,
    ContractError,
    GatewayError,
    SourceError,
    SourceErrorCode,
    TokenRefreshError,
    TokenRefreshRequired,
    TransportError,
    TransportErrorKind,
    build_response,
)

from .actions import ActionRegistry, ClassifiedSourceError, Deadline

logger = structlog.get_logger(__name__)

DJANGO_SETTINGS_MODULE = "posthog.settings.connector_gateway"
UNEXPECTED_FAILURE_MESSAGE = "the worker failed to run the action"

# The router retries a call on another worker only when the gRPC status details start with this. A plain
# UNAVAILABLE could come from a call that ran, so the router counts it as possibly applied.
REFUSED_MARKER_PREFIX = b"connector-gateway-refused:"


class Dispatcher(Protocol):
    def actions(self) -> Sequence[ConnectorAction]:
        """The actions this dispatcher can run. The server refuses any other action before dispatch."""
        ...

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        """Run one request and return its response. Never raise: map every failure to an error response."""
        ...


def transport_error(kind: TransportErrorKind, message: str, *, retry_safe: bool, detail: str = "") -> TransportError:
    return TransportError(kind=kind, message=message, retry_safe=retry_safe, detail=detail)


class CallBounced(Exception):
    """No process started work on the call, so another worker can take it.

    The server answers it with gRPC UNAVAILABLE and `marker` in the status details. `error` is the retry-safe
    `TransportError` that the call would otherwise get. Every other failure is an `ActionResponse`.
    """

    def __init__(self, kind: TransportErrorKind, message: str) -> None:
        super().__init__(message)
        self.error = transport_error(kind, message, retry_safe=True)

    @property
    def detail(self) -> str:
        return f"{self.error.kind.value}: {self.error.message}"

    @property
    def marker(self) -> bytes:
        return REFUSED_MARKER_PREFIX + self.error.kind.value.encode()


def unexpected_source_error(error: BaseException) -> SourceError:
    # The text of an unclassified exception can hold config values, so the error carries its type only. A
    # handler that knows the failure raises `ClassifiedSourceError` with the text it chose.
    return SourceError(
        code=SourceErrorCode.UNEXPECTED,
        user_message=UNEXPECTED_FAILURE_MESSAGE,
        retryable=False,
        http_status=500,
        expected=False,
        exception_type=type(error).__name__,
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
            error = transport_error(
                TransportErrorKind.BAD_REQUEST, f"the worker has no handler for {request.action}", retry_safe=True
            )
            return build_response(request, error=error, duration_ms=0)
        try:
            self._ensure_django()
            # Django setup or a wait for the lock can use up the budget. Nothing has run yet, so the caller may retry.
            if deadline.expired() or deadline.is_cancelled():
                error = transport_error(
                    TransportErrorKind.TIMEOUT,
                    f"the deadline of {request.action} passed before its handler started",
                    retry_safe=True,
                )
                return build_response(request, error=error, duration_ms=_elapsed_ms(started))
            result = handler(request, deadline)
        except Exception as raised:
            return build_response(request, error=_handler_error(request, raised), duration_ms=_elapsed_ms(started))
        # An inline handler cannot be stopped, so a late result is dropped. The forkserver dispatcher kills the child.
        if deadline.expired():
            error = transport_error(
                TransportErrorKind.TIMEOUT, f"{request.action} did not finish before its deadline", retry_safe=False
            )
            return build_response(request, error=error, duration_ms=_elapsed_ms(started))
        return _result_response(request, result, _elapsed_ms(started))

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


def _handler_error(request: ActionRequest, raised: Exception) -> GatewayError:
    if isinstance(raised, ClassifiedSourceError):
        return raised.error
    if isinstance(raised, TokenRefreshRequired):
        return TokenRefreshError(integration_id=raised.integration_id)
    logger.warning("connector_gateway_handler_failed", action=str(request.action), error_type=type(raised).__name__)
    return unexpected_source_error(raised)


def _result_response(request: ActionRequest, result: ActionResult, duration_ms: int) -> ActionResponse:
    try:
        return build_response(request, result=result, duration_ms=duration_ms)
    except ContractError as error:
        logger.warning("connector_gateway_bad_result", action=str(request.action), result_type=type(result).__name__)
        internal = transport_error(
            TransportErrorKind.INTERNAL,
            "the handler returned a result that is not the action's result model",
            retry_safe=False,
            detail=str(error),
        )
        return build_response(request, error=internal, duration_ms=duration_ms)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
