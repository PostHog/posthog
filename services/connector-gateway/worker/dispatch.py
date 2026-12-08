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
from dataclasses import dataclass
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
    decode_response,
    encode_request,
)

from . import metrics
from .actions import ActionRegistry, ClassifiedSourceError, Deadline, Handler
from .framing import (
    CHILD_EXIT_REASONS,
    EVENT_FORKED,
    OP_RUN,
    ExitReason,
    FramingError,
    Message,
    MessageReader,
    encode_message,
    peer_pid,
)

logger = structlog.get_logger(__name__)

DJANGO_SETTINGS_MODULE = "posthog.settings.connector_gateway"
UNEXPECTED_FAILURE_MESSAGE = "the worker failed to run the action"


# The router retries a call on another worker only when the gRPC status details start with this. A plain
# UNAVAILABLE could come from a call that ran, so the router counts it as possibly applied.
REFUSED_MARKER_PREFIX = b"connector-gateway-refused:"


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


class Dispatcher(Protocol):
    def actions(self) -> Sequence[ConnectorAction]:
        """The actions this dispatcher can run. The server refuses any other action before dispatch."""
        ...

    def dispatch(self, request: ActionRequest, deadline: Deadline) -> ActionResponse:
        """Run one request and return its response.

        Raise `CallBounced` for a call that no process started. Map every other failure to an error response.
        """
        ...


def transport_error(kind: TransportErrorKind, message: str, *, retry_safe: bool, detail: str = "") -> TransportError:
    return TransportError(kind=kind, message=message, retry_safe=retry_safe, detail=detail)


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
        except Exception as raised:
            return build_response(request, error=_handler_error(request, raised), duration_ms=_elapsed_ms(started))
        # Django setup or a wait for the lock can use up the budget. Nothing has run yet, so the caller may retry.
        if deadline.expired() or deadline.is_cancelled():
            error = transport_error(
                TransportErrorKind.TIMEOUT,
                f"the deadline of {request.action} passed before its handler started",
                retry_safe=True,
            )
            return build_response(request, error=error, duration_ms=_elapsed_ms(started))
        # An inline handler cannot be stopped, so `run_handler` drops a late result. The forkserver kills the child.
        return run_handler(handler, request, deadline)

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


def run_handler(handler: Handler, request: ActionRequest, deadline: Deadline) -> ActionResponse:
    """Run a handler and map its result or its exception to a response. The inline path and the child share it."""
    started = time.monotonic()
    try:
        result = handler(request, deadline)
    except MemoryError:
        error = transport_error(
            TransportErrorKind.RESOURCE_LIMIT, f"{request.action} went over its memory limit", retry_safe=False
        )
        return build_response(request, error=error, duration_ms=_elapsed_ms(started))
    except Exception as raised:
        return build_response(request, error=_handler_error(request, raised), duration_ms=_elapsed_ms(started))
    if deadline.expired():
        return timeout_response(request, duration_ms=_elapsed_ms(started))
    return _result_response(request, result, _elapsed_ms(started))


def timeout_response(request: ActionRequest, *, duration_ms: int) -> ActionResponse:
    error = transport_error(
        TransportErrorKind.TIMEOUT, f"{request.action} did not finish before its deadline", retry_safe=False
    )
    return build_response(request, error=error, duration_ms=duration_ms)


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


# How often a waiting call checks whether its caller went away.
_CANCEL_POLL_SECONDS = 0.1
_CONNECT_TIMEOUT_SECONDS = 5.0
# The forkserver answers at the deadline. This covers a forkserver that stopped answering.
_REPLY_GRACE_SECONDS = 5.0
_READ_BYTES = 256 * 1024
# Only the forkserver sends these, and only before a child runs.
_REFUSALS = frozenset({ExitReason.DRAINING, ExitReason.BUSY, ExitReason.EXPIRED, ExitReason.FORK_FAILED})


class _Cancelled(Exception):
    pass


class _Expired(Exception):
    pass


class _ForkserverFailed(Exception):
    def __init__(self, message: str, *, retry_safe: bool) -> None:
        super().__init__(message)
        self.message = message
        self.retry_safe = retry_safe


@dataclass(frozen=True, kw_only=True, slots=True)
class ForkserverEndpoint:
    socket_path: str
    # The forkserver's pid. A connection whose peer has another pid is refused, because a child runs as the same
    # user and could put its own socket at the path.
    pid: int


class ForkserverDispatcher:
    """Sends each request to a forkserver, which runs it in a new child process. Forkservers take calls in turn."""

    def __init__(self, endpoints: Sequence[ForkserverEndpoint], actions: Sequence[ConnectorAction]) -> None:
        if not endpoints:
            raise ValueError("a forkserver dispatcher needs at least one forkserver")
        self._endpoints = list(endpoints)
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
            # The forkserver killed and reaped the child. Nobody reads this response.
            metrics.CHILD_EXIT_TOTAL.labels(reason=ExitReason.CANCELLED).inc()
            error = transport_error(TransportErrorKind.TIMEOUT, "the caller cancelled the call", retry_safe=False)
            return build_response(request, error=error, duration_ms=_elapsed_ms(started))
        except _Expired:
            metrics.CHILD_EXIT_TOTAL.labels(reason=ExitReason.TIMEOUT).inc()
            return timeout_response(request, duration_ms=_elapsed_ms(started))
        except _ForkserverFailed as failure:
            if failure.retry_safe:
                raise CallBounced(TransportErrorKind.INTERNAL, failure.message) from failure
            logger.warning(
                "connector_gateway_forkserver_call_failed", action=str(request.action), error=failure.message
            )
            error = transport_error(TransportErrorKind.INTERNAL, failure.message, retry_safe=False)
            return build_response(request, error=error, duration_ms=_elapsed_ms(started))
        return _reply_response(request, reply, _elapsed_ms(started))

    def _endpoint(self) -> ForkserverEndpoint:
        with self._lock:
            endpoint = self._endpoints[self._next % len(self._endpoints)]
            self._next += 1
        return endpoint

    def _call(self, request: ActionRequest, deadline: Deadline) -> Message:
        endpoint = self._endpoint()
        body = encode_request(request)
        header = {
            "op": OP_RUN,
            # Absolute, so the forkserver and the child keep the caller's deadline.
            "deadline": deadline.expires_at,
            "body_bytes": len(body),
            "action": str(request.action),
            "request_id": request.request_id,
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            try:
                sock.settimeout(_CONNECT_TIMEOUT_SECONDS)
                sock.connect(endpoint.socket_path)
                if peer_pid(sock) != endpoint.pid:
                    raise _ForkserverFailed("another process listens on the forkserver socket", retry_safe=True)
                sock.sendall(encode_message(header))
            except OSError as error:
                raise _ForkserverFailed(
                    f"the worker could not reach its forkserver: {type(error).__name__}", retry_safe=True
                )
            return _exchange(sock, body, deadline)


def _exchange(sock: socket.socket, body: bytes, deadline: Deadline) -> Message:
    """Send the body when the child announces itself, then wait for the `exit` message."""
    poller = select.poll()
    poller.register(sock, select.POLLIN)
    reader = MessageReader()
    give_up_at = deadline.expires_at + _REPLY_GRACE_SECONDS
    forked = False
    cancelled = False
    try:
        while True:
            if not cancelled and deadline.is_cancelled():
                # A half-close makes the forkserver kill the child. The call keeps its slot until the forkserver
                # reaped the child and closed the connection.
                cancelled = True
                give_up_at = min(give_up_at, time.monotonic() + _REPLY_GRACE_SECONDS)
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            wait = min(_CANCEL_POLL_SECONDS, give_up_at - time.monotonic())
            if wait <= 0:
                if cancelled:
                    raise _Cancelled()
                raise _ForkserverFailed("the forkserver did not answer after the deadline", retry_safe=False)
            if not poller.poll(wait * 1000):
                continue
            chunk = sock.recv(_READ_BYTES)
            if not chunk:
                if cancelled:
                    raise _Cancelled()
                # The child was killed in the middle of its response.
                if deadline.expired():
                    raise _Expired()
                raise _ForkserverFailed("the forkserver closed the call without an answer", retry_safe=False)
            reader.feed(chunk)
            while (message := reader.next_message()) is not None:
                if message.header.get("event") != EVENT_FORKED:
                    if cancelled:
                        raise _Cancelled()
                    if forked and message.header.get("reason") in _REFUSALS:
                        # Only the forkserver refuses, and only before a child runs. Once a child ran, a
                        # refusal is a child's forgery that would make the router retry an action that ran.
                        raise _ForkserverFailed("the child sent a refusal after it started", retry_safe=False)
                    return message
                forked = True
                metrics.CHILDREN_IN_FLIGHT.inc()
                metrics.FORK_DURATION_SECONDS.observe(float(message.header["fork_seconds"]))
                if not cancelled:
                    try:
                        sock.sendall(body)
                    except OSError:
                        # The child stopped. The forkserver sends the reason when it reaps the child.
                        pass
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
        return _child_response(request, reply.body, duration_ms)
    detail = str(reply.header.get("detail", ""))
    match reason:
        case ExitReason.TIMEOUT:
            return timeout_response(request, duration_ms=duration_ms)
        case ExitReason.EXPIRED:
            error = transport_error(
                TransportErrorKind.TIMEOUT,
                f"the deadline of {request.action} passed before its handler started",
                retry_safe=True,
            )
        case ExitReason.RESOURCE_LIMIT:
            error = transport_error(
                TransportErrorKind.RESOURCE_LIMIT, f"{request.action} went over its {detail}", retry_safe=False
            )
        case ExitReason.CHILD_CRASHED:
            error = transport_error(
                TransportErrorKind.CHILD_CRASHED,
                f"the process that ran {request.action} stopped",
                retry_safe=False,
                detail=detail,
            )
        case ExitReason.DRAINING:
            raise CallBounced(TransportErrorKind.DRAINING, "the forkserver is shutting down")
        case ExitReason.BUSY:
            raise CallBounced(TransportErrorKind.BUSY, "the forkserver runs its maximum number of children")
        case ExitReason.FORK_FAILED:
            raise CallBounced(
                TransportErrorKind.INTERNAL, f"the worker could not start a process for the call: {detail}"
            )
        case _:
            error = transport_error(
                TransportErrorKind.INTERNAL,
                "the forkserver sent an unknown answer",
                retry_safe=False,
                detail=str(reason),
            )
    return build_response(request, error=error, duration_ms=duration_ms)


def _child_response(request: ActionRequest, body: bytes, duration_ms: int) -> ActionResponse:
    # The child runs connector code, so its response is checked like any other input.
    try:
        response = decode_response(body)
    except ContractError as decode_error:
        response = None
        reason = f"the child sent a response that does not decode: {type(decode_error).__name__}"
    else:
        reason = "the child answered for another call"
    if response is None or response.request_id != request.request_id or response.action != request.action.value:
        error = transport_error(TransportErrorKind.INTERNAL, reason, retry_safe=False)
        return build_response(request, error=error, duration_ms=duration_ms)
    if isinstance(response.error, TokenRefreshError) and not _refresh_in_call(request, response.error):
        return build_response(request, error=_unsent_integration_error(), duration_ms=duration_ms)
    return response.model_copy(update={"duration_ms": duration_ms})


def _refresh_in_call(request: ActionRequest, refresh: TokenRefreshError) -> bool:
    # Django refreshes the integration that the error names. A child runs connector code, so it may only name one
    # that the signed call sent. An int names an `Integration` row and a str a Custom source OAuth2 row.
    config = request.config
    sent: set[int | str] = {integration.id for integration in config.integrations}
    sent.update(oauth.id for oauth in config.custom_oauth2_integrations)
    return refresh.integration_id in sent


def _unsent_integration_error() -> TransportError:
    logger.warning("connector_gateway_refresh_for_unsent_integration")
    return transport_error(
        TransportErrorKind.INTERNAL,
        "the handler asked to refresh an integration that the call did not send",
        retry_safe=False,
    )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
