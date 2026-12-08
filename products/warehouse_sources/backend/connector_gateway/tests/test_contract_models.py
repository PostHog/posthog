from typing import Any

import pytest

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    MAX_ERROR_MESSAGE_BYTES,
    PREVIEW_MAX_ROWS,
    AccountKind,
    ActionRequest,
    ConnectorAction,
    DestinationCheckResult,
    DestinationTestStepArgs,
    DiscoverSchemasArgs,
    ListAccountsArgs,
    MalformedPayload,
    PreviewResourceArgs,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TransportError,
    TransportErrorKind,
    UnknownAction,
    ValidateArgs,
    build_request,
    build_response,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
)
from products.warehouse_sources.backend.connector_gateway.tests.contract_samples import (
    SAMPLES,
    SECRET_DETAIL,
    SECRET_PASSWORD,
    SECRET_TOKEN,
    SECRETS,
    as_bytes,
    as_payload,
    config,
    custom_oauth2,
    integration,
    request,
    source_error,
    team,
)


@pytest.mark.parametrize(
    "value",
    [
        integration(),
        custom_oauth2(),
        config(),
        request(),
        request(ConnectorAction.WEBHOOK_INPUTS_UPDATED),
        request(ConnectorAction.DESTINATION_RUN_TEST_STEP),
        SAMPLES[ConnectorAction.WEBHOOK_CREATE][1],
        SAMPLES[ConnectorAction.SOURCE_PREVIEW_RESOURCE][1],
        build_response(
            request(ConnectorAction.WEBHOOK_CREATE), result=SAMPLES[ConnectorAction.WEBHOOK_CREATE][1], duration_ms=1
        ),
        build_response(
            request(ConnectorAction.SOURCE_PREVIEW_RESOURCE),
            result=SAMPLES[ConnectorAction.SOURCE_PREVIEW_RESOURCE][1],
            duration_ms=1,
        ),
        source_error(),
        TransportError(
            kind=TransportErrorKind.INTERNAL, message="Internal error.", retry_safe=False, detail=SECRET_DETAIL
        ),
        build_response(request(), error=source_error(), duration_ms=1),
    ],
)
def test_repr_and_str_hide_secrets(value: object) -> None:
    for text in (repr(value), str(value)):
        assert [secret for secret in SECRETS if secret in text] == []


def test_decode_error_never_quotes_the_input() -> None:
    payload = as_payload(encode_request(request()))
    payload["config"]["integrations"][0]["sensitive_config"] = SECRET_TOKEN
    payload["config"]["job_inputs"] = SECRET_PASSWORD

    with pytest.raises(MalformedPayload) as raised:
        decode_request(as_bytes(payload))

    assert SECRET_TOKEN not in str(raised.value)
    assert SECRET_PASSWORD not in str(raised.value)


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
@pytest.mark.parametrize(
    "build, field",
    [
        (lambda text: source_error(user_message=text), "user_message"),
        (lambda text: source_error(detail=text), "detail"),
        (lambda text: TransportError(kind=TransportErrorKind.INTERNAL, message=text, retry_safe=False), "message"),
        (
            lambda text: TransportError(kind=TransportErrorKind.INTERNAL, message="", retry_safe=False, detail=text),
            "detail",
        ),
    ],
)
def test_error_text_is_truncated_on_encode(message: str, expected: str, build: Any, field: str) -> None:
    response = build_response(request(), error=build(message), duration_ms=1)

    decoded = decode_response(encode_response(response))

    assert getattr(decoded.error, field) == expected


@pytest.mark.parametrize(
    "build",
    [
        lambda: ValidateArgs(require_ssl=True),
        lambda: ValidateArgs(access_method="direct", source_id="src-1"),
        lambda: ValidateArgs(access_method="direct", owner_user_id=3),
        lambda: ListAccountsArgs(kind=AccountKind.OAUTH),
        lambda: ListAccountsArgs(kind=AccountKind.CREDENTIAL, integration_id=42),
        lambda: ListAccountsArgs(kind=AccountKind.CREDENTIAL, search="acme"),
        lambda: PreviewResourceArgs(resource_name="orders", max_rows=0),
        lambda: PreviewResourceArgs(resource_name="orders", max_rows=PREVIEW_MAX_ROWS + 1),
        lambda: DestinationTestStepArgs(destination_type="BigQuery", config={}, step=-1),
        lambda: DestinationCheckResult(message="A message with no failure."),
        lambda: ResolvedConfig(source_type="Postgres", job_inputs={"ratio": float("nan")}),
        lambda: ResolvedConfig(source_type="Postgres", job_inputs={"nested": [{"ratio": float("inf")}]}),
        lambda: SourceError(code=SourceErrorCode.UNEXPECTED, user_message="x", retryable=False, http_status=302),
        # The base envelope, built without `build_request`, still checks the args model of the action.
        lambda: ActionRequest(
            request_id="req-1",
            action=ConnectorAction.SOURCE_VALIDATE,
            team=team(),
            config=config(),
            args=DiscoverSchemasArgs(),
            deadline_seconds=30,
        ),
    ],
)
def test_models_reject_invalid_values(build: Any) -> None:
    with pytest.raises(ValueError):
        build()


@pytest.mark.parametrize(
    "overrides",
    [
        {"args": DiscoverSchemasArgs()},
        {"request_id": ""},
        {"deadline_seconds": 0},
        {"deadline_seconds": -1},
        {"deadline_seconds": ACTIONS[ConnectorAction.SOURCE_VALIDATE].max_timeout_seconds + 0.001},
        {"deadline_seconds": float("inf")},
        {"contract_version": 0},
    ],
)
def test_build_request_rejects_wrong_args_and_deadlines(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        request(ConnectorAction.SOURCE_VALIDATE, **overrides)


@pytest.mark.parametrize("action", list(ConnectorAction))
def test_build_request_takes_any_deadline_up_to_the_hard_cap(action: ConnectorAction) -> None:
    spec = ACTIONS[action]

    assert request(action).deadline_seconds == spec.timeout_seconds
    assert request(action, deadline_seconds=spec.max_timeout_seconds).deadline_seconds == spec.max_timeout_seconds


def test_build_request_rejects_an_unknown_action() -> None:
    with pytest.raises(UnknownAction):
        build_request(
            action="source.drop_tables",  # type: ignore[arg-type]
            args=DiscoverSchemasArgs(),
            request_id="req-1",
            team=team(),
            config=config(),
        )


@pytest.mark.parametrize(
    "build",
    [
        lambda: build_response(request(), result=SAMPLES[ConnectorAction.SOURCE_LIST_ACCOUNTS][1], duration_ms=1),
        lambda: build_response(request(), duration_ms=1),
        lambda: build_response(
            request(), result=SAMPLES[ConnectorAction.SOURCE_VALIDATE][1], error=source_error(), duration_ms=1
        ),
        lambda: build_response(request(), result=SAMPLES[ConnectorAction.SOURCE_VALIDATE][1], duration_ms=-1),
    ],
)
def test_build_response_rejects_an_inconsistent_outcome(build: Any) -> None:
    with pytest.raises(MalformedPayload):
        build()
