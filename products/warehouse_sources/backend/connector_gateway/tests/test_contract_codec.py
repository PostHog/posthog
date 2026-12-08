from typing import Any

import pytest

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    HEADER_ACTION,
    HEADER_DEADLINE_MS,
    HEADER_IDEMPOTENT,
    HEADER_REQUEST_ID,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ActionResponse,
    ConnectionMetadataResult,
    ConnectorAction,
    MalformedPayload,
    PayloadTooLarge,
    RoutingMismatch,
    SourceError,
    SourceErrorCode,
    TokenRefreshError,
    TransportError,
    TransportErrorKind,
    UnknownAction,
    UnsupportedContractVersion,
    build_response,
    check_routing_headers,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
    envelope,
    error_response,
    routing_headers,
)
from products.warehouse_sources.backend.connector_gateway.tests.contract_samples import (
    SAMPLES,
    as_bytes,
    as_payload,
    config,
    request,
    source_error,
    with_raw,
    with_value,
)


@pytest.mark.parametrize("action", list(ConnectorAction))
def test_request_and_result_round_trip_for_every_action(action: ConnectorAction) -> None:
    sent = request(action)
    response = build_response(sent, result=SAMPLES[action][1], duration_ms=12)

    decoded_request = decode_request(encode_request(sent))
    decoded_response = decode_response(encode_response(response))

    assert decoded_request == sent
    assert type(decoded_request.args) is ACTIONS[action].args_model
    assert decoded_response == response
    assert type(decoded_response.result) is ACTIONS[action].result_model


@pytest.mark.parametrize(
    "error",
    [
        *[TransportError(kind=kind, message="Busy.", retry_safe=True, detail="x") for kind in TransportErrorKind],
        *[source_error(code=code) for code in SourceErrorCode],
        source_error(http_status=503, retryable=True, expected=False, exception_type=None, detail=""),
        TokenRefreshError(integration_id=42),
        TokenRefreshError(integration_id="0190a1b2-0000-0000-0000-0000000000aa"),
    ],
)
def test_error_response_round_trip(error: TransportError | SourceError | TokenRefreshError) -> None:
    response = build_response(request(), error=error, duration_ms=3)

    assert decode_response(encode_response(response)) == response


@pytest.mark.parametrize("action", ["source.from_a_newer_version", ConnectorAction.CDC_ALTER_TABLES.value])
def test_error_response_without_a_decoded_request_round_trips(action: str) -> None:
    error = TransportError(kind=TransportErrorKind.BAD_REQUEST, message="Bad request.", retry_safe=True)
    response = error_response(action, error, request_id="req-1", duration_ms=0)

    assert decode_response(encode_response(response)) == response


@pytest.mark.parametrize(
    "field, value, expected",
    [
        ("code", "a_code_from_a_newer_version", SourceErrorCode.UNRECOGNIZED),
        ("code", "host_not_allowed", SourceErrorCode.HOST_NOT_ALLOWED),
    ],
)
def test_unknown_source_error_code_decodes_as_unrecognized(field: str, value: str, expected: SourceErrorCode) -> None:
    payload = as_payload(encode_response(build_response(request(), error=source_error(), duration_ms=1)))
    payload["error"][field] = value

    decoded = decode_response(as_bytes(payload))

    assert isinstance(decoded.error, SourceError)
    assert decoded.error.code == expected
    assert decoded.error.user_message == "We couldn't validate those credentials."


def test_unknown_transport_kind_decodes_as_internal() -> None:
    error = TransportError(kind=TransportErrorKind.BUSY, message="Busy.", retry_safe=True)
    payload = as_payload(encode_response(build_response(request(), error=error, duration_ms=1)))
    payload["error"]["kind"] = "a_kind_from_a_newer_version"

    decoded = decode_response(as_bytes(payload))

    assert isinstance(decoded.error, TransportError)
    assert decoded.error.kind == TransportErrorKind.INTERNAL


def _request_of_size(size: int) -> ActionRequest:
    base = len(encode_request(request(config=config(job_inputs={"padding": ""}))))
    return request(config=config(job_inputs={"padding": "x" * (size - base)}))


def _response_of_size(size: int) -> ActionResponse:
    def response(padding: str) -> ActionResponse:
        result = ConnectionMetadataResult(metadata={"padding": padding})
        return build_response(request(ConnectorAction.SOURCE_GET_CONNECTION_METADATA), result=result, duration_ms=1)

    return response("x" * (size - len(encode_response(response("")))))


@pytest.mark.parametrize(
    "build, encode, decode, limit",
    [
        (_request_of_size, encode_request, decode_request, MAX_REQUEST_BYTES),
        (_response_of_size, encode_response, decode_response, MAX_RESPONSE_BYTES),
    ],
    ids=["request", "response"],
)
def test_size_limit_is_inclusive_and_enforced_on_encode(build: Any, encode: Any, decode: Any, limit: int) -> None:
    at_limit = build(limit)
    data = encode(at_limit)

    assert len(data) == limit
    assert decode(data) == at_limit
    with pytest.raises(PayloadTooLarge):
        encode(build(limit + 1))


@pytest.mark.parametrize("decode, limit", [(decode_request, MAX_REQUEST_BYTES), (decode_response, MAX_RESPONSE_BYTES)])
def test_decode_rejects_oversize_payload_before_parsing(decode: Any, limit: int) -> None:
    # Not valid JSON, so only the size check can raise PayloadTooLarge.
    with pytest.raises(PayloadTooLarge):
        decode(b"x" * (limit + 1))


def _response_bytes(version: int) -> bytes:
    payload = as_payload(encode_response(build_response(request(), error=source_error(), duration_ms=1)))
    return as_bytes({**payload, "contract_version": version})


@pytest.mark.parametrize("version, accepted", [(0, False), (1, True), (2, True), (3, False)])
@pytest.mark.parametrize("side", ["request", "response"])
def test_each_side_reads_its_version_and_the_one_before(
    monkeypatch: pytest.MonkeyPatch, side: str, version: int, accepted: bool
) -> None:
    monkeypatch.setattr(envelope, "CONTRACT_VERSION", 2)
    monkeypatch.setattr(envelope, "MIN_CONTRACT_VERSION", 1)
    decode: Any
    if side == "request":
        data, decode = as_bytes({**as_payload(encode_request(request())), "contract_version": version}), decode_request
    else:
        data, decode = _response_bytes(version), decode_response

    if accepted:
        assert decode(data).contract_version == version
    else:
        with pytest.raises(UnsupportedContractVersion):
            decode(data)


def test_version_is_checked_before_the_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    # A later version may reshape the body, so the version error must win over a shape error.
    data = as_bytes({"contract_version": envelope.CONTRACT_VERSION + 1, "action": "source.validate", "args": []})

    with pytest.raises(UnsupportedContractVersion):
        decode_request(data)


def test_response_uses_the_version_of_its_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(envelope, "CONTRACT_VERSION", 2)
    monkeypatch.setattr(envelope, "MIN_CONTRACT_VERSION", 1)
    sent = decode_request(encode_request(request(contract_version=1)))

    assert build_response(sent, result=SAMPLES[ConnectorAction.SOURCE_VALIDATE][1], duration_ms=1).contract_version == 1
    assert build_response(sent, error=source_error(), duration_ms=1).contract_version == 1


@pytest.mark.parametrize("action", ["source.validate_credentials", "source.drop_tables", "", "SOURCE.VALIDATE"])
def test_unknown_action_is_rejected(action: str) -> None:
    with pytest.raises(UnknownAction):
        decode_request(as_bytes({**as_payload(encode_request(request())), "action": action}))


def test_successful_response_for_an_unknown_action_is_rejected() -> None:
    payload = as_payload(
        encode_response(build_response(request(), result=SAMPLES[ConnectorAction.SOURCE_VALIDATE][1], duration_ms=1))
    )

    with pytest.raises(UnknownAction):
        decode_response(as_bytes({**payload, "action": "source.from_a_newer_version"}))


def test_decoders_ignore_unknown_fields_at_every_level() -> None:
    sent = request(ConnectorAction.SOURCE_LIST_ACCOUNTS)
    payload = as_payload(encode_request(sent))
    payload["added_in_a_later_version"] = {"x": 1}
    payload["team"]["plan"] = "enterprise"
    payload["team"]["managed_warehouse_target"]["zone"] = "a"
    payload["config"]["region_hint"] = "us-east-1"
    payload["config"]["integrations"][0]["expires_at"] = "2030-01-01T00:00:00Z"
    payload["config"]["custom_oauth2_integrations"][0]["scopes"] = ["read"]
    payload["args"]["page_size"] = 100

    assert decode_request(as_bytes(payload)) == sent


def test_decoders_give_a_missing_optional_field_its_default() -> None:
    payload = as_payload(encode_request(request()))
    del payload["team"]["managed_warehouse_target"]
    del payload["config"]["integrations"][0]["errors"]
    del payload["config"]["custom_oauth2_integrations"]
    del payload["config"]["api_version"]

    decoded = decode_request(as_bytes(payload))

    assert decoded.team.managed_warehouse_target is None
    assert decoded.config.integrations[0].errors == ""
    assert decoded.config.custom_oauth2_integrations == []
    assert decoded.config.api_version is None


def _request_payload() -> dict[str, Any]:
    return as_payload(encode_request(request()))


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        b"null",
        as_bytes({k: v for k, v in _request_payload().items() if k != "request_id"}),
        as_bytes({k: v for k, v in _request_payload().items() if k != "action"}),
        as_bytes(with_value(_request_payload(), ("contract_version",), "1")),
        as_bytes(with_value(_request_payload(), ("contract_version",), True)),
        as_bytes(with_value(_request_payload(), ("team", "team_id"), "7")),
        as_bytes(with_value(_request_payload(), ("team", "team_id"), True)),
        as_bytes(with_value(_request_payload(), ("team", "team_id"), 7.0)),
        as_bytes(with_value(_request_payload(), ("team", "managed_warehouse_target", "ports"), ["5432"])),
        as_bytes(with_value(_request_payload(), ("config", "job_inputs"), None)),
        as_bytes(with_value(_request_payload(), ("config", "integrations"), ["integration:42"])),
        as_bytes(with_value(_request_payload(), ("args", "require_ssl"), "true")),
        as_bytes(with_value(_request_payload(), ("args", "access_method"), None)),
        as_bytes(with_value(_request_payload(), ("deadline_seconds",), "30")),
        as_bytes(with_value(_request_payload(), ("deadline_seconds",), 0)),
        as_bytes(with_value(_request_payload(), ("deadline_seconds",), 111)),
        with_raw(_request_payload(), ("config", "job_inputs", "ratio"), "NaN"),
        with_raw(_request_payload(), ("config", "job_inputs", "ratio"), "-Infinity"),
        with_raw(_request_payload(), ("config", "job_inputs", "ratio"), "1e309"),
        with_raw(_request_payload(), ("config", "integrations", 0, "config", "n"), "[1e309]"),  # type: ignore[arg-type]
        with_raw(_request_payload(), ("config", "job_inputs", "count"), "9" * 5000),
        with_raw(_request_payload(), ("config", "job_inputs", "nested"), "[" * 100_000 + "]" * 100_000),
        with_raw(_request_payload(), ("config", "job_inputs", "text"), '"\\ud800"'),
        with_raw(_request_payload(), ("deadline_seconds",), "1" + "0" * 400),
    ],
)
def test_decode_request_rejects_malformed_payload(data: bytes) -> None:
    with pytest.raises(MalformedPayload):
        decode_request(data)


def _response_payload(action: ConnectorAction = ConnectorAction.SOURCE_VALIDATE) -> dict[str, Any]:
    return as_payload(encode_response(build_response(request(action), result=SAMPLES[action][1], duration_ms=1)))


def _error_payload() -> dict[str, Any]:
    return as_payload(encode_response(build_response(request(), error=source_error(), duration_ms=1)))


@pytest.mark.parametrize(
    "data",
    [
        as_bytes(with_value(_response_payload(), ("ok",), "true")),
        as_bytes(with_value(_response_payload(), ("duration_ms",), -1)),
        as_bytes(with_value(_response_payload(), ("duration_ms",), 1.5)),
        as_bytes(with_value(_response_payload(), ("result",), None)),
        as_bytes(with_value(_response_payload(), ("result", "valid"), "false")),
        # A result of another action.
        as_bytes(
            with_value(
                _response_payload(), ("result",), _response_payload(ConnectorAction.SOURCE_LIST_ACCOUNTS)["result"]
            )
        ),
        as_bytes(with_value(_error_payload(), ("ok",), True)),
        as_bytes(with_value(_error_payload(), ("error",), None)),
        as_bytes(with_value(_error_payload(), ("error", "category"), "network")),
        as_bytes(with_value(_error_payload(), ("error", "http_status"), 200)),
        as_bytes(with_value(_error_payload(), ("error", "retryable"), "no")),
        as_bytes(with_value(_error_payload(), ("error",), {"category": "token_refresh"})),
        with_raw(
            _response_payload(ConnectorAction.SOURCE_GET_CONNECTION_METADATA), ("result", "metadata"), '{"v": NaN}'
        ),
        with_raw(_response_payload(ConnectorAction.SOURCE_PREVIEW_RESOURCE), ("result", "rows"), '[{"v": 1e309}]'),
    ],
)
def test_decode_response_rejects_malformed_payload(data: bytes) -> None:
    with pytest.raises(MalformedPayload):
        decode_response(data)


@pytest.mark.parametrize(
    "source_type, idempotent",
    [("Postgres", "true"), ("Custom", "false")],
)
def test_routing_headers_describe_the_request(source_type: str, idempotent: str) -> None:
    sent = request(config=config(source_type=source_type), deadline_seconds=42.5)

    assert routing_headers(sent) == {
        HEADER_ACTION: "source.validate",
        HEADER_IDEMPOTENT: idempotent,
        HEADER_REQUEST_ID: "req-1",
        HEADER_DEADLINE_MS: "42500",
    }
    check_routing_headers(sent, {name.upper(): value for name, value in routing_headers(sent).items()})


@pytest.mark.parametrize(
    "source_type, header, value",
    [
        ("Postgres", HEADER_ACTION, "source.discover_schemas"),
        ("Postgres", HEADER_REQUEST_ID, "req-2"),
        ("Custom", HEADER_IDEMPOTENT, "true"),
    ],
)
def test_check_routing_headers_rejects_headers_that_differ_from_the_body(
    source_type: str, header: str, value: str
) -> None:
    sent = request(config=config(source_type=source_type))

    with pytest.raises(RoutingMismatch):
        check_routing_headers(sent, {**routing_headers(sent), header: value})


def test_check_routing_headers_allows_a_header_that_lowers_the_retry_policy() -> None:
    sent = request()

    check_routing_headers(sent, {**routing_headers(sent), HEADER_IDEMPOTENT: "false"})
