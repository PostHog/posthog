"""`RemoteExecutor` runs each `ConnectorExecutor` call in the connector gateway, and `remote_executor_for` picks it.

Django resolves the config and refreshes OAuth tokens (`resolve.py`), the client mints a scoped token for
each call (`client.py`), and the router sends the call to a worker. A failed call raises the same exception
type and text as the in-process call, so the views give the same status and message on both paths.

Two kinds of call stay in this process even when the flag is on, because the worker cannot serve them:

- A config whose `aws_auth` uses an IAM role. `common/aws_auth.py` calls AWS STS inside the source call, and
  the worker has no AWS role.
- A credential check or a preview of a Custom source with OAuth2 credentials. It stores rotated secrets in the
  database, which the worker lacks.
"""

import re
import sys
import uuid
import functools
from collections.abc import Callable, Collection, Mapping
from typing import Any, Optional

from django.conf import settings

import structlog
from prometheus_client import Counter

from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.batch_exports.backend.facade.contracts import DestinationTestStep
from products.warehouse_sources.backend.connector_gateway.client import TLS_SCHEME, get_client
from products.warehouse_sources.backend.connector_gateway.codecs import (
    decode_accounts,
    decode_connection_metadata,
    decode_credential_check,
    decode_endpoint_permissions,
    decode_optional_schema,
    decode_preview_result,
    decode_schemas,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionRequest,
    ConnectorAction,
    ContractError,
    GatewayError,
    GatewayErrorKind,
    JsonValue,
    ResolvedConfig,
    TeamContext,
)
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor
from products.warehouse_sources.backend.connector_gateway.minting import CONNECTOR_GATEWAY_PURPOSE
from products.warehouse_sources.backend.connector_gateway.resolve import (
    build_team_context,
    refresh_integrations,
    resolve_config,
    snapshot_integrations,
)
from products.warehouse_sources.backend.connector_gateway.source_args import (
    PREVIEW_DEFAULT_ROWS,
    DescribePinnedSchemaArgs,
    GetConnectionMetadataArgs,
    GetEndpointPermissionsArgs,
    GetSchemasArgs,
    ListCredentialAccountsArgs,
    ListOAuthAccountsArgs,
    PreviewResourceArgs,
    ValidateCredentialsArgs,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import _CUSTOM_OAUTH2_FIELDS
from products.warehouse_sources.backend.connector_gateway.webhook_cdc_destination_codecs import (
    decode_cdc_fields,
    decode_cdc_prerequisites,
    decode_cdc_setup,
    decode_destination_check,
    decode_destination_test_step,
    decode_nothing,
    decode_webhook_creation,
    decode_webhook_deletion,
    decode_webhook_info,
    decode_webhook_inputs_updated,
    decode_webhook_sync,
)
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTOR_GATEWAY_TIMEOUT_MESSAGE,
    CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE,
    ConnectorGatewayError,
    ConnectorGatewayUnavailableError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.custom import CustomSourceConfig
from products.warehouse_sources.backend.types import ExternalDataSourceType, SourceKey

logger = structlog.get_logger(__name__)

CONNECTOR_GATEWAY_FLAG = "connector-gateway-web"
# The actions that are not idempotent (`ACTIONS[action].idempotent` is False) need this flag as well.
CONNECTOR_GATEWAY_MUTATIONS_FLAG = "connector-gateway-web-mutations"

# A worker that runs out of time, crashes, hits a limit, is full or shuts down did not finish the call.
_UNFINISHED_KINDS = frozenset(
    {
        GatewayErrorKind.CHILD_CRASHED,
        GatewayErrorKind.RESOURCE_LIMIT,
        GatewayErrorKind.BUSY,
        GatewayErrorKind.DRAINING,
        GatewayErrorKind.UNAUTHENTICATED,
    }
)
# `TokenRefreshRequired` names the integration in its message.
_REFRESH_INTEGRATION_ID = re.compile(r"^Integration (\d+) needs an access token refresh")
_UNICODE_ENCODE_ERROR = re.compile(r"^'([^']+)' codec can't encode")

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
    without the URL or the signing keys, the flag off, and a flag check that failed. A configured gateway with
    the flag on never falls back to this process, so a gateway outage is an error.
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
    has_url = bool(settings.CONNECTOR_GATEWAY_URL)
    has_keys = CONNECTOR_GATEWAY_PURPOSE.enabled()
    if not has_url and not has_keys:
        return "unconfigured"
    if has_url != has_keys:
        _warn_half_configured("CONNECTOR_GATEWAY_JWT_SECRETS" if has_url else "CONNECTOR_GATEWAY_URL")
        return "half_configured"
    # The URL scheme picks TLS. A CA file with a plaintext URL asks for TLS that the URL does not give, so the calls
    # stay in process instead of going out in plaintext.
    if settings.CONNECTOR_GATEWAY_TLS_CA_FILE and not settings.CONNECTOR_GATEWAY_URL.startswith(TLS_SCHEME):
        _warn_half_configured(f"a {TLS_SCHEME} CONNECTOR_GATEWAY_URL for CONNECTOR_GATEWAY_TLS_CA_FILE")
        return "half_configured"
    return None


@functools.cache
def _warn_half_configured(missing: str) -> None:
    logger.warning(
        "connector_gateway_half_configured_running_locally",
        missing=missing,
        detail="Set both CONNECTOR_GATEWAY_URL and CONNECTOR_GATEWAY_JWT_SECRETS, or neither.",
    )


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

    def validate_credentials(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        source_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
    ) -> tuple[bool, str | None]:
        return self._source_call(
            ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
            source_type,
            config,
            team_id,
            ValidateCredentialsArgs(
                schema_name=schema_name, api_version=api_version, source_id=source_id, owner_user_id=owner_user_id
            ).as_args(),
            decode_credential_check,
            api_version=api_version,
            local=lambda: self._local.validate_credentials(
                source_type,
                config,
                team_id,
                schema_name=schema_name,
                api_version=api_version,
                source_id=source_id,
                owner_user_id=owner_user_id,
            ),
        )

    def validate_credentials_for_access_method(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        access_method: str,
        *,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        return self._source_call(
            ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
            source_type,
            config,
            team_id,
            ValidateCredentialsArgs(
                schema_name=schema_name,
                api_version=api_version,
                access_method=str(access_method),
                require_ssl=require_ssl,
            ).as_args(),
            decode_credential_check,
            api_version=api_version,
            local=lambda: self._local.validate_credentials_for_access_method(
                source_type,
                config,
                team_id,
                access_method,
                schema_name=schema_name,
                api_version=api_version,
                require_ssl=require_ssl,
            ),
        )

    def get_schemas(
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
            ConnectorAction.SOURCE_GET_SCHEMAS,
            source_type,
            config,
            team_id,
            GetSchemasArgs(
                names=None if names is None else list(names), force_refresh=force_refresh, api_version=api_version
            ).as_args(),
            decode_schemas,
            api_version=api_version,
            local=lambda: self._local.get_schemas(
                source_type, config, team_id, names=names, force_refresh=force_refresh, api_version=api_version
            ),
        )

    def describe_pinned_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None:
        return self._source_call(
            ConnectorAction.SOURCE_DESCRIBE_PINNED_SCHEMA,
            source_type,
            config,
            team_id,
            DescribePinnedSchemaArgs(name=name, schema_metadata=dict(schema_metadata)).as_args(),
            decode_optional_schema,
            local=lambda: self._local.describe_pinned_schema(source_type, config, team_id, name, schema_metadata),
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
            GetEndpointPermissionsArgs(endpoints=list(endpoints), api_version=api_version).as_args(),
            decode_endpoint_permissions,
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
            GetConnectionMetadataArgs(require_ssl=require_ssl).as_args(),
            decode_connection_metadata,
            local=lambda: self._local.get_connection_metadata(source_type, config, team_id, require_ssl=require_ssl),
        )

    def list_oauth_accounts(
        self, source_type: SourceKey, integration_id: int, team_id: int, *, search: str | None = None
    ) -> list[IntegrationAccount]:
        action = ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS
        team = self._team(team_id)
        # The method reads only the integration, so the request carries that row and no source config.
        config = ResolvedConfig(
            source_type=str(source_type),
            job_inputs={},
            integrations=snapshot_integrations(team_id, [integration_id], action=action),
            api_version=None,
        )
        return self._send(
            action,
            build_team_context(team, source_type=source_type),
            config,
            ListOAuthAccountsArgs(integration_id=integration_id, search=search).as_args(),
            decode_accounts,
        )

    def list_credential_accounts(
        self, source_type: SourceKey, config: Config, team_id: int, *, api_version: str | None = None
    ) -> list[IntegrationAccount]:
        return self._source_call(
            ConnectorAction.SOURCE_LIST_CREDENTIAL_ACCOUNTS,
            source_type,
            config,
            team_id,
            ListCredentialAccountsArgs(api_version=api_version).as_args(),
            decode_accounts,
            api_version=api_version,
            local=lambda: self._local.list_credential_accounts(source_type, config, team_id, api_version=api_version),
        )

    def preview_resource(
        self,
        source_type: SourceKey,
        config: CustomSourceConfig,
        team_id: int,
        resource_name: str,
        max_rows: int = PREVIEW_DEFAULT_ROWS,
        *,
        owner_user_id: Optional[int] = None,
    ) -> PreviewResult:
        return self._source_call(
            ConnectorAction.SOURCE_PREVIEW_RESOURCE,
            source_type,
            config,
            team_id,
            PreviewResourceArgs(resource_name=resource_name, max_rows=max_rows, owner_user_id=owner_user_id).as_args(),
            decode_preview_result,
            local=lambda: self._local.preview_resource(
                source_type, config, team_id, resource_name, max_rows, owner_user_id=owner_user_id
            ),
        )

    def get_webhook_info(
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
            {"webhook_url": webhook_url, "api_version": api_version},
            decode_webhook_info,
            api_version=api_version,
            local=lambda: self._local.get_webhook_info(
                source_type, config, team_id, webhook_url, api_version=api_version
            ),
        )

    def create_webhook(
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
            {"webhook_url": webhook_url, "api_version": api_version},
            decode_webhook_creation,
            api_version=api_version,
            local=lambda: self._local.create_webhook(
                source_type, config, team_id, webhook_url, api_version=api_version
            ),
        )

    def sync_webhook_events(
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
            {
                "webhook_url": webhook_url,
                "eligible_schema_names": list(eligible_schema_names),
                "api_version": api_version,
            },
            decode_webhook_sync,
            api_version=api_version,
            local=lambda: self._local.sync_webhook_events(
                source_type, config, team_id, webhook_url, eligible_schema_names, api_version=api_version
            ),
        )

    def delete_webhook(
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
            {"webhook_url": webhook_url, "api_version": api_version},
            decode_webhook_deletion,
            api_version=api_version,
            local=lambda: self._local.delete_webhook(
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
            {"webhook_url": webhook_url, "inputs": dict(inputs), "api_version": api_version},
            decode_webhook_inputs_updated,
            api_version=api_version,
            local=lambda: self._local.webhook_inputs_updated(
                source_type, config, team_id, webhook_url, inputs, api_version=api_version
            ),
        )

    def cdc_check_prerequisites(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        management_mode: str,
        tables: list[str],
        setup: Mapping[str, Any],
        require_ssl: bool = True,
        source_id: str | None = None,
        schema: str = "public",
    ) -> list[str]:
        return self._source_call(
            ConnectorAction.CDC_CHECK_PREREQUISITES,
            source_type,
            config,
            team_id,
            {
                "management_mode": str(management_mode),
                "tables": list(tables),
                "setup": dict(setup),
                "require_ssl": require_ssl,
                "source_id": source_id,
                "schema": schema,
            },
            decode_cdc_prerequisites,
            local=lambda: self._local.cdc_check_prerequisites(
                source_type,
                config,
                team_id,
                management_mode=management_mode,
                tables=tables,
                setup=setup,
                require_ssl=require_ssl,
                source_id=source_id,
                schema=schema,
            ),
        )

    def cdc_get_status(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        source_id: str,
        cdc_settings: Mapping[str, Any],
        require_ssl: bool,
    ) -> dict[str, Any]:
        return self._source_call(
            ConnectorAction.CDC_GET_STATUS,
            source_type,
            config,
            team_id,
            {"source_id": source_id, "cdc_settings": dict(cdc_settings), "require_ssl": require_ssl},
            decode_cdc_fields,
            local=lambda: self._local.cdc_get_status(
                source_type, config, team_id, source_id=source_id, cdc_settings=cdc_settings, require_ssl=require_ssl
            ),
        )

    def cdc_setup_resources(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        source_id: str,
        setup: Mapping[str, Any],
        require_ssl: bool,
    ) -> tuple[dict[str, Any], str | None]:
        return self._source_call(
            ConnectorAction.CDC_SETUP_RESOURCES,
            source_type,
            config,
            team_id,
            {"source_id": source_id, "setup": dict(setup), "require_ssl": require_ssl},
            decode_cdc_setup,
            local=lambda: self._local.cdc_setup_resources(
                source_type, config, team_id, source_id=source_id, setup=setup, require_ssl=require_ssl
            ),
        )

    def cdc_cleanup_resources(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        source_id: str,
        cdc_settings: Mapping[str, Any],
        require_ssl: bool,
    ) -> None:
        self._source_call(
            ConnectorAction.CDC_CLEANUP_RESOURCES,
            source_type,
            config,
            team_id,
            {"source_id": source_id, "cdc_settings": dict(cdc_settings), "require_ssl": require_ssl},
            decode_nothing,
            local=lambda: self._local.cdc_cleanup_resources(
                source_type, config, team_id, source_id=source_id, cdc_settings=cdc_settings, require_ssl=require_ssl
            ),
        )

    def cdc_recreate_stream(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        source_id: str,
        cdc_settings: Mapping[str, Any],
        default_schema: str,
        tables: list[str],
        require_ssl: bool,
    ) -> dict[str, Any]:
        return self._source_call(
            ConnectorAction.CDC_RECREATE_STREAM,
            source_type,
            config,
            team_id,
            {
                "source_id": source_id,
                "cdc_settings": dict(cdc_settings),
                "default_schema": default_schema,
                "tables": list(tables),
                "require_ssl": require_ssl,
            },
            decode_cdc_fields,
            local=lambda: self._local.cdc_recreate_stream(
                source_type,
                config,
                team_id,
                source_id=source_id,
                cdc_settings=cdc_settings,
                default_schema=default_schema,
                tables=tables,
                require_ssl=require_ssl,
            ),
        )

    def cdc_alter_tables(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        source_id: str,
        cdc_settings: Mapping[str, Any],
        default_schema: str,
        require_ssl: bool,
        schema: str,
        table: str,
        add: bool,
        active_cdc_tables: list[str],
    ) -> None:
        self._source_call(
            ConnectorAction.CDC_ALTER_TABLES,
            source_type,
            config,
            team_id,
            {
                "source_id": source_id,
                "cdc_settings": dict(cdc_settings),
                "default_schema": default_schema,
                "require_ssl": require_ssl,
                "schema": schema,
                "table": table,
                "add": add,
                "active_cdc_tables": list(active_cdc_tables),
            },
            decode_nothing,
            local=lambda: self._local.cdc_alter_tables(
                source_type,
                config,
                team_id,
                source_id=source_id,
                cdc_settings=cdc_settings,
                default_schema=default_schema,
                require_ssl=require_ssl,
                schema=schema,
                table=table,
                add=add,
                active_cdc_tables=active_cdc_tables,
            ),
        )

    def destination_check_postgres(self, config: Mapping[str, Any], team_id: int) -> str | None:
        return self._destination_call(
            ConnectorAction.DESTINATION_CHECK_POSTGRES, "postgres", config, team_id, {}, decode_destination_check
        )

    def destination_check_motherduck(self, config: Mapping[str, Any], team_id: int) -> str | None:
        return self._destination_call(
            ConnectorAction.DESTINATION_CHECK_MOTHERDUCK, "motherduck", config, team_id, {}, decode_destination_check
        )

    def destination_run_test_step(
        self,
        destination_type: str,
        config: Mapping[str, object],
        team_id: int,
        *,
        integration_id: int | None,
        step: int,
    ) -> DestinationTestStep:
        return self._destination_call(
            ConnectorAction.DESTINATION_RUN_TEST_STEP,
            destination_type,
            config,
            team_id,
            {"destination_type": destination_type, "integration_id": integration_id, "step": step},
            decode_destination_test_step,
            integration_ids=[] if integration_id is None else [integration_id],
        )

    def _source_call[T](
        self,
        action: ConnectorAction,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        args: dict[str, Any],
        decode: Callable[[JsonValue], T],
        *,
        local: Callable[[], T],
        api_version: str | None = None,
    ) -> T:
        if not ACTIONS[action].idempotent and not self._run_mutations_remotely:
            return self._run_locally(action, "mutations_off", local)
        job_inputs: dict[str, Any] = {}
        local_reason = _aws_role_reason(config)
        if local_reason is None:
            job_inputs = SourceRegistry.get_source(source_type).serialize_config(config)
            local_reason = _custom_oauth2_reason(action, source_type, job_inputs)
        if local_reason is not None:
            return self._run_locally(action, local_reason, local)
        team = self._team(team_id)
        resolved = resolve_config(team, source_type, job_inputs, action=action, api_version=api_version)
        return self._send(action, build_team_context(team, source_type=source_type), resolved, args, decode)

    def _destination_call[T](
        self,
        action: ConnectorAction,
        destination_type: str,
        config: Mapping[str, Any],
        team_id: int,
        args: dict[str, Any],
        decode: Callable[[JsonValue], T],
        *,
        integration_ids: Collection[int] = (),
    ) -> T:
        # The destination config travels where a source config does, so it gets the same protection.
        resolved = ResolvedConfig(
            source_type=f"destination:{destination_type}",
            job_inputs=dict(config),
            integrations=snapshot_integrations(team_id, integration_ids, action=action) if integration_ids else [],
            api_version=None,
        )
        return self._send(action, build_team_context(self._team(team_id)), resolved, args, decode)

    def _run_locally[T](self, action: ConnectorAction, reason: str, local: Callable[[], T]) -> T:
        CONNECTOR_GATEWAY_LOCAL_CALLS.labels(action=str(action), reason=reason).inc()
        return local()

    def _send[T](
        self,
        action: ConnectorAction,
        team: TeamContext,
        config: ResolvedConfig,
        args: dict[str, Any],
        decode: Callable[[JsonValue], T],
    ) -> T:
        request = _request(action, team, config, args)
        response = get_client().call(request)
        if response.error is not None and response.error.kind == GatewayErrorKind.TOKEN_REFRESH_REQUIRED:
            config = refresh_integrations(
                team.team_id, config, integration_ids=_refresh_integration_ids(response.error.message)
            )
            request = _request(action, team, config, args)
            response = get_client().call(request)
        if response.error is not None:
            raise exception_for(response.error, request_id=request.request_id)
        try:
            return decode(response.result)
        except ContractError as error:
            raise ConnectorGatewayError(
                f"The connector gateway sent a malformed result for {action}: {error}", request_id=request.request_id
            ) from error

    def _team(self, team_id: int) -> Team:
        if team_id not in self._teams:
            self._teams[team_id] = Team.objects.only("id", "organization_id").get(id=team_id)
        return self._teams[team_id]


def _request(action: ConnectorAction, team: TeamContext, config: ResolvedConfig, args: dict[str, Any]) -> ActionRequest:
    # Each attempt gets its own id, because the router and the worker treat an id as one call.
    return ActionRequest(
        request_id=uuid.uuid4().hex,
        action=action,
        team=team,
        config=config,
        args=args,
        deadline_seconds=ACTIONS[action].timeout_seconds,
    )


def _aws_role_reason(config: Config) -> str | None:
    aws_auth = getattr(config, "aws_auth", None)
    if aws_auth is not None and getattr(aws_auth, "selection", None) == "role":
        return "aws_role"
    return None


# The worker refuses these calls for a Custom source with OAuth2 secrets, because they adopt or rotate the secrets
# in a database row (`guard_custom_oauth2` in `source_actions.py`).
_CUSTOM_OAUTH2_DATABASE_ACTIONS = frozenset(
    {ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, ConnectorAction.SOURCE_PREVIEW_RESOURCE}
)


def _custom_oauth2_reason(action: ConnectorAction, source_type: SourceKey, job_inputs: Mapping[str, Any]) -> str | None:
    if (
        action in _CUSTOM_OAUTH2_DATABASE_ACTIONS
        and source_type == ExternalDataSourceType.CUSTOM
        and any(job_inputs.get(name) for name in _CUSTOM_OAUTH2_FIELDS)
    ):
        return "custom_oauth2"
    return None


def _refresh_integration_ids(message: str) -> list[int] | None:
    match = _REFRESH_INTEGRATION_ID.match(message)
    return None if match is None else [int(match.group(1))]


def exception_for(error: GatewayError, *, request_id: str | None = None) -> Exception:
    """The exception that the in-process call would raise for this error, as far as this process can rebuild it.

    A source failure comes back as the source's own exception type with the same text, so a view's
    `except` clauses and its text classifiers (`_classify_refresh_schemas_error`, `get_non_retryable_errors()`)
    see what they see in process. A failure of the gateway itself is a `ConnectorGatewayUnavailableError`.
    """
    if error.kind == GatewayErrorKind.TIMEOUT:
        return ConnectorGatewayUnavailableError(
            CONNECTOR_GATEWAY_TIMEOUT_MESSAGE, gateway_error=error, request_id=request_id
        )
    if error.kind in _UNFINISHED_KINDS:
        logger.warning(
            "connector_gateway_call_not_finished", kind=str(error.kind), request_id=request_id, detail=error.message
        )
        return ConnectorGatewayUnavailableError(
            CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE, gateway_error=error, request_id=request_id
        )
    # An internal error is a gap or a defect of the gateway, such as a source that reads the database there.
    # The in-process call would not fail that way, so the source's exception type is not rebuilt.
    if error.kind != GatewayErrorKind.INTERNAL and error.exception_type is not None:
        rebuilt = _rebuild(error.exception_type, error.message)
        if rebuilt is not None:
            rebuilt.__cause__ = ConnectorGatewayError(
                f"{error.kind} in the connector gateway", gateway_error=error, request_id=request_id
            )
            return rebuilt
        return _stand_in_class(error.exception_type)(error.message, gateway_error=error, request_id=request_id)
    return ConnectorGatewayError(error.message, gateway_error=error, request_id=request_id)


def _rebuild(exception_type: str, message: str) -> Exception | None:
    """An instance of the named exception class with `message`, or None when that is not safe or not possible.

    Only a class that this process has already imported is used, so a response can never make this process
    import a module. The class must be an `Exception` whose one-argument instance has `message` as its text,
    so a class with a different constructor or text format is not rebuilt with wrong text.
    """
    module_name, _, qualname = exception_type.rpartition(".")
    module = sys.modules.get(module_name)
    if module is None or not qualname:
        return None
    found: Any = module
    for part in qualname.split("."):
        found = getattr(found, part, None)
    if not isinstance(found, type) or not issubclass(found, Exception):
        return None
    if found is UnicodeEncodeError:
        return _rebuild_unicode_encode_error(message)
    try:
        instance = found(message)
    except Exception:
        return None
    if str(instance) != message:
        return None
    return instance


def _rebuild_unicode_encode_error(message: str) -> UnicodeEncodeError:
    # Its constructor takes five values and the message holds only some of them. The credential check reads
    # only the type (`_credentials_validation_failed`), so the text keeps the encoding and the original message.
    match = _UNICODE_ENCODE_ERROR.match(message)
    return UnicodeEncodeError(match.group(1) if match else "utf-8", message, 0, len(message), message)


@functools.cache
def _stand_in_class(exception_type: str) -> type[ConnectorGatewayError]:
    """A `ConnectorGatewayError` subclass with the class name of the remote exception.

    The text classifiers read `type(error).__name__`, for example "ConnectTimeout" matches "timeout", so the
    stand-in keeps the name. The set of names is bounded by the exception classes of the sources.
    """
    name = exception_type.rpartition(".")[2]
    if not name.isidentifier():
        return ConnectorGatewayError
    return type(name, (ConnectorGatewayError,), {"__module__": __name__, "__qualname__": name})
