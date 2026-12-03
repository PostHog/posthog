from typing import Optional, cast

from products.warehouse_sources.sources.expo._config import ExpoSourceConfig
from products.warehouse_sources.sources.expo.expo import (
    EXPO_GRAPHQL_URL,
    OBSERVE_NOT_IN_PLAN_ERROR,
    PROJECT_NOT_FOUND_ERROR,
    REPEATED_CURSOR_ERROR,
    ExpoResumeConfig,
    expo_source,
    validate_credentials as validate_expo_credentials,
)
from products.warehouse_sources.sources.expo.settings import (
    DEFAULT_INCREMENTAL_LOOKBACK_SECONDS,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    SHOULD_SYNC_DEFAULT,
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
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)


@SourceRegistry.register
class ExpoSource(ResumableSource[ExpoSourceConfig, ExpoResumeConfig]):
    codebase_detection = detect(
        env=("^EXPO_",),
        npm=("expo", "eas-cli", "expo-server-sdk"),
        pypi=("exponent-server-sdk",),
        rubygems=("exponent-server-sdk",),
    )

    api_docs_url = "https://docs.expo.dev/accounts/programmatic-access/"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.EXPO

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        unknown_project = (
            "Expo cannot find the configured project. Run `eas project:info` to check the project ID, "
            "then reconnect the source with the correct ID."
        )
        return {
            "401 Client Error: Unauthorized for url: https://api.expo.dev": "Expo rejected this access token. Create a new one at expo.dev under Access tokens and reconnect the source.",
            "Expo API error: Entity not authorized": "This access token cannot read the configured project. Check the project ID and the token's account.",
            # Expo's GraphQL error when the project ID is wrong or the project was deleted.
            "Expo API error: Experience with id": unknown_project,
            PROJECT_NOT_FOUND_ERROR: unknown_project,
            OBSERVE_NOT_IN_PLAN_ERROR: "This Expo account's plan does not include Expo Observe. Upgrade the plan, or turn off the Observe tables.",
            # A retry resumes from the saved cursor and gets the same repeat, so it can never pass.
            REPEATED_CURSOR_ERROR: "Expo returned the same page of results twice, so the sync stopped to avoid reading the same rows again. Reset the table to start the sync from the beginning.",
        }

    def get_retryable_errors(self) -> set[str]:
        # `_run_query` POSTs, and the shared session only retries GET/HEAD/OPTIONS, so a 5xx from
        # Expo surfaces as a plain `HTTPError`. It is a transient outage that a later Temporal
        # attempt clears. Match the full status text so a 4xx on the same URL is still reported.
        return {
            f"500 Server Error: Internal Server Error for url: {EXPO_GRAPHQL_URL}",
            f"502 Server Error: Bad Gateway for url: {EXPO_GRAPHQL_URL}",
            f"503 Server Error: Service Unavailable for url: {EXPO_GRAPHQL_URL}",
            f"504 Server Error: Gateway Timeout for url: {EXPO_GRAPHQL_URL}",
        }

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.EXPO,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="Expo (EAS)",
            caption="""Enter an Expo access token and a project ID to sync your EAS builds, store submissions, updates, and workflow runs into the PostHog Data warehouse, including build duration, queue time, and failure reasons. Projects that use Expo Observe can also sync error reports and update download statistics.

Create a personal access token at [expo.dev under Access tokens](https://expo.dev/settings/access-tokens), or use a robot user's token for an account-owned integration.

Find the project ID by running `eas project:info`, or in the project's page on expo.dev. One source syncs one project, so add a source per project you want to track.""",
            iconPath="/static/services/expo.png",
            docsUrl="https://posthog.com/docs/cdp/sources/expo",
            keywords=["eas", "react native", "mobile builds"],
            releaseStatus=ReleaseStatus.GA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="access_token",
                        label="Access token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                        caption="A personal or robot access token, created at expo.dev under Access tokens.",
                    ),
                    SourceFieldInputConfig(
                        name="project_id",
                        label="Project ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="12345678-1234-1234-1234-123456789012",
                        secret=False,
                        caption="Run `eas project:info` to see this, or copy it from the project page on expo.dev.",
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.expo.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: ExpoSourceConfig,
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
            # Late errors rely on the lookback and on merge dedupe, which append does not have.
            merge_only=("observe_errors",),
            should_sync_default=SHOULD_SYNC_DEFAULT,
            default_incremental_lookback_seconds=DEFAULT_INCREMENTAL_LOOKBACK_SECONDS,
        )

    def validate_credentials(
        self,
        config: ExpoSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_expo_credentials(config.access_token, config.project_id)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ExpoResumeConfig]:
        return ResumableSourceManager[ExpoResumeConfig](inputs, ExpoResumeConfig)

    def source_for_pipeline(
        self,
        config: ExpoSourceConfig,
        resumable_source_manager: ResumableSourceManager[ExpoResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name not in ENDPOINTS:
            raise ValueError(f"Unknown Expo endpoint: {inputs.schema_name}")

        return expo_source(
            access_token=config.access_token,
            project_id=config.project_id,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
