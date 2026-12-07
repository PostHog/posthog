from typing import Optional, cast

from products.warehouse_sources.sources.manus._config import ManusSourceConfig
from products.warehouse_sources.sources.manus.manus import (
    ManusResumeConfig,
    manus_source,
    validate_credentials as validate_manus_credentials,
)
from products.warehouse_sources.sources.manus.settings import ENDPOINTS, INCREMENTAL_FIELDS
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

SOURCE_KEY = "Manus"


@SourceRegistry.register
class ManusSource(ResumableSource[ManusSourceConfig, ManusResumeConfig]):
    # Manus has no official SDK package. Its docs name the key variable MANUS_API_KEY.
    codebase_detection = detect(env=("^MANUS_API_KEY$",))

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # Manus versions the API in the URL path. v2 is the current version.
    supported_versions = ("v2",)
    default_version = "v2"
    api_docs_url = "https://open.manus.ai/docs/v2/introduction"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.PRODUCTIVITY,
            keywords=["manus ai", "ai agent"],
            label="Manus",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Manus API key to pull your tasks, projects, artifacts, skills, agents and credit usage into the PostHog Data warehouse.

Create a key on the [Developers settings](https://manus.im/app#settings/developers) page in Manus. Copy the key when you create it, because Manus shows it only one time.
""",
            iconPath="/static/warehouse-sources/manus/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/manus",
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
            "401 Client Error: Unauthorized for url: https://api.manus.ai": (
                "Manus didn't accept your API key. Create a new key in the Developers settings of Manus, "
                "then reconnect the source."
            ),
            "403 Client Error: Forbidden for url: https://api.manus.ai": (
                "Your Manus API key can't read this table. Turn off the table, or use a key of a user "
                "who has access to it."
            ),
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.manus.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: ManusSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names)

    def validate_credentials(
        self,
        config: ManusSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_manus_credentials(config.api_key, self.resolve_api_version(api_version))

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ManusResumeConfig]:
        return ResumableSourceManager[ManusResumeConfig](inputs, ManusResumeConfig).with_namespace(inputs.schema_name)

    def source_for_pipeline(
        self,
        config: ManusSourceConfig,
        resumable_source_manager: ResumableSourceManager[ManusResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return manus_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            api_version=self.resolve_api_version(inputs.api_version),
        )
