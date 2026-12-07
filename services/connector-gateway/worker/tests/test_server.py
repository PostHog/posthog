import json
import time
import threading
from collections.abc import Callable
from dataclasses import replace
from typing import Any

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

from ..actions import ActionFailed, Deadline
from ..server import HEALTH_ACTION, _Rejected, deadline_seconds
from .conftest import ACTION, Gateway, build_request, call_headers, mint, start_gateway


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


def _signed(body: bytes, *, action: str = str(ACTION), **header_overrides: str) -> tuple[str, bytes, dict[str, str]]:
    # Headers whose token covers `body` exactly, for bodies that do not decode.
    token = mint({"team_id": 7, "action": action, "request_id": "req-1", "body_sha256": body_sha256(body)})
    headers = {HEADER_AUTHORIZATION: f"Bearer {token}", HEADER_ACTION: action, HEADER_REQUEST_ID: "req-1"}
    return action, body, {**headers, **header_overrides}


def _valid(**header_overrides: str) -> tuple[str, bytes, dict[str, str]]:
    request = build_request()
    body = _body(request)
    return str(ACTION), body, {**call_headers(request, body), **header_overrides}


def _with_claims(**claims: Any) -> tuple[str, bytes, dict[str, str]]:
    request = build_request()
    body = _body(request)
    return str(ACTION), body, call_headers(request, body, **claims)


def _with_token(token: str) -> tuple[str, bytes, dict[str, str]]:
    return _valid(**{HEADER_AUTHORIZATION: f"Bearer {token}"})


def _claims() -> dict[str, Any]:
    request = build_request()
    return request_claims(request, _body(request))


def _unregistered_action() -> tuple[str, bytes, dict[str, str]]:
    request = build_request(action=ConnectorAction.SOURCE_GET_SCHEMAS)
    body = _body(request)
    return str(request.action), body, call_headers(request, body)


REJECTIONS: list[tuple[str, Callable[[], tuple[str, bytes, dict[str, str]]], GatewayErrorKind]] = [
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
        lambda: ("source.get_schemas", *_valid()[1:]),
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
    build: Callable[[], tuple[str, bytes, dict[str, str]]],
    kind: GatewayErrorKind,
) -> None:
    action_type, body, headers = build()

    response = gateway.call(action_type, body, headers)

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
        (RuntimeError("boom: " + "y" * 10_000), GatewayErrorKind.INTERNAL, "RuntimeError", False),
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
    assert response.error.message == str(error)[: len(response.error.message)]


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
    def handler(request: ActionRequest, deadline: Deadline) -> str:
        while not deadline.expired():
            time.sleep(0.001)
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


def test_draining_worker_bounces_calls_as_unavailable(gateway: Gateway, handled: list[ActionRequest]) -> None:
    gateway.state.begin_drain()

    # The router retries on another worker only a gRPC UNAVAILABLE whose status details carry the marker.
    with pytest.raises(flight.FlightUnavailableError, match="^draining: ") as bounced:
        gateway.call_request(build_request())

    assert bounced.value.extra_info == b"connector-gateway-refused:draining"
    assert handled == []


def test_call_over_capacity_bounces_as_busy() -> None:
    entered = threading.Event()
    release = threading.Event()

    def handler(request: ActionRequest, deadline: Deadline) -> str:
        entered.set()
        release.wait(timeout=10)
        return request.request_id

    gateway = start_gateway({ACTION: handler}, capacity=1)
    first: list[Any] = []
    thread = threading.Thread(target=lambda: first.append(gateway.call_request(build_request())))
    busy_before = _sample("connector_gateway_busy_total")
    try:
        thread.start()
        assert entered.wait(timeout=10)
        assert _sample("connector_gateway_in_flight") >= 1

        with pytest.raises(flight.FlightUnavailableError, match="^busy: ") as bounced:
            gateway.call_request(replace(build_request(), request_id="req-2"))
    finally:
        release.set()
        thread.join(timeout=10)
        gateway.server.shutdown()

    assert bounced.value.extra_info == b"connector-gateway-refused:busy"
    assert _sample("connector_gateway_busy_total") == busy_before + 1
    assert first[0].ok
    assert gateway.state.in_flight == 0


def test_health_and_list_actions(gateway: Gateway) -> None:
    results = list(gateway.client.do_action(HEALTH_ACTION))
    listed = [action.type for action in gateway.client.list_actions()]

    assert json.loads(results[0].body.to_pybytes()) == {"status": "ok", "in_flight": 0, "capacity": 4}
    assert listed == [HEALTH_ACTION, str(ACTION)]
