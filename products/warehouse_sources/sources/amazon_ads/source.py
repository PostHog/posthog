from typing import Optional, cast

from products.warehouse_sources.sources.amazon_ads._config import AmazonAdsSourceConfig
from products.warehouse_sources.sources.amazon_ads.amazon_ads import (
    AMAZON_ADS_HOSTS,
    AmazonAdsResumeConfig,
    amazon_ads_source,
    validate_credentials as validate_amazon_ads_credentials,
)
from products.warehouse_sources.sources.amazon_ads.settings import (
    AMAZON_ADS_ENDPOINTS,
    HISTORY_INCREMENTAL_FIELDS,
    REPORT_INCREMENTAL_FIELDS,
    REPORT_LOOKBACK_SECONDS,
    AmazonAdsEndpointConfig,
)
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
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    detect,
)


def _schema(endpoint: str, config: AmazonAdsEndpointConfig) -> SourceSchema:
    if config.report is not None:
        return SourceSchema(
            name=endpoint,
            supports_incremental=True,
            supports_append=False,
            incremental_fields=REPORT_INCREMENTAL_FIELDS,
            default_incremental_lookback_seconds=REPORT_LOOKBACK_SECONDS,
        )
    if config.history:
        return SourceSchema(
            name=endpoint,
            supports_incremental=True,
            supports_append=False,
            incremental_fields=HISTORY_INCREMENTAL_FIELDS,
        )
    return SourceSchema(name=endpoint, supports_incremental=False, supports_append=False, incremental_fields=[])


@SourceRegistry.register
class AmazonAdsSource(ResumableSource[AmazonAdsSourceConfig, AmazonAdsResumeConfig]):
    codebase_detection = detect(env=("^AMAZON_ADS_",), pypi=("python-amazon-ad-api",))
    setup_requires_ui = True

    api_docs_url = "https://advertising.amazon.com/API/docs"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.AMAZONADS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        # The unified Ads API rejects the targets query with a 400 rather than an empty page when
        # the profile has no Sponsored Brands or Sponsored Display campaigns to scope it to, so a
        # retry gets the same rejection every time. sb_targets and sd_targets share this path and
        # can't be told apart from the URL alone.
        targets_query_bad_request_message = (
            "Amazon Ads rejected the Sponsored Brands/Sponsored Display targets request for this "
            "profile with a 400 error, so PostHog stopped retrying it. This can happen when the "
            "profile has no Sponsored Brands or Sponsored Display campaigns."
        )
        # Amazon can answer 406 for a profile whose marketplace or billing program the legacy
        # Invoices API no longer serves, even with the Accept header Amazon's own docs specify.
        # Retrying sends the same request and gets the same refusal.
        invoices_not_acceptable_message = (
            "Amazon Ads refused to return invoices for this profile with a 406 error, so PostHog "
            "stopped retrying it. This can happen when Amazon hasn't made the Invoices API "
            "available for this profile's marketplace or billing program."
        )
        return {
            "400 Client Error: Bad Request for url: https://api.amazon.com/auth/o2/token": "Amazon Ads authentication failed. Your refresh token may be invalid or revoked — please check your Login with Amazon credentials.",
            "401 Client Error: Unauthorized for url: https://api.amazon.com/auth/o2/token": "Amazon Ads authentication failed. Please check your Login with Amazon client ID and secret.",
            "403 Client Error: Forbidden for url: https://advertising-api": "Amazon Ads denied access. Please check that your Login with Amazon application has Advertising API access and the right region.",
            **{
                f"Bad Request for url: {host}/adsApi/v1/query/targets": targets_query_bad_request_message
                for host in AMAZON_ADS_HOSTS.values()
            },
            **{
                f"Not Acceptable for url: {host}/invoices": invoices_not_acceptable_message
                for host in AMAZON_ADS_HOSTS.values()
            },
            "Amazon Ads refused account_users for every adsAccountId": "Amazon Ads refused to list the users of every advertising account. Give your Login with Amazon user a role that can view account users, then sync the account users table again.",
        }

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.AMAZONADS,
            category=DataWarehouseSourceCategory.ADVERTISING,
            label="Amazon Ads",
            caption="""Connect your Amazon Ads account to pull your advertising entity data into the PostHog Data warehouse.

You need a Login with Amazon (LWA) application with Advertising API access: enter its client ID and secret plus a refresh token authorized for your advertiser account. Pick the region that matches your advertising profiles (North America, Europe, or Far East). Your portfolios, your Sponsored Products, Sponsored Brands, Sponsored Display and Sponsored TV entities, Sponsored Products budget rules, daily performance reports (campaigns, search terms, targets, advertised and purchased products), change history and invoices are synced from every profile the token can access, along with your advertising accounts and the users who can access them.""",
            iconPath="/static/services/amazon_ads.png",
            docsUrl="https://posthog.com/docs/cdp/sources/amazon-ads",
            releaseStatus=ReleaseStatus.GA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldSelectConfig(
                        name="region",
                        label="Region",
                        required=True,
                        defaultValue="na",
                        options=[
                            SourceFieldSelectConfigOption(label="North America", value="na"),
                            SourceFieldSelectConfigOption(label="Europe", value="eu"),
                            SourceFieldSelectConfigOption(label="Far East", value="fe"),
                        ],
                    ),
                    SourceFieldInputConfig(
                        name="client_id",
                        label="LWA client ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="amzn1.application-oa2-client...",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="client_secret",
                        label="LWA client secret",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="refresh_token",
                        label="Refresh token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="Atzr|...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.amazon_ads.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: AmazonAdsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Entity lists have no updated-since filter, so they are full refresh only. Report tables
        # are windowed on `date`, and Amazon restates recent days as attribution lands, so they
        # carry a lookback wide enough to re-read what it revises.
        schemas = [_schema(endpoint, config) for endpoint, config in AMAZON_ADS_ENDPOINTS.items()]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def validate_credentials(
        self,
        config: AmazonAdsSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_amazon_ads_credentials(
            config.region, config.client_id, config.client_secret, config.refresh_token
        )

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[AmazonAdsResumeConfig]:
        return ResumableSourceManager[AmazonAdsResumeConfig](inputs, AmazonAdsResumeConfig)

    def source_for_pipeline(
        self,
        config: AmazonAdsSourceConfig,
        resumable_source_manager: ResumableSourceManager[AmazonAdsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return amazon_ads_source(
            region=config.region,
            client_id=config.client_id,
            client_secret=config.client_secret,
            refresh_token=config.refresh_token,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
