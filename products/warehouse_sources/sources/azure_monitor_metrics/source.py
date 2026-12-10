from typing import Optional, cast

from products.warehouse_sources.sources.azure_monitor_metrics._config import AzureMonitorMetricsSourceConfig
from products.warehouse_sources.sources.azure_monitor_metrics.azure_monitor_metrics import (
    AzureMonitorMetricsResumeConfig,
    azure_monitor_metrics_source,
    validate_credentials as validate_azure_monitor_metrics_credentials,
)
from products.warehouse_sources.sources.azure_monitor_metrics.settings import (
    DESCRIPTIONS,
    ENDPOINTS,
    HISTORY_LOOKBACK,
    INCREMENTAL_FIELDS,
    INCREMENTAL_LOOKBACK_SECONDS,
    METRICS,
    METRICS_API_VERSION,
)
from products.warehouse_sources.sources.sdk import (
    OAUTH2_PERMANENT_ERROR_MARKER,
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)


@SourceRegistry.register
class AzureMonitorMetricsSource(ResumableSource[AzureMonitorMetricsSourceConfig, AzureMonitorMetricsResumeConfig]):
    codebase_detection = detect(
        npm=("@azure/monitor-query", "@azure/arm-monitor"),
        pypi=("azure-monitor-query", "azure-mgmt-monitor"),
        maven=("com.azure:azure-monitor-query", "com.azure.resourcemanager:azure-resourcemanager-monitor"),
        go=("github.com/Azure/azure-sdk-for-go/sdk/monitor/azquery",),
    )

    lists_tables_without_credentials = True
    supported_versions = (METRICS_API_VERSION,)
    default_version = METRICS_API_VERSION
    api_docs_url = "https://learn.microsoft.com/en-us/rest/api/monitor/metrics/list"
    history_lookback = HISTORY_LOOKBACK

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.AZUREMONITORMETRICS

    @property
    def connection_host_fields(self) -> list[str]:
        return ["tenant_id", "subscription_id"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.AZUREMONITORMETRICS,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Microsoft Azure Monitor",
            caption="""Sync hourly Azure Monitor platform metrics (CPU, requests, storage, latency and more) for the resources in an Azure subscription.

Register an app in Microsoft Entra ID, create a client secret for it, and give its service principal the `Monitoring Reader` role on the subscription. Then enter the directory (tenant) ID, the application (client) ID, the secret value and the subscription ID.

Metrics are read once per resource, so limit the sync to the resource types you need, for example `Microsoft.Web/sites, Microsoft.Sql/servers/databases`. Leave it empty to read every resource. The first sync reads the last 30 days; Azure keeps platform metrics for 93 days.""",
            iconPath="/static/services/azure_monitor_metrics.png",
            docsUrl="https://posthog.com/docs/cdp/sources/azure-monitor-metrics",
            keywords=["azure", "azure monitor", "azure metrics", "metrics"],
            releaseStatus=ReleaseStatus.BETA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="tenant_id",
                        label="Directory (tenant) ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="00000000-0000-0000-0000-000000000000",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="client_id",
                        label="Application (client) ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="00000000-0000-0000-0000-000000000000",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="client_secret",
                        label="Client secret",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="subscription_id",
                        label="Subscription ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="00000000-0000-0000-0000-000000000000",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="resource_types",
                        sync_setting=True,
                        label="Resource types (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="Microsoft.Web/sites, Microsoft.Sql/servers/databases",
                        secret=False,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://management.azure.com": "Azure rejected the access token. Check that the app registration is still enabled, then reconnect.",
            "403 Client Error: Forbidden for url: https://management.azure.com": "The service principal cannot read this subscription. Give it the Monitoring Reader role on the subscription, then reconnect.",
            OAUTH2_PERMANENT_ERROR_MARKER: "Microsoft Entra ID rejected the token request. Check the tenant ID, client ID and client secret — the secret may have expired.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.azure_monitor_metrics.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: AzureMonitorMetricsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            merge_only=(METRICS,),
            descriptions=DESCRIPTIONS,
            default_incremental_lookback_seconds={METRICS: INCREMENTAL_LOOKBACK_SECONDS},
        )

    def validate_credentials(
        self,
        config: AzureMonitorMetricsSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_azure_monitor_metrics_credentials(
            config.tenant_id, config.client_id, config.client_secret, config.subscription_id
        )

    def get_resumable_source_manager(
        self, inputs: SourceInputs
    ) -> ResumableSourceManager[AzureMonitorMetricsResumeConfig]:
        return ResumableSourceManager[AzureMonitorMetricsResumeConfig](inputs, AzureMonitorMetricsResumeConfig)

    def source_for_pipeline(
        self,
        config: AzureMonitorMetricsSourceConfig,
        resumable_source_manager: ResumableSourceManager[AzureMonitorMetricsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return azure_monitor_metrics_source(
            tenant_id=config.tenant_id,
            client_id=config.client_id,
            client_secret=config.client_secret,
            subscription_id=config.subscription_id,
            resource_types=config.resource_types,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            history_start=inputs.history_start,
        )
