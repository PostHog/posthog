from collections.abc import Mapping
from typing import Any, Optional, Protocol, cast, runtime_checkable

from products.batch_exports.backend.facade import api as batch_exports_api
from products.batch_exports.backend.facade.contracts import DestinationTestStep
from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import (
    CDCUnsupportedSourceTypeError,
    cdc_engine,
    source_type_supports_cdc,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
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
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.postgres import (
    PostgresSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import PostgresCDCAdapter
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.config import PostgresCDCTarget
from products.warehouse_sources.backend.types import CDCEngine, ExternalDataSourceType, SourceKey


class ConnectorExecutor(Protocol):
    """The source calls that open a connection to the customer's system.

    Each method takes the source type and the parsed config instead of a source instance, so that
    an implementation can run the call in a different process.
    """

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
    ) -> tuple[bool, str | None]: ...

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
    ) -> tuple[bool, str | None]: ...

    def get_schemas(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        *,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]: ...

    def describe_pinned_schema(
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

    def list_oauth_accounts(
        self, source_type: SourceKey, integration_id: int, team_id: int, *, search: str | None = None
    ) -> list[IntegrationAccount]: ...

    def list_credential_accounts(
        self, source_type: SourceKey, config: Config, team_id: int, *, api_version: str | None = None
    ) -> list[IntegrationAccount]: ...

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

    def get_webhook_info(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> ExternalWebhookInfo | None: ...

    def create_webhook(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookCreationResult: ...

    def sync_webhook_events(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        eligible_schema_names: list[str],
        *,
        api_version: str | None = None,
    ) -> WebhookSyncResult: ...

    def delete_webhook(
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
        """Unmet CDC prerequisites, one message each.

        Without `source_id` the source does not exist yet, and the source class runs its own check.
        With it, the check is for that existing source: `schema` is its default schema, and a
        PostHog-managed check looks for the publication name derived from the id.
        """
        ...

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
        """Whether the slot and publication exist, the slot lag and the published tables."""
        ...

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
        """The `cdc_*` fields to store on the source, or a user-facing error. Not idempotent."""
        ...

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
        """Best-effort drop of the resources PostHog owns. Not idempotent."""
        ...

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
        """Recreate a lost slot; returns the `cdc_*` fields to store on the source. Not idempotent."""
        ...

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
        """Add a table to, or remove it from, the PostHog-managed publication. Not idempotent.

        An add raises when the table cannot join. A remove is best-effort.
        """
        ...

    def destination_check_postgres(self, config: Mapping[str, Any], team_id: int) -> str | None:
        """Check that a writer can create tables in a Postgres destination.

        `config` holds `host`, `port`, `user`, `password`, `ssl_mode`, `ssl_root_cert`, `database`
        and `schema`. Returns the `CheckFailure` value, or `None` when the destination is usable.
        """
        ...

    def destination_check_motherduck(self, config: Mapping[str, Any], team_id: int) -> str | None:
        """Check that a writer can create tables in a MotherDuck destination.

        `config` holds `access_token`, `database` and `schema`. Returns the `CheckFailure` value,
        or `None` when the destination is usable.
        """
        ...

    def destination_run_test_step(
        self,
        destination_type: str,
        config: Mapping[str, object],
        team_id: int,
        *,
        integration_id: int | None,
        step: int,
    ) -> DestinationTestStep:
        """Run one step of a batch exports destination test, and return the step with its result."""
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
        # Only `CustomSource.validate_credentials` accepts these arguments, so they go to the
        # source only when the caller sets them.
        custom_source_kwargs: dict[str, Any] = {}
        if source_id is not None:
            custom_source_kwargs["source_id"] = source_id
        if owner_user_id is not None:
            custom_source_kwargs["owner_user_id"] = owner_user_id
        return SourceRegistry.get_source(source_type).validate_credentials(
            config, team_id, schema_name=schema_name, api_version=api_version, **custom_source_kwargs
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
        source = SourceRegistry.get_source(source_type)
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
        return SourceRegistry.get_source(source_type).get_schemas(
            config, team_id, names=names, force_refresh=force_refresh, api_version=api_version
        )

    def describe_pinned_schema(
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

    def list_oauth_accounts(
        self, source_type: SourceKey, integration_id: int, team_id: int, *, search: str | None = None
    ) -> list[IntegrationAccount]:
        source = SourceRegistry.get_source(source_type)
        if not isinstance(source, _ListsOAuthAccounts):
            raise TypeError(f"Source type {source_type} does not support listing OAuth accounts")
        return source.get_oauth_accounts(integration_id, team_id, search=search)

    def list_credential_accounts(
        self, source_type: SourceKey, config: Config, team_id: int, *, api_version: str | None = None
    ) -> list[IntegrationAccount]:
        source = SourceRegistry.get_source(source_type)
        if not isinstance(source, _ListsCredentialAccounts):
            raise TypeError(f"Source type {source_type} does not support listing accounts from credentials")
        return source.get_credential_accounts(config, team_id, api_version=api_version)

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

    def get_webhook_info(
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

    def create_webhook(
        self,
        source_type: SourceKey,
        config: Config,
        team_id: int,
        webhook_url: str,
        *,
        api_version: str | None = None,
    ) -> WebhookCreationResult:
        return _get_webhook_source(source_type).create_webhook(config, webhook_url, team_id, api_version=api_version)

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
        return _get_webhook_source(source_type).sync_webhook_events(
            config, webhook_url, team_id, eligible_schema_names, api_version=api_version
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
        if source_id is None:
            source = SourceRegistry.get_source(source_type)
            if not isinstance(source, CDCSourceMixin):
                raise CDCUnsupportedSourceTypeError(f"CDC is not supported for source type: {source_type}")
            return source.check_cdc_prerequisites(
                config,
                management_mode=management_mode,
                tables=tables,
                setup=setup,
                require_ssl=require_ssl,
                team_id=team_id,
            )
        return _postgres_cdc_adapter(source_type).validate_prerequisites(
            _postgres_cdc_target(config, team_id, source_id=source_id, require_ssl=require_ssl),
            management_mode=cast(ManagementMode, management_mode),
            tables=tables,
            schema=schema,
            setup=setup,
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
        return _postgres_cdc_adapter(source_type).get_status(
            _postgres_cdc_target(
                config, team_id, source_id=source_id, require_ssl=require_ssl, cdc_settings=cdc_settings
            )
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
        return _postgres_cdc_adapter(source_type).setup_resources(
            _postgres_cdc_target(config, team_id, source_id=source_id, require_ssl=require_ssl), dict(setup)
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
        _postgres_cdc_adapter(source_type).cleanup_resources(
            _postgres_cdc_target(
                config, team_id, source_id=source_id, require_ssl=require_ssl, cdc_settings=cdc_settings
            )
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
        return _postgres_cdc_adapter(source_type).recreate_stream(
            _postgres_cdc_target(
                config,
                team_id,
                source_id=source_id,
                require_ssl=require_ssl,
                cdc_settings=cdc_settings,
                default_schema=default_schema,
            ),
            tables=tables,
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
        adapter = _postgres_cdc_adapter(source_type)
        target = _postgres_cdc_target(
            config,
            team_id,
            source_id=source_id,
            require_ssl=require_ssl,
            cdc_settings=cdc_settings,
            default_schema=default_schema,
        )
        if add:
            adapter.add_table(target, schema, table, active_cdc_tables=active_cdc_tables)
        else:
            adapter.remove_table(target, schema, table)

    def destination_check_postgres(self, config: Mapping[str, Any], team_id: int) -> str | None:
        return destination_checks.probe_postgres(config, team_id)

    def destination_check_motherduck(self, config: Mapping[str, Any], team_id: int) -> str | None:
        return destination_checks.probe_motherduck(config)

    def destination_run_test_step(
        self,
        destination_type: str,
        config: Mapping[str, object],
        team_id: int,
        *,
        integration_id: int | None,
        step: int,
    ) -> DestinationTestStep:
        return batch_exports_api.run_destination_test_step(
            team_id, destination_type=destination_type, config=config, integration_id=integration_id, step=step
        )


def _postgres_cdc_adapter(source_type: SourceKey) -> PostgresCDCAdapter:
    # Postgres is the only CDC engine today, and Supabase and Neon share its adapter.
    if (
        not source_type_supports_cdc(source_type)
        or cdc_engine(ExternalDataSourceType(source_type)) != CDCEngine.POSTGRES
    ):
        raise CDCUnsupportedSourceTypeError(f"CDC is not supported for source type: {source_type}")
    return PostgresCDCAdapter()


def _postgres_cdc_target(
    config: Config,
    team_id: int,
    *,
    source_id: str,
    require_ssl: bool,
    cdc_settings: Mapping[str, Any] | None = None,
    default_schema: str = "public",
) -> PostgresCDCTarget:
    if not isinstance(config, PostgresSourceConfig):
        raise TypeError(f"Postgres CDC needs a PostgresSourceConfig, got {type(config).__name__}")
    return PostgresCDCTarget(
        source_id=source_id,
        team_id=team_id,
        config=config,
        require_ssl=require_ssl,
        cdc_settings=dict(cdc_settings or {}),
        default_schema=default_schema,
    )


def get_executor(team_id: int, organization_id: str | None = None) -> ConnectorExecutor:
    """The executor for this team's source calls. Call it once for each HTTP request.

    `RemoteExecutor` when `CONNECTOR_GATEWAY_URL` and the signing keys are set and the `connector-gateway-web`
    flag is on for the team, else `LocalExecutor`. `organization_id` saves a team lookup for the flag check.
    """
    # `remote_executor` imports `LocalExecutor` from this module, and it loads pyarrow for the Flight client.
    from products.warehouse_sources.backend.connector_gateway.remote_executor import (  # noqa: PLC0415
        remote_executor_for,
    )

    remote = remote_executor_for(team_id, organization_id)
    return remote if remote is not None else LocalExecutor()
