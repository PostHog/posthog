from typing import Optional, cast

from products.warehouse_sources.sources.safebase._config import SafeBaseSourceConfig
from products.warehouse_sources.sources.safebase.safebase import (
    SafeBaseResumeConfig,
    safebase_source,
    validate_credentials as validate_safebase_credentials,
)
from products.warehouse_sources.sources.safebase.settings import (
    ACCOUNTS_LIMIT_ERROR,
    ACCOUNTS_LIMIT_MESSAGE,
    AUTH_ERROR,
    ENDPOINTS,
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

SOURCE_KEY = "SafeBase"


@SourceRegistry.register
class SafeBaseSource(ResumableSource[SafeBaseSourceConfig, SafeBaseResumeConfig]):
    codebase_detection = detect(env=("^SAFEBASE_",))

    api_docs_url = "https://docs.safebase.io/reference"

    lists_tables_without_credentials = True

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.SALES,
            keywords=["trust center"],
            label="SafeBase",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your SafeBase API key to pull your Trust Center access requests and accounts into the PostHog Data warehouse.

Create an API key in SafeBase with the `accounts:view` scope. The source only reads data, so the key needs no other scopes.
""",
            iconPath="/static/warehouse-sources/safebase/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/safebase",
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

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.safebase.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: SafeBaseSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, {}, names)

    def validate_credentials(
        self,
        config: SafeBaseSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_safebase_credentials(config.api_key)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://app.safebase.io": AUTH_ERROR,
            "403 Client Error: Forbidden for url: https://app.safebase.io": AUTH_ERROR,
            ACCOUNTS_LIMIT_ERROR: ACCOUNTS_LIMIT_MESSAGE,
        }

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[SafeBaseResumeConfig]:
        return ResumableSourceManager[SafeBaseResumeConfig](inputs, SafeBaseResumeConfig)

    def source_for_pipeline(
        self,
        config: SafeBaseSourceConfig,
        resumable_source_manager: ResumableSourceManager[SafeBaseResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return safebase_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            logger=inputs.logger,
        )
