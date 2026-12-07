from typing import Optional, cast

from products.warehouse_sources.sources.gemini._config import GeminiSourceConfig
from products.warehouse_sources.sources.gemini.gemini import (
    GEMINI_HOST,
    GeminiResumeConfig,
    gemini_source,
    validate_credentials as validate_gemini_credentials,
)
from products.warehouse_sources.sources.gemini.settings import ENDPOINTS, INCREMENTAL_FIELDS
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

SOURCE_KEY = "Gemini"


@SourceRegistry.register
class GeminiSource(ResumableSource[GeminiSourceConfig, GeminiResumeConfig]):
    codebase_detection = detect(
        env=("^GEMINI_API_KEY$", "^GOOGLE_API_KEY$"),
        pypi=("google-genai", "google-generativeai"),
        npm=("@google/genai", "@google/generative-ai"),
    )

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # The Gemini API has two channels: `v1` (stable) and `v1beta` (early features). The SDKs
    # default to `v1` since their November 2026 releases, and `v1` lists models, files, batches,
    # file search stores and documents with the same shapes as `v1beta`, so the source pins `v1`.
    # Explicit context caching is still `v1beta` only, so the cached_contents table alone calls
    # `v1beta` (see `api_version_override` in settings.py).
    supported_versions = ("v1",)
    default_version = "v1"
    api_docs_url = "https://aistudio.google.com/api-reference/api-versions"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            keywords=["google ai studio", "generative ai", "llm"],
            label="Google Gemini",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter a Gemini API key to pull the models, files, context caches, batch jobs and file search stores of its Google Cloud project into the PostHog Data warehouse.

Create a key on the [API keys](https://aistudio.google.com/app/apikey) page of Google AI Studio. If the key has API restrictions, allow the Generative Language API.

The Gemini API doesn't report usage or costs. That data is in Google Cloud billing.
""",
            iconPath="/static/warehouse-sources/gemini/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/gemini",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="AIza...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        invalid_key = (
            "Google didn't accept your Gemini API key. Create a new key in Google AI Studio, then reconnect the source."
        )
        return {
            # Google answers 400 API_KEY_INVALID for a deleted or unknown key.
            f"400 Client Error: Bad Request for url: {GEMINI_HOST}": invalid_key,
            f"401 Client Error: Unauthorized for url: {GEMINI_HOST}": invalid_key,
            f"403 Client Error: Forbidden for url: {GEMINI_HOST}": (
                "Your Gemini API key can't call the Generative Language API. Allow that API in the key's "
                "restrictions in Google Cloud, then reconnect the source."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.gemini.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: GeminiSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: GeminiSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_gemini_credentials(config.api_key, self.resolve_api_version(api_version))

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[GeminiResumeConfig]:
        return ResumableSourceManager[GeminiResumeConfig](inputs, GeminiResumeConfig).with_namespace(inputs.schema_name)

    def source_for_pipeline(
        self,
        config: GeminiSourceConfig,
        resumable_source_manager: ResumableSourceManager[GeminiResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return gemini_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            api_version=self.resolve_api_version(inputs.api_version),
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
        )
