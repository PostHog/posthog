import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest

from prometheus_client import REGISTRY
from pyarrow import flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    CONTRACT_VERSION,
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_DEADLINE_MS,
    HEADER_IDEMPOTENT,
    HEADER_REQUEST_ID,
    MAX_ERROR_MESSAGE_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ActionResponse,
    ActionResult,
    ConnectorAction,
    DiscoverSchemasResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TokenRefreshError,
    TokenRefreshRequired,
    TransportError,
    TransportErrorKind,
    ValidateResult,
    body_sha256,
    encode_request,
    request_claims,
)

from ..actions import ActionRegistry, ClassifiedSourceError, Deadline
from ..dispatch import UNEXPECTED_FAILURE_MESSAGE, InlineDispatcher
from ..server import HEALTH_ACTION, ConnectorGatewayServer, _Rejected, deadline_seconds
from ..state import Admission, WorkerState
from .conftest import ACTION, Gateway, build_request, call_headers, make_certificates, mint, start_gateway

OK = ValidateResult(valid=True)


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _transport_error(response: ActionResponse) -> TransportError:
    assert not response.ok
    assert isinstance(response.error, TransportError)
    return response.error


def test_valid_call_dispatches_and_counts(gateway: Gateway, handled: list[ActionRequest]) -> None:
    labels = {"action": str(ACTION), "source_type": "Postgres", "outcome": "ok"}
    before = _sample("connector_gateway_action_total", **labels)
    before_duration = _sample("connector_gateway_action_duration_seconds_count", action=str(ACTION), outcome="ok")

    response = gateway.call_request(build_request())

    assert response.ok
    assert response.result == ValidateResult(valid=True, message="team 7")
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


def _call(request: ActionRequest, **header_overrides: str) -> _Call:
    body = _body(request)
    return _Call(
        action_type=str(request.action), body=body, headers={**call_headers(request, body), **header_overrides}
    )


def _valid(**header_overrides: str) -> _Call:
    return _call(build_request(), **header_overrides)


def _without_header(name: str) -> _Call:
    call = _valid()
    return replace(call, headers={key: value for key, value in call.headers.items() if key != name})


def _with_claims(**claims: Any) -> _Call:
    request = build_request()
    body = _body(request)
    return _Call(action_type=str(ACTION), body=body, headers=call_headers(request, body, **claims))


def _with_token(token: str) -> _Call:
    return _valid(**{HEADER_AUTHORIZATION: f"Bearer {token}"})


def _claims() -> dict[str, Any]:
    request = build_request()
    return request_claims(request, _body(request))


def _custom_source_marked_idempotent() -> _Call:
    # The table never lets a Custom source validation run twice, so the header may not allow a retry.
    request = build_request(config=ResolvedConfig(source_type="Custom", job_inputs={}))
    return _call(request, **{HEADER_IDEMPOTENT: "true"})


OTHER_ACTION = ConnectorAction.SOURCE_DISCOVER_SCHEMAS.value

REJECTIONS: list[tuple[str, Callable[[], _Call], TransportErrorKind]] = [
    ("no token", lambda: _valid(**{HEADER_AUTHORIZATION: ""}), TransportErrorKind.UNAUTHENTICATED),
    ("not a bearer token", lambda: _valid(**{HEADER_AUTHORIZATION: "Basic abc"}), TransportErrorKind.UNAUTHENTICATED),
    ("malformed token", lambda: _with_token("not-a-jwt"), TransportErrorKind.UNAUTHENTICATED),
    ("wrong key", lambda: _with_token(mint(_claims(), key="another-key")), TransportErrorKind.UNAUTHENTICATED),
    ("expired", lambda: _with_token(mint(_claims(), ttl=-5)), TransportErrorKind.UNAUTHENTICATED),
    (
        "wrong audience",
        lambda: _with_token(mint(_claims(), audience="posthog:recording_api")),
        TransportErrorKind.UNAUTHENTICATED,
    ),
    ("missing claim", lambda: _with_token(mint({"team_id": 7})), TransportErrorKind.UNAUTHENTICATED),
    ("other team", lambda: _with_claims(team_id=8), TransportErrorKind.UNAUTHENTICATED),
    ("other action", lambda: _with_claims(action=OTHER_ACTION), TransportErrorKind.UNAUTHENTICATED),
    ("other request id", lambda: _with_claims(request_id="req-2"), TransportErrorKind.UNAUTHENTICATED),
    ("other body", lambda: _with_claims(body_sha256="0" * 64), TransportErrorKind.UNAUTHENTICATED),
    ("action header differs", lambda: _valid(**{HEADER_ACTION: OTHER_ACTION}), TransportErrorKind.BAD_REQUEST),
    ("request id header differs", lambda: _valid(**{HEADER_REQUEST_ID: "req-2"}), TransportErrorKind.BAD_REQUEST),
    ("request id header missing", lambda: _without_header(HEADER_REQUEST_ID), TransportErrorKind.BAD_REQUEST),
    ("idempotent header raises the policy", _custom_source_marked_idempotent, TransportErrorKind.BAD_REQUEST),
    ("action type differs", lambda: replace(_valid(), action_type=OTHER_ACTION), TransportErrorKind.BAD_REQUEST),
    ("oversize request", lambda: _signed(b" " * (MAX_REQUEST_BYTES + 1)), TransportErrorKind.BAD_REQUEST),
    ("malformed json", lambda: _signed(b"{not json"), TransportErrorKind.BAD_REQUEST),
    (
        "other contract version",
        lambda: _signed(_payload(contract_version=CONTRACT_VERSION + 1)),
        TransportErrorKind.BAD_REQUEST,
    ),
    (
        "unknown action",
        lambda: _signed(_payload(action="source.unknown"), action="source.unknown"),
        TransportErrorKind.BAD_REQUEST,
    ),
    ("no handler for the action", lambda: _call(build_request(action=OTHER_ACTION)), TransportErrorKind.BAD_REQUEST),
    (
        "deadline header is not a number",
        lambda: _valid(**{HEADER_DEADLINE_MS: "soon"}),
        TransportErrorKind.BAD_REQUEST,
    ),
    ("deadline already passed", lambda: _valid(**{HEADER_DEADLINE_MS: "0"}), TransportErrorKind.TIMEOUT),
]


@pytest.mark.parametrize(
    "build, kind", [(build, kind) for _, build, kind in REJECTIONS], ids=[name for name, _, _ in REJECTIONS]
)
def test_rejected_calls_return_a_retry_safe_error_without_running_the_handler(
    gateway: Gateway,
    handled: list[ActionRequest],
    build: Callable[[], _Call],
    kind: TransportErrorKind,
) -> None:
    call = build()

    response = gateway.call(call.action_type, call.body, call.headers)

    error = _transport_error(response)
    assert error.kind == kind
    assert error.retry_safe
    assert handled == []


CLASSIFIED = SourceError(
    code=SourceErrorCode.HOST_NOT_ALLOWED,
    user_message="refused: " + "x" * 10_000,
    retryable=False,
    http_status=400,
    exception_type="HostNotAllowedError",
)


@pytest.mark.parametrize(
    "raised, expected",
    [
        (ClassifiedSourceError(CLASSIFIED), CLASSIFIED),
        (TokenRefreshRequired(42), TokenRefreshError(integration_id=42)),
        (TokenRefreshRequired("0190a1b2-uuid"), TokenRefreshError(integration_id="0190a1b2-uuid")),
        (
            RuntimeError("could not connect to postgres://user:fake-password-3f9a@db.example.com"),
            SourceError(
                code=SourceErrorCode.UNEXPECTED,
                user_message=UNEXPECTED_FAILURE_MESSAGE,
                retryable=False,
                http_status=500,
                expected=False,
                exception_type="RuntimeError",
            ),
        ),
    ],
    ids=["classified source error", "token refresh", "custom source token refresh", "unclassified exception"],
)
def test_handler_failure_maps_to_its_error(raised: Exception, expected: SourceError | TokenRefreshError) -> None:
    def handler(request: ActionRequest, deadline: Deadline) -> ActionResult:
        raise raised

    gateway = start_gateway({ACTION: handler})
    try:
        response = gateway.call_request(build_request())
    finally:
        gateway.server.shutdown()

    assert not response.ok
    if isinstance(expected, SourceError):
        assert isinstance(response.error, SourceError)
        # The encoder cuts long text, so compare the start and check the limit.
        assert response.error.model_copy(update={"user_message": ""}) == expected.model_copy(
            update={"user_message": ""}
        )
        assert expected.user_message.startswith(response.error.user_message)
        assert len(response.error.user_message.encode()) <= MAX_ERROR_MESSAGE_BYTES
        # The text of an unclassified exception can hold config values, so it never reaches the caller.
        assert "fake-password" not in response.error.detail
    else:
        assert response.error == expected


@pytest.mark.parametrize(
    "result",
    [ValidateResult(valid=True, message="z" * MAX_RESPONSE_BYTES), DiscoverSchemasResult(schemas=[])],
    ids=["oversize", "result model of another action"],
)
def test_result_that_cannot_be_sent_returns_internal(result: ActionResult) -> None:
    gateway = start_gateway({ACTION: lambda request, deadline: result})
    try:
        response = gateway.call_request(build_request())
    finally:
        gateway.server.shutdown()

    error = _transport_error(response)
    assert error.kind == TransportErrorKind.INTERNAL
    assert not error.retry_safe


def test_handler_that_runs_past_its_deadline_returns_timeout() -> None:
    never_set = threading.Event()

    def handler(request: ActionRequest, deadline: Deadline) -> ActionResult:
        while not deadline.expired():
            never_set.wait(timeout=deadline.remaining_seconds() + 0.001)
        return OK

    gateway = start_gateway({ACTION: handler})
    try:
        response = gateway.call_request(build_request(), **{HEADER_DEADLINE_MS: "20"})
    finally:
        gateway.server.shutdown()

    error = _transport_error(response)
    assert error.kind == TransportErrorKind.TIMEOUT
    assert not error.retry_safe


@pytest.mark.parametrize(
    "header, request_deadline, expected",
    [
        (None, 30.0, 30.0),
        (None, 110.0, 110.0),
        ("2500", 30.0, 2.5),
        ("2500.5", 30.0, 2.5005),
        ("200000", 30.0, 30.0),
        ("200000", 110.0, 110.0),
    ],
    ids=[
        "request deadline",
        "request deadline at the action cap",
        "header",
        "fractional header",
        "header above the request deadline",
        "header above the action cap",
    ],
)
def test_deadline_seconds(header: str | None, request_deadline: float, expected: float) -> None:
    request = build_request(deadline_seconds=request_deadline)

    assert deadline_seconds(header, request) == pytest.approx(expected)


@pytest.mark.parametrize(
    "header, kind",
    [
        ("soon", TransportErrorKind.BAD_REQUEST),
        ("nan", TransportErrorKind.BAD_REQUEST),
        ("inf", TransportErrorKind.BAD_REQUEST),
        ("0", TransportErrorKind.TIMEOUT),
        ("-10", TransportErrorKind.TIMEOUT),
    ],
)
def test_deadline_seconds_rejects(header: str, kind: TransportErrorKind) -> None:
    with pytest.raises(_Rejected) as rejected:
        deadline_seconds(header, build_request())

    assert rejected.value.error.kind == kind
    assert rejected.value.error.retry_safe


def _assert_refused(refused: pytest.ExceptionInfo[flight.FlightUnavailableError], kind: str) -> None:
    # The router's failover matches these exact status details, so a change here breaks retries.
    assert refused.type is flight.FlightUnavailableError
    assert refused.value.extra_info == f"connector-gateway-refused:{kind}".encode()


def test_draining_worker_refuses_calls(gateway: Gateway, handled: list[ActionRequest]) -> None:
    labels = {"action": str(ACTION), "source_type": "unknown", "outcome": "draining"}
    before = _sample("connector_gateway_action_total", **labels)
    gateway.state.begin_drain()

    with pytest.raises(flight.FlightUnavailableError) as refused:
        gateway.call_request(build_request())

    _assert_refused(refused, "draining")
    assert handled == []
    assert _sample("connector_gateway_action_total", **labels) == before + 1


@pytest.mark.parametrize("case", ["busy", "draining", "handler started"])
def test_only_a_call_that_never_started_carries_the_refused_marker(case: str) -> None:
    entered = threading.Event()
    release = threading.Event()
    ran: list[str] = []

    def handler(request: ActionRequest, deadline: Deadline) -> ActionResult:
        ran.append(request.request_id)
        if request.request_id == "req-source-error":
            # Work started, so even a failure the handler reports must not tell the router that the call can move.
            raise ClassifiedSourceError(
                SourceError(
                    code=SourceErrorCode.CONNECTION_FAILED, user_message="busy source", retryable=True, http_status=503
                )
            )
        entered.set()
        release.wait(timeout=10)
        return OK

    gateway = start_gateway({ACTION: handler}, capacity=1 if case == "busy" else 4)
    holder = threading.Thread(target=lambda: gateway.call_request(build_request(request_id="req-holder")))
    busy_before = _sample("connector_gateway_busy_total")
    try:
        if case == "busy":
            holder.start()
            assert entered.wait(timeout=10)
        if case == "draining":
            gateway.state.begin_drain()
        call = build_request(request_id="req-source-error" if case == "handler started" else "req-2")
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
        assert isinstance(response.error, SourceError)
        assert ran == ["req-source-error"]
    else:
        _assert_refused(bounced, case)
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

    response = gateway.call("made-up-action-from-a-header", b"{}", {})

    assert _transport_error(response).kind == TransportErrorKind.UNAUTHENTICATED
    assert _sample("connector_gateway_action_total", action="unknown", **labels) == before + 1
    assert _sample("connector_gateway_action_total", action="made-up-action-from-a-header", **labels) == 0


def test_slot_is_held_until_the_response_is_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    encoding = threading.Event()
    release = threading.Event()
    real_encode = ConnectorGatewayServer._encode

    def slow_encode(self: ConnectorGatewayServer, response: ActionResponse) -> Any:
        # Only the first call's successful response waits, so the second call's refusal can encode.
        if response.ok and not encoding.is_set():
            encoding.set()
            release.wait(timeout=10)
        return real_encode(self, response)

    monkeypatch.setattr(ConnectorGatewayServer, "_encode", slow_encode)
    gateway = start_gateway({ACTION: lambda request, deadline: OK}, capacity=1)
    first: list[ActionResponse] = []
    thread = threading.Thread(target=lambda: first.append(gateway.call_request(build_request())))
    try:
        thread.start()
        assert encoding.wait(timeout=10)

        with pytest.raises(flight.FlightUnavailableError) as refused:
            gateway.call_request(build_request(request_id="req-2"))
    finally:
        release.set()
        thread.join(timeout=10)
        gateway.server.shutdown()

    _assert_refused(refused, "busy")
    assert first[0].ok
    assert first[0].result == OK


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

    def handler(request: ActionRequest, deadline: Deadline) -> ActionResult:
        started.append(request)
        return OK

    dispatcher = InlineDispatcher(ActionRegistry([(ACTION, handler)]))

    response = dispatcher.dispatch(build_request(), deadline)

    error = _transport_error(response)
    assert error.kind == TransportErrorKind.TIMEOUT
    assert error.retry_safe
    assert started == []


@pytest.mark.parametrize(
    "require_client_cert, send_client_cert, accepted",
    [(False, False, True), (True, True, True), (True, False, False)],
    ids=["tls", "mutual tls", "mutual tls without a client certificate"],
)
def test_tls_listener(require_client_cert: bool, send_client_cert: bool, accepted: bool) -> None:
    certificates = make_certificates(require_client_cert=require_client_cert)
    gateway = start_gateway(
        {ACTION: lambda request, deadline: OK},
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
    gateway = start_gateway({ACTION: lambda request, deadline: OK}, tls=certificates.server)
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
    gateway = start_gateway({ACTION: lambda request, deadline: OK}, tls=certificates.server if tls else None)
    try:
        assert _sample("connector_gateway_worker_transport_tls") == (1.0 if tls else 0.0)
        assert gateway.call_request(build_request()).ok
    finally:
        gateway.server.shutdown()
