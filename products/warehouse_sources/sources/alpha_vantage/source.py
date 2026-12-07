from collections.abc import Callable
from typing import Optional, cast

from products.warehouse_sources.sources.alpha_vantage._config import AlphaVantageSourceConfig
from products.warehouse_sources.sources.alpha_vantage.alpha_vantage import (
    INDEX_SYMBOLS_ERROR,
    TRANSCRIPT_QUARTER_ERROR,
    alpha_vantage_source,
    validate_credentials as validate_alpha_vantage_credentials,
    validate_index_symbols,
    validate_symbols,
    validate_transcript_quarter,
)
from products.warehouse_sources.sources.alpha_vantage.settings import ALPHA_VANTAGE_ENDPOINTS
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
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
class AlphaVantageSource(SimpleSource[AlphaVantageSourceConfig]):
    codebase_detection = detect(env=("^(ALPHA_VANTAGE|ALPHAVANTAGE)_",), pypi=("alpha-vantage",))

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    api_docs_url = "https://www.alphavantage.co/documentation/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.ALPHAVANTAGE

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Alpha Vantage returns HTTP 200 with an "Information" envelope when the daily quota is
            # exhausted or the dataset is premium-only; retrying within the same run can never satisfy
            # it, so fail fast. The next scheduled sync retries once the quota resets.
            "Alpha Vantage API error [rate_limit_or_premium]": "Alpha Vantage returned a rate-limit or premium-only message. The free tier is limited to ~25 requests/day and some datasets require a paid plan. Wait for the quota to reset or upgrade your plan, then resync.",
            "Alpha Vantage API error [unexpected_response]": "Alpha Vantage returned an unexpected response. Please try again later.",
            TRANSCRIPT_QUARTER_ERROR: TRANSCRIPT_QUARTER_ERROR,
            INDEX_SYMBOLS_ERROR: INDEX_SYMBOLS_ERROR,
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.alpha_vantage.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: AlphaVantageSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Only the functions carrying a server-side time filter can sync incrementally, and none
        # supports append. See `incremental_fields` in settings.py for why.
        schemas = [
            SourceSchema(
                name=endpoint.name,
                supports_incremental=bool(endpoint.incremental_fields),
                supports_append=False,
                incremental_fields=endpoint.incremental_fields,
                detected_primary_keys=endpoint.primary_keys,
                should_sync_default=endpoint.should_sync_default,
                description=endpoint.description,
            )
            for endpoint in ALPHA_VANTAGE_ENDPOINTS.values()
        ]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def validate_sync_config(
        self, get_config: Callable[[], AlphaVantageSourceConfig], is_schema_enabled: Callable[[str], bool]
    ) -> str | None:
        if is_schema_enabled("earnings_call_transcript"):
            error = validate_transcript_quarter(get_config().transcript_quarter, required=True).error
            if error:
                return error
        if is_schema_enabled("index_data"):
            return validate_index_symbols(get_config().index_symbols, required=True)[1]
        return None

    def validate_credentials(
        self,
        config: AlphaVantageSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        _, symbols_error = validate_symbols(config.symbols)
        if symbols_error:
            return False, symbols_error

        if schema_name in (None, "earnings_call_transcript"):
            validation = validate_transcript_quarter(
                config.transcript_quarter, required=schema_name == "earnings_call_transcript"
            )
            if validation.error:
                return False, validation.error

        if schema_name in (None, "index_data"):
            _, index_symbols_error = validate_index_symbols(config.index_symbols, required=schema_name == "index_data")
            if index_symbols_error:
                return False, index_symbols_error

        if validate_alpha_vantage_credentials(config.api_key):
            return True, None

        return False, "Invalid Alpha Vantage API key"

    def source_for_pipeline(self, config: AlphaVantageSourceConfig, inputs: SourceInputs) -> SourceResponse:
        # Re-validate here so a previously-saved oversized symbol list can't trigger a runaway sync.
        symbols, symbols_error = validate_symbols(config.symbols)
        if symbols_error:
            raise ValueError(f"Alpha Vantage source misconfigured: {symbols_error}")

        return alpha_vantage_source(
            api_key=config.api_key,
            symbols=symbols,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            transcript_quarter=config.transcript_quarter,
            index_symbols=config.index_symbols,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.ALPHAVANTAGE,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            label="Alpha Vantage",
            releaseStatus=ReleaseStatus.BETA,
            keywords=["stocks", "market data", "financial", "equities", "fundamentals"],
            caption="""Enter your Alpha Vantage API key and the stock symbols you want to track to pull market data and company fundamentals into the PostHog Data warehouse.

You can claim a free API key on the [Alpha Vantage support page](https://www.alphavantage.co/support/#api-key).

Note: the free tier is limited to roughly 25 requests per day, and each selected table costs one request per symbol on every sync. Some datasets require a paid plan.""",
            iconPath="/static/services/alpha_vantage.png",
            docsUrl="https://posthog.com/docs/cdp/sources/alpha-vantage",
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
                        name="symbols",
                        sync_setting=True,
                        label="Symbols (comma-separated)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="IBM, AAPL, MSFT",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="transcript_quarter",
                        sync_setting=True,
                        label="Earnings call quarter",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="2024Q1",
                        caption="Set a fiscal quarter to sync earnings call transcripts. If you change the quarter, the next sync replaces the old quarter's rows. Leave this field blank if you do not use that table.",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="index_symbols",
                        sync_setting=True,
                        label="Index symbols (comma-separated)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="SPX, DJI, COMP",
                        caption="Enter the market indices to sync index data for. The index catalog table lists the supported symbols. Leave this field blank if you do not use the index data table.",
                        secret=False,
                    ),
                ],
            ),
        )
