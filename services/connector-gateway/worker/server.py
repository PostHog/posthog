"""The connector gateway worker's Arrow Flight server.

Each call is a Flight DoAction. The action type is the `ConnectorAction`, the body is an encoded
`ActionRequest`, and the one result is an encoded `ActionResponse`. A failure is an `ActionResponse` with a
`GatewayError`, so the caller gets a typed error. The exception is a call that no process started (the worker is
busy or draining): it fails with gRPC UNAVAILABLE and the status details `connector-gateway-refused:<kind>`, so
the router retries it on another worker.

Run it with `python -m worker.server`, with `services/connector-gateway` and the repo root on `PYTHONPATH`.

pyarrow does not expose gRPC's receive size limit, and Arrow sets it to unlimited, so gRPC buffers a whole message
before `do_action` runs. The router enforces `MAX_REQUEST_BYTES` before it forwards a call, and the deployment
must let only the router reach the Flight port. The size check here is a second check, not the bound.
"""

import os
import sys
import json
import math
import time
import shutil
import signal
import tempfile
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog
from pyarrow import flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    ACTIONS,
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_DEADLINE_MS,
    HEADER_REQUEST_ID,
    MAX_REQUEST_BYTES,
    ActionRequest,
    ActionResponse,
    ClaimMismatch,
    ConnectorAction,
    ContractError,
    GatewayErrorKind,
    InvalidToken,
    RequestClaims,
    check_body_hash,
    check_request_claims,
    decode_request,
    encode_response,
    verify_request_token,
)

from . import metrics
from .actions import Deadline
from .dispatch import CallBounced, Dispatcher, ForkserverDispatcher, InlineDispatcher, error_response
from .isolation import FORKSERVER_MODULE, ForkserverConfig, ForkserverProcess, load_actions_registry, make_undumpable
from .probes import ProbeServer
from .settings import WorkerSettings
from .state import Admission, WorkerState

logger = structlog.get_logger(__name__)

HEALTH_ACTION = "health"
_MIDDLEWARE_KEY = "connector-gateway-headers"
_UNKNOWN = "unknown"
_MAX_LABEL_LENGTH = 64
# The action label is read before authentication, so it only takes values from this fixed set.
_ACTION_LABELS = frozenset({HEALTH_ACTION, *(str(action) for action in ConnectorAction)})
# How long `main` waits for the Flight server to stop after the drain. A handler that ignores its deadline would
# otherwise keep the process alive.
SHUTDOWN_GRACE_SECONDS = 5.0


class _Rejected(Exception):
    """A call refused before any work started, so the caller can retry any action."""

    def __init__(self, kind: GatewayErrorKind, message: str, *, expected: bool = False) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.expected = expected

    def response(self, duration_ms: int) -> ActionResponse:
        return error_response(self.kind, self.message, retry_safe=True, expected=self.expected, duration_ms=duration_ms)


class _HeadersMiddleware(flight.ServerMiddleware):
    def __init__(self, headers: Mapping[str, list[Any]]) -> None:
        self.headers = headers

    def header(self, name: str) -> str | None:
        values = self.headers.get(name)
        if not values:
            return None
        value = values[0]
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


class _HeadersMiddlewareFactory(flight.ServerMiddlewareFactory):
    # `ServerCallContext` gives no access to request headers, so the middleware keeps them for `do_action`.
    def start_call(self, info: flight.CallInfo, headers: Mapping[str, list[Any]]) -> _HeadersMiddleware:
        return _HeadersMiddleware(headers)


@dataclass(frozen=True, kw_only=True, slots=True)
class TlsMaterial:
    cert_pem: str
    key_pem: str = field(repr=False)
    client_ca_pem: str | None = None

    @classmethod
    def from_settings(cls, settings: WorkerSettings) -> "TlsMaterial | None":
        if settings.tls_cert_file is None or settings.tls_key_file is None:
            return None
        return cls(
            cert_pem=_read(settings.tls_cert_file),
            key_pem=_read(settings.tls_key_file),
            client_ca_pem=_read(settings.tls_client_ca_file) if settings.tls_client_ca_file else None,
        )


def flight_location(host: str, port: int, *, tls: bool) -> str:
    return f"{'grpc+tls' if tls else 'grpc'}://{host}:{port}"


@dataclass(frozen=True, kw_only=True, slots=True)
class _EncodedResponse:
    data: bytes
    outcome: str


@dataclass(frozen=False, kw_only=True, slots=True)
class _CallLabels:
    action: str = _UNKNOWN
    source_type: str = _UNKNOWN
    request_id: str | None = field(default=None)


def deadline_seconds(header_value: str | None, request: ActionRequest) -> float:
    """The time the call may take: the router's remaining budget, never above the request's or the action's limit."""
    limit = min(ACTIONS[request.action].timeout_seconds, request.deadline_seconds)
    if header_value is None:
        return limit
    try:
        budget_ms = float(header_value)
    except ValueError:
        raise _Rejected(GatewayErrorKind.BAD_REQUEST, f"{HEADER_DEADLINE_MS} must be a number of milliseconds")
    if not math.isfinite(budget_ms):
        raise _Rejected(GatewayErrorKind.BAD_REQUEST, f"{HEADER_DEADLINE_MS} must be a finite number")
    if budget_ms <= 0:
        raise _Rejected(
            GatewayErrorKind.TIMEOUT, "the deadline passed before the call reached the worker", expected=True
        )
    return min(budget_ms / 1000, limit)


class ConnectorGatewayServer(flight.FlightServerBase):
    def __init__(
        self,
        location: str,
        *,
        dispatcher: Dispatcher,
        state: WorkerState,
        jwt_keys: list[str],
        tls: TlsMaterial | None,
    ) -> None:
        super().__init__(
            location,
            tls_certificates=[(tls.cert_pem, tls.key_pem)] if tls else None,
            verify_client=tls is not None and tls.client_ca_pem is not None,
            root_certificates=tls.client_ca_pem if tls else None,
            middleware={_MIDDLEWARE_KEY: _HeadersMiddlewareFactory()},
        )
        self._dispatcher = dispatcher
        self._state = state
        self._jwt_keys = jwt_keys
        metrics.CAPACITY.set(state.capacity)
        metrics.TRANSPORT_TLS.set(1 if tls else 0)

    # pyarrow-stubs types the result as `Action`, but pyarrow reads each item as an (type, description) tuple.
    def list_actions(self, context: flight.ServerCallContext) -> list[flight.ActionType]:  # type: ignore[override]
        return [
            flight.ActionType(type=HEALTH_ACTION, description="Report whether the worker takes calls."),
            *(
                flight.ActionType(type=str(action), description="Run a connector action.")
                for action in self._dispatcher.actions()
            ),
        ]

    def do_action(self, context: flight.ServerCallContext, action: flight.Action) -> Iterable[bytes]:
        if action.type == HEALTH_ACTION:
            return [self._health()]

        started = time.monotonic()
        labels = _CallLabels(action=_action_label(action.type))
        try:
            encoded = self._handle(context, action, started, labels)
        except CallBounced as bounced:
            self._record(labels, str(bounced.kind), started)
            # pyarrow sends `extra_info` as the gRPC status details, where the router reads the marker.
            raise flight.FlightUnavailableError(bounced.detail, bounced.marker)
        except _Rejected as rejection:
            encoded = self._encode(rejection.response(_elapsed_ms(started)))
        except Exception as error:
            logger.exception("connector_gateway_call_failed", action=labels.action, error_type=type(error).__name__)
            encoded = self._encode(
                error_response(
                    GatewayErrorKind.INTERNAL,
                    "the worker failed to run the call",
                    retry_safe=False,
                    expected=False,
                    exception_type=type(error).__name__,
                    duration_ms=_elapsed_ms(started),
                )
            )
        self._record(labels, encoded.outcome, started)
        return [encoded.data]

    def _handle(
        self, context: flight.ServerCallContext, action: flight.Action, started: float, labels: _CallLabels
    ) -> _EncodedResponse:
        if action.body.size > MAX_REQUEST_BYTES:
            raise _Rejected(
                GatewayErrorKind.BAD_REQUEST,
                f"the request is {action.body.size} bytes, the limit is {MAX_REQUEST_BYTES}",
            )
        if self._state.draining:
            raise CallBounced(GatewayErrorKind.DRAINING, "the worker is shutting down")

        middleware = _headers(context)
        body = action.body.to_pybytes()
        claims = self._authenticate(middleware.header(HEADER_AUTHORIZATION), body)
        request = _decode(body)
        labels.source_type = request.config.source_type[:_MAX_LABEL_LENGTH]
        labels.request_id = request.request_id
        try:
            check_request_claims(claims, request)
        except ClaimMismatch as mismatch:
            raise _Rejected(GatewayErrorKind.UNAUTHENTICATED, str(mismatch))
        _check_routing(action.type, middleware, request)
        if request.action not in self._dispatcher.actions():
            raise _Rejected(GatewayErrorKind.BAD_REQUEST, f"the worker has no handler for {request.action}")

        seconds = deadline_seconds(middleware.header(HEADER_DEADLINE_MS), request)
        deadline = Deadline(expires_at=started + seconds, is_cancelled=context.is_cancelled)
        return self._dispatch(request, deadline)

    def _authenticate(self, authorization: str | None, body: bytes) -> RequestClaims:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _Rejected(GatewayErrorKind.UNAUTHENTICATED, "the call has no bearer token")
        try:
            claims = verify_request_token(token.strip(), self._jwt_keys)
            check_body_hash(claims, body)
        except (InvalidToken, ClaimMismatch) as error:
            raise _Rejected(GatewayErrorKind.UNAUTHENTICATED, str(error))
        return claims

    def _dispatch(self, request: ActionRequest, deadline: Deadline) -> _EncodedResponse:
        admission = self._state.try_acquire()
        if admission is Admission.DRAINING:
            raise CallBounced(GatewayErrorKind.DRAINING, "the worker is shutting down")
        if admission is Admission.BUSY:
            metrics.BUSY_TOTAL.inc()
            raise CallBounced(GatewayErrorKind.BUSY, "every call slot of the worker is in use")
        metrics.IN_FLIGHT.inc()
        try:
            # Encoding copies the result, so it stays inside the slot: the capacity also bounds that memory.
            return self._encode(self._dispatcher.dispatch(request, deadline))
        finally:
            metrics.IN_FLIGHT.dec()
            self._state.release()

    def _encode(self, response: ActionResponse) -> _EncodedResponse:
        outcome = "ok" if response.error is None else str(response.error.kind)
        try:
            return _EncodedResponse(data=encode_response(response), outcome=outcome)
        except ContractError as error:
            fallback = error_response(
                GatewayErrorKind.INTERNAL,
                f"the worker could not encode the response: {error}",
                retry_safe=False,
                expected=False,
                exception_type=type(error).__name__,
                duration_ms=response.duration_ms,
            )
            return _EncodedResponse(data=encode_response(fallback), outcome=str(GatewayErrorKind.INTERNAL))

    def _health(self) -> bytes:
        status = {
            "status": "draining" if self._state.draining else "ok",
            "in_flight": self._state.in_flight,
            "capacity": self._state.capacity,
        }
        return json.dumps(status).encode()

    def _record(self, labels: _CallLabels, outcome: str, started: float) -> None:
        duration = time.monotonic() - started
        metrics.ACTION_TOTAL.labels(action=labels.action, source_type=labels.source_type, outcome=outcome).inc()
        metrics.ACTION_DURATION_SECONDS.labels(action=labels.action, outcome=outcome).observe(duration)
        logger.info(
            "connector_gateway_call",
            action=labels.action,
            source_type=labels.source_type,
            request_id=labels.request_id,
            outcome=outcome,
            duration_ms=int(duration * 1000),
        )


def _decode(body: bytes) -> ActionRequest:
    try:
        return decode_request(body)
    except ContractError as error:
        raise _Rejected(GatewayErrorKind.BAD_REQUEST, str(error))


def _check_routing(action_type: str, middleware: _HeadersMiddleware, request: ActionRequest) -> None:
    # The router routes on the header and the token, never on the body, so all three must name the same call.
    header_action = middleware.header(HEADER_ACTION)
    if header_action != request.action or action_type != request.action:
        raise _Rejected(
            GatewayErrorKind.BAD_REQUEST,
            f"the action type, the {HEADER_ACTION} header and the body name different actions",
        )
    header_request_id = middleware.header(HEADER_REQUEST_ID)
    if header_request_id is not None and header_request_id != request.request_id:
        raise _Rejected(GatewayErrorKind.BAD_REQUEST, f"the {HEADER_REQUEST_ID} header and the body differ")


def _headers(context: flight.ServerCallContext) -> _HeadersMiddleware:
    middleware = context.get_middleware(_MIDDLEWARE_KEY)
    if not isinstance(middleware, _HeadersMiddleware):
        raise RuntimeError("the headers middleware is not installed")
    return middleware


def _action_label(action_type: str) -> str:
    return action_type if action_type in _ACTION_LABELS else _UNKNOWN


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as file:
        return file.read()


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# A forkserver that drains stops once its children end. Draining waited for them already, so this is short.
_FORKSERVER_STOP_SECONDS = 5.0


def start_forkservers(settings: WorkerSettings, socket_dir: str, module: str) -> list[ForkserverProcess]:
    configs = [
        ForkserverConfig(
            socket_path=f"{socket_dir}/forkserver-{index}.sock",
            load_sources=settings.load_sources,
            warmups=settings.warmups,
            memory_headroom_bytes=settings.child_memory_headroom_mb * 1024 * 1024,
            open_files=settings.child_open_files,
            max_children=settings.capacity,
        )
        for index in range(settings.forkservers)
    ]
    # Every forkserver loads Django and the sources, so they start together.
    forkservers = [ForkserverProcess.launch(config, module=module) for config in configs]
    try:
        for forkserver in forkservers:
            forkserver.wait_ready()
    except BaseException:
        for forkserver in forkservers:
            forkserver.stop(timeout=_FORKSERVER_STOP_SECONDS)
        raise
    return forkservers


def main(*, forkserver_module: str = FORKSERVER_MODULE) -> None:
    settings = WorkerSettings.from_env()
    state = WorkerState(settings.capacity)
    socket_dir = tempfile.mkdtemp(prefix="connector-gateway-")
    forkservers: list[ForkserverProcess] = []
    dispatcher: Dispatcher
    if settings.isolation == "forkserver":
        # The Flight process holds the token keys. A connector child runs as the same user, and must not read
        # them from this process's environment or memory.
        make_undumpable()
        forkservers = start_forkservers(settings, socket_dir, forkserver_module)
        actions = [ConnectorAction(action) for action in forkservers[0].describe()["actions"]]
        dispatcher = ForkserverDispatcher([forkserver.endpoint for forkserver in forkservers], actions)
    else:
        dispatcher = InlineDispatcher(load_actions_registry(), setup_django=settings.load_sources)
    tls = TlsMaterial.from_settings(settings)
    server = ConnectorGatewayServer(
        flight_location(settings.flight_host, settings.flight_port, tls=tls is not None),
        dispatcher=dispatcher,
        state=state,
        jwt_keys=settings.jwt_keys,
        tls=tls,
    )
    probes = ProbeServer(settings.http_host, settings.http_port, state)
    probes.start()
    state.mark_ready()
    logger.info(
        "connector_gateway_started",
        flight_port=server.port,
        http_port=probes.port,
        isolation=settings.isolation,
        forkservers=[forkserver.pid for forkserver in forkservers],
        transport="tls" if tls else "plaintext",
    )

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    exit_code = 0
    # A short wait timeout lets the main thread run the signal handlers.
    while not stop.wait(timeout=1):
        if not all(forkserver.alive() for forkserver in forkservers):
            # Calls to a dead forkserver fail, so the pod restarts.
            logger.error("connector_gateway_forkserver_died")
            exit_code = 1
            break

    state.begin_drain()
    drained = state.wait_idle(settings.drain_seconds)
    logger.info("connector_gateway_stopping", drained=drained, in_flight=state.in_flight)
    for forkserver in forkservers:
        forkserver.stop(timeout=_FORKSERVER_STOP_SECONDS)
    shutil.rmtree(socket_dir, ignore_errors=True)
    probes.stop()
    # `shutdown` waits for every call in flight, so it runs in a thread that `main` stops waiting for.
    stopper = threading.Thread(target=server.shutdown, name="flight-shutdown", daemon=True)
    stopper.start()
    stopper.join(timeout=SHUTDOWN_GRACE_SECONDS)
    if stopper.is_alive():
        logger.warning("connector_gateway_forced_exit", in_flight=state.in_flight)
        os._exit(1)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
