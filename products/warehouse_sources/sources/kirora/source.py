from typing import Optional, cast

from products.warehouse_sources.sources.kirora._config import KiroraSourceConfig
from products.warehouse_sources.sources.kirora.kirora import (
    KiroraResumeConfig,
    endpoint_permissions,
    kirora_source,
    validate_credentials as validate_kirora_credentials,
)
from products.warehouse_sources.sources.kirora.settings import (
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    INCREMENTAL_LOOKBACK_SECONDS,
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

SOURCE_KEY = "Kirora"


@SourceRegistry.register
class KiroraSource(ResumableSource[KiroraSourceConfig, KiroraResumeConfig]):
    codebase_detection = detect(
        env=("^KIRORA_API_KEY$",),
        npm=("@kirora/web", "@kirora/node"),
        composer=("kirora/kirora-php", "kirora/kirora-laravel"),
        cocoapods=("Kirora",),
        swiftpm=("github.com/kiroratech/kirora-ios",),
    )

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # The API has one version, the `/v1/` path segment, and the OpenAPI document has no other.
    api_docs_url = "https://kirora.io/docs/api"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.MARKETING___EMAIL,
            label="Kirora",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter a Kirora API key to pull your contacts, events, messages, campaigns, journeys, templates, forms and sending setup into the PostHog Data warehouse.

Create an integration key in the Kirora dashboard under **Developer**, **API keys**. Give it the `read` scope of each table you want to sync, for example `contacts:read`, `events:read` and `messages:read`. The key starts with `kirora_`. If the key has an IP allowlist, add the PostHog IP addresses to it.
""",
            iconPath="/static/warehouse-sources/kirora/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/kirora",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="kirora_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://api.kirora.io": (
                "Kirora didn't accept your API key. It may be revoked or expired. Create a new key in Kirora, "
                "then reconnect the source."
            ),
            "403 Client Error: Forbidden for url: https://api.kirora.io": (
                "Kirora refused your API key for this table. Add the table's `read` scope to the key, and "
                "if the key has an IP allowlist, add the PostHog IP addresses to it. Or turn the table off."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.kirora.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: KiroraSourceConfig,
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
            default_incremental_lookback_seconds=INCREMENTAL_LOOKBACK_SECONDS,
        )

    def get_endpoint_permissions(
        self,
        config: KiroraSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return endpoint_permissions(config.api_key, endpoints)

    def validate_credentials(
        self,
        config: KiroraSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_kirora_credentials(config.api_key)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[KiroraResumeConfig]:
        return ResumableSourceManager[KiroraResumeConfig](inputs, KiroraResumeConfig).with_namespace(inputs.schema_name)

    def source_for_pipeline(
        self,
        config: KiroraSourceConfig,
        resumable_source_manager: ResumableSourceManager[KiroraResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return kirora_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
