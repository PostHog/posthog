from typing import Optional, cast

from products.warehouse_sources.sources.asana._config import AsanaSourceConfig
from products.warehouse_sources.sources.asana.asana import (
    AsanaResumeConfig,
    asana_source,
    validate_credentials as validate_asana_credentials,
)
from products.warehouse_sources.sources.asana.settings import ENDPOINTS, INCREMENTAL_FIELDS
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


@SourceRegistry.register
class AsanaSource(ResumableSource[AsanaSourceConfig, AsanaResumeConfig]):
    codebase_detection = detect(
        env=("^ASANA_",),
        npm=("asana",),
        pypi=("asana",),
        composer=("asana/asana",),
        maven=("com.asana:asana",),
        rubygems=("asana", "omniauth-asana"),
    )

    supported_versions = ("1.0",)
    default_version = "1.0"
    api_docs_url = "https://developers.asana.com/reference/rest-api-reference"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.ASANA

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.ASANA,
            category=DataWarehouseSourceCategory.PRODUCTIVITY,
            label="Asana",
            releaseStatus=ReleaseStatus.GA,
            caption="""Enter an Asana personal access token to pull your Asana data into the PostHog Data warehouse.

You can create a personal access token from the [developer console](https://app.asana.com/0/my-apps).

Grant these read scopes so every table can sync:
- `workspaces:read`
- `users:read`
- `projects:read`
- `tasks:read`
- `stories:read`
- `goals:read`
- `time_tracking_entries:read`
- `tags:read`
- `teams:read`
- `custom_fields:read`
- `team_memberships:read`
- `portfolios:read`
- `time_tracking_categories:read`

The `allocations` table has no read scope of its own, so it needs a token with full access (the `default` scope). Skip it if your token is scoped.

The AI Studio usage tables (`ai_studio_runs`, `ai_studio_seats`) additionally need the `admin.ai_studio_usage:read` scope on an AI Studio-licensed organization. Skip them if you don't use AI Studio.
""",
            iconPath="/static/services/asana.png",
            docsUrl="https://posthog.com/docs/cdp/sources/asana",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="access_token",
                        label="Personal access token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="1/12345...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.asana.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://app.asana.com": "Your Asana token is invalid or expired. Please generate a new personal access token and reconnect.",
            "403 Client Error: Forbidden for url: https://app.asana.com": "Your Asana token is missing the required read scopes. Please grant the scopes listed in the connection form and reconnect.",
            # Asana returns 402 for any endpoint that is gated to premium organizations/workspaces
            # (e.g. Goals), independent of the token's scopes.
            "402 Client Error: Payment Required for url: https://app.asana.com": "This table needs an Asana plan that includes the requested feature (for example, Goals requires a paid Asana tier). Upgrade your Asana plan, or turn off the affected table, then resync.",
        }

    def get_schemas(
        self,
        config: AsanaSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self, config: AsanaSourceConfig, team_id: int, schema_name: Optional[str] = None, api_version: str | None = None
    ) -> tuple[bool, str | None]:
        if validate_asana_credentials(config.access_token):
            return True, None

        return False, "Invalid Asana personal access token"

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[AsanaResumeConfig]:
        return ResumableSourceManager[AsanaResumeConfig](inputs, AsanaResumeConfig)

    def source_for_pipeline(
        self,
        config: AsanaSourceConfig,
        resumable_source_manager: ResumableSourceManager[AsanaResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return asana_source(
            access_token=config.access_token,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            db_incremental_field_last_value=None,  # every Asana endpoint is full refresh
        )
