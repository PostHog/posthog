from collections.abc import Mapping
from typing import Any, Literal, Optional, Protocol, cast, runtime_checkable

from products.batch_exports.backend.facade import api as batch_exports_api
from products.batch_exports.backend.facade.contracts import DestinationTestStep
from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.connector_gateway.cdc_args import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import (
    CDCUnsupportedSourceTypeError,
    get_cdc_adapter_for_type,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import ManagementMode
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
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    PREVIEW_DEFAULT_ROWS,
    PreviewResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.custom import CustomSourceConfig
from products.warehouse_sources.backend.types import SourceKey


class ConnectorExecutor(Protocol):
    """The calls that open a connection to the customer's system.

    Each source method takes the source type and the parsed config instead of a source instance,
    and each `destination_*` method takes the resolved destination config, so that an
    implementation can run the call in a different process.
    """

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
        """Check the credentials.

        With `access_method` set, the source checks the credentials for that access method, and only
        `schema_name`, `api_version` and `require_ssl` apply. Without it, only `schema_name`,
        `api_version`, `source_id` and `owner_user_id` apply.
        """
        ...

    def discover_schemas(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]: ...

    def describe_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None: ...

    def get_endpoint_permissions(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        endpoints: list[str],
        *,
        api_version: str | None = None,
    ) -> dict[str, str | None]: ...

    def get_connection_metadata(
        self, source_type: SourceKey, config: Config, team_id: int, *, require_ssl: bool = False
    ) -> dict[str, Any] | None:
        """`None` when the source has no connection metadata call."""
        ...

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
        """`kind="oauth"` needs `integration_id` (and takes `search`); `kind="credential"` needs `config` (and takes `api_version`)."""
        ...

    def preview_resource(
        self,
        source_type: SourceKey,
        config: CustomSourceConfig,
        team_id: int,
        resource_name: str,
        max_rows: int = PREVIEW_DEFAULT_ROWS,
        *,
        owner_user_id: Optional[int] = None,
    ) -> PreviewResult: ...

    def webhook_get_info(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> ExternalWebhookInfo | None: ...

    def webhook_create(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookCreationResult: ...

    def webhook_sync_events(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        eligible_schema_names: list[str],
        *,
        api_version: str | None = None,
    ) -> WebhookSyncResult: ...

    def webhook_delete(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookDeletionResult: ...

    def webhook_inputs_updated(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        inputs: dict[str, Any],
        *,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]: ...
    def cdc_check_prerequisites(
        self, source_type: SourceKey, target: CDCTarget, args: CdcCheckPrerequisitesArgs
    ) -> list[str]:
        """Unmet CDC prerequisites, one user-facing message each.

        A target without a `source_id` is a source that does not exist yet, and the source class
        runs its own check.
        """
        ...

    def cdc_get_status(self, source_type: SourceKey, target: CDCTarget) -> dict[str, Any]: ...

    def cdc_setup_resources(
        self, source_type: SourceKey, target: CDCTarget, args: CdcSetupResourcesArgs
    ) -> tuple[dict[str, Any], str | None]:
        """The `cdc_*` fields to store on the source, or a user-facing error."""
        ...

    def cdc_cleanup_resources(self, source_type: SourceKey, target: CDCTarget) -> None: ...

    def cdc_recreate_stream(
        self, source_type: SourceKey, target: CDCTarget, args: CdcRecreateStreamArgs
    ) -> dict[str, Any]:
        """The `cdc_*` fields to store on the source."""
        ...

    def cdc_alter_tables(self, source_type: SourceKey, target: CDCTarget, args: CdcAlterTablesArgs) -> None:
        """An add raises when the table cannot join the capture set. A remove is best-effort."""

    def destination_check_connection(
        self, destination_type: str, config: Mapping[str, Any], team_id: int
    ) -> str | None:
        """Check that a writer can create tables in the destination.

        `config` is the resolved connection config. Postgres holds `host`, `port`, `user`,
        `password`, `ssl_mode`, `ssl_root_cert`, `database` and `schema`. MotherDuck holds
        `access_token`, `database` and `schema`. Returns the `CheckFailure` value, or `None` when
        the destination is usable. Raises `UnsupportedDestinationTypeError` for any other type.
        """
        ...

    def destination_run_test_step(
        self, destination_type: str, resolved_config: Mapping[str, object], team_id: int, *, step: int
    ) -> DestinationTestStep:
        """Run one step of a batch exports destination test, and return the step with its result.

        `resolved_config` is the output of `resolve_destination_test_config`, which the caller
        runs first because it reads the database.
        """
        ...


@runtime_checkable
class _ValidatesForAccessMethod(Protocol):
    def validate_credentials_for_access_method(
        self,
        config: Any,
        team_id: int,
        access_method: str,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]: ...


@runtime_checkable
class _ListsOAuthAccounts(Protocol):
    def get_oauth_accounts(
        self, integration_id: int, team_id: int, search: str | None = None
    ) -> list[IntegrationAccount]: ...


@runtime_checkable
class _ListsCredentialAccounts(Protocol):
    def get_credential_accounts(
        self, config: Any, team_id: int, api_version: str | None = None
    ) -> list[IntegrationAccount]: ...


@runtime_checkable
class _PreviewsResource(Protocol):
    def preview_resource(
        self,
        config: Any,
        team_id: int,
        resource_name: str,
        max_rows: int = PREVIEW_DEFAULT_ROWS,
        *,
        owner_user_id: Optional[int] = None,
    ) -> PreviewResult: ...


@runtime_checkable
class _ManagesWebhooks(Protocol):
    def create_webhook(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookCreationResult: ...

    def sync_webhook_events(
        self,
        config: Any,
        webhook_url: str,
        team_id: int,
        eligible_schema_names: list[str],
        api_version: str | None = None,
    ) -> WebhookSyncResult: ...

    def get_external_webhook_info(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo | None: ...

    def delete_webhook(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookDeletionResult: ...

    def webhook_inputs_updated(
        self, config: Any, webhook_url: str, team_id: int, inputs: dict[str, Any], api_version: str | None = None
    ) -> tuple[bool, str | None]: ...


def _get_webhook_source(source_type: SourceKey) -> _ManagesWebhooks:
    source = SourceRegistry.get_source(source_type)
    if not isinstance(source, _ManagesWebhooks):
        raise TypeError(f"Source type {source_type} does not support webhooks")
    return source


class LocalExecutor:
    """Runs each call on the registered source class in this process."""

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
        source = SourceRegistry.get_source(source_type)
        if access_method is not None:
            if not isinstance(source, _ValidatesForAccessMethod):
                raise TypeError(f"Source type {source_type} has no access-method credential check")
            return source.validate_credentials_for_access_method(
                config,
                team_id,
                access_method,
                schema_name=schema_name,
                api_version=api_version,
                require_ssl=require_ssl,
            )
        # Only `CustomSource.validate_credentials` accepts these arguments, so they go to the
        # source only when the caller sets them.
        custom_source_kwargs: dict[str, Any] = {}
        if source_id is not None:
            custom_source_kwargs["source_id"] = source_id
        if owner_user_id is not None:
            custom_source_kwargs["owner_user_id"] = owner_user_id
        return source.validate_credentials(
            config, team_id, schema_name=schema_name, api_version=api_version, **custom_source_kwargs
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
        return SourceRegistry.get_source(source_type).get_schemas(
            config, team_id, names=names, force_refresh=force_refresh, api_version=api_version
        )

    def describe_schema(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        name: str,
        schema_metadata: Mapping[str, Any],
    ) -> SourceSchema | None:
        return SourceRegistry.get_source(source_type).describe_pinned_schema(config, team_id, name, schema_metadata)

    def get_endpoint_permissions(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        endpoints: list[str],
        *,
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return SourceRegistry.get_source(source_type).get_endpoint_permissions(
            config, team_id, endpoints, api_version=api_version
        )

    def get_connection_metadata(
        self, source_type: SourceKey, config: Config, team_id: int, *, require_ssl: bool = False
    ) -> dict[str, Any] | None:
        fetch_metadata = getattr(SourceRegistry.get_source(source_type), "get_connection_metadata", None)
        if not callable(fetch_metadata):
            return None
        return fetch_metadata(config, team_id, require_ssl=require_ssl)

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
        if kind == "oauth":
            if integration_id is None:
                raise ValueError("list_accounts with kind='oauth' needs integration_id")
            oauth_source = SourceRegistry.get_source(source_type)
            if not isinstance(oauth_source, _ListsOAuthAccounts):
                raise TypeError(f"Source type {source_type} does not support listing OAuth accounts")
            return oauth_source.get_oauth_accounts(integration_id, team_id, search=search)
        if kind == "credential":
            if config is None:
                raise ValueError("list_accounts with kind='credential' needs config")
            credential_source = SourceRegistry.get_source(source_type)
            if not isinstance(credential_source, _ListsCredentialAccounts):
                raise TypeError(f"Source type {source_type} does not support listing accounts from credentials")
            return credential_source.get_credential_accounts(config, team_id, api_version=api_version)
        raise ValueError(f"Unknown account listing kind: {kind!r}")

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
        source = SourceRegistry.get_source(source_type)
        if not isinstance(source, _PreviewsResource):
            raise TypeError(f"Source type {source_type} does not support previewing a resource")
        return source.preview_resource(config, team_id, resource_name, max_rows, owner_user_id=owner_user_id)

    def webhook_get_info(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> ExternalWebhookInfo | None:
        return _get_webhook_source(source_type).get_external_webhook_info(
            config, webhook_url, team_id, api_version=api_version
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
        return _get_webhook_source(source_type).create_webhook(config, webhook_url, team_id, api_version=api_version)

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
        return _get_webhook_source(source_type).sync_webhook_events(
            config, webhook_url, team_id, eligible_schema_names, api_version=api_version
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
        return _get_webhook_source(source_type).delete_webhook(config, webhook_url, team_id, api_version=api_version)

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
        return _get_webhook_source(source_type).webhook_inputs_updated(
            config, webhook_url, team_id, inputs, api_version=api_version
        )

    def cdc_check_prerequisites(
        self, source_type: SourceKey, target: CDCTarget, args: CdcCheckPrerequisitesArgs
    ) -> list[str]:
        if target.source_id is None:
            source = SourceRegistry.get_source(source_type)
            if not isinstance(source, CDCSourceMixin):
                raise CDCUnsupportedSourceTypeError(f"CDC is not supported for source type: {source_type}")
            return source.check_cdc_prerequisites(
                target.config,
                management_mode=args.management_mode,
                tables=args.tables,
                setup=args.setup,
                require_ssl=target.require_ssl,
                team_id=target.team_id,
            )
        return get_cdc_adapter_for_type(source_type).validate_prerequisites(
            target,
            management_mode=cast(ManagementMode, args.management_mode),
            tables=args.tables,
            schema=args.schema,
            setup=args.setup,
        )

    def cdc_get_status(self, source_type: SourceKey, target: CDCTarget) -> dict[str, Any]:
        return get_cdc_adapter_for_type(source_type).get_status(target)

    def cdc_setup_resources(
        self, source_type: SourceKey, target: CDCTarget, args: CdcSetupResourcesArgs
    ) -> tuple[dict[str, Any], str | None]:
        return get_cdc_adapter_for_type(source_type).setup_resources(target, dict(args.setup))

    def cdc_cleanup_resources(self, source_type: SourceKey, target: CDCTarget) -> None:
        get_cdc_adapter_for_type(source_type).cleanup_resources(target)

    def cdc_recreate_stream(
        self, source_type: SourceKey, target: CDCTarget, args: CdcRecreateStreamArgs
    ) -> dict[str, Any]:
        return get_cdc_adapter_for_type(source_type).recreate_stream(target, tables=args.tables)

    def cdc_alter_tables(self, source_type: SourceKey, target: CDCTarget, args: CdcAlterTablesArgs) -> None:
        adapter = get_cdc_adapter_for_type(source_type)
        if args.add:
            adapter.add_table(target, args.schema, args.table, args.active_cdc_tables)
        else:
            adapter.remove_table(target, args.schema, args.table)

    def destination_check_connection(
        self, destination_type: str, config: Mapping[str, Any], team_id: int
    ) -> str | None:
        return destination_checks.check_connection(destination_type, config, team_id)

    def destination_run_test_step(
        self, destination_type: str, resolved_config: Mapping[str, object], team_id: int, *, step: int
    ) -> DestinationTestStep:
        return batch_exports_api.execute_destination_test_step(
            destination_type=destination_type, config=resolved_config, step=step
        )


def get_executor(team_id: int, organization_id: str | None = None) -> ConnectorExecutor:
    """The executor for this team's calls. Call it once for each HTTP request.

    `RemoteExecutor` when `CONNECTOR_GATEWAY_URL` and the signing keys are set and the `connector-gateway-web`
    flag is on for the team, else `LocalExecutor`. `organization_id` saves a team lookup for the flag check.
    """
    # `remote_executor` imports `LocalExecutor` from this module, and it loads pyarrow for the Flight client.
    from products.warehouse_sources.backend.connector_gateway.remote_executor import (  # noqa: PLC0415
        remote_executor_for,
    )

    remote = remote_executor_for(team_id, organization_id)
    return remote if remote is not None else LocalExecutor()
