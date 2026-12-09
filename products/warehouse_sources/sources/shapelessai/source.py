from typing import Optional, cast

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
from products.warehouse_sources.sources.shapelessai._config import ShapelessAISourceConfig
from products.warehouse_sources.sources.shapelessai.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.shapelessai.shapelessai import (
    ShapelessAIResumeConfig,
    shapelessai_source,
    validate_credentials as validate_shapelessai_credentials,
)

SOURCE_KEY = "ShapelessAI"


@SourceRegistry.register
class ShapelessAISource(ResumableSource[ShapelessAISourceConfig, ShapelessAIResumeConfig]):
    codebase_detection = detect(
        env=("^SHAPELESS_API_KEY$",),
        npm=("shapelessai",),
    )

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # The API has one version: the OpenAPI document says `version: 1`, and only the jobs routes
    # carry a `/v1/` path segment.
    api_docs_url = "https://shapelessai.com/docs/api"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def credential_kind(self) -> str | None:
        # One brand name: the default kebab-case split would give `shapeless-a-i`.
        return "shapelessai"

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.MARKETING___EMAIL,
            keywords=["shapeless", "social media"],
            label="ShapelessAI",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your ShapelessAI API key to pull your connected social accounts, posts, agent jobs, tags and daily metrics into the PostHog Data warehouse.

Create a key under [Settings, API keys](https://shapelessai.com/studio/api-keys) in ShapelessAI. Give it only the `read` scope. The key starts with `slk_`.
""",
            iconPath="/static/warehouse-sources/shapelessai/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/shapelessai",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="slk_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized": (
                "ShapelessAI didn't accept your API key. Create a new key under Settings, API keys in "
                "ShapelessAI, then reconnect the source."
            ),
            "403 Client Error: Forbidden": (
                "Your ShapelessAI API key has no `read` scope. Create a key with the `read` scope, then "
                "reconnect the source."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.shapelessai.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: ShapelessAISourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: ShapelessAISourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_shapelessai_credentials(config.api_key)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ShapelessAIResumeConfig]:
        return ResumableSourceManager[ShapelessAIResumeConfig](inputs, ShapelessAIResumeConfig).with_namespace(
            inputs.schema_name
        )

    def source_for_pipeline(
        self,
        config: ShapelessAISourceConfig,
        resumable_source_manager: ResumableSourceManager[ShapelessAIResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return shapelessai_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
