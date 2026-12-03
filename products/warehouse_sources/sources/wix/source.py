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
from products.warehouse_sources.sources.wix._config import WixSourceConfig
from products.warehouse_sources.sources.wix.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.wix.wix import (
    WIX_NO_SITE_ERROR_CODE,
    WixResumeConfig,
    check_endpoint_permissions,
    validate_credentials as validate_wix_credentials,
    wix_source,
)


@SourceRegistry.register
class WixSource(ResumableSource[WixSourceConfig, WixResumeConfig]):
    codebase_detection = detect(
        env=("^WIX_CLIENT_ID$", "^NEXT_PUBLIC_WIX_CLIENT_ID$"),
        npm=("@wix/sdk", "@wix/cli", "@wix/api-client", "@wix/stores", "@wix/data"),
    )

    # Wix versions each API family in its path rather than the account as a whole, so there is no
    # single account-wide version to pin.
    api_docs_url = "https://dev.wix.com/docs/rest/api-reference"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.WIX

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Wix also answers 401 for one table when its app is not installed, while other tables still sync.
            "401 Client Error: Unauthorized for url: https://www.wixapis.com": "Wix refused this API key for this table. Check that the Wix app for this table is installed on the site and that the key is still active in the Wix API Key Manager.",
            "403 Client Error: Forbidden for url: https://www.wixapis.com": "This API key is missing a permission for this table. Grant it in the Wix API Key Manager and reconnect the source.",
            # Wix answers 428 when the app behind the table (Stores, Events, Pricing Plans) is not installed,
            # and also when the site is not reachable with this key.
            "428 Client Error": "The Wix app for this table is not installed on the site, or the site ID no longer belongs to this API key's account. Install the app in Wix or check the site ID, then turn the table back on.",
            # Wix answers 400 for a request it rejects. Only a site mismatch is permanent and fixable by the
            # user; other codes, such as a field violation in the request we build, stay retryable.
            f"(codes: {WIX_NO_SITE_ERROR_CODE}": "Wix could not find this site. Check the site ID matches the site you want to sync, and that the API key belongs to the same account.",
        }

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.WIX,
            category=DataWarehouseSourceCategory.E_COMMERCE,
            label="Wix",
            caption="""Enter a Wix API key and the ID of the site you want to sync, to pull your orders with their payments and fulfillments, products with their categories and inventory, pricing plans and their orders, bookings and booking services, events with their guests and RSVPs, contacts, members, and blog posts and categories into the PostHog Data warehouse.

Create an API key in the [Wix API Key Manager](https://manage.wix.com/account/api-keys) and give it read access to the areas you want to sync: eCommerce Orders, Stores, Categories, Pricing Plans, Bookings, Events, Contacts, Members, and Blog. Only an account owner or a co-owner with full permissions can create one.

Find the site ID in the Wix dashboard URL for your site, in the part after `/dashboard/`. A key that is missing a permission still connects, and the table picker marks the tables it cannot read.""",
            iconPath="/static/services/wix.png",
            docsUrl="https://posthog.com/docs/cdp/sources/wix",
            keywords=["wix", "website builder", "ecommerce"],
            releaseStatus=ReleaseStatus.GA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                        caption="Create this in the Wix API Key Manager under your account settings.",
                    ),
                    SourceFieldInputConfig(
                        name="site_id",
                        label="Site ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="12345678-1234-1234-1234-123456789012",
                        secret=False,
                        caption="The site's ID, shown in your Wix dashboard URL after `/dashboard/`.",
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.wix.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: WixSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: WixSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_wix_credentials(config.api_key, config.site_id)

    def get_endpoint_permissions(
        self, config: WixSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        return check_endpoint_permissions(config.api_key, config.site_id, endpoints)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[WixResumeConfig]:
        return ResumableSourceManager[WixResumeConfig](inputs, WixResumeConfig)

    def source_for_pipeline(
        self,
        config: WixSourceConfig,
        resumable_source_manager: ResumableSourceManager[WixResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name not in ENDPOINTS:
            raise ValueError(f"Unknown Wix endpoint: {inputs.schema_name}")

        return wix_source(
            api_key=config.api_key,
            site_id=config.site_id,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            incremental_field=inputs.incremental_field if inputs.should_use_incremental_field else None,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
