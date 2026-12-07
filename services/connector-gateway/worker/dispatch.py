"""How the Flight server runs a decoded request.

The Flight process stays light: it does not set up Django or import sources. A `Dispatcher` runs the
request somewhere else. `ForkserverDispatcher` runs each request in its own child process of a forkserver
(`isolation.py`). `InlineDispatcher` runs the handler in this process, for tests and local runs.
"""

import os
import time
import select
import socket
import threading
from collections.abc import Sequence
from dataclasses import replace
from typing import Protocol

import structlog

from products.warehouse_sources.backend.facade.connector_gateway import (
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    ContractError,
    GatewayError,
    GatewayErrorKind,
    JsonValue,
    decode_response,
    encode_request,
    encode_response,
)

from . import metrics
from .actions import ActionFailed, ActionRegistry, Deadline, Handler
from .framing import (
    CHILD_EXIT_REASONS,
    EVENT_FORKED,
    OP_RUN,
    ExitReason,
    FramingError,
    Message,
    MessageReader,
    encode_message,
)

logger = structlog.get_logger(__name__)

DJANGO_SETTINGS_MODULE = "posthog.settings.connector_gateway"


class CallBounced(Exception):
    """No process started work on the call, so another worker can take it.

    The server answers it with gRPC UNAVAILABLE, the status the router retries on another worker. Every other
    failure is an `ActionResponse`.
    """

    def __init__(self, kind: GatewayErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message

    @property
    def detail(self) -> str:
        return f"{self.kind}: {self.message}"


class Dispatcher(Protocol):
    def actions(self) -> Sequence[ConnectorAction]:
        """The actions this dispatcher can run. The server refuses any other action before dispatch."""
        ...

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        """Run one request and return its response.

        Raise `CallBounced` for a call that no process started. Map every other failure to an error response.
        """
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


def run_handler(handler: Handler, request: ActionRequest, deadline: Deadline) -> ActionResponse:
    """Run a handler and map its result or its exception to a response."""
    started = time.monotonic()
    try:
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
    except MemoryError:
        return error_response(
            GatewayErrorKind.RESOURCE_LIMIT,
            f"{request.action} went over its memory limit",
            retry_safe=False,
            expected=False,
            exception_type=MemoryError.__name__,
            duration_ms=_elapsed_ms(started),
        )
    except Exception as error:
        # The message can hold config values, so the log gets the type only. The caller gets both.
        logger.warning("connector_gateway_handler_failed", action=str(request.action), error_type=type(error).__name__)
        return error_response(
            GatewayErrorKind.INTERNAL,
            str(error),
            retry_safe=False,
            expected=False,
            exception_type=type(error).__name__,
            duration_ms=_elapsed_ms(started),
        )
    if deadline.expired():
        return timeout_response(request, duration_ms=_elapsed_ms(started))
    return ActionResponse(ok=True, result=result, error=None, duration_ms=_elapsed_ms(started))


def timeout_response(request: ActionRequest, *, duration_ms: int) -> ActionResponse:
    return error_response(
        GatewayErrorKind.TIMEOUT,
        f"{request.action} did not finish before its deadline",
        retry_safe=False,
        expected=True,
        duration_ms=duration_ms,
    )


def encode_or_internal(response: ActionResponse) -> tuple[bytes, ActionResponse]:
    """Encode the response. A response the contract refuses, such as one over the size limit, becomes `internal`."""
    try:
        return encode_response(response), response
    except ContractError as error:
        fallback = error_response(
            GatewayErrorKind.INTERNAL,
            f"the worker could not encode the response: {error}",
            retry_safe=False,
            expected=False,
            exception_type=type(error).__name__,
            duration_ms=response.duration_ms,
        )
        return encode_response(fallback), fallback


class InlineDispatcher:
    def __init__(self, registry: ActionRegistry, *, setup_django: bool = False) -> None:
        self._registry = registry
        self._setup_django = setup_django
        self._django_lock = threading.Lock()
        self._django_ready = False

    def actions(self) -> Sequence[ConnectorAction]:
        return self._registry.actions()

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        handler = self._registry.get(request.action)
        if handler is None:
            return error_response(
                GatewayErrorKind.BAD_REQUEST,
                f"the worker has no handler for {request.action}",
                retry_safe=True,
                expected=False,
                duration_ms=0,
            )

        def run(request: ActionRequest, deadline: Deadline) -> JsonValue:
            self._ensure_django()
            return handler(request, deadline)

        # An inline handler cannot be stopped, so `run_handler` drops a late result. The forkserver kills the child.
        return run_handler(run, request, deadline)

    def _ensure_django(self) -> None:
        if not self._setup_django or self._django_ready:
            return
        with self._django_lock:
            if self._django_ready:
                return
            import django  # noqa: PLC0415 - the Flight process loads Django only when an inline handler needs it

            os.environ.setdefault("DJANGO_SETTINGS_MODULE", DJANGO_SETTINGS_MODULE)
            django.setup()
            self._django_ready = True


# How often a waiting call checks whether its caller went away.
_CANCEL_POLL_SECONDS = 0.1
_CONNECT_TIMEOUT_SECONDS = 5.0
# The forkserver answers at the deadline. This covers a forkserver that stopped answering.
_REPLY_GRACE_SECONDS = 5.0
_READ_BYTES = 256 * 1024


class _Cancelled(Exception):
    pass


class _ForkserverFailed(Exception):
    def __init__(self, message: str, *, retry_safe: bool) -> None:
        super().__init__(message)
        self.message = message
        self.retry_safe = retry_safe


class ForkserverDispatcher:
    """Sends each request to a forkserver, which runs it in a new child process. Forkservers take calls in turn."""

    def __init__(self, socket_paths: Sequence[str], actions: Sequence[ConnectorAction]) -> None:
        if not socket_paths:
            raise ValueError("a forkserver dispatcher needs at least one forkserver")
        self._socket_paths = list(socket_paths)
        self._actions = sorted(actions)
        self._lock = threading.Lock()
        self._next = 0

    def actions(self) -> Sequence[ConnectorAction]:
        return self._actions

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        started = time.monotonic()
        try:
            reply = self._call(request, deadline)
        except _Cancelled:
            # Closing the socket made the forkserver kill the child. Nobody reads this response.
            metrics.CHILD_EXIT_TOTAL.labels(reason=ExitReason.CANCELLED).inc()
            return error_response(
                GatewayErrorKind.TIMEOUT,
                "the caller cancelled the call",
                retry_safe=False,
                expected=True,
                duration_ms=_elapsed_ms(started),
            )
        except _ForkserverFailed as failure:
            if failure.retry_safe:
                raise CallBounced(GatewayErrorKind.INTERNAL, failure.message) from failure
            logger.warning(
                "connector_gateway_forkserver_call_failed", action=str(request.action), error=failure.message
            )
            return error_response(
                GatewayErrorKind.INTERNAL,
                failure.message,
                retry_safe=failure.retry_safe,
                expected=False,
                duration_ms=_elapsed_ms(started),
            )
        return _reply_response(request, reply, _elapsed_ms(started))

    def _socket_path(self) -> str:
        with self._lock:
            path = self._socket_paths[self._next % len(self._socket_paths)]
            self._next += 1
        return path

    def _call(self, request: ActionRequest, deadline: Deadline) -> Message:
        header = {
            "op": OP_RUN,
            "timeout_seconds": deadline.remaining_seconds(),
            "action": str(request.action),
            "request_id": request.request_id,
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            try:
                sock.settimeout(_CONNECT_TIMEOUT_SECONDS)
                sock.connect(self._socket_path())
                sock.sendall(encode_message(header, encode_request(request)))
            except OSError as error:
                raise _ForkserverFailed(
                    f"the worker could not reach its forkserver: {type(error).__name__}", retry_safe=True
                )
            return _wait_for_exit(sock, deadline)


def _wait_for_exit(sock: socket.socket, deadline: Deadline) -> Message:
    poller = select.poll()
    poller.register(sock, select.POLLIN)
    reader = MessageReader()
    give_up_at = deadline.expires_at + _REPLY_GRACE_SECONDS
    forked = False
    try:
        while True:
            if deadline.is_cancelled():
                raise _Cancelled()
            wait = min(_CANCEL_POLL_SECONDS, give_up_at - time.monotonic())
            if wait <= 0:
                raise _ForkserverFailed("the forkserver did not answer after the deadline", retry_safe=False)
            if not poller.poll(wait * 1000):
                continue
            chunk = sock.recv(_READ_BYTES)
            if not chunk:
                raise _ForkserverFailed("the forkserver closed the call without an answer", retry_safe=False)
            reader.feed(chunk)
            while (message := reader.next_message()) is not None:
                if message.header.get("event") != EVENT_FORKED:
                    return message
                forked = True
                metrics.CHILDREN_IN_FLIGHT.inc()
                metrics.FORK_DURATION_SECONDS.observe(float(message.header["fork_seconds"]))
    except (OSError, FramingError, ValueError) as error:
        raise _ForkserverFailed(
            f"the worker lost its forkserver connection: {type(error).__name__}", retry_safe=False
        ) from error
    finally:
        if forked:
            metrics.CHILDREN_IN_FLIGHT.dec()


def _reply_response(request: ActionRequest, reply: Message, duration_ms: int) -> ActionResponse:
    reason = reply.header.get("reason")
    if reason in CHILD_EXIT_REASONS:
        metrics.CHILD_EXIT_TOTAL.labels(reason=reason).inc()
    if reply.body:
        try:
            response = decode_response(reply.body)
        except ContractError as error:
            return error_response(
                GatewayErrorKind.INTERNAL,
                f"the child sent a response that does not decode: {error}",
                retry_safe=False,
                expected=False,
                exception_type=type(error).__name__,
                duration_ms=duration_ms,
            )
        return replace(response, duration_ms=duration_ms)
    detail = str(reply.header.get("detail", ""))
    match reason:
        case ExitReason.TIMEOUT:
            return timeout_response(request, duration_ms=duration_ms)
        case ExitReason.RESOURCE_LIMIT:
            return error_response(
                GatewayErrorKind.RESOURCE_LIMIT,
                f"{request.action} went over its {detail}",
                retry_safe=False,
                expected=False,
                duration_ms=duration_ms,
            )
        case ExitReason.CHILD_CRASHED:
            return error_response(
                GatewayErrorKind.CHILD_CRASHED,
                f"the process that ran {request.action} stopped: {detail}",
                retry_safe=False,
                expected=False,
                duration_ms=duration_ms,
            )
        case ExitReason.DRAINING:
            raise CallBounced(GatewayErrorKind.DRAINING, "the forkserver is shutting down")
        case ExitReason.FORK_FAILED:
            raise CallBounced(GatewayErrorKind.INTERNAL, f"the worker could not start a process for the call: {detail}")
        case _:
            return error_response(
                GatewayErrorKind.INTERNAL,
                f"the forkserver sent an unknown answer: {reason}",
                retry_safe=False,
                expected=False,
                duration_ms=duration_ms,
            )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
