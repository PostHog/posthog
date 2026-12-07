"""Request and response contract for running source connection calls in a separate service.

Django resolves the source config and sends it in each call, so the service needs no database access.
The body is JSON. Routing metadata goes in headers, because the router in front of the service reads
only headers and token claims, never the body.

This module must not import Django, directly or through `posthog`, because the service imports it
without Django settings. That is why it does not use `posthog.dataclasses.frozen` or
`posthog.integrations.contracts.FrozenIntegrationRecord`: `posthog/__init__.py` imports Celery and Django.
"""

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

CONTRACT_VERSION = 1

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_ERROR_MESSAGE_BYTES = 4 * 1024

HEADER_AUTHORIZATION = "authorization"
HEADER_ACTION = "x-connector-action"
HEADER_IDEMPOTENT = "x-connector-idempotent"
HEADER_REQUEST_ID = "x-request-id"


class ContractError(ValueError):
    pass


class UnsupportedContractVersion(ContractError):
    pass


class UnknownAction(ContractError):
    pass


class PayloadTooLarge(ContractError):
    pass


class MalformedPayload(ContractError):
    pass


class ConnectorAction(StrEnum):
    SOURCE_VALIDATE_CREDENTIALS = "source.validate_credentials"
    SOURCE_GET_SCHEMAS = "source.get_schemas"
    SOURCE_DESCRIBE_PINNED_SCHEMA = "source.describe_pinned_schema"
    SOURCE_GET_ENDPOINT_PERMISSIONS = "source.get_endpoint_permissions"
    SOURCE_GET_CONNECTION_METADATA = "source.get_connection_metadata"
    SOURCE_HOST_CHECKS = "source.host_checks"
    SOURCE_LIST_OAUTH_ACCOUNTS = "source.list_oauth_accounts"
    SOURCE_LIST_CREDENTIAL_ACCOUNTS = "source.list_credential_accounts"
    SOURCE_PREVIEW_RESOURCE = "source.preview_resource"
    WEBHOOK_GET_INFO = "webhook.get_info"
    WEBHOOK_CREATE = "webhook.create"
    WEBHOOK_SYNC_EVENTS = "webhook.sync_events"
    WEBHOOK_DELETE = "webhook.delete"
    WEBHOOK_INPUTS_UPDATED = "webhook.inputs_updated"
    CDC_CHECK_PREREQUISITES = "cdc.check_prerequisites"
    CDC_GET_STATUS = "cdc.get_status"
    CDC_SETUP_RESOURCES = "cdc.setup_resources"
    CDC_CLEANUP_RESOURCES = "cdc.cleanup_resources"
    CDC_RECREATE_STREAM = "cdc.recreate_stream"
    CDC_ALTER_TABLES = "cdc.alter_tables"
    DESTINATION_CHECK_POSTGRES = "destination.check_postgres"
    DESTINATION_CHECK_MOTHERDUCK = "destination.check_motherduck"
    DESTINATION_RUN_TEST_STEP = "destination.run_test_step"


@dataclass(frozen=True, kw_only=True, slots=True)
class ActionSpec:
    timeout_seconds: float
    # True when a second run of the action has the same effect as one run, so a caller can retry it
    # after the service started work. The router reads this from the `x-connector-idempotent` header.
    idempotent: bool


def _spec(timeout_seconds: float, *, idempotent: bool) -> ActionSpec:
    return ActionSpec(timeout_seconds=timeout_seconds, idempotent=idempotent)


ACTIONS: Mapping[ConnectorAction, ActionSpec] = MappingProxyType(
    {
        ConnectorAction.SOURCE_VALIDATE_CREDENTIALS: _spec(30, idempotent=True),
        ConnectorAction.SOURCE_GET_SCHEMAS: _spec(60, idempotent=True),
        ConnectorAction.SOURCE_DESCRIBE_PINNED_SCHEMA: _spec(30, idempotent=True),
        ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: _spec(30, idempotent=True),
        ConnectorAction.SOURCE_GET_CONNECTION_METADATA: _spec(15, idempotent=True),
        ConnectorAction.SOURCE_HOST_CHECKS: _spec(10, idempotent=True),
        ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS: _spec(20, idempotent=True),
        ConnectorAction.SOURCE_LIST_CREDENTIAL_ACCOUNTS: _spec(20, idempotent=True),
        ConnectorAction.SOURCE_PREVIEW_RESOURCE: _spec(30, idempotent=True),
        ConnectorAction.WEBHOOK_GET_INFO: _spec(20, idempotent=True),
        ConnectorAction.WEBHOOK_CREATE: _spec(20, idempotent=False),
        ConnectorAction.WEBHOOK_SYNC_EVENTS: _spec(20, idempotent=False),
        ConnectorAction.WEBHOOK_DELETE: _spec(20, idempotent=False),
        ConnectorAction.WEBHOOK_INPUTS_UPDATED: _spec(20, idempotent=False),
        ConnectorAction.CDC_CHECK_PREREQUISITES: _spec(20, idempotent=True),
        ConnectorAction.CDC_GET_STATUS: _spec(20, idempotent=True),
        ConnectorAction.CDC_SETUP_RESOURCES: _spec(30, idempotent=False),
        ConnectorAction.CDC_CLEANUP_RESOURCES: _spec(30, idempotent=False),
        ConnectorAction.CDC_RECREATE_STREAM: _spec(30, idempotent=False),
        ConnectorAction.CDC_ALTER_TABLES: _spec(30, idempotent=False),
        ConnectorAction.DESTINATION_CHECK_POSTGRES: _spec(10, idempotent=True),
        ConnectorAction.DESTINATION_CHECK_MOTHERDUCK: _spec(15, idempotent=True),
        ConnectorAction.DESTINATION_RUN_TEST_STEP: _spec(60, idempotent=True),
    }
)


class GatewayErrorKind(StrEnum):
    SOURCE_ERROR = "source_error"
    HOST_NOT_ALLOWED = "host_not_allowed"
    TOKEN_REFRESH_REQUIRED = "token_refresh_required"
    TIMEOUT = "timeout"
    CHILD_CRASHED = "child_crashed"
    RESOURCE_LIMIT = "resource_limit"
    BUSY = "busy"
    DRAINING = "draining"
    UNAUTHENTICATED = "unauthenticated"
    BAD_REQUEST = "bad_request"
    INTERNAL = "internal"


@dataclass(frozen=True, kw_only=True, slots=True)
class TeamContext:
    team_id: int
    organization_id: str
    region: str
    managed_warehouse_target: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class IntegrationSnapshot:
    """The values of one integration row that a connector reads, resolved by Django before the call."""

    id: int
    reference: str
    kind: str
    integration_id: str | None
    auth_type: str
    config: dict[str, Any]
    sensitive_config: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, kw_only=True, slots=True)
class ResolvedConfig:
    source_type: str
    job_inputs: dict[str, Any] = field(repr=False)
    integrations: list[IntegrationSnapshot] = field(repr=False)
    api_version: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class ActionRequest:
    contract_version: int = CONTRACT_VERSION
    request_id: str
    action: ConnectorAction
    team: TeamContext
    config: ResolvedConfig
    args: dict[str, Any]
    deadline_seconds: float

    def __post_init__(self) -> None:
        _check_version(self.contract_version)
        _check_action(self.action)
        if not math.isfinite(self.deadline_seconds) or self.deadline_seconds <= 0:
            raise MalformedPayload(f"deadline_seconds must be a positive number, got {self.deadline_seconds!r}")


@dataclass(frozen=True, kw_only=True, slots=True)
class GatewayError:
    kind: GatewayErrorKind
    exception_type: str | None
    message: str
    expected: bool
    captured: bool
    enum_code: str | None
    # True only when the service rejected the call before any work started, so any action can be retried.
    retry_safe: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class ActionResponse:
    contract_version: int = CONTRACT_VERSION
    ok: bool
    result: Any | None
    error: GatewayError | None
    duration_ms: int

    def __post_init__(self) -> None:
        _check_version(self.contract_version)
        if self.ok != (self.error is None):
            raise MalformedPayload("a response must have an error exactly when ok is false")
        if self.duration_ms < 0:
            raise MalformedPayload(f"duration_ms must not be negative, got {self.duration_ms}")


def encode_request(request: ActionRequest) -> bytes:
    return _dump(asdict(request), limit=MAX_REQUEST_BYTES, what="request")


def decode_request(data: bytes) -> ActionRequest:
    payload = _load(data, limit=MAX_REQUEST_BYTES, what="request")
    team = _object(payload, "team")
    config = _object(payload, "config")
    return ActionRequest(
        contract_version=_int(payload, "contract_version"),
        request_id=_value(payload, "request_id", str),
        action=_action(_value(payload, "action", str)),
        team=TeamContext(
            team_id=_int(team, "team_id"),
            organization_id=_value(team, "organization_id", str),
            region=_value(team, "region", str),
            managed_warehouse_target=_optional(team, "managed_warehouse_target", str),
        ),
        config=ResolvedConfig(
            source_type=_value(config, "source_type", str),
            job_inputs=_value(config, "job_inputs", dict),
            integrations=[_integration(item) for item in _value(config, "integrations", list)],
            api_version=_optional(config, "api_version", str),
        ),
        args=_value(payload, "args", dict),
        deadline_seconds=_number(payload, "deadline_seconds"),
    )


def encode_response(response: ActionResponse) -> bytes:
    payload = asdict(response)
    if response.error is not None:
        payload["error"]["message"] = _truncate_utf8(response.error.message, MAX_ERROR_MESSAGE_BYTES)
    return _dump(payload, limit=MAX_RESPONSE_BYTES, what="response")


def decode_response(data: bytes) -> ActionResponse:
    payload = _load(data, limit=MAX_RESPONSE_BYTES, what="response")
    return ActionResponse(
        contract_version=_int(payload, "contract_version"),
        ok=_value(payload, "ok", bool),
        result=payload.get("result"),
        error=None if payload.get("error") is None else _gateway_error(_object(payload, "error")),
        duration_ms=_int(payload, "duration_ms"),
    )


def _check_version(version: int) -> None:
    if version != CONTRACT_VERSION:
        raise UnsupportedContractVersion(f"unsupported contract version {version!r}, expected {CONTRACT_VERSION}")


def _check_action(action: str) -> None:
    if action not in ACTIONS:
        raise UnknownAction(f"unknown action {action!r}")


def _action(name: str) -> ConnectorAction:
    _check_action(name)
    return ConnectorAction(name)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    # "ignore" drops a multi-byte character that the cut splits, so the result stays valid UTF-8.
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _dump(payload: dict[str, Any], *, limit: int, what: str) -> bytes:
    try:
        data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise MalformedPayload(f"{what} is not JSON serializable: {error}") from error
    if len(data) > limit:
        raise PayloadTooLarge(f"{what} is {len(data)} bytes, the limit is {limit}")
    return data


def _load(data: bytes, *, limit: int, what: str) -> dict[str, Any]:
    if len(data) > limit:
        raise PayloadTooLarge(f"{what} is {len(data)} bytes, the limit is {limit}")
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MalformedPayload(f"{what} is not valid JSON: {error}") from error
    if not isinstance(payload, dict):
        raise MalformedPayload(f"{what} must be a JSON object")
    # Check the version before any other field, because another version can have a different shape.
    _check_version(_int(payload, "contract_version"))
    return payload


def _value[T](payload: Mapping[str, Any], key: str, expected: type[T]) -> T:
    if key not in payload:
        raise MalformedPayload(f"missing field {key!r}")
    value = payload[key]
    if not isinstance(value, expected):
        raise MalformedPayload(f"field {key!r} must be {expected.__name__}, got {type(value).__name__}")
    return value


def _optional[T](payload: Mapping[str, Any], key: str, expected: type[T]) -> T | None:
    if payload.get(key) is None:
        return None
    return _value(payload, key, expected)


def _object(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    return _value(payload, key, dict)


# JSON booleans decode to `bool`, which is a subclass of `int`, so the int and number readers refuse them.
def _int(payload: Mapping[str, Any], key: str) -> int:
    value = _value(payload, key, int)
    if isinstance(value, bool):
        raise MalformedPayload(f"field {key!r} must be int, got bool")
    return value


def _number(payload: Mapping[str, Any], key: str) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise MalformedPayload(f"field {key!r} must be a number, got {type(value).__name__}")
    return float(value)


def _integration(item: Any) -> IntegrationSnapshot:
    if not isinstance(item, dict):
        raise MalformedPayload("each integration must be a JSON object")
    return IntegrationSnapshot(
        id=_int(item, "id"),
        reference=_value(item, "reference", str),
        kind=_value(item, "kind", str),
        integration_id=_optional(item, "integration_id", str),
        auth_type=_value(item, "auth_type", str),
        config=_value(item, "config", dict),
        sensitive_config=_value(item, "sensitive_config", dict),
    )


def _gateway_error(payload: Mapping[str, Any]) -> GatewayError:
    kind = _value(payload, "kind", str)
    try:
        error_kind = GatewayErrorKind(kind)
    except ValueError as error:
        raise MalformedPayload(f"unknown error kind {kind!r}") from error
    return GatewayError(
        kind=error_kind,
        exception_type=_optional(payload, "exception_type", str),
        message=_value(payload, "message", str),
        expected=_value(payload, "expected", bool),
        captured=_value(payload, "captured", bool),
        enum_code=_optional(payload, "enum_code", str),
        retry_safe=_value(payload, "retry_safe", bool),
    )
