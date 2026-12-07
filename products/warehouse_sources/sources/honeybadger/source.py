from typing import Optional, cast

from products.warehouse_sources.sources.honeybadger._config import HoneybadgerSourceConfig
from products.warehouse_sources.sources.honeybadger.honeybadger import (
    HoneybadgerResumeConfig,
    honeybadger_source,
    validate_credentials as validate_honeybadger_credentials,
)
from products.warehouse_sources.sources.honeybadger.settings import ENDPOINTS, HONEYBADGER_ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ProductKey,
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
class HoneybadgerSource(ResumableSource[HoneybadgerSourceConfig, HoneybadgerResumeConfig]):
    codebase_detection = detect(
        env=(
            "^HONEYBADGER_",
            "^NEXT_PUBLIC_HONEYBADGER_API_KEY$",
            "^NEXT_PUBLIC_HONEYBADGER_ASSETS_URL$",
            "^NEXT_PUBLIC_HONEYBADGER_REVISION$",
            "^NEXT_PUBLIC_HONEYBADGER_SERVICE_NAME$",
            "^REACT_APP_HONEYBADGER_API_KEY$",
        ),
        script_hosts=("js.honeybadger.io",),
        npm=(
            "@honeybadger-io/js",
            "@honeybadger-io/react",
            "@honeybadger-io/vue",
            "@honeybadger-io/react-native",
            "@honeybadger-io/nextjs",
            "@honeybadger-io/webpack",
            "@honeybadger-io/core",
            "@honeybadger-io/cloudflare",
            "@honeybadger-io/esbuild-plugin",
            "@honeybadger-io/rollup-plugin",
            "@honeybadger-io/plugin-core",
            "@honeybadger-io/gatsby-plugin-honeybadger",
            "honeybadger-js",
            "honeybadger",
        ),
        pypi=("honeybadger",),
        cargo=("honeybadger",),
        cocoapods=("Honeybadger",),
        composer=(
            "honeybadger-io/honeybadger-php",
            "honeybadger-io/honeybadger-laravel",
            "honeybadger-io/nova-honeybadger",
        ),
        go=("github.com/honeybadger-io/honeybadger-go", "github.com/honeybadger-io/api-go"),
        hex=("honeybadger",),
        maven=("io.honeybadger:honeybadger-java", "io.honeybadger:honeybadger-java-shaded"),
        rubygems=("honeybadger", "yabeda-honeybadger_insights", "resque-honeybadger", "delayed_job_honeybadger"),
        swiftpm=("github.com/honeybadger-io/honeybadger-cocoa",),
        alternative_to=(ProductKey.ERROR_TRACKING,),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.HONEYBADGER

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.HONEYBADGER,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Honeybadger",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter your Honeybadger personal authentication token to pull your error monitoring data (projects, environments, errors, occurrences, affected users, comments, deployments, uptime checks and their results, outages, check-ins, status pages, alarms and their history, reports, teams and their members, and account users) into the PostHog Data warehouse.

You can find your personal authentication token on your [Honeybadger profile page](https://app.honeybadger.io/users/edit).

Note that Honeybadger's API is limited to 360 requests per hour, so large backfills (especially of the notices, affected_users, comments, and uptime_checks tables) can take a while.""",
            iconPath="/static/services/honeybadger.png",
            docsUrl="https://posthog.com/docs/cdp/sources/honeybadger",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="Personal authentication token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.honeybadger.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        # Honeybadger also answers rate-limited requests with a 403, but those are converted to
        # a retryable error before raise_for_status runs (see honeybadger.py), so a 403
        # HTTPError here can only be a credential/permission problem.
        return {
            "401 Client Error: Unauthorized for url: https://app.honeybadger.io": "Your Honeybadger authentication token is invalid or has been revoked. Copy a valid personal authentication token from your Honeybadger profile page, then reconnect.",
            "403 Client Error: Forbidden for url: https://app.honeybadger.io": "Honeybadger denied access with this authentication token. Copy a valid personal authentication token from your Honeybadger profile page, then reconnect.",
        }

    def get_schemas(
        self,
        config: HoneybadgerSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        def _description(endpoint: str) -> str | None:
            if endpoint == "notices":
                return (
                    "One row per error occurrence. Fetched per fault, so syncing large accounts is slow "
                    "against Honeybadger's 360 requests/hour limit — prefer incremental sync"
                )
            if endpoint == "affected_users":
                return (
                    "Users affected by each error, with an occurrence count per user. Fetched per fault, so "
                    "syncing large accounts is slow against Honeybadger's 360 requests/hour limit — prefer "
                    "incremental sync"
                )
            if endpoint == "occurrences":
                return (
                    "Daily error occurrence counts per project. Honeybadger only serves the most recent month, "
                    "so each sync replaces it; use the notices table for older history"
                )
            if endpoint == "uptime_checks":
                return (
                    "One row per uptime check result, per site and location. Frequent checks produce many rows, "
                    "so syncing is slow against Honeybadger's 360 requests/hour limit. Prefer incremental sync"
                )
            if endpoint == "comments":
                return (
                    "Comments on each error. Fetched per fault with no time filter, so every sync is slow "
                    "against Honeybadger's 360 requests/hour limit"
                )
            if endpoint == "alarms":
                return "Honeybadger Insights alarm definitions per project, with each alarm's current state"
            if endpoint == "alarm_history":
                return "State changes of each Honeybadger Insights alarm"
            if endpoint == "notices_per_day":
                return (
                    "Daily error counts per project from the Reports tab. The first sync reads the last 30 days, "
                    "and incremental syncs add each new day"
                )
            if endpoint == "notices_by_class":
                return "Error counts per error class and project over the last 30 days. Each sync replaces the table"
            if endpoint == "status_pages":
                return "Status pages of each Honeybadger account, with the sites and check-ins each page shows"
            if endpoint == "teams":
                return "Honeybadger teams across every account the token can access, with their members and projects"
            if endpoint == "team_members":
                return "Members of each Honeybadger team. Listing members can need team admin rights"
            if endpoint == "account_users":
                return "Users of each Honeybadger account, with their role. Listing users can need account admin rights"
            return None

        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=len(INCREMENTAL_FIELDS.get(endpoint, [])) > 0,
                supports_append=len(INCREMENTAL_FIELDS.get(endpoint, [])) > 0,
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
                should_sync_default=HONEYBADGER_ENDPOINTS[endpoint].should_sync_default,
                description=_description(endpoint),
            )
            for endpoint in ENDPOINTS
        ]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def validate_credentials(
        self,
        config: HoneybadgerSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        if validate_honeybadger_credentials(config.api_key):
            return True, None

        return False, "Invalid Honeybadger authentication token"

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[HoneybadgerResumeConfig]:
        return ResumableSourceManager[HoneybadgerResumeConfig](inputs, HoneybadgerResumeConfig)

    def source_for_pipeline(
        self,
        config: HoneybadgerSourceConfig,
        resumable_source_manager: ResumableSourceManager[HoneybadgerResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return honeybadger_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            incremental_field=inputs.incremental_field,
        )
