from typing import Optional, cast

from products.warehouse_sources.sources.openalex._config import OpenalexSourceConfig
from products.warehouse_sources.sources.openalex.openalex import (
    PERSONAL_KEY_REQUIRED_MESSAGE,
    OpenAlexResumeConfig,
    collections_access_error,
    openalex_source,
    validate_credentials as validate_openalex_credentials,
)
from products.warehouse_sources.sources.openalex.settings import ENDPOINTS, INCREMENTAL_FIELDS, OPENALEX_ENDPOINTS
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)

# Endpoints whose table can be narrowed with an OpenAlex filter expression, mapped to the
# config field holding it.
FILTERABLE_ENDPOINTS: dict[str, str] = {
    name: endpoint.filter_config_field
    for name, endpoint in OPENALEX_ENDPOINTS.items()
    if endpoint.filter_config_field is not None
}

PERSONAL_KEY_ENDPOINTS = frozenset(name for name, endpoint in OPENALEX_ENDPOINTS.items() if endpoint.needs_personal_key)


@SourceRegistry.register
class OpenalexSource(ResumableSource[OpenalexSourceConfig, OpenAlexResumeConfig]):
    codebase_detection = detect(env=("^OPENALEX_",), pypi=("pyalex",))

    lists_tables_without_credentials = True  # static endpoint catalog, safe for public docs
    # OpenAlex serves a single unversioned API at api.openalex.org: no version path segment,
    # header or param, so there is nothing to pin.
    api_docs_url = "https://developers.openalex.org/api-reference/introduction"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.OPENALEX

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Listed before the general 401, because the first matching entry gives the message.
            "401 Client Error: Unauthorized for url: https://api.openalex.org/collections": PERSONAL_KEY_REQUIRED_MESSAGE,
            "401 Client Error: Unauthorized for url: https://api.openalex.org": "Your OpenAlex API key is invalid or expired. Create a new key at openalex.org/settings/api and reconnect.",
            "403 Client Error: Forbidden for url: https://api.openalex.org": "OpenAlex rejected this request as needing a paid plan. Check that your filters only use fields your OpenAlex plan includes.",
            "400 Client Error: Bad Request for url: https://api.openalex.org": "OpenAlex rejected the request. Check that your filter expressions use valid OpenAlex filter fields.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.openalex.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: OpenalexSourceConfig,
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
            should_sync_default=dict.fromkeys(PERSONAL_KEY_ENDPOINTS, False),
        )

    def get_endpoint_permissions(
        self, config: OpenalexSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        # An organization key reads every other table, so only the collection tables are probed.
        checked = [endpoint for endpoint in endpoints if endpoint in PERSONAL_KEY_ENDPOINTS]
        reason = collections_access_error(config.api_key) if checked else None
        return {endpoint: reason if endpoint in checked else None for endpoint in endpoints}

    def validate_credentials(
        self,
        config: OpenalexSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        filters = {endpoint: self._filter_for(config, endpoint) for endpoint in FILTERABLE_ENDPOINTS}
        return validate_openalex_credentials(config.api_key, filters)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[OpenAlexResumeConfig]:
        return ResumableSourceManager[OpenAlexResumeConfig](inputs, OpenAlexResumeConfig)

    def source_for_pipeline(
        self,
        config: OpenalexSourceConfig,
        resumable_source_manager: ResumableSourceManager[OpenAlexResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return openalex_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            entity_filter=self._filter_for(config, inputs.schema_name),
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )

    @staticmethod
    def _filter_for(config: OpenalexSourceConfig, endpoint: str) -> Optional[str]:
        field_name = FILTERABLE_ENDPOINTS.get(endpoint)
        if field_name is None:
            return None
        value = getattr(config, field_name, None)
        return value if isinstance(value, str) else None

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.OPENALEX,
            category=DataWarehouseSourceCategory.ANALYTICS,
            label="OpenAlex",
            caption="""Enter your OpenAlex API key to pull scholarly metadata into the PostHog Data warehouse.

Keys are free and take about a minute to create at [openalex.org/settings/api](https://openalex.org/settings/api).

OpenAlex indexes over 300 million works and 120 million authors, which is more than a free key's daily allowance covers. Use the filter fields to narrow the works, authors, awards and locations tables to the records you care about, for example `authorships.institutions.lineage:i27837315` for one institution's papers. The [filtering guide](https://developers.openalex.org/guides/filtering) lists the available filter fields. Leave a filter blank to sync the whole entity.""",
            iconPath="/static/services/openalex.png",
            docsUrl="https://posthog.com/docs/cdp/sources/openalex",
            releaseStatus=ReleaseStatus.BETA,
            keywords=["research", "scholarly", "citations", "publications"],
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
                    SourceFieldInputConfig(
                        name="works_filter",
                        sync_setting=True,
                        label="Works filter (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="authorships.institutions.lineage:i27837315",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="authors_filter",
                        sync_setting=True,
                        label="Authors filter (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="last_known_institutions.id:i27837315",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="awards_filter",
                        sync_setting=True,
                        label="Awards filter (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="funder.id:f4320306076",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="locations_filter",
                        sync_setting=True,
                        label="Locations filter (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="source_id:S4306400194",
                        secret=False,
                    ),
                ],
            ),
        )
