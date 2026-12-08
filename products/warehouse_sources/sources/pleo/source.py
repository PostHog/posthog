from typing import Optional, cast

from products.warehouse_sources.sources.pleo._config import PleoSourceConfig
from products.warehouse_sources.sources.pleo.pleo import (
    PleoResumeConfig,
    pleo_source,
    validate_credentials as validate_pleo_credentials,
)
from products.warehouse_sources.sources.pleo.settings import (
    ACCOUNTING_ENTRIES,
    ACCOUNTING_ENTRIES_LOOKBACK_SECONDS,
    DESCRIPTIONS,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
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

SOURCE_KEY = "Pleo"


@SourceRegistry.register
class PleoSource(ResumableSource[PleoSourceConfig, PleoResumeConfig]):
    codebase_detection = NOT_DETECTABLE

    lists_tables_without_credentials = True
    # Pleo versions each path (`/v1/...`, `/v2/...`), not the API as a whole.
    api_docs_url = "https://developers.pleo.io/reference"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            label="Pleo",
            releaseStatus=ReleaseStatus.BETA,
            keywords=["expenses", "company cards", "spend management"],
            caption="""Import your Pleo expenses, card spend and bookkeeping data with a Pleo API key.

API keys are not on by default: ask Pleo Support or your Customer Success Manager to enable them for your organisation. Then an admin or bookkeeper creates a key in the Pleo web app under **Settings → API Keys**.

Give the key these read scopes: `companies:read` (needed for every table), `accounting-entries:read`, `users:read`, `team:read`, `tag-groups:read`, `vendors:read`, `tax-codes:read` and `accounts:read`. You only need the scopes of the tables you sync.""",
            iconPath="/static/warehouse-sources/pleo/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/pleo",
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
            "401 Client Error: Unauthorized for url: https://external.pleo.io": "Pleo rejected the API key. It may have expired: create a new key in Pleo, then reconnect the source.",
            "403 Client Error: Forbidden for url: https://external.pleo.io": "Your Pleo API key is missing the read scope for this table. Create a key with that scope, then reconnect the source.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.pleo.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: PleoSourceConfig,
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
            merge_only=(ACCOUNTING_ENTRIES,),
            descriptions=DESCRIPTIONS,
            default_incremental_lookback_seconds={ACCOUNTING_ENTRIES: ACCOUNTING_ENTRIES_LOOKBACK_SECONDS},
        )

    def validate_credentials(
        self,
        config: PleoSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_pleo_credentials(config.api_key)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PleoResumeConfig]:
        return ResumableSourceManager[PleoResumeConfig](inputs, PleoResumeConfig)

    def source_for_pipeline(
        self,
        config: PleoSourceConfig,
        resumable_source_manager: ResumableSourceManager[PleoResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return pleo_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
