import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast

import pytest

from prometheus_client import REGISTRY
from pyarrow import flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    CONTRACT_VERSION,
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_DEADLINE_MS,
    HEADER_REQUEST_ID,
    MAX_ERROR_MESSAGE_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ConnectorAction,
    GatewayErrorKind,
    body_sha256,
    encode_request,
    request_claims,
)

from ..actions import ActionFailed, ActionRegistry, Deadline
from ..dispatch import UNEXPECTED_FAILURE_MESSAGE, InlineDispatcher
from ..server import HEALTH_ACTION, _Rejected, deadline_seconds
from ..state import Admission, WorkerState
from .conftest import ACTION, Gateway, build_request, call_headers, make_certificates, mint, start_gateway


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_valid_call_dispatches_and_counts(gateway: Gateway, handled: list[ActionRequest]) -> None:
    labels = {"action": str(ACTION), "source_type": "Postgres", "outcome": "ok"}
    before = _sample("connector_gateway_action_total", **labels)
    before_duration = _sample("connector_gateway_action_duration_seconds_count", action=str(ACTION), outcome="ok")

    response = gateway.call_request(build_request())

    assert response.ok
    assert response.result == {"valid": True, "team_id": 7}
    assert [request.request_id for request in handled] == ["req-1"]
    assert _sample("connector_gateway_action_total", **labels) == before + 1
    assert (
        _sample("connector_gateway_action_duration_seconds_count", action=str(ACTION), outcome="ok")
        == before_duration + 1
    )


def _body(request: ActionRequest) -> bytes:
    return encode_request(request)


def _payload(**overrides: Any) -> bytes:
    return json.dumps({**json.loads(_body(build_request())), **overrides}).encode()


@dataclass(frozen=True, kw_only=True, slots=True)
class _Call:
    action_type: str
    body: bytes
    headers: dict[str, str]


def _signed(body: bytes, *, action: str = str(ACTION), **header_overrides: str) -> _Call:
    # Headers whose token covers `body` exactly, for bodies that do not decode.
    token = mint({"team_id": 7, "action": action, "request_id": "req-1", "body_sha256": body_sha256(body)})
    headers = {HEADER_AUTHORIZATION: f"Bearer {token}", HEADER_ACTION: action, HEADER_REQUEST_ID: "req-1"}
    return _Call(action_type=action, body=body, headers={**headers, **header_overrides})


def _valid(**header_overrides: str) -> _Call:
    request = build_request()
    body = _body(request)
    return _Call(action_type=str(ACTION), body=body, headers={**call_headers(request, body), **header_overrides})


def _with_claims(**claims: Any) -> _Call:
    request = build_request()
    body = _body(request)
    return _Call(action_type=str(ACTION), body=body, headers=call_headers(request, body, **claims))


def _with_token(token: str) -> _Call:
    return _valid(**{HEADER_AUTHORIZATION: f"Bearer {token}"})


def _claims() -> dict[str, Any]:
    request = build_request()
    return request_claims(request, _body(request))


def _unregistered_action() -> _Call:
    request = build_request(action=ConnectorAction.SOURCE_GET_SCHEMAS)
    body = _body(request)
    return _Call(action_type=str(request.action), body=body, headers=call_headers(request, body))


REJECTIONS: list[tuple[str, Callable[[], _Call], GatewayErrorKind]] = [
    ("no token", lambda: _valid(**{HEADER_AUTHORIZATION: ""}), GatewayErrorKind.UNAUTHENTICATED),
    ("not a bearer token", lambda: _valid(**{HEADER_AUTHORIZATION: "Basic abc"}), GatewayErrorKind.UNAUTHENTICATED),
    ("malformed token", lambda: _with_token("not-a-jwt"), GatewayErrorKind.UNAUTHENTICATED),
    ("wrong key", lambda: _with_token(mint(_claims(), key="another-key")), GatewayErrorKind.UNAUTHENTICATED),
    ("expired", lambda: _with_token(mint(_claims(), ttl=-5)), GatewayErrorKind.UNAUTHENTICATED),
    (
        "wrong audience",
        lambda: _with_token(mint(_claims(), audience="posthog:recording_api")),
        GatewayErrorKind.UNAUTHENTICATED,
    ),
    ("missing claim", lambda: _with_token(mint({"team_id": 7})), GatewayErrorKind.UNAUTHENTICATED),
    ("other team", lambda: _with_claims(team_id=8), GatewayErrorKind.UNAUTHENTICATED),
    ("other action", lambda: _with_claims(action="source.get_schemas"), GatewayErrorKind.UNAUTHENTICATED),
    ("other request id", lambda: _with_claims(request_id="req-2"), GatewayErrorKind.UNAUTHENTICATED),
    ("other body", lambda: _with_claims(body_sha256="0" * 64), GatewayErrorKind.UNAUTHENTICATED),
    ("action header differs", lambda: _valid(**{HEADER_ACTION: "source.get_schemas"}), GatewayErrorKind.BAD_REQUEST),
    ("request id header differs", lambda: _valid(**{HEADER_REQUEST_ID: "req-2"}), GatewayErrorKind.BAD_REQUEST),
    (
        "action type differs",
        lambda: replace(_valid(), action_type="source.get_schemas"),
        GatewayErrorKind.BAD_REQUEST,
    ),
    ("oversize request", lambda: _signed(b" " * (MAX_REQUEST_BYTES + 1)), GatewayErrorKind.BAD_REQUEST),
    ("malformed json", lambda: _signed(b"{not json"), GatewayErrorKind.BAD_REQUEST),
    (
        "other contract version",
        lambda: _signed(_payload(contract_version=CONTRACT_VERSION + 1)),
        GatewayErrorKind.BAD_REQUEST,
    ),
    (
        "unknown action",
        lambda: _signed(_payload(action="source.unknown"), action="source.unknown"),
        GatewayErrorKind.BAD_REQUEST,
    ),
    ("no handler for the action", _unregistered_action, GatewayErrorKind.BAD_REQUEST),
    ("deadline header is not a number", lambda: _valid(**{HEADER_DEADLINE_MS: "soon"}), GatewayErrorKind.BAD_REQUEST),
    ("deadline already passed", lambda: _valid(**{HEADER_DEADLINE_MS: "0"}), GatewayErrorKind.TIMEOUT),
]


@pytest.mark.parametrize(
    "build, kind", [(build, kind) for _, build, kind in REJECTIONS], ids=[name for name, _, _ in REJECTIONS]
)
def test_rejected_calls_return_a_retry_safe_error_without_running_the_handler(
    gateway: Gateway,
    handled: list[ActionRequest],
    build: Callable[[], _Call],
    kind: GatewayErrorKind,
) -> None:
    call = build()

    response = gateway.call(call.action_type, call.body, call.headers)

    assert not response.ok
    assert response.error is not None
    assert response.error.kind == kind
    assert response.error.retry_safe
    assert handled == []


@pytest.mark.parametrize(
    "error, kind, exception_type, expected",
    [
        (
            ActionFailed("refused: " + "x" * 10_000, exception_type="AuthError"),
            GatewayErrorKind.SOURCE_ERROR,
            "AuthError",
            True,
        ),
        (
            ActionFailed("host is private", kind=GatewayErrorKind.HOST_NOT_ALLOWED),
            GatewayErrorKind.HOST_NOT_ALLOWED,
            None,
            True,
        ),
        (
            RuntimeError("could not connect to postgres://user:fake-password-3f9a@db.example.com"),
            GatewayErrorKind.INTERNAL,
            "RuntimeError",
            False,
        ),
    ],
    ids=["source error", "typed source error", "unexpected exception"],
)
def test_handler_failure_maps_to_an_error_that_is_not_retry_safe(
    error: Exception, kind: GatewayErrorKind, exception_type: str | None, expected: bool
) -> None:
    def handler(request: ActionRequest, deadline: Deadline) -> None:
        raise error

    gateway = start_gateway({ACTION: handler})
    try:
        response = gateway.call_request(build_request())
    finally:
        gateway.server.shutdown()

    assert response.error is not None
    assert response.error.kind == kind
    assert response.error.exception_type == exception_type
    assert response.error.expected is expected
    assert not response.error.retry_safe
    assert len(response.error.message.encode()) <= MAX_ERROR_MESSAGE_BYTES
    if isinstance(error, ActionFailed):
        assert response.error.message == str(error)[: len(response.error.message)]
    else:
        # The text of an unexpected exception can hold config values, so it never reaches the caller.
        assert response.error.message == UNEXPECTED_FAILURE_MESSAGE


@pytest.mark.parametrize(
    "result",
    [{"rows": "z" * MAX_RESPONSE_BYTES}, {"value": object()}],
    ids=["oversize", "not json"],
)
def test_result_that_cannot_be_encoded_returns_internal(result: Any) -> None:
    gateway = start_gateway({ACTION: lambda request, deadline: result})
    try:
        response = gateway.call_request(build_request())
    finally:
        gateway.server.shutdown()

    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.INTERNAL
    assert not response.error.retry_safe


def test_handler_that_runs_past_its_deadline_returns_timeout() -> None:
    never_set = threading.Event()

    def handler(request: ActionRequest, deadline: Deadline) -> str:
        while not deadline.expired():
            never_set.wait(timeout=deadline.remaining_seconds() + 0.001)
        return "late"

    gateway = start_gateway({ACTION: handler})
    try:
        response = gateway.call_request(build_request(), **{HEADER_DEADLINE_MS: "20"})
    finally:
        gateway.server.shutdown()

    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.TIMEOUT
    assert not response.error.retry_safe


@pytest.mark.parametrize(
    "header, request_deadline, expected",
    [
        (None, 30.0, 30.0),
        (None, 5.0, 5.0),
        ("2500", 30.0, 2.5),
        ("2500.5", 30.0, 2.5005),
        ("120000", 30.0, 30.0),
        ("120000", 10.0, 10.0),
    ],
    ids=["action limit", "request limit", "header", "fractional header", "header above action", "header above request"],
)
def test_deadline_seconds(header: str | None, request_deadline: float, expected: float) -> None:
    request = build_request(deadline_seconds=request_deadline)

    assert deadline_seconds(header, request) == pytest.approx(expected)


@pytest.mark.parametrize(
    "header, kind",
    [
        ("soon", GatewayErrorKind.BAD_REQUEST),
        ("nan", GatewayErrorKind.BAD_REQUEST),
        ("inf", GatewayErrorKind.BAD_REQUEST),
        ("0", GatewayErrorKind.TIMEOUT),
        ("-10", GatewayErrorKind.TIMEOUT),
    ],
)
def test_deadline_seconds_rejects(header: str, kind: GatewayErrorKind) -> None:
    with pytest.raises(_Rejected) as rejected:
        deadline_seconds(header, build_request())

    assert rejected.value.kind == kind


@pytest.mark.parametrize("case", ["busy", "draining", "handler started"])
def test_only_a_call_that_never_started_carries_the_refused_marker(case: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    ran: list[str] = []

    def handler(request: ActionRequest, deadline: Deadline) -> str:
        ran.append(request.request_id)
        if request.request_id == "req-busy-handler":
            # Work started, so even a handler's own `busy` must not tell the router that the call can move.
            raise ActionFailed("the source is busy", kind=GatewayErrorKind.BUSY)
        entered.set()
        release.wait(timeout=10)
        return request.request_id

    gateway = start_gateway({ACTION: handler}, capacity=1 if case == "busy" else 4)
    holder = threading.Thread(target=lambda: gateway.call_request(build_request(request_id="req-holder")))
    busy_before = _sample("connector_gateway_busy_total")
    try:
        if case == "busy":
            holder.start()
            assert entered.wait(timeout=10)
        if case == "draining":
            gateway.state.begin_drain()
        call = build_request(request_id="req-busy-handler" if case == "handler started" else "req-2")
        # The router retries on another worker only a gRPC UNAVAILABLE whose status details carry the marker.
        if case == "handler started":
            response = gateway.call_request(call)
        else:
            with pytest.raises(flight.FlightUnavailableError, match=f"^{case}: ") as bounced:
                gateway.call_request(call)
    finally:
        release.set()
        if holder.is_alive():
            holder.join(timeout=10)
        gateway.server.shutdown()

    if case == "handler started":
        assert response.error is not None
        assert (response.error.kind, response.error.retry_safe) == (GatewayErrorKind.BUSY, False)
        assert ran == ["req-busy-handler"]
    else:
        assert bounced.value.extra_info == f"connector-gateway-refused:{case}".encode()
        assert "req-2" not in ran
    assert _sample("connector_gateway_busy_total") == busy_before + (1 if case == "busy" else 0)
    assert gateway.state.in_flight == 0


def test_health_and_list_actions(gateway: Gateway) -> None:
    results = list(gateway.client.do_action(flight.Action(HEALTH_ACTION, b"")))
    listed = [action.type for action in gateway.client.list_actions()]

    assert json.loads(results[0].body.to_pybytes()) == {"status": "ok", "in_flight": 0, "capacity": 4}
    assert listed == [HEALTH_ACTION, str(ACTION)]


def test_unknown_action_type_is_counted_under_a_fixed_label(gateway: Gateway) -> None:
    labels = {"source_type": "unknown", "outcome": "unauthenticated"}
    before = _sample("connector_gateway_action_total", action="unknown", **labels)

    gateway.call("made-up-action-from-a-header", b"{}", {})

    assert _sample("connector_gateway_action_total", action="unknown", **labels) == before + 1
    assert _sample("connector_gateway_action_total", action="made-up-action-from-a-header", **labels) == 0


def test_slot_is_held_until_the_response_is_encoded() -> None:
    encoding = threading.Event()
    release = threading.Event()

    class _SlowToCopy:
        # Encoding deep-copies the result, so this blocks the first call while it encodes.
        def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
            encoding.set()
            release.wait(timeout=10)
            return {"rows": 1}

    # Not a JSON value on purpose: only a custom object lets the test pause inside encoding.
    gateway = start_gateway({ACTION: lambda request, deadline: cast(Any, _SlowToCopy())}, capacity=1)
    first: list[Any] = []
    thread = threading.Thread(target=lambda: first.append(gateway.call_request(build_request())))
    try:
        thread.start()
        assert encoding.wait(timeout=10)

        with pytest.raises(flight.FlightUnavailableError) as bounced:
            gateway.call_request(replace(build_request(), request_id="req-2"))
    finally:
        release.set()
        thread.join(timeout=10)
        gateway.server.shutdown()

    assert bounced.value.extra_info == b"connector-gateway-refused:busy"
    assert first[0].ok
    assert first[0].result == {"rows": 1}


def test_drain_refuses_a_slot_to_a_call_that_passed_the_early_check() -> None:
    state = WorkerState(capacity=2)
    state.mark_ready()

    state.begin_drain()
    admission = state.try_acquire()

    assert admission is Admission.DRAINING
    assert state.in_flight == 0
    assert state.wait_idle(timeout=0)


@pytest.mark.parametrize(
    "deadline",
    [
        Deadline(expires_at=0.0, is_cancelled=lambda: False),
        Deadline(expires_at=float("inf"), is_cancelled=lambda: True),
    ],
    ids=["deadline passed", "caller cancelled"],
)
def test_handler_does_not_start_after_the_deadline(deadline: Deadline) -> None:
    started: list[ActionRequest] = []
    dispatcher = InlineDispatcher(ActionRegistry([(ACTION, lambda request, _: started.append(request))]))

    response = dispatcher.dispatch(build_request(), deadline)

    assert response.error is not None
    assert response.error.kind == GatewayErrorKind.TIMEOUT
    assert response.error.retry_safe
    assert started == []


@pytest.mark.parametrize(
    "require_client_cert, send_client_cert, accepted",
    [(False, False, True), (True, True, True), (True, False, False)],
    ids=["tls", "mutual tls", "mutual tls without a client certificate"],
)
def test_tls_listener(require_client_cert: bool, send_client_cert: bool, accepted: bool) -> None:
    certificates = make_certificates(require_client_cert=require_client_cert)
    gateway = start_gateway(
        {ACTION: lambda request, deadline: "ok"},
        tls=certificates.server,
        client_cert_pem=certificates.client_cert_pem if send_client_cert else None,
        client_key_pem=certificates.client_key_pem if send_client_cert else None,
    )
    try:
        if accepted:
            assert gateway.call_request(build_request()).ok
        else:
            with pytest.raises(flight.FlightError):
                gateway.call_request(build_request())
    finally:
        gateway.server.shutdown()


def test_tls_listener_refuses_a_plaintext_client() -> None:
    certificates = make_certificates(require_client_cert=False)
    gateway = start_gateway({ACTION: lambda request, deadline: "ok"}, tls=certificates.server)
    plaintext = flight.FlightClient(f"grpc://localhost:{gateway.server.port}")
    try:
        with pytest.raises(flight.FlightError):
            list(plaintext.do_action(flight.Action(HEALTH_ACTION, b""), options=flight.FlightCallOptions(timeout=5)))
    finally:
        plaintext.close()
        gateway.server.shutdown()


@pytest.mark.parametrize("tls", [False, True], ids=["plaintext", "tls"])
def test_transport_gauge_reports_the_listener_transport(tls: bool) -> None:
    certificates = make_certificates(require_client_cert=False)
    gateway = start_gateway({ACTION: lambda request, deadline: "ok"}, tls=certificates.server if tls else None)
    try:
        assert _sample("connector_gateway_worker_transport_tls") == (1.0 if tls else 0.0)
        assert gateway.call_request(build_request()).ok
    finally:
        gateway.server.shutdown()
