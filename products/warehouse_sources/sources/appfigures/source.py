from typing import Optional, cast

from products.warehouse_sources.sources.appfigures._config import AppfiguresSourceConfig
from products.warehouse_sources.sources.appfigures.appfigures import (
    PRODUCTS_PATH,
    AppfiguresResumeConfig,
    appfigures_source,
    check_credentials,
)
from products.warehouse_sources.sources.appfigures.settings import APPFIGURES_ENDPOINTS, ENDPOINTS, INCREMENTAL_FIELDS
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
    detect,
)


@SourceRegistry.register
class AppfiguresSource(ResumableSource[AppfiguresSourceConfig, AppfiguresResumeConfig]):
    codebase_detection = detect(env=("^APPFIGURES_",))

    supported_versions = ("v2",)
    default_version = "v2"
    api_docs_url = "https://docs.appfigures.com/api/reference/v2"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.APPFIGURES

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.APPFIGURES,
            category=DataWarehouseSourceCategory.ANALYTICS,
            label="Appfigures",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter an Appfigures Personal Access Token to pull your app-store analytics into the PostHog Data warehouse.

Create an API client and Personal Access Token at [appfigures.com/developers/keys](https://appfigures.com/developers/keys). When creating the client, grant the data sets you want to sync:
- `products:read` — Products
- `public:read` — Reviews, Ranks, Ratings report, Featured, ASO keywords and stats, Demographics, Complementary apps, Search Ads keywords
- `private:read` — Sales, Revenue, Subscriptions, Ads, Ad spend, Payments, and Usage reports
- `account:read` — Events, External accounts

Stores, Categories, and Countries are reference tables that need no data set granted. The ASO tables only return rows for the apps and countries you track keywords for in Appfigures. The Estimates report needs an Appfigures plan that includes download and revenue estimates. Featured, Demographics, and Complementary apps need the Public Data API add-on and spend partner credits.
""",
            iconPath="/static/services/appfigures.png",
            docsUrl="https://posthog.com/docs/cdp/sources/appfigures",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="personal_access_token",
                        label="Personal access token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="pat_...",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="aso_countries",
                        sync_setting=True,
                        label="ASO keyword countries (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="US, GB, DE",
                        secret=False,
                        caption="Country codes to pull tracked keyword positions for, comma-separated. The ASO keywords and ASO stats tables send one request per app and country. The Search Ads keywords table sends every code in one request per app. Only these three tables use it. They cover the United States when left blank.",
                    ),
                    SourceFieldInputConfig(
                        name="estimate_products",
                        sync_setting=True,
                        label="Estimate product IDs (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="284882215, 310633997",
                        secret=False,
                        caption="Appfigures product IDs to pull download and revenue estimates for, comma-separated. Add any app from the App Store or Google Play, including competitors. Only the Estimates report uses it. It covers your own apps when left blank.",
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.appfigures.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        # A bad/expired token (401) or a token missing the endpoint's scope (403) can't be fixed by
        # retrying. Match the stable status text and base host, not the per-request path/query.
        return {
            "401 Client Error: Unauthorized for url: https://api.appfigures.com": "Your Appfigures personal access token is invalid or expired. Create a new token in your Appfigures developer settings, then reconnect.",
            "403 Client Error: Forbidden for url: https://api.appfigures.com": "Your Appfigures personal access token is missing the scope needed to sync this data. Grant the required data sets to your API client, then reconnect.",
            # Appfigures returns this 403 (with a custom reason phrase, not "Forbidden") when the
            # account no longer owns one or more products the request covers — no retry fixes that.
            "Some given products are not owned by your account": "Your Appfigures account doesn't own one or more products this sync needs credits for. Check product ownership and available credits in Appfigures, then reconnect.",
        }

    def get_retryable_errors(self) -> set[str]:
        # "Appfigures API error (retryable)" is _fetch's own backoff running out on a 429 or 5xx.
        # make_tracked_session's DEFAULT_RETRY can also exhaust first on a dropped connection or read
        # timeout, surfacing as urllib3's "Max retries exceeded with url: ..." wrapped in a
        # ConnectionError; _fetch's tenacity retry already treats that as transient too. Either way
        # Temporal retries the activity next, so log it at warning instead of raising an error
        # tracking issue. The host is fixed (never user input), so matching on it is safe.
        return {"Appfigures API error (retryable)", "HTTPSConnectionPool(host='api.appfigures.com', port=443)"}

    def get_schemas(
        self,
        config: AppfiguresSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        def _build_schema(endpoint: str) -> SourceSchema:
            endpoint_config = APPFIGURES_ENDPOINTS[endpoint]
            has_incremental = bool(INCREMENTAL_FIELDS.get(endpoint))
            return SourceSchema(
                name=endpoint,
                supports_incremental=has_incremental,
                supports_append=has_incremental,
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
                should_sync_default=endpoint_config.should_sync_default,
                detected_primary_keys=endpoint_config.primary_keys,
            )

        schemas = [_build_schema(endpoint) for endpoint in ENDPOINTS]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: AppfiguresSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        # Probe the endpoint the requested schema actually hits (so per-table scope checks are
        # accurate), or the cheap products catalog at source-create.
        path = PRODUCTS_PATH
        if schema_name and schema_name in APPFIGURES_ENDPOINTS:
            endpoint_config = APPFIGURES_ENDPOINTS[schema_name]
            path = endpoint_config.probe_path or endpoint_config.path

        status = check_credentials(config.personal_access_token, path)
        if status is None:
            return False, "Could not reach Appfigures. Please try again."
        if status == 401:
            return False, "Invalid Appfigures personal access token"
        if status == 403:
            # A valid token may simply lack this endpoint's scope. Don't block source-create over it;
            # only fail when validating a specific schema the user chose to sync.
            if schema_name:
                return False, f"Your token is missing the scope required to sync '{schema_name}'"
            return True, None
        if status == 200:
            return True, None
        return False, f"Appfigures returned status {status}"

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[AppfiguresResumeConfig]:
        return ResumableSourceManager[AppfiguresResumeConfig](inputs, AppfiguresResumeConfig)

    def source_for_pipeline(
        self,
        config: AppfiguresSourceConfig,
        resumable_source_manager: ResumableSourceManager[AppfiguresResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return appfigures_source(
            token=config.personal_access_token,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            aso_countries=config.aso_countries,
            estimate_products=config.estimate_products,
        )
