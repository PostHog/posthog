from typing import Optional, cast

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
from products.warehouse_sources.sources.unleash._config import UnleashSourceConfig
from products.warehouse_sources.sources.unleash.settings import ENDPOINTS, UNLEASH_ENDPOINTS
from products.warehouse_sources.sources.unleash.unleash import (
    UnleashResumeConfig,
    check_endpoint_permissions,
    unleash_source,
    validate_credentials as validate_unleash_credentials,
)


@SourceRegistry.register
class UnleashSource(ResumableSource[UnleashSourceConfig, UnleashResumeConfig]):
    codebase_detection = detect(
        env=(
            "^UNLEASH_",
            "^NEXT_PUBLIC_UNLEASH_FRONTEND_API_URL$",
            "^NEXT_PUBLIC_UNLEASH_FRONTEND_API_TOKEN$",
            "^NEXT_PUBLIC_UNLEASH_APP_NAME$",
            "^NEXT_PUBLIC_UNLEASH_URL$",
            "^NEXT_PUBLIC_UNLEASH_CLIENT_KEY$",
            "^VITE_UNLEASH_FRONTEND_API_URL$",
            "^VITE_UNLEASH_FRONTEND_API_KEY$",
        ),
        npm=(
            "unleash-client",
            "unleash-proxy-client",
            "@unleash/proxy-client-react",
            "@unleash/proxy-client-vue",
            "@unleash/nextjs",
            "@unleash/proxy-client-svelte",
            "@unleash/unleash-react-native-sdk",
            "@unleash/openfeature-node-provider",
            "@unleash/toolbar",
            "@unleash/proxy",
            "unleash-server",
            "@openfeature/unleash-web-provider",
            "@karelics/angular-unleash-proxy-client",
            "nestjs-unleash",
        ),
        pypi=(
            "unleashclient",
            "flask-unleash",
            "unleash-openfeature-python-provider",
            "yggdrasil-engine",
            "openfeature-provider-unleash",
        ),
        cargo=(
            "unleash-api-client",
            "unleash-yggdrasil",
            "unleash-types",
            "unleash-openfeature-rust-provider",
            "unleash-edge",
        ),
        cocoapods=("UnleashProxyClientSwift",),
        composer=(
            "unleash/client",
            "unleash/symfony-client-bundle",
            "unleash/openfeature-provider",
            "rikudou/unleash-sdk",
            "rikudou/unleash-sdk-bundle",
        ),
        go=(
            "github.com/Unleash/unleash-client-go",
            "github.com/Unleash/unleash-go-sdk",
            "github.com/Unleash/unleash-server-api-go",
            "github.com/open-feature/go-sdk-contrib/providers/unleash",
        ),
        hex=("unleash",),
        maven=(
            "io.getunleash:unleash-client-java",
            "io.getunleash:unleash-android",
            "io.getunleash:springboot-unleash-starter",
            "io.getunleash:springboot-unleash-autoconfigure",
            "io.getunleash:springboot-unleash-core",
            "io.getunleash:unleash-android-proxy-sdk",
            "io.getunleash:unleash-openfeature-android-provider",
            "io.getunleash:unleash-proxy-client-kotlin",
            "io.getunleash:yggdrasil-engine",
            "no.finn.unleash:unleash-client-java",
            "dev.openfeature.contrib.providers:unleash",
        ),
        pub=("unleash_proxy_client_flutter", "unleash"),
        rubygems=("unleash", "unleash-openfeature-provider", "yggdrasil-engine"),
        swiftpm=(
            "github.com/unleash/unleash-proxy-client-swift",
            "github.com/unleash/unleash-ios-sdk",
            "github.com/unleash/unleash-openfeature-swift-provider",
        ),
        alternative_to=(ProductKey.FEATURE_FLAGS,),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    api_docs_url = "https://docs.getunleash.io/reference/api/unleash"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.UNLEASH

    @property
    def connection_host_fields(self) -> list[str]:
        # `instance_url` is where the stored API token is sent; retargeting it must re-require the token.
        return ["instance_url"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.UNLEASH,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Unleash",
            releaseStatus=ReleaseStatus.GA,
            keywords=["feature flags", "feature toggles", "getunleash"],
            caption="""Enter your Unleash instance URL and an Admin API token to sync your feature flags, flag strategies and usage metrics, the event log, projects, environments, segments, and other configuration data into the PostHog Data warehouse.

The instance URL is where you open the Unleash UI — for Unleash cloud it includes your instance name (e.g. `https://us.app.unleash-hosted.com/your-instance`); for self-hosted it's your server's URL. The token is a [personal access token](https://docs.getunleash.io/how-to/how-to-create-personal-access-tokens) or, on Enterprise, a [service account token](https://docs.getunleash.io/reference/service-accounts); it inherits the owner's permissions, and the `users` table additionally requires the Admin root role. The `features`, `feature_strategies`, `feature_metrics`, and `feature_lifecycle` tables use the flag search API, which requires Unleash 5.12 or newer. The `project_access` table requires Unleash Enterprise. The `feature_metrics` table holds hourly evaluation counts. Unleash keeps them for 48 hours, so sync it incrementally at least every 48 hours to keep the full history.
""",
            iconPath="/static/services/unleash.svg",
            docsUrl="https://posthog.com/docs/cdp/sources/unleash",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="instance_url",
                        label="Instance URL",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://us.app.unleash-hosted.com/your-instance",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="api_token",
                        label="API token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.unleash.canonical_descriptions import (
            CANONICAL_DESCRIPTIONS,  # noqa: PLC0415
        )

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error": "Your Unleash API token is invalid or has expired. Generate a new personal access token or service account token and reconnect.",
            "Unauthorized for url": "Your Unleash API token is invalid or has expired. Generate a new personal access token or service account token and reconnect.",
            "403 Client Error": "Your Unleash API token does not have permission to read this data. Check the token owner's role (the users table requires the Admin root role), then reconnect.",
        }

    def get_schemas(
        self,
        config: UnleashSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Only events and feature metrics sync incrementally; the configuration tables are full
        # refresh only (see settings.py). Append is off: both reads overlap the previous sync, so
        # only a merge on the primary key drops the repeated rows.
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=bool(UNLEASH_ENDPOINTS[endpoint].incremental_fields),
                supports_append=False,
                incremental_fields=UNLEASH_ENDPOINTS[endpoint].incremental_fields,
            )
            for endpoint in ENDPOINTS
        ]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: UnleashSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_unleash_credentials(config.instance_url, config.api_token, schema_name, team_id)

    def get_endpoint_permissions(
        self, config: UnleashSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        # Tokens inherit their owner's role, so per-table access varies (users needs the Admin
        # root role). Probe each endpoint so the schema picker can flag unreadable tables.
        return check_endpoint_permissions(config.instance_url, config.api_token, endpoints, team_id)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[UnleashResumeConfig]:
        return ResumableSourceManager[UnleashResumeConfig](inputs, UnleashResumeConfig)

    def source_for_pipeline(
        self,
        config: UnleashSourceConfig,
        resumable_source_manager: ResumableSourceManager[UnleashResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name not in UNLEASH_ENDPOINTS:
            raise ValueError(f"Unknown Unleash schema '{inputs.schema_name}'")

        return unleash_source(
            instance_url=config.instance_url,
            api_token=config.api_token,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
