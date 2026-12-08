from typing import Optional, cast

from products.warehouse_sources.sources.hail._config import HailSourceConfig
from products.warehouse_sources.sources.hail.hail import (
    HailResumeConfig,
    hail_events_source,
    validate_credentials as validate_hail_credentials,
)
from products.warehouse_sources.sources.hail.settings import (
    ENDPOINTS,
    EVENTS,
    EVENTS_INCREMENTAL_LOOKBACK_SECONDS,
    HAIL_API_BASE_URL,
    INCREMENTAL_FIELDS,
)
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceKey,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
    source_key,
)

SOURCE_KEY = "Hail"


@SourceRegistry.register
class HailSource(ResumableSource[HailSourceConfig, HailResumeConfig]):
    codebase_detection = detect(pypi=("hail-sdk",), env=("^HAIL_API_KEY$",))

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # Hail serves every route under /v1 and has never offered a second version.
    api_docs_url = "https://hail.so/docs/api/list_events_v1_events_get"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.COMMUNICATION,
            keywords=["hail.so", "ai agent", "voice", "sms"],
            label="Hail",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Hail API key to pull the call, SMS and email events of your Hail workspace into the PostHog Data warehouse.

Create a key under **API keys** in the [Hail console](https://hail.so/console). The table holds event metadata only. It doesn't hold message content.
""",
            iconPath="/static/warehouse-sources/hail/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/hail",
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
            f"401 Client Error: Unauthorized for url: {HAIL_API_BASE_URL}": (
                "Hail didn't accept your API key. Create a new key in the Hail console, then reconnect the source."
            ),
            f"403 Client Error: Forbidden for url: {HAIL_API_BASE_URL}": (
                "Your Hail API key can't read events. Use a key with full access to the workspace."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.hail.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: HailSourceConfig,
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
            default_incremental_lookback_seconds={EVENTS: EVENTS_INCREMENTAL_LOOKBACK_SECONDS},
        )

    def validate_credentials(
        self,
        config: HailSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_hail_credentials(config.api_key)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[HailResumeConfig]:
        return ResumableSourceManager[HailResumeConfig](inputs, HailResumeConfig)

    def source_for_pipeline(
        self,
        config: HailSourceConfig,
        resumable_source_manager: ResumableSourceManager[HailResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        if inputs.schema_name != EVENTS:
            raise ValueError(f"Unknown Hail schema '{inputs.schema_name}'")
        return hail_events_source(
            api_key=config.api_key,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
