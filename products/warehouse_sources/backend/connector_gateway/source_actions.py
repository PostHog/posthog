"""The `source.*` actions: read the args, run one method of the source inside `source_call`, encode the result.

The worker's handler calls `run_source_action` and nothing else of the product. A failure comes back as a
`SourceActionFailure` so that the worker turns it into an error response without importing a product exception.
"""

import json
from collections.abc import Callable
from typing import Any

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.connector_gateway.codecs import (
    HostChecks,
    encode_accounts,
    encode_connection_metadata,
    encode_credential_check,
    encode_endpoint_permissions,
    encode_host_checks,
    encode_optional_schema,
    encode_preview_result,
    encode_schemas,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ConnectorAction,
    ContractError,
    GatewayErrorKind,
    JsonValue,
)
from products.warehouse_sources.backend.connector_gateway.source_args import (
    DescribePinnedSchemaArgs,
    GetConnectionMetadataArgs,
    GetEndpointPermissionsArgs,
    GetSchemasArgs,
    HostChecksArgs,
    ListCredentialAccountsArgs,
    ListOAuthAccountsArgs,
    PreviewResourceArgs,
    ValidateCredentialsArgs,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import SourceCall, SourceCallFailed, source_call
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult

# A custom preview can read up to 20 MiB of upstream bodies, but a response holds 16 MiB at most, headroom included.
MAX_PREVIEW_BYTES = MAX_RESPONSE_BYTES - 1024 * 1024
PREVIEW_TOO_LARGE_MESSAGE = "The preview is too large to return. Ask for fewer rows and try again."


@frozen
class SourceActionFailure:
    kind: GatewayErrorKind
    message: str
    expected: bool
    exception_type: str | None
    enum_code: str | None


@frozen
class SourceActionResult:
    # None when the action failed.
    result: JsonValue
    failure: SourceActionFailure | None


def run_source_action(request: ActionRequest) -> SourceActionResult:
    handler = _HANDLERS.get(request.action)
    try:
        if handler is None:
            raise SourceCallFailed(
                f"{request.action} is not a source action",
                kind=GatewayErrorKind.BAD_REQUEST,
                expected=False,
                exception_type=None,
            )
        return SourceActionResult(result=handler(request), failure=None)
    except SourceCallFailed as failed:
        return SourceActionResult(
            result=None,
            failure=SourceActionFailure(
                kind=failed.kind,
                message=failed.message,
                expected=failed.expected,
                exception_type=failed.exception_type,
                enum_code=failed.enum_code,
            ),
        )


def _args[Args](request: ActionRequest, parse: Callable[[dict[str, Any]], Args]) -> Args:
    try:
        return parse(request.args)
    except ContractError as error:
        raise SourceCallFailed(
            str(error), kind=GatewayErrorKind.BAD_REQUEST, expected=False, exception_type=None
        ) from error


def _method(prepared: SourceCall, name: str) -> Callable[..., Any]:
    method = getattr(prepared.source, name, None)
    if not callable(method):
        raise NotImplementedError(f"{type(prepared.source).__name__} does not support {name}")
    return method


def _validate_credentials(request: ActionRequest) -> JsonValue:
    args = _args(request, ValidateCredentialsArgs.from_args)
    with source_call(request, guard_custom_oauth2=True) as prepared:
        api_version = args.api_version or prepared.api_version
        if args.access_method is not None:
            check = getattr(prepared.source, "validate_credentials_for_access_method", None)
            if not callable(check):
                raise TypeError(f"Source type {prepared.source.source_type} has no access-method credential check")
            result = check(
                prepared.config,
                prepared.team_id,
                args.access_method,
                schema_name=args.schema_name,
                api_version=api_version,
                require_ssl=args.require_ssl,
            )
        else:
            # Only `CustomSource.validate_credentials` takes these two, so they go to the source only when set.
            extra: dict[str, Any] = {}
            if args.source_id is not None:
                extra["source_id"] = args.source_id
            if args.owner_user_id is not None:
                extra["owner_user_id"] = args.owner_user_id
            result = prepared.source.validate_credentials(
                prepared.config, prepared.team_id, schema_name=args.schema_name, api_version=api_version, **extra
            )
    return encode_credential_check(result)


def _get_schemas(request: ActionRequest) -> JsonValue:
    args = _args(request, GetSchemasArgs.from_args)
    with source_call(request) as prepared:
        schemas = prepared.source.get_schemas(
            prepared.config,
            prepared.team_id,
            names=args.names,
            force_refresh=args.force_refresh,
            api_version=args.api_version or prepared.api_version,
        )
    return encode_schemas(schemas)


def _describe_pinned_schema(request: ActionRequest) -> JsonValue:
    args = _args(request, DescribePinnedSchemaArgs.from_args)
    with source_call(request) as prepared:
        schema = prepared.source.describe_pinned_schema(
            prepared.config, prepared.team_id, args.name, args.schema_metadata
        )
    return encode_optional_schema(schema)


def _get_endpoint_permissions(request: ActionRequest) -> JsonValue:
    args = _args(request, GetEndpointPermissionsArgs.from_args)
    with source_call(request) as prepared:
        permissions = prepared.source.get_endpoint_permissions(
            prepared.config, prepared.team_id, args.endpoints, api_version=args.api_version or prepared.api_version
        )
    return encode_endpoint_permissions(permissions)


def _get_connection_metadata(request: ActionRequest) -> JsonValue:
    args = _args(request, GetConnectionMetadataArgs.from_args)
    with source_call(request) as prepared:
        fetch = getattr(prepared.source, "get_connection_metadata", None)
        metadata = fetch(prepared.config, prepared.team_id, require_ssl=args.require_ssl) if callable(fetch) else None
    return encode_connection_metadata(metadata)


def _host_checks(request: ActionRequest) -> JsonValue:
    args = _args(request, HostChecksArgs.from_args)
    with source_call(request) as prepared:
        source, config = prepared.source, prepared.config
        ssh_tunnel = None
        ssh_check = getattr(source, "ssh_tunnel_is_valid", None)
        if args.check_ssh_tunnel and callable(ssh_check):
            ssh_tunnel = ssh_check(config, prepared.team_id)
        if ssh_tunnel is not None and not ssh_tunnel[0]:
            checks = HostChecks(ssh_tunnel=ssh_tunnel, host=None)
        else:
            host_check = getattr(source, "is_database_host_valid", None)
            if not callable(host_check):
                raise TypeError(f"Source type {source.source_type} has no host check")
            ssh_config = getattr(config, "ssh_tunnel", None)
            using_ssh_tunnel = (
                args.using_ssh_tunnel if args.using_ssh_tunnel is not None else bool(ssh_config and ssh_config.enabled)
            )
            host = args.host if args.host is not None else config.host
            checks = HostChecks(
                ssh_tunnel=ssh_tunnel,
                host=host_check(
                    host,
                    prepared.team_id,
                    using_ssh_tunnel=using_ssh_tunnel,
                    port=args.port,
                    source_type=args.source_type,
                ),
            )
    return encode_host_checks(checks)


def _list_oauth_accounts(request: ActionRequest) -> JsonValue:
    args = _args(request, ListOAuthAccountsArgs.from_args)
    # The account picker runs before the config is complete, and the view that serves it builds no config.
    with source_call(request, parse_config=False) as prepared:
        accounts = _method(prepared, "get_oauth_accounts")(args.integration_id, prepared.team_id, search=args.search)
    return encode_accounts(accounts)


def _list_credential_accounts(request: ActionRequest) -> JsonValue:
    args = _args(request, ListCredentialAccountsArgs.from_args)
    with source_call(request) as prepared:
        accounts = _method(prepared, "get_credential_accounts")(
            prepared.config, prepared.team_id, api_version=args.api_version or prepared.api_version
        )
    return encode_accounts(accounts)


def _preview_resource(request: ActionRequest) -> JsonValue:
    args = _args(request, PreviewResourceArgs.from_args)
    with source_call(request, guard_custom_oauth2=True) as prepared:
        result = _method(prepared, "preview_resource")(
            prepared.config,
            prepared.team_id,
            args.resource_name,
            args.max_rows,
            owner_user_id=args.owner_user_id,
        )
    encoded = encode_preview_result(result)
    if len(json.dumps(encoded, separators=(",", ":"))) > MAX_PREVIEW_BYTES:
        return encode_preview_result(PreviewResult(rows=[], row_count=0, columns=[], error=PREVIEW_TOO_LARGE_MESSAGE))
    return encoded


_HANDLERS: dict[ConnectorAction, Callable[[ActionRequest], JsonValue]] = {
    ConnectorAction.SOURCE_VALIDATE_CREDENTIALS: _validate_credentials,
    ConnectorAction.SOURCE_GET_SCHEMAS: _get_schemas,
    ConnectorAction.SOURCE_DESCRIBE_PINNED_SCHEMA: _describe_pinned_schema,
    ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: _get_endpoint_permissions,
    ConnectorAction.SOURCE_GET_CONNECTION_METADATA: _get_connection_metadata,
    ConnectorAction.SOURCE_HOST_CHECKS: _host_checks,
    ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS: _list_oauth_accounts,
    ConnectorAction.SOURCE_LIST_CREDENTIAL_ACCOUNTS: _list_credential_accounts,
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: _preview_resource,
}
