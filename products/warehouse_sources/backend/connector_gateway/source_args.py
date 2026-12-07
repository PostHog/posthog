"""The `args` of each `source.*` action, one frozen dataclass for each.

The names are the keyword arguments of the source method (and of `ConnectorExecutor`), so the web process
builds `args` with `as_args()` and the service reads it with `from_args()`. The config, the team and the
integration rows travel in the request, not in `args`. `from_args` ignores unknown keys, and it raises
`MalformedPayload` for a key of the wrong type.

This module must not import Django.
"""

from collections.abc import Mapping
from dataclasses import fields
from typing import Any, Self

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.connector_gateway.contract import JsonValue, MalformedPayload

# The default of `CustomSource.preview_resource`, repeated here because that module needs Django.
PREVIEW_DEFAULT_ROWS = 10


class _Args:
    def as_args(self) -> dict[str, Any]:
        return {field.name: getattr(self, field.name) for field in fields(self)}  # type: ignore[arg-type]


@frozen
class ValidateCredentialsArgs(_Args):
    schema_name: str | None = None
    # None means the pin of the request's config.
    api_version: str | None = None
    # `source_id` and `owner_user_id` only reach `CustomSource.validate_credentials`.
    source_id: str | None = None
    owner_user_id: int | None = None
    # A name here runs `validate_credentials_for_access_method` of the source, which only Postgres and MySQL
    # have. The contract has no action of its own for it.
    access_method: str | None = None
    # Read only together with `access_method`.
    require_ssl: bool = False

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        return cls(
            schema_name=_optional_str(args, "schema_name"),
            api_version=_optional_str(args, "api_version"),
            source_id=_optional_str(args, "source_id"),
            owner_user_id=_optional_int(args, "owner_user_id"),
            access_method=_optional_str(args, "access_method"),
            require_ssl=_bool(args, "require_ssl", default=False),
        )


@frozen
class GetSchemasArgs(_Args):
    names: list[str] | None = None
    force_refresh: bool = False
    api_version: str | None = None

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        return cls(
            names=_optional_str_list(args, "names"),
            force_refresh=_bool(args, "force_refresh", default=False),
            api_version=_optional_str(args, "api_version"),
        )


@frozen
class DescribePinnedSchemaArgs(_Args):
    name: str
    # The `schema_metadata` stored on the schema row.
    schema_metadata: dict[str, JsonValue]

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        metadata = args.get("schema_metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise MalformedPayload("arg 'schema_metadata' must be an object")
        return cls(name=_str(args, "name"), schema_metadata=metadata)


@frozen
class GetEndpointPermissionsArgs(_Args):
    endpoints: list[str]
    api_version: str | None = None

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        endpoints = _optional_str_list(args, "endpoints")
        if endpoints is None:
            raise MalformedPayload("missing arg 'endpoints'")
        return cls(endpoints=endpoints, api_version=_optional_str(args, "api_version"))


@frozen
class GetConnectionMetadataArgs(_Args):
    require_ssl: bool = False

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        return cls(require_ssl=_bool(args, "require_ssl", default=False))


@frozen
class HostChecksArgs(_Args):
    # None means the `host` field of the config.
    host: str | None = None
    # None means that the config enables an SSH tunnel.
    using_ssh_tunnel: bool | None = None
    port: int | None = None
    source_type: str | None = None
    # False skips the SSH tunnel check, for a source without tunnel support.
    check_ssh_tunnel: bool = True

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        using_ssh_tunnel = args.get("using_ssh_tunnel")
        if using_ssh_tunnel is not None and not isinstance(using_ssh_tunnel, bool):
            raise MalformedPayload("arg 'using_ssh_tunnel' must be bool or null")
        return cls(
            host=_optional_str(args, "host"),
            using_ssh_tunnel=using_ssh_tunnel,
            port=_optional_int(args, "port"),
            source_type=_optional_str(args, "source_type"),
            check_ssh_tunnel=_bool(args, "check_ssh_tunnel", default=True),
        )


@frozen
class ListOAuthAccountsArgs(_Args):
    integration_id: int
    search: str | None = None

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        integration_id = _optional_int(args, "integration_id")
        if integration_id is None:
            raise MalformedPayload("missing arg 'integration_id'")
        return cls(integration_id=integration_id, search=_optional_str(args, "search"))


@frozen
class ListCredentialAccountsArgs(_Args):
    api_version: str | None = None

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        return cls(api_version=_optional_str(args, "api_version"))


@frozen
class PreviewResourceArgs(_Args):
    resource_name: str
    max_rows: int = PREVIEW_DEFAULT_ROWS
    owner_user_id: int | None = None

    @classmethod
    def from_args(cls, args: Mapping[str, Any]) -> Self:
        max_rows = _optional_int(args, "max_rows")
        return cls(
            resource_name=_str(args, "resource_name"),
            max_rows=PREVIEW_DEFAULT_ROWS if max_rows is None else max_rows,
            owner_user_id=_optional_int(args, "owner_user_id"),
        )


def _str(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise MalformedPayload(f"arg {key!r} must be str")
    return value


def _optional_str(args: Mapping[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is not None and not isinstance(value, str):
        raise MalformedPayload(f"arg {key!r} must be str or null")
    return value


def _optional_int(args: Mapping[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise MalformedPayload(f"arg {key!r} must be int or null")
    return value


def _bool(args: Mapping[str, Any], key: str, *, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise MalformedPayload(f"arg {key!r} must be bool")
    return value


def _optional_str_list(args: Mapping[str, Any], key: str) -> list[str] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise MalformedPayload(f"arg {key!r} must be a list of str or null")
    return value
