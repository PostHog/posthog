"""`RemoteExecutor` runs each `ConnectorExecutor` call in the connector gateway, and `remote_executor_for` picks it.

Django resolves the config and refreshes OAuth tokens (`resolve.py`), the client mints a scoped token for each call
(`client.py`), and the router sends the call to a worker. Each call builds the typed args of its action and decodes
the typed result. A failed call raises the same exception type and text as the in-process call, so the views give
the same status and message on both paths.

Two kinds of call stay in this process even when the flag is on, because the worker cannot serve them:

- A config whose `aws_auth` uses an IAM role. `common/aws_auth.py` calls AWS STS inside the source call, and the
  worker has no AWS role.
- A Custom source with OAuth2 credentials. It adopts and rotates the secrets in a database row, which the worker
  lacks.
"""

import sys
import uuid
import functools
from collections.abc import Callable, Collection, Mapping
from typing import Any, Literal, Optional, cast

from django.conf import settings

import structlog
from prometheus_client import Counter

from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.batch_exports.backend.facade.contracts import (
    DestinationTestStep,
    DestinationTestStepResult as BatchExportTestStepResult,
)
from products.warehouse_sources.backend.connector_gateway.cdc_args import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
)
from products.warehouse_sources.backend.connector_gateway.client import PLAINTEXT_SCHEME, get_client
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    AccountKind,
    ActionArgs,
    ActionResult,
    CdcAlterTablesArgs as ContractCdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs as ContractCdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs as ContractCdcRecreateStreamArgs,
    CdcSetupResourcesArgs as ContractCdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    ContractError,
    DescribeSchemaArgs,
    DescribeSchemaResult,
    DestinationCheckResult,
    DestinationTestStepArgs,
    DestinationTestStepResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    EndpointPermissionsArgs,
    EndpointPermissionsResult,
    ListAccountsArgs,
    ListAccountsResult,
    NoArgs,
    NoResult,
    PreviewResourceArgs,
    PreviewResourceResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshError,
    TransportError,
    TransportErrorKind,
    ValidateArgs,
    ValidateResult,
    WebhookArgs,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookInputsUpdatedArgs,
    WebhookOutcomeResult,
    WebhookSyncEventsArgs,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor
from products.warehouse_sources.backend.connector_gateway.minting import CONNECTOR_GATEWAY_PURPOSE
from products.warehouse_sources.backend.connector_gateway.resolve import (
    build_team_context,
    refresh_integrations,
    resolve_config,
    snapshot_integrations,
)
from products.warehouse_sources.backend.connector_gateway.source_models import (
    accounts_from_contract,
    preview_from_contract,
    schema_from_contract,
    to_json_object,
)
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTOR_GATEWAY_TIMEOUT_MESSAGE,
    CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE,
    ConnectorGatewayError,
    ConnectorGatewayUnavailableError,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCUnsupportedSourceTypeError
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.custom import CustomSourceConfig
from products.warehouse_sources.backend.types import ExternalDataSourceType, SourceKey

logger = structlog.get_logger(__name__)

CONNECTOR_GATEWAY_FLAG = "connector-gateway-web"
# The actions that are not idempotent (`ACTIONS[action].idempotent` is False) need this flag as well.
CONNECTOR_GATEWAY_MUTATIONS_FLAG = "connector-gateway-web-mutations"

# The fields of a Custom source config that hold its inline OAuth2 secrets, or the id of their database row.
_CUSTOM_OAUTH2_INPUTS = ("auth_oauth2_integration_id", "auth_oauth2_client_secret", "auth_oauth2_refresh_token")

# A worker that is full, shuts down, crashes or hits a limit did not finish the call, and neither did a call
# whose token the gateway refused.
_UNFINISHED_KINDS = frozenset(
    {
        TransportErrorKind.BUSY,
        TransportErrorKind.DRAINING,
        TransportErrorKind.CHILD_CRASHED,
        TransportErrorKind.RESOURCE_LIMIT,
        TransportErrorKind.UNAUTHENTICATED,
    }
)
# The exception that the in-process call raises for each code that a view handles by type. Used only when the
# worker's exception class cannot be rebuilt here.
_EXCEPTION_OF_CODE: Mapping[SourceErrorCode, type[Exception]] = {
    SourceErrorCode.SOURCE_UNAVAILABLE: NotImplementedError,
    SourceErrorCode.HOST_NOT_ALLOWED: HostNotAllowedError,
    SourceErrorCode.ACCOUNT_LISTING_FAILED: IntegrationAccountListingError,
    SourceErrorCode.CDC_UNSUPPORTED_SOURCE_TYPE: CDCUnsupportedSourceTypeError,
}

CONNECTOR_GATEWAY_EXECUTOR_CHOICE = Counter(
    "posthog_connector_gateway_executor_choice_total",
    "Executors chosen for source connection calls, by executor and reason",
    labelnames=["executor", "reason"],
)
CONNECTOR_GATEWAY_LOCAL_CALLS = Counter(
    "posthog_connector_gateway_local_calls_total",
    "Calls that RemoteExecutor runs in this process, because the worker cannot serve them",
    labelnames=["action", "reason"],
)


def remote_executor_for(team_id: int, organization_id: str | None = None) -> "RemoteExecutor | None":
    """`RemoteExecutor` when the gateway is configured and `connector-gateway-web` is on for the team, else None.

    None means the caller runs the calls in this process. That covers self-hosted deployments, a deployment
    without the URL or the signing keys, a URL that is not plaintext gRPC, the flag off, and a flag check that
    failed. A configured gateway with the flag on never falls back to this process, so a gateway outage is an error.
    """
    reason = _not_configured_reason()
    if reason is not None:
        CONNECTOR_GATEWAY_EXECUTOR_CHOICE.labels(executor="local", reason=reason).inc()
        return None
    try:
        if organization_id is None:
            organization_id = str(Team.objects.values_list("organization_id", flat=True).get(id=team_id))
        enabled = _flag_enabled(CONNECTOR_GATEWAY_FLAG, team_id, organization_id)
        mutations = enabled and _flag_enabled(CONNECTOR_GATEWAY_MUTATIONS_FLAG, team_id, organization_id)
    except Exception:
        logger.warning("connector_gateway_flag_check_failed", team_id=team_id, exc_info=True)
        CONNECTOR_GATEWAY_EXECUTOR_CHOICE.labels(executor="local", reason="flag_error").inc()
        return None
    if not enabled:
        CONNECTOR_GATEWAY_EXECUTOR_CHOICE.labels(executor="local", reason="flag_off").inc()
        return None
    CONNECTOR_GATEWAY_EXECUTOR_CHOICE.labels(
        executor="remote", reason="mutations_on" if mutations else "mutations_off"
    ).inc()
    return RemoteExecutor(run_mutations_remotely=mutations)


def _not_configured_reason() -> str | None:
    url = settings.CONNECTOR_GATEWAY_URL
    has_keys = CONNECTOR_GATEWAY_PURPOSE.enabled()
    if not url and not has_keys:
        return "unconfigured"
    if bool(url) != has_keys:
        _warn_misconfigured("CONNECTOR_GATEWAY_JWT_SECRETS is empty" if url else "CONNECTOR_GATEWAY_URL is empty")
        return "half_configured"
    if not url.startswith(PLAINTEXT_SCHEME):
        _warn_misconfigured(f"CONNECTOR_GATEWAY_URL must start with {PLAINTEXT_SCHEME}")
        return "unsupported_url"
    return None


@functools.cache
def _warn_misconfigured(problem: str) -> None:
    logger.warning("connector_gateway_misconfigured_running_locally", problem=problem)


def _flag_enabled(flag: str, team_id: int, organization_id: str) -> bool:
    return feature_enabled_or_false(
        flag,
        organization_id,
        groups={"organization": organization_id, "project": str(team_id)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team_id)}},
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


class RemoteExecutor:
    """Runs each call in the connector gateway. Make it with `remote_executor_for`, once for each HTTP request."""

    def __init__(self, *, run_mutations_remotely: bool) -> None:
        self._run_mutations_remotely = run_mutations_remotely
        self._local = LocalExecutor()
        self._teams: dict[int, Team] = {}

    def validate(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        access_method: str | None = None,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        source_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        args = ValidateArgs(
            access_method=access_method,
            schema_name=schema_name,
            source_id=source_id,
            owner_user_id=owner_user_id,
            require_ssl=require_ssl,
        )
        return self._source_call(
            ConnectorAction.SOURCE_VALIDATE,
            source_type,
            config,
            team_id,
            args,
            ValidateResult,
            lambda result: (result.valid, result.message),
            api_version=api_version,
            local=lambda: self._local.validate(
                source_type,
                config,
                team_id,
                access_method=access_method,
                schema_name=schema_name,
                api_version=api_version,
                source_id=source_id,
                owner_user_id=owner_user_id,
                require_ssl=require_ssl,
            ),
        )

    def discover_schemas(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return self._source_call(
            ConnectorAction.SOURCE_DISCOVER_SCHEMAS,
            source_type,
            config,
            team_id,
            DiscoverSchemasArgs(names=None if names is None else list(names), force_refresh=force_refresh),
            DiscoverSchemasResult,
            lambda result: [schema_from_contract(schema) for schema in result.schemas],
            api_version=api_version,
            local=lambda: self._local.discover_schemas(
                source_type, config, team_id, names=names, force_refresh=force_refresh, api_version=api_version
            ),
        )

    def describe_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None:
        return self._source_call(
            ConnectorAction.SOURCE_DESCRIBE_SCHEMA,
            source_type,
            config,
            team_id,
            DescribeSchemaArgs(name=name, schema_metadata=to_json_object(schema_metadata)),
            DescribeSchemaResult,
            lambda result: None if result.source_schema is None else schema_from_contract(result.source_schema),
            local=lambda: self._local.describe_schema(source_type, config, team_id, name, schema_metadata),
        )

    def get_endpoint_permissions(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        endpoints: list[str],
        *,
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return self._source_call(
            ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS,
            source_type,
            config,
            team_id,
            EndpointPermissionsArgs(endpoints=list(endpoints)),
            EndpointPermissionsResult,
            lambda result: dict(result.permissions),
            api_version=api_version,
            local=lambda: self._local.get_endpoint_permissions(
                source_type, config, team_id, endpoints, api_version=api_version
            ),
        )

    def get_connection_metadata(
        self, source_type: SourceKey, config: Config, team_id: int, *, require_ssl: bool = False
    ) -> dict[str, Any] | None:
        return self._source_call(
            ConnectorAction.SOURCE_GET_CONNECTION_METADATA,
            source_type,
            config,
            team_id,
            ConnectionMetadataArgs(require_ssl=require_ssl),
            ConnectionMetadataResult,
            lambda result: None if result.metadata is None else dict(result.metadata),
            local=lambda: self._local.get_connection_metadata(source_type, config, team_id, require_ssl=require_ssl),
        )

    def list_accounts(
        self,
        source_type: SourceKey,
        team_id: int,
        *,
        kind: Literal["oauth", "credential"],
        integration_id: int | None = None,
        search: str | None = None,
        config: Config | None = None,
        api_version: str | None = None,
    ) -> list[IntegrationAccount]:
        action = ConnectorAction.SOURCE_LIST_ACCOUNTS
        if kind == "credential" and config is not None:
            return self._source_call(
                action,
                source_type,
                config,
                team_id,
                ListAccountsArgs(kind=AccountKind.CREDENTIAL),
                ListAccountsResult,
                lambda result: accounts_from_contract(result.accounts),
                api_version=api_version,
                local=lambda: self._local.list_accounts(
                    source_type, team_id, kind=kind, config=config, api_version=api_version
                ),
            )
        if kind != "oauth" or integration_id is None:
            # The in-process call raises the same `ValueError` for a call that misses its arguments.
            return self._local.list_accounts(
                source_type, team_id, kind=kind, integration_id=integration_id, search=search, config=config
            )
        local_reason = _must_run_locally(action, source_type, None)
        if local_reason is not None:
            return self._run_locally(
                action,
                local_reason,
                lambda: self._local.list_accounts(
                    source_type, team_id, kind=kind, integration_id=integration_id, search=search
                ),
            )
        # An OAuth listing reads only the integration, so the request carries that row and no source config.
        team = self._team(team_id)
        resolved = ResolvedConfig(
            source_type=str(source_type),
            job_inputs={},
            integrations=snapshot_integrations(team_id, [integration_id], action=action),
        )
        listed = self._send(
            action,
            build_team_context(team, source_type=source_type),
            resolved,
            ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=integration_id, search=search),
            ListAccountsResult,
        )
        return accounts_from_contract(listed.accounts)

    def preview_resource(
        self,
        source_type: SourceKey,
        config: CustomSourceConfig,
        team_id: int,
        resource_name: str,
        max_rows: int = PreviewResourceArgs.model_fields["max_rows"].default,
        *,
        owner_user_id: Optional[int] = None,
    ) -> PreviewResult:
        return self._source_call(
            ConnectorAction.SOURCE_PREVIEW_RESOURCE,
            source_type,
            config,
            team_id,
            PreviewResourceArgs(resource_name=resource_name, max_rows=max_rows, owner_user_id=owner_user_id),
            PreviewResourceResult,
            preview_from_contract,
            local=lambda: self._local.preview_resource(
                source_type, config, team_id, resource_name, max_rows, owner_user_id=owner_user_id
            ),
        )

    def webhook_get_info(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> ExternalWebhookInfo | None:
        return self._source_call(
            ConnectorAction.WEBHOOK_GET_INFO,
            source_type,
            config,
            team_id,
            WebhookArgs(webhook_url=webhook_url),
            WebhookInfoResult,
            _webhook_info,
            api_version=api_version,
            local=lambda: self._local.webhook_get_info(
                source_type, config, team_id, webhook_url, api_version=api_version
            ),
        )

    def webhook_create(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookCreationResult:
        return self._source_call(
            ConnectorAction.WEBHOOK_CREATE,
            source_type,
            config,
            team_id,
            WebhookArgs(webhook_url=webhook_url),
            WebhookCreateResult,
            _webhook_creation,
            api_version=api_version,
            local=lambda: self._local.webhook_create(
                source_type, config, team_id, webhook_url, api_version=api_version
            ),
        )

    def webhook_sync_events(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        eligible_schema_names: list[str],
        *,
        api_version: str | None = None,
    ) -> WebhookSyncResult:
        return self._source_call(
            ConnectorAction.WEBHOOK_SYNC_EVENTS,
            source_type,
            config,
            team_id,
            WebhookSyncEventsArgs(webhook_url=webhook_url, eligible_schema_names=list(eligible_schema_names)),
            WebhookOutcomeResult,
            lambda result: WebhookSyncResult(success=result.success, error=result.error),
            api_version=api_version,
            local=lambda: self._local.webhook_sync_events(
                source_type, config, team_id, webhook_url, eligible_schema_names, api_version=api_version
            ),
        )

    def webhook_delete(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookDeletionResult:
        return self._source_call(
            ConnectorAction.WEBHOOK_DELETE,
            source_type,
            config,
            team_id,
            WebhookArgs(webhook_url=webhook_url),
            WebhookOutcomeResult,
            lambda result: WebhookDeletionResult(success=result.success, error=result.error),
            api_version=api_version,
            local=lambda: self._local.webhook_delete(
                source_type, config, team_id, webhook_url, api_version=api_version
            ),
        )

    def webhook_inputs_updated(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        inputs: dict[str, Any],
        *,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return self._source_call(
            ConnectorAction.WEBHOOK_INPUTS_UPDATED,
            source_type,
            config,
            team_id,
            WebhookInputsUpdatedArgs(webhook_url=webhook_url, inputs=to_json_object(inputs)),
            WebhookOutcomeResult,
            lambda result: (result.success, result.error),
            api_version=api_version,
            local=lambda: self._local.webhook_inputs_updated(
                source_type, config, team_id, webhook_url, inputs, api_version=api_version
            ),
        )

    def cdc_check_prerequisites(
        self, source_type: SourceKey, target: CDCTarget, args: CdcCheckPrerequisitesArgs
    ) -> list[str]:
        return self._source_call(
            ConnectorAction.CDC_CHECK_PREREQUISITES,
            source_type,
            target.config,
            target.team_id,
            ContractCdcCheckPrerequisitesArgs(
                management_mode=args.management_mode,
                tables=list(args.tables),
                setup=to_json_object(args.setup),
                require_ssl=target.require_ssl,
                source_id=target.source_id,
                default_schema=args.schema,
            ),
            CdcPrerequisitesResult,
            lambda result: list(result.errors),
            local=lambda: self._local.cdc_check_prerequisites(source_type, target, args),
        )

    def cdc_get_status(self, source_type: SourceKey, target: CDCTarget) -> dict[str, Any]:
        return self._source_call(
            ConnectorAction.CDC_GET_STATUS,
            source_type,
            target.config,
            target.team_id,
            _cdc_source_args(target),
            CdcStatusResult,
            lambda result: result.model_dump(),
            local=lambda: self._local.cdc_get_status(source_type, target),
        )

    def cdc_setup_resources(
        self, source_type: SourceKey, target: CDCTarget, args: CdcSetupResourcesArgs
    ) -> tuple[dict[str, Any], str | None]:
        return self._source_call(
            ConnectorAction.CDC_SETUP_RESOURCES,
            source_type,
            target.config,
            target.team_id,
            ContractCdcSetupResourcesArgs(
                source_id=_existing_source_id(target), setup=to_json_object(args.setup), require_ssl=target.require_ssl
            ),
            CdcSourceFieldsResult,
            lambda result: (dict(result.source_fields), result.error),
            local=lambda: self._local.cdc_setup_resources(source_type, target, args),
        )

    def cdc_cleanup_resources(self, source_type: SourceKey, target: CDCTarget) -> None:
        self._source_call(
            ConnectorAction.CDC_CLEANUP_RESOURCES,
            source_type,
            target.config,
            target.team_id,
            _cdc_source_args(target),
            NoResult,
            lambda result: None,
            local=lambda: self._local.cdc_cleanup_resources(source_type, target),
        )

    def cdc_recreate_stream(
        self, source_type: SourceKey, target: CDCTarget, args: CdcRecreateStreamArgs
    ) -> dict[str, Any]:
        return self._source_call(
            ConnectorAction.CDC_RECREATE_STREAM,
            source_type,
            target.config,
            target.team_id,
            ContractCdcRecreateStreamArgs(
                **_cdc_source_args(target).model_dump(),
                default_schema=target.default_schema,
                tables=list(args.tables),
            ),
            CdcSourceFieldsResult,
            lambda result: dict(result.source_fields),
            local=lambda: self._local.cdc_recreate_stream(source_type, target, args),
        )

    def cdc_alter_tables(self, source_type: SourceKey, target: CDCTarget, args: CdcAlterTablesArgs) -> None:
        self._source_call(
            ConnectorAction.CDC_ALTER_TABLES,
            source_type,
            target.config,
            target.team_id,
            ContractCdcAlterTablesArgs(
                **_cdc_source_args(target).model_dump(),
                default_schema=target.default_schema,
                table_schema=args.schema,
                table=args.table,
                add=args.add,
                active_cdc_tables=list(args.active_cdc_tables),
            ),
            NoResult,
            lambda result: None,
            local=lambda: self._local.cdc_alter_tables(source_type, target, args),
        )

    def destination_check_connection(
        self, destination_type: str, config: Mapping[str, Any], team_id: int
    ) -> str | None:
        return self._destination_call(
            ConnectorAction.DESTINATION_CHECK_CONNECTION,
            ResolvedConfig(source_type=destination_type, job_inputs=to_json_object(config)),
            team_id,
            NoArgs(),
            DestinationCheckResult,
            lambda result: None if result.failure is None else result.failure.value,
            local=lambda: self._local.destination_check_connection(destination_type, config, team_id),
        )

    def destination_run_test_step(
        self, destination_type: str, resolved_config: Mapping[str, object], team_id: int, *, step: int
    ) -> DestinationTestStep:
        return self._destination_call(
            ConnectorAction.DESTINATION_RUN_TEST_STEP,
            ResolvedConfig(source_type=destination_type, job_inputs={}),
            team_id,
            DestinationTestStepArgs(
                destination_type=destination_type, config=to_json_object(resolved_config), step=step
            ),
            DestinationTestStepResult,
            _destination_test_step,
            local=lambda: self._local.destination_run_test_step(destination_type, resolved_config, team_id, step=step),
        )

    def _source_call[R: ActionResult, T](
        self,
        action: ConnectorAction,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        args: ActionArgs,
        result_model: type[R],
        decode: Callable[[R], T],
        *,
        local: Callable[[], T],
        api_version: str | None = None,
    ) -> T:
        if not ACTIONS[action].idempotent and not self._run_mutations_remotely:
            return self._run_locally(action, "mutations_off", local)
        local_reason = _must_run_locally(action, source_type, config)
        if local_reason is not None:
            return self._run_locally(action, local_reason, local)
        job_inputs = SourceRegistry.get_source(source_type).serialize_config(config)
        team = self._team(team_id)
        resolved = resolve_config(team, source_type, job_inputs, action=action, api_version=api_version)
        return decode(
            self._send(action, build_team_context(team, source_type=source_type), resolved, args, result_model)
        )

    def _destination_call[R: ActionResult, T](
        self,
        action: ConnectorAction,
        config: ResolvedConfig,
        team_id: int,
        args: ActionArgs,
        result_model: type[R],
        decode: Callable[[R], T],
        *,
        local: Callable[[], T],
    ) -> T:
        if not ACTIONS[action].idempotent and not self._run_mutations_remotely:
            return self._run_locally(action, "mutations_off", local)
        return decode(self._send(action, build_team_context(self._team(team_id)), config, args, result_model))

    def _run_locally[T](self, action: ConnectorAction, reason: str, local: Callable[[], T]) -> T:
        CONNECTOR_GATEWAY_LOCAL_CALLS.labels(action=str(action), reason=reason).inc()
        return local()

    def _send[R: ActionResult](
        self,
        action: ConnectorAction,
        team: TeamContext,
        config: ResolvedConfig,
        args: ActionArgs,
        result_model: type[R],
    ) -> R:
        request = _request(action, team, config, args)
        response = get_client().call(request)
        if isinstance(response.error, TokenRefreshError):
            config = refresh_integrations(
                team.team_id, config, integration_ids=_refreshable_ids([response.error.integration_id])
            )
            request = _request(action, team, config, args)
            response = get_client().call(request)
        if response.error is not None:
            raise exception_for(response.error, request_id=request.request_id)
        if not isinstance(response.result, result_model):
            raise ConnectorGatewayError(
                f"The connector gateway answered {action} with another result", request_id=request.request_id
            )
        return response.result

    def _team(self, team_id: int) -> Team:
        if team_id not in self._teams:
            self._teams[team_id] = Team.objects.only("id", "organization_id").get(id=team_id)
        return self._teams[team_id]


def _request(action: ConnectorAction, team: TeamContext, config: ResolvedConfig, args: ActionArgs) -> Any:
    # Each attempt gets its own id, because the router and the worker treat an id as one call.
    try:
        return build_request(action=action, args=args, request_id=uuid.uuid4().hex, team=team, config=config)
    except ContractError as error:
        raise ConnectorGatewayError(f"The request for {action} is not valid: {error}") from error


def _webhook_info(result: WebhookInfoResult) -> ExternalWebhookInfo | None:
    return None if result.info is None else ExternalWebhookInfo(**result.info.model_dump())


def _webhook_creation(result: WebhookCreateResult) -> WebhookCreationResult:
    return WebhookCreationResult(
        success=result.success,
        error=result.error,
        extra_inputs=dict(result.extra_inputs),
        pending_inputs=list(result.pending_inputs),
    )


def _destination_test_step(result: DestinationTestStepResult) -> DestinationTestStep:
    outcome = result.result
    return DestinationTestStep(
        name=result.name,
        description=result.description,
        result=None
        if outcome is None
        else BatchExportTestStepResult(status=outcome.status.value, message=outcome.message),
    )


def _cdc_source_args(target: CDCTarget) -> CdcSourceArgs:
    return CdcSourceArgs(
        source_id=_existing_source_id(target),
        cdc_settings=to_json_object(target.cdc_settings),
        require_ssl=target.require_ssl,
    )


def _existing_source_id(target: CDCTarget) -> str:
    if target.source_id is None:
        raise ValueError("This CDC operation needs a source that exists")
    return target.source_id


def _must_run_locally(action: ConnectorAction, source_type: SourceKey, config: Config | None) -> str | None:
    """Why this call must run in this process even with the gateway on, or None when the gateway can run it.

    The worker has no database, no AWS role and no GitHub app, so it cannot serve these calls safely yet.
    """
    if action == ConnectorAction.SOURCE_LIST_ACCOUNTS and source_type == ExternalDataSourceType.GITHUB:
        # The repository picker reads repositories that Django caches, through the GitHub app.
        return "github_accounts"
    if action == ConnectorAction.SOURCE_VALIDATE and source_type == ExternalDataSourceType.PARDOT:
        # The Pardot credential check refreshes its token in another way than the worker's snapshot refresh.
        return "pardot_validate"
    aws_auth = getattr(config, "aws_auth", None)
    if aws_auth is not None and getattr(aws_auth, "selection", None) == "role":
        # Assuming the customer's role needs Django's own AWS credentials.
        return "aws_role"
    if source_type == ExternalDataSourceType.CUSTOM and any(
        getattr(config, name, None) for name in _CUSTOM_OAUTH2_INPUTS
    ):
        # The Custom source adopts inline OAuth2 secrets and rotates them in a database row.
        return "custom_oauth2"
    return None


def _refreshable_ids(ids: Collection[int | str]) -> list[int] | None:
    # A str id names a Custom source OAuth2 row, which `refresh_integrations` does not hold. Those sources run in
    # this process, so None (every OAuth row of the call) is only a fallback.
    integer_ids = [item for item in ids if isinstance(item, int)]
    return integer_ids or None


def exception_for(
    error: TransportError | SourceError | TokenRefreshError, *, request_id: str | None = None
) -> Exception:
    """The exception that the in-process call would raise for this error, as far as this process can rebuild it.

    A `SourceError` comes back as the source's own exception type with the same text, so a view's `except`
    clauses and its text classifiers (`_classify_refresh_schemas_error`, `get_non_retryable_errors()`) see what
    they see in process. A failure of the gateway itself is a `ConnectorGatewayUnavailableError`.
    """
    if isinstance(error, TransportError):
        return _transport_exception(error, request_id)
    if isinstance(error, TokenRefreshError):
        return ConnectorGatewayError(
            f"Integration {error.integration_id} still needs an access token refresh", request_id=request_id
        )
    return _source_exception(error, request_id)


def _transport_exception(error: TransportError, request_id: str | None) -> ConnectorGatewayError:
    logger.warning(
        "connector_gateway_transport_error",
        kind=str(error.kind),
        request_id=request_id,
        message=error.message,
        detail=error.detail[:500],
    )
    if error.kind == TransportErrorKind.TIMEOUT:
        return ConnectorGatewayUnavailableError(CONNECTOR_GATEWAY_TIMEOUT_MESSAGE, request_id=request_id)
    if error.kind in _UNFINISHED_KINDS:
        return ConnectorGatewayUnavailableError(CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE, request_id=request_id)
    # A bad request or an internal error is a defect of Django or of the gateway, not of the customer's system.
    return ConnectorGatewayError(error.message, request_id=request_id)


def _source_exception(error: SourceError, request_id: str | None) -> Exception:
    name = (error.exception_type or "").rpartition(".")[2]
    prefix = f"{name}: "
    message = error.detail[len(prefix) :] if name and error.detail.startswith(prefix) else error.detail
    message = message or error.user_message
    rebuilt = _rebuild(error.exception_type, message) if error.exception_type else None
    if rebuilt is None and error.code in _EXCEPTION_OF_CODE:
        rebuilt = _construct(_EXCEPTION_OF_CODE[error.code], message)
    if rebuilt is not None:
        rebuilt.__cause__ = ConnectorGatewayError(f"{error.code} in the connector gateway", request_id=request_id)
        return rebuilt
    return _stand_in_class(name)(message, request_id=request_id)


def _rebuild(exception_type: str, message: str) -> Exception | None:
    """An instance of the named exception class with `message`, or None when that is not safe or not possible.

    Only a class that this process has already imported is used, so a response can never make this process import
    a module.
    """
    module_name, _, qualname = exception_type.rpartition(".")
    # The worker names an exception that no rule classifies by its bare class name.
    module = sys.modules.get(module_name or "builtins")
    if module is None or not qualname:
        return None
    found: Any = module
    for part in qualname.split("."):
        found = getattr(found, part, None)
    if not isinstance(found, type) or not issubclass(found, Exception):
        return None
    if found is UnicodeEncodeError:
        # Its constructor takes five values and the text holds only some of them. The credential check reads only
        # the type (`_credentials_validation_failed`), so the instance keeps the original text as its reason.
        return UnicodeEncodeError("utf-8", message, 0, len(message), message)
    return _construct(cast(type[Exception], found), message)


def _construct(exception_class: type[Exception], message: str) -> Exception | None:
    # A class whose one-argument instance shows other text would give the classifiers wrong text.
    try:
        instance = exception_class(message)
    except Exception:
        return None
    return instance if str(instance) == message else None


@functools.cache
def _stand_in_class(name: str) -> type[ConnectorGatewayError]:
    """A `ConnectorGatewayError` subclass with the class name of the remote exception.

    The text classifiers read `type(error).__name__`, for example "ConnectTimeout" matches "timeout", so the stand-in
    keeps the name. The set of names is bounded by the exception classes of the sources.
    """
    if not name.isidentifier():
        return ConnectorGatewayError
    return type(name, (ConnectorGatewayError,), {"__module__": __name__, "__qualname__": name})
