from datetime import timedelta
from typing import Optional, cast

from products.warehouse_sources.sources.perform_media._config import PerformMediaSourceConfig
from products.warehouse_sources.sources.perform_media.perform_media import (
    PerformMediaResumeConfig,
    perform_media_source,
    validate_credentials as validate_perform_media_credentials,
)
from products.warehouse_sources.sources.perform_media.settings import (
    ENDPOINTS,
    HISTORY_DAYS,
    INCREMENTAL_FIELDS,
    LOOKBACK,
    MERGE_ONLY,
)
from products.warehouse_sources.sources.sdk import (
    NOT_DETECTABLE,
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
    source_key,
)

SOURCE_KEY = "PerformMedia"

_REJECTED_TOKEN = (
    "Perform Media rejected the access token. Ask your Perform Media account manager for a new one, then "
    "reconnect the source."
)


@SourceRegistry.register
class PerformMediaSource(ResumableSource[PerformMediaSourceConfig, PerformMediaResumeConfig]):
    codebase_detection = NOT_DETECTABLE

    lists_tables_without_credentials = True
    # The reports API has one version, the `/v1/` path segment, and documents no other.
    api_docs_url = "https://performmedia.com/reports-api-generate-custom-report-requests/"

    history_lookback = timedelta(days=HISTORY_DAYS)

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.ADVERTISING,
            keywords=["performmedia", "perform media ads"],
            label="Perform Media",
            caption="""Sync daily campaign, ad group, ad and keyword reports from Perform Media, with spend, impressions, clicks, conversions, conversion value, CPC, CPM and CPA.

Ask your Perform Media account manager for a Reports API access token. The first sync reads the last year, the longest the API allows. Each later sync re-reads the last 14 days so late conversions land; you can change that window per table in its sync settings.

To sync several advertiser accounts, add one source per account's access token.
""",
            iconPath="/static/warehouse-sources/perform_media/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/perform-media",
            releaseStatus=ReleaseStatus.ALPHA,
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
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://campaigns.performmedia.com": _REJECTED_TOKEN,
            "403 Client Error: Forbidden for url: https://campaigns.performmedia.com": _REJECTED_TOKEN,
            "400 Client Error: Bad Request for url: https://campaigns.performmedia.com": (
                "Perform Media rejected the report request. Contact PostHog support with the name of the table."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.perform_media.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: PerformMediaSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(
            ENDPOINTS, INCREMENTAL_FIELDS, names, merge_only=MERGE_ONLY, default_incremental_lookback_seconds=LOOKBACK
        )

    def validate_credentials(
        self,
        config: PerformMediaSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_perform_media_credentials(config.access_token)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PerformMediaResumeConfig]:
        return ResumableSourceManager[PerformMediaResumeConfig](inputs, PerformMediaResumeConfig)

    def source_for_pipeline(
        self,
        config: PerformMediaSourceConfig,
        resumable_source_manager: ResumableSourceManager[PerformMediaResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return perform_media_source(
            access_token=config.access_token,
            endpoint=inputs.schema_name,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            history_start=inputs.history_start,
        )
