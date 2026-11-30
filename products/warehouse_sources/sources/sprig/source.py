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
from products.warehouse_sources.sources.sprig._config import SprigSourceConfig
from products.warehouse_sources.sources.sprig.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.sprig.sprig import (
    SprigResumeConfig,
    sprig_source,
    validate_credentials as validate_sprig_credentials,
)


@SourceRegistry.register
class SprigSource(ResumableSource[SprigSourceConfig, SprigResumeConfig]):
    codebase_detection = detect(
        script_hosts=("cdn.sprig.com",),
        npm=("@sprig-technologies/sprig-browser", "react-native-userleap"),
        cocoapods=("UserLeapKit",),
        maven=("com.userleap:userleap-android-sdk",),
        pub=("sprig_flutter_plugin",),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    api_docs_url = "https://docs.sprig.com/reference/sprig-api/overview"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.SPRIG

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.SPRIG,
            category=DataWarehouseSourceCategory.ANALYTICS,
            label="Sprig",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Sprig API key to automatically pull your survey and response data into the PostHog Data warehouse.

Find your API key under **Integrations > Enrichment > Data Import API** in Sprig (Admin or Developer role required). Free/Starter plans need to contact [support@sprig.com](mailto:support@sprig.com) to enable API access first.""",
            iconPath="/static/services/sprig.png",
            docsUrl="https://posthog.com/docs/cdp/sources/sprig",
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
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://api.sprig.com": "Your Sprig API key is invalid or has been revoked. Create a new API key in Sprig under Integrations > Enrichment > Data Import API, then reconnect.",
            "403 Client Error: Forbidden for url: https://api.sprig.com": "Your Sprig API key does not have permission to read this data. Check the key's environment/permissions in Sprig, then reconnect.",
        }

    def get_retryable_errors(self) -> set[str]:
        # Temporal retries a refused redirect, so each attempt logs at warning, not as an exception.
        return set(self.get_retry_exhausted_errors())

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # The REST client refuses every 3xx. That stays retryable (#101797): it is a vendor edge
        # condition the customer cannot fix, so it must not disable the schema.
        return {
            "Unexpected redirect (": "Sprig answered the API request with a redirect. PostHog does not follow redirects, so your API key is only sent to Sprig's API host. This is usually temporary, and the next scheduled sync will try again. If it keeps happening, contact Sprig support.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.sprig.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: SprigSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: SprigSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        if validate_sprig_credentials(config.api_key):
            return True, None

        return False, "Invalid Sprig API key"

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[SprigResumeConfig]:
        return ResumableSourceManager[SprigResumeConfig](inputs, SprigResumeConfig)

    def source_for_pipeline(
        self,
        config: SprigSourceConfig,
        resumable_source_manager: ResumableSourceManager[SprigResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return sprig_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
