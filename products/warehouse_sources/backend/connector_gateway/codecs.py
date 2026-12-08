"""JSON codecs for the results of the `source.*` actions.

The service encodes what a source method returns, and the web process decodes it into the type that the
in-process call returns, so a view cannot tell the two paths apart. Every encoder returns a `JsonValue`
and every decoder raises `MalformedPayload` for a value of the wrong shape. A decoder ignores unknown
object keys, so the encoder can add a field without a contract version bump.

This module imports no Django models, because the service's handlers load it before they touch a source.
"""

import dataclasses
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any, cast

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.connector_gateway.contract import JsonValue, MalformedPayload
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.types import IncrementalField, IncrementalFieldType

type CredentialCheck = tuple[bool, str | None]


@frozen
class HostChecks:
    """The outcome of `source.host_checks`. A check that did not run is None."""

    # The SSH tunnel check. None when the source has no SSH tunnel support or the caller skipped it.
    ssh_tunnel: CredentialCheck | None
    # The host check. None when the SSH tunnel check failed first, as in the views.
    host: CredentialCheck | None


def encode_credential_check(result: CredentialCheck) -> JsonValue:
    valid, message = result
    return {"valid": bool(valid), "message": message}


def decode_credential_check(value: JsonValue) -> CredentialCheck:
    payload = _object(value, "credential check")
    return _bool(payload, "valid"), _optional_str(payload, "message")


def encode_host_checks(checks: HostChecks) -> JsonValue:
    return {
        "ssh_tunnel": None if checks.ssh_tunnel is None else encode_credential_check(checks.ssh_tunnel),
        "host": None if checks.host is None else encode_credential_check(checks.host),
    }


def decode_host_checks(value: JsonValue) -> HostChecks:
    payload = _object(value, "host checks")
    ssh_tunnel = payload.get("ssh_tunnel")
    host = payload.get("host")
    return HostChecks(
        ssh_tunnel=None if ssh_tunnel is None else decode_credential_check(ssh_tunnel),
        host=None if host is None else decode_credential_check(host),
    )


def encode_schema(schema: SourceSchema) -> JsonValue:
    payload: dict[str, JsonValue] = {}
    for schema_field in dataclasses.fields(SourceSchema):
        payload[schema_field.name] = to_json(getattr(schema, schema_field.name))
    return payload


# How `decode_schema` checks each field of `SourceSchema`. A field that is in none of these sets is checked by hand.
_SCHEMA_STR_FIELDS = {"name"}
_SCHEMA_BOOL_FIELDS = {
    "supports_incremental",
    "supports_append",
    "supports_webhooks",
    "webhook_only",
    "supports_cdc",
    "supports_xmin",
    "should_sync_default",
    "prefers_full_refresh",
    "declares_primary_keys",
}
_SCHEMA_OPTIONAL_STR_FIELDS = {
    "description",
    "source_catalog",
    "source_schema",
    "source_table_name",
    "label",
    "rls_warning",
}
_SCHEMA_OPTIONAL_INT_FIELDS = {"row_count", "default_incremental_lookback_seconds"}
SCHEMA_CHECKED_BY_HAND = {"incremental_fields", "columns", "foreign_keys", "detected_primary_keys", "schema_metadata"}


def decode_schema(value: JsonValue) -> SourceSchema:
    payload = _object(value, "schema")
    kwargs: dict[str, Any] = {}
    for schema_field in dataclasses.fields(SourceSchema):
        if schema_field.name not in payload:
            if schema_field.default is dataclasses.MISSING and schema_field.default_factory is dataclasses.MISSING:
                raise MalformedPayload(f"missing field {schema_field.name!r} of a schema")
            continue
        kwargs[schema_field.name] = payload[schema_field.name]
    _check_schema_scalars(kwargs)
    # JSON has no tuples, and a consumer reads these as tuples.
    if "columns" in kwargs:
        kwargs["columns"] = [_triple(item, "columns", (str, str, bool)) for item in _list(kwargs["columns"], "columns")]
    if "foreign_keys" in kwargs:
        kwargs["foreign_keys"] = [
            _triple(item, "foreign_keys", (str, str, str)) for item in _list(kwargs["foreign_keys"], "foreign_keys")
        ]
    keys = kwargs.get("detected_primary_keys")
    if keys is not None and (not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)):
        raise MalformedPayload("field 'detected_primary_keys' must be a list of str or null")
    if kwargs.get("schema_metadata") is not None and not isinstance(kwargs["schema_metadata"], dict):
        raise MalformedPayload("field 'schema_metadata' must be an object or null")
    if "incremental_fields" in kwargs:
        kwargs["incremental_fields"] = [
            _incremental_field(item) for item in _list(kwargs["incremental_fields"], "incremental_fields")
        ]
    try:
        return SourceSchema(**kwargs)
    except TypeError as error:
        raise MalformedPayload(f"a schema is malformed: {error}") from error


def encode_schemas(schemas: Sequence[SourceSchema]) -> JsonValue:
    return [encode_schema(schema) for schema in schemas]


def decode_schemas(value: JsonValue) -> list[SourceSchema]:
    return [decode_schema(item) for item in _list(value, "schemas")]


def encode_optional_schema(schema: SourceSchema | None) -> JsonValue:
    return None if schema is None else encode_schema(schema)


def decode_optional_schema(value: JsonValue) -> SourceSchema | None:
    return None if value is None else decode_schema(value)


def encode_endpoint_permissions(permissions: Mapping[str, str | None]) -> JsonValue:
    return {str(name): reason for name, reason in permissions.items()}


def decode_endpoint_permissions(value: JsonValue) -> dict[str, str | None]:
    payload = _object(value, "endpoint permissions")
    for name, reason in payload.items():
        if reason is not None and not isinstance(reason, str):
            raise MalformedPayload(f"the permission of {name!r} must be a string or null")
    return dict(payload)


def encode_connection_metadata(metadata: Mapping[str, Any] | None) -> JsonValue:
    return None if metadata is None else {str(key): to_json(item) for key, item in metadata.items()}


def decode_connection_metadata(value: JsonValue) -> dict[str, Any] | None:
    return None if value is None else _object(value, "connection metadata")


def encode_accounts(accounts: Sequence[IntegrationAccount]) -> JsonValue:
    return [to_json(dataclasses.asdict(account)) for account in accounts]


def decode_accounts(value: JsonValue) -> list[IntegrationAccount]:
    accounts: list[IntegrationAccount] = []
    for item in _list(value, "accounts"):
        payload = _object(item, "account")
        accounts.append(
            IntegrationAccount(
                value=_str(payload, "value"),
                display_name=_str(payload, "display_name"),
                is_primary=_bool(payload.get("is_primary", False), "is_primary"),
                badges=tuple(_str_items(payload.get("badges", []), "badges")),
                group=_optional_str(payload, "group"),
                secondary_text=_optional_str(payload, "secondary_text"),
            )
        )
    return accounts


def encode_preview_result(result: PreviewResult) -> JsonValue:
    return {
        "rows": to_json(result.rows),
        "row_count": result.row_count,
        "columns": to_json(result.columns),
        "error": result.error,
    }


def decode_preview_result(value: JsonValue) -> PreviewResult:
    payload = _object(value, "preview result")
    rows = _list(payload.get("rows"), "rows")
    columns = _list(payload.get("columns"), "columns")
    if not all(isinstance(row, dict) for row in rows):
        raise MalformedPayload("each preview row must be an object")
    if not all(isinstance(column, dict) for column in columns):
        raise MalformedPayload("each preview column must be an object")
    row_count = payload.get("row_count")
    if isinstance(row_count, bool) or not isinstance(row_count, int):
        raise MalformedPayload("field 'row_count' must be int")
    return PreviewResult(rows=rows, row_count=row_count, columns=columns, error=_optional_str(payload, "error"))


def to_json(value: Any) -> JsonValue:
    """Turn a result value into plain JSON. A value of an unknown type becomes its text, as the API would show it."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Enum):
        return to_json(value.value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): to_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [to_json(item) for item in value]
    return str(value)


def _incremental_field(item: Any) -> IncrementalField:
    payload = dict(_object(item, "incremental field"))
    for key in ("type", "field_type"):
        if key in payload:
            try:
                payload[key] = IncrementalFieldType(payload[key])
            except ValueError as error:
                raise MalformedPayload(f"field {key!r} of an incremental field is not a known type") from error
    return cast(IncrementalField, payload)


def _check_schema_scalars(values: Mapping[str, Any]) -> None:
    for name, value in values.items():
        if name in _SCHEMA_STR_FIELDS:
            valid = isinstance(value, str)
        elif name in _SCHEMA_BOOL_FIELDS:
            valid = isinstance(value, bool)
        elif name in _SCHEMA_OPTIONAL_STR_FIELDS:
            valid = value is None or isinstance(value, str)
        elif name in _SCHEMA_OPTIONAL_INT_FIELDS:
            valid = value is None or (isinstance(value, int) and not isinstance(value, bool))
        else:
            continue
        if not valid:
            raise MalformedPayload(f"field {name!r} of a schema has the wrong type")


def _triple(item: Any, what: str, types: tuple[type, ...]) -> tuple[Any, ...]:
    if not isinstance(item, list | tuple) or len(item) != len(types):
        raise MalformedPayload(f"each entry of {what!r} must be a list of {len(types)} values")
    if not all(isinstance(part, part_type) for part, part_type in zip(item, types, strict=True)):
        raise MalformedPayload(f"an entry of {what!r} holds a value of the wrong type")
    return tuple(item)


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MalformedPayload(f"{what} must be an object")
    return value


def _list(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise MalformedPayload(f"{what} must be a list")
    return value


def _bool(payload: Any, key: str) -> bool:
    value = payload.get(key) if isinstance(payload, dict) else payload
    if not isinstance(value, bool):
        raise MalformedPayload(f"field {key!r} must be bool")
    return value


def _str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise MalformedPayload(f"field {key!r} must be str")
    return value


def _optional_str(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise MalformedPayload(f"field {key!r} must be str or null")
    return value


def _str_items(value: Any, what: str) -> list[str]:
    items = _list(value, what)
    if not all(isinstance(item, str) for item in items):
        raise MalformedPayload(f"{what} must hold only strings")
    return items
