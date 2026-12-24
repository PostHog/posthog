from typing import Optional, cast

from products.warehouse_sources.sources.pganalyze._config import PgAnalyzeSourceConfig
from products.warehouse_sources.sources.pganalyze.pganalyze import (
    pganalyze_source,
    validate_credentials as validate_pganalyze_credentials,
)
from products.warehouse_sources.sources.pganalyze.settings import ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.sdk import (
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    SimpleSource,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    detect,
)


@SourceRegistry.register
class PgAnalyzeSource(SimpleSource[PgAnalyzeSourceConfig]):
    codebase_detection = detect(env=("^PGA_API_KEY$", "^PGA_API_SYSTEM_ID$"))

    api_docs_url = "https://pganalyze.com/docs/api"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.PGANALYZE

    @property
    def connection_host_fields(self) -> list[str]:
        return ["api_url"]

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error": "pganalyze authentication failed. Please check your API token.",
            "403 Client Error": "pganalyze authentication failed. Please check your API token.",
            "Invalid pganalyze API token": "pganalyze authentication failed. Please check your API token and organization slug.",
        }

    def get_retryable_errors(self) -> set[str]:
        # A response body cut off mid-stream surfaces as urllib3's "Response ended prematurely" or
        # "Connection broken: ..." (wrapped in `ChunkedEncodingError`) once `_post_graphql`'s own
        # retries run out.
        return {
            "Response ended prematurely",
            "Connection broken:",
        }

    def get_schemas(
        self,
        config: PgAnalyzeSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=bool(INCREMENTAL_FIELDS.get(endpoint)),
                supports_append=bool(INCREMENTAL_FIELDS.get(endpoint)),
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
            )
            for endpoint in list(ENDPOINTS)
        ]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: PgAnalyzeSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_pganalyze_credentials(
            api_key=config.api_key,
            organization_slug=config.organization_slug,
            api_url=config.api_url,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.PGANALYZE,
            category=DataWarehouseSourceCategory.ENGINEERING___MONITORING,
            label="pganalyze",
            caption="Connect pganalyze to sync Postgres performance issues, query stats, and server metadata into the PostHog Data warehouse.",
            iconPath="/static/services/pganalyze.svg",
            docsUrl="https://posthog.com/docs/cdp/sources/pganalyze",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="Read-only pganalyze API key",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="organization_slug",
                        label="Organization slug",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="your-organization-slug",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="api_url",
                        label="API URL (optional, for self-hosted Enterprise Server)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="https://app.pganalyze.com/graphql",
                        secret=False,
                    ),
                ],
            ),
        )

    def source_for_pipeline(self, config: PgAnalyzeSourceConfig, inputs: SourceInputs) -> SourceResponse:
        return pganalyze_source(
            api_key=config.api_key,
            api_url=config.api_url,
            organization_slug=config.organization_slug,
            endpoint_name=inputs.schema_name,
            logger=inputs.logger,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
