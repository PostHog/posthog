import os
import sys
import json
import threading
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    CONTRACT_VERSION,
    MAX_ERROR_MESSAGE_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    CustomOAuth2RefreshError,
    CustomOAuth2Snapshot,
    GatewayError,
    GatewayErrorKind,
    IntegrationSnapshot,
    MalformedPayload,
    ManagedWarehouseEndpoint,
    PayloadTooLarge,
    ResolvedConfig,
    TeamContext,
    UnknownAction,
    UnsupportedContractVersion,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
)

REPO_ROOT = Path(__file__).resolve().parents[5]

SECRET_PASSWORD = "fake-password-7f3a9c"
SECRET_TOKEN = "fake-access-token-b81e42"


def _integration(**overrides: Any) -> IntegrationSnapshot:
    values: dict[str, Any] = {
        "id": 42,
        "reference": "integration:42",
        "kind": "example-oauth",
        "integration_id": "acct-1",
        "auth_type": "oauth",
        "config": {"account_name": "Example account"},
        "sensitive_config": {"access_token": SECRET_TOKEN, "refresh_token": "fake-refresh-token"},
        "errors": "",
    }
    return IntegrationSnapshot(**{**values, **overrides})


def _custom_oauth2(**overrides: Any) -> CustomOAuth2Snapshot:
    values: dict[str, Any] = {
        "id": "0190a1b2-0000-0000-0000-0000000000aa",
        "external_data_source_id": "0190a1b2-0000-0000-0000-0000000000bb",
        "created_by_id": 5,
        "config": {"client_id": "client-1", "token_url": "https://auth.example.com/token", "refreshed_at": 1},
        "access_token": SECRET_TOKEN,
        "token_expiry": "2030-01-01T00:00:00+00:00",
        "refresh_error": None,
    }
    return CustomOAuth2Snapshot(**{**values, **overrides})


def _request(**overrides: Any) -> ActionRequest:
    values: dict[str, Any] = {
        "request_id": "req-1",
        "action": ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        "team": TeamContext(
            team_id=7,
            organization_id="0190a1b2-0000-0000-0000-000000000001",
            region="us",
            managed_warehouse_target=ManagedWarehouseEndpoint(
                host="acme.dw.example.com", ports=[5432, 8443], ingress_ips=["10.0.0.5"]
            ),
        ),
        "config": ResolvedConfig(
            source_type="Postgres",
            job_inputs={"host": "db.example.com", "port": 5432, "password": SECRET_PASSWORD},
            integrations=[_integration()],
            api_version="2024-01",
        ),
        "args": {"schemas": ["public"], "limit": 10},
    }
    action = overrides.get("action", values["action"])
    values["deadline_seconds"] = ACTIONS[action].timeout_seconds if action in ACTIONS else 30.0
    return ActionRequest(**{**values, **overrides})


def _error(**overrides: Any) -> GatewayError:
    values: dict[str, Any] = {
        "kind": GatewayErrorKind.SOURCE_ERROR,
        "exception_type": "OperationalError",
        "message": "could not connect to server",
        "expected": True,
        "captured": False,
        "enum_code": "connection_refused",
        "retry_safe": False,
    }
    return GatewayError(**{**values, **overrides})


def _ok_response(result: Any = None) -> ActionResponse:
    return ActionResponse(ok=True, result=result, error=None, duration_ms=12)


def _error_response(error: GatewayError) -> ActionResponse:
    return ActionResponse(ok=False, result=None, error=error, duration_ms=3)


def _request_payload(**overrides: Any) -> dict[str, Any]:
    return {**json.loads(encode_request(_request())), **overrides}


def _response_payload(**overrides: Any) -> dict[str, Any]:
    return {**json.loads(encode_response(_error_response(_error()))), **overrides}


def _bytes(payload: Any) -> bytes:
    return json.dumps(payload).encode()


@pytest.mark.parametrize(
    "request_",
    [
        _request(),
        _request(
            team=TeamContext(team_id=1, organization_id="org", region="eu", managed_warehouse_target=None),
            config=ResolvedConfig(source_type="Stripe", job_inputs={}, integrations=[], api_version=None),
            args={},
            deadline_seconds=0.5,
        ),
        _request(
            config=replace(_request().config, integrations=[_integration(integration_id=None), _integration(id=43)])
        ),
        _request(args={"nested": {"list": [1, 2.5, None, True, "ü"]}}),
        _request(
            config=replace(
                _request().config,
                custom_oauth2_integrations=[
                    _custom_oauth2(),
                    _custom_oauth2(
                        external_data_source_id=None,
                        created_by_id=None,
                        access_token=None,
                        token_expiry=None,
                        refresh_error=CustomOAuth2RefreshError(
                            message="invalid_grant", error_code="invalid_grant", is_permanent=True
                        ),
                    ),
                ],
            )
        ),
        *[_request(action=action) for action in ConnectorAction],
    ],
)
def test_request_round_trip(request_: ActionRequest) -> None:
    decoded = decode_request(encode_request(request_))

    assert decoded == request_
    assert type(decoded.action) is ConnectorAction


@pytest.mark.parametrize(
    "response",
    [
        _ok_response(),
        _ok_response({"schemas": [{"name": "users", "incremental": True}]}),
        _ok_response("plain string"),
        _error_response(_error(exception_type=None, enum_code=None, expected=False, captured=True, retry_safe=True)),
        *[_error_response(_error(kind=kind)) for kind in GatewayErrorKind],
    ],
)
def test_response_round_trip(response: ActionResponse) -> None:
    decoded = decode_response(encode_response(response))

    assert decoded == response
    if decoded.error is not None:
        assert type(decoded.error.kind) is GatewayErrorKind


@pytest.mark.parametrize(
    "value",
    [
        _integration(),
        _custom_oauth2(
            refresh_error=CustomOAuth2RefreshError(message=SECRET_PASSWORD, error_code=None, is_permanent=False)
        ),
        replace(_request().config, custom_oauth2_integrations=[_custom_oauth2()]),
        _request().config,
        _request(),
        _request(action=ConnectorAction.WEBHOOK_INPUTS_UPDATED, args={"signing_secret": SECRET_TOKEN}),
        _ok_response({"extra_inputs": {"signing_secret": SECRET_TOKEN}}),
        _ok_response([{"password": SECRET_PASSWORD}]),
    ],
)
def test_repr_hides_secrets(value: object) -> None:
    text = repr(value)

    assert SECRET_PASSWORD not in text
    assert SECRET_TOKEN not in text


@pytest.mark.parametrize(
    "message, expected",
    [
        ("short", "short"),
        ("a" * MAX_ERROR_MESSAGE_BYTES, "a" * MAX_ERROR_MESSAGE_BYTES),
        ("a" * (MAX_ERROR_MESSAGE_BYTES + 1), "a" * MAX_ERROR_MESSAGE_BYTES),
        # Two-byte characters: the cut lands on a character boundary.
        ("é" * MAX_ERROR_MESSAGE_BYTES, "é" * (MAX_ERROR_MESSAGE_BYTES // 2)),
        # One byte of padding pushes every four-byte character off the boundary, so the split one is dropped.
        ("a" + "😀" * MAX_ERROR_MESSAGE_BYTES, "a" + "😀" * ((MAX_ERROR_MESSAGE_BYTES - 1) // 4)),
        # An unpaired surrogate cannot encode as UTF-8, so the encoder replaces it with "?".
        ("\ud800" + "a" * MAX_ERROR_MESSAGE_BYTES, "?" + "a" * (MAX_ERROR_MESSAGE_BYTES - 1)),
        ("\ud800 short", "? short"),
    ],
)
def test_error_message_is_truncated_on_encode(message: str, expected: str) -> None:
    response = _error_response(_error(message=message))

    decoded = decode_response(encode_response(response))

    assert decoded.error is not None
    assert decoded.error.message == expected
    assert len(decoded.error.message.encode()) <= MAX_ERROR_MESSAGE_BYTES
    assert response.error is not None and response.error.message == message


def _request_of_size(size: int) -> ActionRequest:
    base = len(encode_request(_request(args={"padding": ""})))
    return _request(args={"padding": "x" * (size - base)})


def _response_of_size(size: int) -> ActionResponse:
    base = len(encode_response(_ok_response({"padding": ""})))
    return _ok_response({"padding": "x" * (size - base)})


def test_request_at_size_limit_is_accepted() -> None:
    request = _request_of_size(MAX_REQUEST_BYTES)
    data = encode_request(request)

    assert len(data) == MAX_REQUEST_BYTES
    assert decode_request(data) == request


def test_response_at_size_limit_is_accepted() -> None:
    response = _response_of_size(MAX_RESPONSE_BYTES)
    data = encode_response(response)

    assert len(data) == MAX_RESPONSE_BYTES
    assert decode_response(data) == response


@pytest.mark.parametrize(
    "encode",
    [
        lambda: encode_request(_request_of_size(MAX_REQUEST_BYTES + 1)),
        lambda: encode_request(
            _request(config=replace(_request().config, job_inputs={"blob": "x" * MAX_REQUEST_BYTES}))
        ),
        lambda: encode_response(_response_of_size(MAX_RESPONSE_BYTES + 1)),
    ],
    ids=["request_one_byte_over", "request_large_job_inputs", "response_one_byte_over"],
)
def test_encode_rejects_oversize_payload(encode: Any) -> None:
    with pytest.raises(PayloadTooLarge):
        encode()


@pytest.mark.parametrize(
    "decode, limit",
    [
        (decode_request, MAX_REQUEST_BYTES),
        (decode_response, MAX_RESPONSE_BYTES),
    ],
)
def test_decode_rejects_oversize_payload_before_parsing(decode: Any, limit: int) -> None:
    # Not valid JSON, so only the size check can raise PayloadTooLarge.
    with pytest.raises(PayloadTooLarge):
        decode(b"x" * (limit + 1))


@pytest.mark.parametrize("version", [0, CONTRACT_VERSION + 1, 99])
@pytest.mark.parametrize(
    "decode, payload",
    [
        (decode_request, _request_payload),
        (decode_response, _response_payload),
    ],
)
def test_decode_rejects_unknown_contract_version(decode: Any, payload: Any, version: int) -> None:
    with pytest.raises(UnsupportedContractVersion):
        decode(_bytes(payload(contract_version=version)))


@pytest.mark.parametrize(
    "decode, payload",
    [
        (decode_request, {"contract_version": CONTRACT_VERSION + 1, "call": {"name": "source.get_schemas"}}),
        (decode_response, {"contract_version": CONTRACT_VERSION + 1, "status": "ok"}),
    ],
)
def test_decode_reports_unknown_version_before_checking_the_shape(decode: Any, payload: dict[str, Any]) -> None:
    with pytest.raises(UnsupportedContractVersion):
        decode(_bytes(payload))


@pytest.mark.parametrize(
    "build",
    [
        lambda: _request(contract_version=CONTRACT_VERSION + 1),
        lambda: ActionResponse(contract_version=CONTRACT_VERSION + 1, ok=True, result=None, error=None, duration_ms=1),
    ],
    ids=["request", "response"],
)
def test_construction_rejects_unknown_contract_version(build: Any) -> None:
    with pytest.raises(UnsupportedContractVersion):
        build()


@pytest.mark.parametrize("action", ["source.drop_tables", "", "SOURCE.GET_SCHEMAS", "source.get_schemas "])
def test_unknown_action_is_rejected(action: str) -> None:
    with pytest.raises(UnknownAction):
        decode_request(_bytes(_request_payload(action=action)))
    with pytest.raises(UnknownAction):
        _request(action=action)


def test_decode_request_ignores_unknown_fields() -> None:
    payload = _request_payload(added_in_a_later_version={"x": 1})
    payload["team"]["plan"] = "enterprise"
    payload["config"]["region_hint"] = "us-east-1"
    payload["config"]["integrations"][0]["expires_at"] = "2030-01-01T00:00:00Z"

    assert decode_request(_bytes(payload)) == _request()


def test_decode_request_without_custom_oauth2_integrations_reads_none() -> None:
    payload = _request_payload()
    del payload["config"]["custom_oauth2_integrations"]

    assert decode_request(_bytes(payload)).config.custom_oauth2_integrations == []


def test_decode_response_ignores_unknown_fields() -> None:
    response = _error_response(_error())
    payload = json.loads(encode_response(response))
    payload["trace_id"] = "abc"
    payload["error"]["details"] = {"line": 3}

    assert decode_response(_bytes(payload)) == response


def _without(payload: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != key}


def _custom_oauth2_payload() -> dict[str, Any]:
    return json.loads(
        encode_request(_request(config=replace(_request().config, custom_oauth2_integrations=[_custom_oauth2()])))
    )["config"]["custom_oauth2_integrations"][0]


def _with_team(**team: Any) -> dict[str, Any]:
    payload = _request_payload()
    payload["team"] = {**payload["team"], **team}
    return payload


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        _bytes(_without(_request_payload(), "contract_version")),
        _bytes(_without(_request_payload(), "request_id")),
        _bytes(_without(_request_payload(), "team")),
        _bytes(_request_payload(contract_version="1")),
        _bytes(_request_payload(contract_version=True)),
        _bytes(_request_payload(team="7")),
        _bytes(_with_team(team_id="7")),
        _bytes(_with_team(team_id=True)),
        _bytes(_with_team(team_id=7.0)),
        _bytes(_with_team(managed_warehouse_target="acme.dw.example.com")),
        _bytes(_with_team(managed_warehouse_target={"host": "acme.dw.example.com", "ports": [5432]})),
        _bytes(_with_team(managed_warehouse_target={"host": "h", "ports": [True], "ingress_ips": []})),
        _bytes(_with_team(managed_warehouse_target={"host": "h", "ports": ["5432"], "ingress_ips": []})),
        _bytes(_with_team(managed_warehouse_target={"host": "h", "ports": [5432], "ingress_ips": [10]})),
        _bytes(_request_payload(args=[])),
        _bytes(_request_payload(deadline_seconds="30")),
        _bytes(_request_payload(deadline_seconds=True)),
        _bytes(_request_payload(deadline_seconds=0)),
        _bytes(_request_payload(config={**_request_payload()["config"], "integrations": ["integration:42"]})),
        _bytes(_request_payload(config={**_request_payload()["config"], "job_inputs": None})),
        *[
            _bytes(_request_payload(config={**_request_payload()["config"], "custom_oauth2_integrations": [item]}))
            for item in [
                "0190a1b2-0000-0000-0000-0000000000aa",
                {**_custom_oauth2_payload(), "id": 7},
                {**_custom_oauth2_payload(), "created_by_id": True},
                {**_custom_oauth2_payload(), "config": None},
                {**_custom_oauth2_payload(), "refresh_error": {"message": "m", "is_permanent": "yes"}},
            ]
        ],
    ],
)
def test_decode_request_rejects_malformed_payload(data: bytes) -> None:
    with pytest.raises(MalformedPayload):
        decode_request(data)


@pytest.mark.parametrize(
    "payload",
    [
        _response_payload(ok="false"),
        _response_payload(ok=True),
        _response_payload(error=None),
        _response_payload(duration_ms=-1),
        _response_payload(duration_ms=1.5),
        _response_payload(error={**_response_payload()["error"], "kind": "rate_limited"}),
        _response_payload(error={**_response_payload()["error"], "retry_safe": "yes"}),
        _without(_response_payload(), "ok"),
    ],
)
def test_decode_response_rejects_malformed_payload(payload: dict[str, Any]) -> None:
    with pytest.raises(MalformedPayload):
        decode_response(_bytes(payload))


def _with_raw_value(payload: dict[str, Any], key: str, raw: str) -> bytes:
    return _bytes({**payload, key: "__raw__"}).replace(b'"__raw__"', raw.encode())


@pytest.mark.parametrize(
    "decode, data",
    [
        (decode_request, _with_raw_value(_request_payload(), "args", '{"ratio": NaN}')),
        (decode_request, _with_raw_value(_request_payload(), "args", '{"limit": -Infinity}')),
        (
            decode_request,
            _with_raw_value(_request_payload(), "args", '{"nested": ' + "[" * 100_000 + "]" * 100_000 + "}"),
        ),
        (decode_request, _with_raw_value(_request_payload(), "args", '{"count": ' + "9" * 5000 + "}")),
        (decode_request, _with_raw_value(_request_payload(), "deadline_seconds", "1" + "0" * 400)),
        (decode_response, _with_raw_value(_response_payload(ok=True, error=None), "result", "Infinity")),
        (
            decode_response,
            _with_raw_value(_response_payload(ok=True, error=None), "result", "[" * 100_000 + "]" * 100_000),
        ),
    ],
    ids=[
        "nan",
        "infinity",
        "deep_nesting",
        "too_many_digits",
        "deadline_overflow",
        "response_infinity",
        "response_deep_nesting",
    ],
)
def test_decode_rejects_values_the_parser_cannot_hold(decode: Any, data: bytes) -> None:
    with pytest.raises(MalformedPayload):
        decode(data)


@pytest.mark.parametrize("deadline_seconds", [0.0, -1.0, 30.001, 3600.0, float("inf"), float("nan")])
def test_request_rejects_invalid_deadline(deadline_seconds: float) -> None:
    with pytest.raises(MalformedPayload):
        _request(action=ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, deadline_seconds=deadline_seconds)


@pytest.mark.parametrize(
    "ok, error",
    [
        (True, _error()),
        (False, None),
    ],
)
def test_response_requires_error_exactly_when_not_ok(ok: bool, error: GatewayError | None) -> None:
    with pytest.raises(MalformedPayload):
        ActionResponse(ok=ok, result=None, error=error, duration_ms=1)


@pytest.mark.parametrize(
    "encode",
    [
        lambda: encode_request(_request(args={"when": object()})),
        lambda: encode_request(_request(args={"ratio": float("nan")})),
        lambda: encode_request(_request(config=replace(_request().config, job_inputs={"lock": threading.Lock()}))),
        lambda: encode_response(_ok_response({"rows": {1, 2}})),
    ],
    ids=["request_object", "request_nan", "request_not_copyable", "response_set"],
)
def test_encode_rejects_values_that_are_not_json(encode: Any) -> None:
    with pytest.raises(MalformedPayload):
        encode()


@pytest.mark.parametrize("action", list(ConnectorAction))
def test_every_action_has_a_spec(action: ConnectorAction) -> None:
    spec = ACTIONS[action]

    assert spec.timeout_seconds > 0
    assert isinstance(spec.idempotent, bool)


def test_non_idempotent_actions() -> None:
    non_idempotent = {action.value for action, spec in ACTIONS.items() if not spec.idempotent}

    assert non_idempotent == {
        "webhook.create",
        "webhook.sync_events",
        "webhook.delete",
        "webhook.inputs_updated",
        "cdc.setup_resources",
        "cdc.cleanup_resources",
        "cdc.recreate_stream",
        "cdc.alter_tables",
    }


def test_contract_imports_without_django() -> None:
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    script = (
        "import sys\n"
        "import products.warehouse_sources.backend.connector_gateway.contract\n"
        "loaded = sorted(name for name in sys.modules if name == 'django' or name.startswith('django.'))\n"
        "assert not loaded, loaded\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60
    )

    assert completed.returncode == 0, completed.stderr
