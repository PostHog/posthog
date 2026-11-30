from typing import cast

from products.warehouse_sources.sources.revolut_business._config import RevolutBusinessSourceConfig
from products.warehouse_sources.sources.revolut_business.revolut_business import (
    AUTH_ERROR,
    MISSING_TIMESTAMP_ERROR,
    PAGING_ERROR,
    PERMISSION_ERROR,
    SANDBOX_EXPENSES_ERROR,
    STUCK_PAGE_ERROR,
    RevolutBusinessResumeConfig,
    revolut_business_source,
    validate_credentials,
)
from products.warehouse_sources.sources.revolut_business.settings import (
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    INCREMENTAL_LOOKBACK,
    READ_SCOPES,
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
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceKey,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
    source_key,
)

SOURCE_KEY = "RevolutBusiness"

_SCOPES = [f"`{scope}`" for scope in dict.fromkeys(READ_SCOPES.values())]
CAPTION = f"""Enter a Revolut Business API key to import your accounts, transactions, cards, team and accounting settings.

Create the key in the [API Console](https://developer.revolut.com/docs/guides/api-console/introduction) of the Revolut Business app, for the environment you select below. Turn off request signing for the key, because PostHog does not sign requests.

Give the key the read permission of each table you want to sync: {", ".join(_SCOPES[:-1])} and {_SCOPES[-1]}. Expenses are only available in Production.
"""


@SourceRegistry.register
class RevolutBusinessSource(ResumableSource[RevolutBusinessSourceConfig, RevolutBusinessResumeConfig]):
    codebase_detection = detect(env=("^(REVOLUT_BUSINESS|REVOLUTBUSINESS)_",))

    lists_tables_without_credentials = True
    # The `/api/1.0` path segment has never changed and the API offers no version choice.
    api_docs_url = "https://developer.revolut.com/docs/api/business"

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def connection_host_fields(self) -> list[str]:
        # `environment` picks the host the stored API key is sent to.
        return ["environment"]

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error": AUTH_ERROR,
            "403 Client Error": PERMISSION_ERROR,
            STUCK_PAGE_ERROR: PAGING_ERROR,
            MISSING_TIMESTAMP_ERROR: PAGING_ERROR,
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.revolut_business.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: RevolutBusinessSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        incremental = [name for name, fields in INCREMENTAL_FIELDS.items() if fields]
        # Incremental runs read a lookback window again, so append would store duplicates.
        return build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            merge_only=incremental,
            default_incremental_lookback_seconds=dict.fromkeys(incremental, int(INCREMENTAL_LOOKBACK.total_seconds())),
        )

    def get_endpoint_permissions(
        self,
        config: RevolutBusinessSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return {
            name: SANDBOX_EXPENSES_ERROR
            if config.environment == "sandbox" and name in ENDPOINTS and ENDPOINTS[name].production_only
            else None
            for name in endpoints
        }

    def validate_credentials(
        self,
        config: RevolutBusinessSourceConfig,
        team_id: int,
        schema_name: str | None = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_credentials(config.api_key, config.environment, schema_name)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[RevolutBusinessResumeConfig]:
        return ResumableSourceManager(inputs, RevolutBusinessResumeConfig)

    def source_for_pipeline(
        self,
        config: RevolutBusinessSourceConfig,
        resumable_source_manager: ResumableSourceManager[RevolutBusinessResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return revolut_business_source(
            api_key=config.api_key,
            environment=config.environment,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            incremental_field=inputs.incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            keywords=["revolut", "banking", "bank transactions"],
            label="Revolut Business",
            iconPath="/static/warehouse-sources/revolut_business/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/revolut-business",
            releaseStatus=ReleaseStatus.BETA,
            caption=CAPTION,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        secret=True,
                        placeholder="",
                    ),
                    SourceFieldSelectConfig(
                        name="environment",
                        label="Environment",
                        defaultValue="production",
                        required=True,
                        options=[
                            SourceFieldSelectConfigOption(label="Production", value="production"),
                            SourceFieldSelectConfigOption(label="Sandbox", value="sandbox"),
                        ],
                    ),
                ],
            ),
        )
