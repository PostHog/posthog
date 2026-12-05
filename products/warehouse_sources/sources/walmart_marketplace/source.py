from typing import Optional, cast

from products.warehouse_sources.sources.sdk import (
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
from products.warehouse_sources.sources.walmart_marketplace._config import WalmartMarketplaceSourceConfig
from products.warehouse_sources.sources.walmart_marketplace.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.walmart_marketplace.walmart_marketplace import (
    ORDER_CAP_EXCEEDED,
    WalmartResumeConfig,
    validate_credentials as validate_walmart_credentials,
    walmart_marketplace_source,
)


@SourceRegistry.register
class WalmartMarketplaceSource(ResumableSource[WalmartMarketplaceSourceConfig, WalmartResumeConfig]):
    codebase_detection = detect(env=("^WALMART_",))

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    supported_versions = ("v3",)
    default_version = "v3"
    api_docs_url = "https://developer.walmart.com/us-marketplace/changelog"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.WALMARTMARKETPLACE

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://marketplace.walmartapis.com": "Walmart rejected your API key. Check the client ID and the client secret in the Walmart Developer Portal, then reconnect the source.",
            "400 Client Error: Bad Request for url: https://marketplace.walmartapis.com/v3/token": "Walmart could not issue a token for your API key. Check the client ID and the client secret, then reconnect the source.",
            "403 Client Error: Forbidden for url: https://marketplace.walmartapis.com": "Your Walmart API key can't read this table. Give the key access to orders, returns and reports in the Walmart Developer Portal.",
            ORDER_CAP_EXCEEDED: "Walmart found more than 10,000 orders in a single hour, which its orders API can't return, so the orders table can't sync for this account.",
            "MISSING_REQUEST_PARAM.GMP_RETURNS_API": "Walmart rejected the returns sync for this account as a bad request. Contact Walmart Marketplace support to confirm the account can use the Returns API, then reconnect the source.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.walmart_marketplace.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: WalmartMarketplaceSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Every table re-reads rows that changed, so an append would duplicate them.
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names, merge_only=ENDPOINTS)

    def validate_credentials(
        self,
        config: WalmartMarketplaceSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_walmart_credentials(config.client_id, config.client_secret)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[WalmartResumeConfig]:
        return ResumableSourceManager[WalmartResumeConfig](inputs, WalmartResumeConfig)

    def source_for_pipeline(
        self,
        config: WalmartMarketplaceSourceConfig,
        resumable_source_manager: ResumableSourceManager[WalmartResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return walmart_marketplace_source(
            client_id=config.client_id,
            client_secret=config.client_secret,
            endpoint=inputs.schema_name,
            manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.WALMARTMARKETPLACE,
            category=DataWarehouseSourceCategory.E_COMMERCE,
            label="Walmart Marketplace (Walmart Seller API)",
            caption="""Import orders, returns and the payment reconciliation report (sales, refunds, fees and adjustments) from a Walmart Marketplace seller account in the US.

In Seller Center, open **API Integration**, then **API Key Management**. In the Walmart Developer Portal, copy the client ID and the client secret of your personal key pair.

Walmart serves 180 days of order history.""",
            docsUrl="https://posthog.com/docs/cdp/sources/walmart-marketplace",
            iconPath="/static/warehouse-sources/walmart_marketplace/icon.png",
            keywords=["walmart", "seller center"],
            releaseStatus=ReleaseStatus.BETA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="client_id",
                        label="Client ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="",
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
                ],
            ),
        )
