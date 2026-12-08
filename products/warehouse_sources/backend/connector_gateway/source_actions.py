"""The `source.*` actions: run one method of the source inside `source_call`, and answer with the action's result model.

The worker's handler calls `run_source_action` and nothing else of the product. A failure that a rule of
`classification.py` names comes back as a `SourceError`. A refresh that a connector asks for is raised as
`TokenRefreshRequired`. Any other exception propagates, and the dispatcher answers it with the `unexpected` code.
"""

from collections.abc import Callable, Mapping
from typing import Any

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.connector_gateway.classification import (
    classify_validate,
    make_discovery_classifier,
    make_list_accounts_classifier,
    make_preview_classifier,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    MAX_RESPONSE_BYTES,
    AccountKind,
    ActionArgs,
    ActionRequest,
    ActionResult,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    DescribeSchemaArgs,
    DescribeSchemaResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    EndpointPermissionsArgs,
    EndpointPermissionsResult,
    ListAccountsArgs,
    ListAccountsResult,
    PreviewResourceArgs,
    PreviewResourceResult,
    SourceError,
    ValidateArgs,
    ValidateResult,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import SourceCall, SourceCallFailed, source_call
from products.warehouse_sources.backend.connector_gateway.source_models import (
    accounts_to_contract,
    preview_to_contract,
    schema_to_contract,
    to_json_object,
)

# A custom preview can read up to 20 MiB of upstream bodies, but a response holds 16 MiB at most, headroom included.
MAX_PREVIEW_BYTES = MAX_RESPONSE_BYTES - 1024 * 1024
PREVIEW_TOO_LARGE_MESSAGE = "The preview is too large to return. Ask for fewer rows and try again."
CREDENTIAL_ACCOUNTS_CONFIG_MESSAGE = "Fill in the credentials above to list accounts."


@frozen
class SourceActionOutcome:
    """The result of the action, or the classified error. Exactly one is set."""

    result: ActionResult | None
    error: SourceError | None


def run_source_action(request: ActionRequest) -> SourceActionOutcome:
    return run_action_handlers(request, _HANDLERS, family="source")


def run_action_handlers(
    request: ActionRequest, handlers: Mapping[ConnectorAction, Callable[[ActionRequest], ActionResult]], *, family: str
) -> SourceActionOutcome:
    """Run the handler of the request's action. The webhook, CDC and destination actions use it too."""
    handler = handlers.get(request.action)
    if handler is None:
        raise ValueError(f"{request.action} is not a {family} action")
    try:
        return SourceActionOutcome(result=handler(request), error=None)
    except SourceCallFailed as failed:
        return SourceActionOutcome(result=None, error=failed.error)


def args_of[Args: ActionArgs](request: ActionRequest, model: type[Args]) -> Args:
    # The contract builds a request with the args model of its action, so this only narrows the type.
    if not isinstance(request.args, model):
        raise TypeError(f"{request.action} takes {model.__name__}")
    return request.args


def _method(prepared: SourceCall, name: str) -> Callable[..., Any]:
    method = getattr(prepared.source, name, None)
    if not callable(method):
        raise NotImplementedError(f"{type(prepared.source).__name__} does not support {name}")
    return method


def _validate(request: ActionRequest) -> ActionResult:
    args = args_of(request, ValidateArgs)
    with source_call(request, classifier=classify_validate, guard_custom_oauth2=True) as prepared:
        if args.access_method is not None:
            check = getattr(prepared.source, "validate_credentials_for_access_method", None)
            if not callable(check):
                raise TypeError(f"Source type {prepared.source.source_type} has no access-method credential check")
            valid, message = check(
                prepared.config,
                prepared.team_id,
                args.access_method,
                schema_name=args.schema_name,
                api_version=prepared.api_version,
                require_ssl=args.require_ssl,
            )
        else:
            # Only `CustomSource.validate_credentials` takes these two, so they go to the source only when set.
            extra: dict[str, Any] = {}
            if args.source_id is not None:
                extra["source_id"] = args.source_id
            if args.owner_user_id is not None:
                extra["owner_user_id"] = args.owner_user_id
            valid, message = prepared.source.validate_credentials(
                prepared.config,
                prepared.team_id,
                schema_name=args.schema_name,
                api_version=prepared.api_version,
                **extra,
            )
        unreachable = bool(not valid and message and prepared.source.is_unreachable_validation_error(message))
    return ValidateResult(valid=valid, message=message, unreachable=unreachable)


def _discover_schemas(request: ActionRequest) -> ActionResult:
    args = args_of(request, DiscoverSchemasArgs)
    classifier = make_discovery_classifier(request.config.source_type)
    with source_call(request, classifier=classifier) as prepared:
        schemas = prepared.source.get_schemas(
            prepared.config,
            prepared.team_id,
            names=args.names,
            force_refresh=args.force_refresh,
            api_version=prepared.api_version,
        )
    return DiscoverSchemasResult(schemas=[schema_to_contract(schema) for schema in schemas])


def _describe_schema(request: ActionRequest) -> ActionResult:
    args = args_of(request, DescribeSchemaArgs)
    classifier = make_discovery_classifier(request.config.source_type)
    with source_call(request, classifier=classifier) as prepared:
        schema = prepared.source.describe_pinned_schema(
            prepared.config, prepared.team_id, args.name, dict(args.schema_metadata)
        )
    return DescribeSchemaResult(source_schema=None if schema is None else schema_to_contract(schema))


def _get_endpoint_permissions(request: ActionRequest) -> ActionResult:
    args = args_of(request, EndpointPermissionsArgs)
    classifier = make_discovery_classifier(request.config.source_type)
    with source_call(request, classifier=classifier) as prepared:
        permissions = prepared.source.get_endpoint_permissions(
            prepared.config, prepared.team_id, args.endpoints, api_version=prepared.api_version
        )
    return EndpointPermissionsResult(permissions=dict(permissions))


def _get_connection_metadata(request: ActionRequest) -> ActionResult:
    args = args_of(request, ConnectionMetadataArgs)
    classifier = make_discovery_classifier(request.config.source_type)
    with source_call(request, classifier=classifier) as prepared:
        fetch = getattr(prepared.source, "get_connection_metadata", None)
        metadata = fetch(prepared.config, prepared.team_id, require_ssl=args.require_ssl) if callable(fetch) else None
    return ConnectionMetadataResult(metadata=None if metadata is None else to_json_object(metadata))


def _list_accounts(request: ActionRequest) -> ActionResult:
    args = args_of(request, ListAccountsArgs)
    classifier = make_list_accounts_classifier(args.kind, request.config.source_type)
    if args.kind == AccountKind.OAUTH:
        # The account picker runs before the config is complete, and the view that serves it builds no config.
        with source_call(request, classifier=classifier, parse_config=False) as prepared:
            accounts = _method(prepared, "get_oauth_accounts")(
                args.integration_id, prepared.team_id, search=args.search
            )
    else:
        with source_call(
            request, classifier=classifier, config_error_message=CREDENTIAL_ACCOUNTS_CONFIG_MESSAGE
        ) as prepared:
            accounts = _method(prepared, "get_credential_accounts")(
                prepared.config, prepared.team_id, api_version=prepared.api_version
            )
    return ListAccountsResult(accounts=accounts_to_contract(accounts))


def _preview_resource(request: ActionRequest) -> ActionResult:
    args = args_of(request, PreviewResourceArgs)
    classifier = make_preview_classifier(request.config.source_type)
    with source_call(request, classifier=classifier, guard_custom_oauth2=True) as prepared:
        preview = _method(prepared, "preview_resource")(
            prepared.config,
            prepared.team_id,
            args.resource_name,
            args.max_rows,
            owner_user_id=args.owner_user_id,
        )
    result = preview_to_contract(preview)
    if len(result.model_dump_json().encode("utf-8")) > MAX_PREVIEW_BYTES:
        return PreviewResourceResult(rows=[], row_count=0, columns=[], error=PREVIEW_TOO_LARGE_MESSAGE)
    return result


_HANDLERS: dict[ConnectorAction, Callable[[ActionRequest], ActionResult]] = {
    ConnectorAction.SOURCE_VALIDATE: _validate,
    ConnectorAction.SOURCE_DISCOVER_SCHEMAS: _discover_schemas,
    ConnectorAction.SOURCE_DESCRIBE_SCHEMA: _describe_schema,
    ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: _get_endpoint_permissions,
    ConnectorAction.SOURCE_GET_CONNECTION_METADATA: _get_connection_metadata,
    ConnectorAction.SOURCE_LIST_ACCOUNTS: _list_accounts,
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: _preview_resource,
}

__all__ = ["SourceActionOutcome", "args_of", "run_action_handlers", "run_source_action"]
