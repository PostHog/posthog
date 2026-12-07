"""JSON codecs for the results of the `webhook.*`, `cdc.*` and `destination.*` actions.

The service encodes what the in-process call returns, and `RemoteExecutor` decodes it into the same type.
The rules are the same as in `codecs.py`: a decoder raises `MalformedPayload` for a value of the wrong
shape and ignores unknown object keys. The worker handlers for these actions must use the encoders here.
"""

import dataclasses
from typing import Any

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway.codecs import (
    decode_credential_check,
    encode_credential_check,
    to_json,
)
from products.warehouse_sources.backend.connector_gateway.contract import JsonValue, MalformedPayload
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)

# `webhook.inputs_updated` returns the same `(success, error)` pair as a credential check.
encode_webhook_inputs_updated = encode_credential_check
decode_webhook_inputs_updated = decode_credential_check


def encode_webhook_info(info: ExternalWebhookInfo | None) -> JsonValue:
    return None if info is None else to_json(dataclasses.asdict(info))


def decode_webhook_info(value: JsonValue) -> ExternalWebhookInfo | None:
    if value is None:
        return None
    payload = _object(value, "webhook info")
    enabled_events = payload.get("enabled_events")
    if enabled_events is not None:
        enabled_events = _str_list(enabled_events, "enabled_events")
    return ExternalWebhookInfo(
        exists=_bool(payload, "exists"),
        url=_optional_str(payload, "url"),
        enabled_events=enabled_events,
        status=_optional_str(payload, "status"),
        description=_optional_str(payload, "description"),
        created_at=_optional_str(payload, "created_at"),
        api_version=_optional_str(payload, "api_version"),
        error=_optional_str(payload, "error"),
    )


def encode_webhook_creation(result: WebhookCreationResult) -> JsonValue:
    return to_json(dataclasses.asdict(result))


def decode_webhook_creation(value: JsonValue) -> WebhookCreationResult:
    payload = _object(value, "webhook creation result")
    return WebhookCreationResult(
        success=_bool(payload, "success"),
        error=_optional_str(payload, "error"),
        extra_inputs=_object(payload.get("extra_inputs", {}), "extra_inputs"),
        pending_inputs=_str_list(payload.get("pending_inputs", []), "pending_inputs"),
    )


def encode_webhook_sync(result: WebhookSyncResult) -> JsonValue:
    return {"success": bool(result.success), "error": result.error}


def decode_webhook_sync(value: JsonValue) -> WebhookSyncResult:
    payload = _object(value, "webhook sync result")
    return WebhookSyncResult(success=_bool(payload, "success"), error=_optional_str(payload, "error"))


def encode_webhook_deletion(result: WebhookDeletionResult) -> JsonValue:
    return {"success": bool(result.success), "error": result.error}


def decode_webhook_deletion(value: JsonValue) -> WebhookDeletionResult:
    payload = _object(value, "webhook deletion result")
    return WebhookDeletionResult(success=_bool(payload, "success"), error=_optional_str(payload, "error"))


def encode_cdc_prerequisites(errors: list[str]) -> JsonValue:
    return [str(error) for error in errors]


def decode_cdc_prerequisites(value: JsonValue) -> list[str]:
    return _str_list(value, "cdc prerequisites")


def encode_cdc_fields(fields: dict[str, Any]) -> JsonValue:
    """The result of `cdc.get_status` and `cdc.recreate_stream`: a JSON object."""
    return to_json(fields)


def decode_cdc_fields(value: JsonValue) -> dict[str, Any]:
    return _object(value, "cdc fields")


def encode_cdc_setup(result: tuple[dict[str, Any], str | None]) -> JsonValue:
    fields, error = result
    return {"fields": to_json(fields), "error": error}


def decode_cdc_setup(value: JsonValue) -> tuple[dict[str, Any], str | None]:
    payload = _object(value, "cdc setup result")
    return _object(payload.get("fields"), "fields"), _optional_str(payload, "error")


def encode_nothing(_: None) -> JsonValue:
    """The result of `cdc.cleanup_resources` and `cdc.alter_tables`."""
    return None


def decode_nothing(value: JsonValue) -> None:
    if value is not None:
        raise MalformedPayload("the action returns no result")


def encode_destination_check(failure: str | None) -> JsonValue:
    """The `CheckFailure` value of `destination.check_postgres` and `destination.check_motherduck`, or null."""
    return failure


def decode_destination_check(value: JsonValue) -> str | None:
    if value is not None and not isinstance(value, str):
        raise MalformedPayload("a destination check result must be a string or null")
    return value


def encode_destination_test_step(step: DestinationTestStep) -> JsonValue:
    return {
        "name": step.name,
        "description": step.description,
        "result": None if step.result is None else {"status": step.result.status, "message": step.result.message},
    }


def decode_destination_test_step(value: JsonValue) -> DestinationTestStep:
    payload = _object(value, "destination test step")
    result = payload.get("result")
    step_result = None
    if result is not None:
        result_payload = _object(result, "destination test step result")
        step_result = DestinationTestStepResult(
            status=_str(result_payload, "status"), message=_optional_str(result_payload, "message")
        )
    return DestinationTestStep(name=_str(payload, "name"), description=_str(payload, "description"), result=step_result)


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MalformedPayload(f"{what} must be an object")
    return value


def _bool(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise MalformedPayload(f"field {key!r} must be bool")
    return value


def _str(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise MalformedPayload(f"field {key!r} must be str")
    return value


def _optional_str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise MalformedPayload(f"field {key!r} must be str or null")
    return value


def _str_list(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise MalformedPayload(f"{what} must be a list of strings")
    return value
