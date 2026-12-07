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
    detect,
)
from products.warehouse_sources.sources.sourcegraph._config import SourcegraphSourceConfig
from products.warehouse_sources.sources.sourcegraph.settings import ENDPOINTS, SOURCEGRAPH_ENDPOINTS
from products.warehouse_sources.sources.sourcegraph.sourcegraph import (
    HOST_NOT_ALLOWED_ERROR,
    RESPONSE_TIMEOUT_ERROR,
    RESPONSE_TOO_LARGE_ERROR,
    SourcegraphResumeConfig,
    get_endpoint_permissions as get_sourcegraph_endpoint_permissions,
    sourcegraph_source,
    validate_credentials as validate_sourcegraph_credentials,
)


@SourceRegistry.register
class SourcegraphSource(ResumableSource[SourcegraphSourceConfig, SourcegraphResumeConfig]):
    codebase_detection = detect(
        env=("^SOURCEGRAPH_", "^SRC_ACCESS_TOKEN$", "^SRC_ENDPOINT$"), npm=("@sourcegraph/src",)
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.SOURCEGRAPH

    @property
    def connection_host_fields(self) -> list[str]:
        # The access token is sent to whatever host `host` points at, so retargeting
        # it must re-require the token (prevents credential exfiltration to another host).
        return ["host"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.SOURCEGRAPH,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Sourcegraph",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Sourcegraph instance URL and an access token to pull your Sourcegraph data into the PostHog Data warehouse.

You can create an access token in Sourcegraph under **Settings > Access tokens**.

The `users`, `organizations`, `exported_events`, `code_hosts`, `external_services`, `roles` and `permissions` tables require a token created by a **site admin**. The `repositories`, `commits`, `contributors` and `git_refs` tables work with any user's token. The `insight_views` and `insights_dashboards` tables need Code Insights on the instance.
""",
            iconPath="/static/services/sourcegraph.png",
            docsUrl="https://posthog.com/docs/cdp/sources/sourcegraph",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="host",
                        label="Sourcegraph URL",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://sourcegraph.example.com",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="access_token",
                        label="Access token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="sgp_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error": "Invalid Sourcegraph access token. Please generate a new token and reconnect.",
            "403 Client Error": "Your Sourcegraph access token lacks the required permissions. Please check the token and try again.",
            "Sourcegraph GraphQL error: not authenticated": "Your Sourcegraph access token is not authenticated for this data. Please generate a new token and reconnect.",
            "Sourcegraph GraphQL error: must be site admin": "This table requires a site-admin access token. Please reconnect with a token created by a Sourcegraph site admin.",
            HOST_NOT_ALLOWED_ERROR: "The Sourcegraph URL is not allowed. Please use your organization's Sourcegraph instance URL.",
            RESPONSE_TOO_LARGE_ERROR: "The Sourcegraph API response was too large to sync.",
            RESPONSE_TIMEOUT_ERROR: "The Sourcegraph API response took too long to download.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.sourcegraph.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: SourcegraphSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=bool(SOURCEGRAPH_ENDPOINTS[endpoint].incremental_fields),
                supports_append=bool(SOURCEGRAPH_ENDPOINTS[endpoint].incremental_fields),
                incremental_fields=SOURCEGRAPH_ENDPOINTS[endpoint].incremental_fields,
                description=SOURCEGRAPH_ENDPOINTS[endpoint].description,
            )
            for endpoint in ENDPOINTS
        ]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: SourcegraphSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_sourcegraph_credentials(config.host, config.access_token, schema_name, team_id)

    def get_endpoint_permissions(
        self, config: SourcegraphSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        return get_sourcegraph_endpoint_permissions(config.host, config.access_token, team_id, endpoints)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[SourcegraphResumeConfig]:
        return ResumableSourceManager[SourcegraphResumeConfig](inputs, SourcegraphResumeConfig)

    def source_for_pipeline(
        self,
        config: SourcegraphSourceConfig,
        resumable_source_manager: ResumableSourceManager[SourcegraphResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return sourcegraph_source(
            host=config.host,
            access_token=config.access_token,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            team_id=inputs.team_id,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
