from typing import Optional, cast

from products.warehouse_sources.sources.finnworlds._config import FinnworldsSourceConfig
from products.warehouse_sources.sources.finnworlds.finnworlds import (
    finnworlds_source,
    parse_countries,
    parse_currencies,
    parse_etf_tickers,
    parse_mutual_fund_tickers,
    parse_tickers,
    validate_credentials as validate_finnworlds_credentials,
)
from products.warehouse_sources.sources.finnworlds.settings import ENDPOINTS, FINNWORLDS_ENDPOINTS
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
class FinnworldsSource(SimpleSource[FinnworldsSourceConfig]):
    codebase_detection = detect(env=("^FINNWORLDS_",))

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    api_docs_url = "https://finnworlds.com/documentation/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.FINNWORLDS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Finnworlds answers an invalid/expired key with HTTP 200 and an error body, which the
            # transport raises as a FinnworldsAuthError carrying this prefix. Retrying can never fix a
            # credential problem, so fail the sync and tell the user to reconnect.
            "Finnworlds authentication failed": "Your Finnworlds API key is invalid or expired, or it lacks access to this dataset. Generate a new key and reconnect.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.finnworlds.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: FinnworldsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Finnworlds exposes no server-side update cursor, so every endpoint is full refresh only.
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=False,
                supports_append=False,
                incremental_fields=[],
                should_sync_default=FINNWORLDS_ENDPOINTS[endpoint].should_sync_default,
            )
            for endpoint in ENDPOINTS
        ]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def validate_credentials(
        self,
        config: FinnworldsSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            parse_tickers(config.tickers)
            parse_countries(config.countries)
            parse_currencies(config.currencies)
            parse_etf_tickers(config.etf_tickers)
            parse_mutual_fund_tickers(config.mutual_fund_tickers)
        except ValueError as exc:
            return False, str(exc)

        return validate_finnworlds_credentials(config.api_key)

    def source_for_pipeline(self, config: FinnworldsSourceConfig, inputs: SourceInputs) -> SourceResponse:
        return finnworlds_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            tickers=parse_tickers(config.tickers),
            countries=parse_countries(config.countries),
            currencies=parse_currencies(config.currencies),
            logger=inputs.logger,
            etf_tickers=parse_etf_tickers(config.etf_tickers),
            mutual_fund_tickers=parse_mutual_fund_tickers(config.mutual_fund_tickers),
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.FINNWORLDS,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            label="Finnworlds",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Finnworlds API key to pull financial market data into the PostHog Data warehouse.

You can find your API key in your [Finnworlds dashboard](https://finnworlds.com/dashboard/).

Most datasets (fundamentals, prices, dividends, ratings) return data for one company per request, so enter the stock tickers you want to sync. The connector fetches each dataset for every ticker. Bond yields are global and ignore the ticker list.

Macroeconomic indicators, the economic calendar, stock market indices and historical bond yields are reported per country, so add the countries you want before you sync those tables.

Exchange rates are listed per base currency, so add the base currencies you want (for example USD or EUR) before you sync that table.

ETF holdings and mutual fund holdings are listed per fund, so add the fund tickers you want (for example QQQ) before you sync those tables.""",
            iconPath="/static/services/finnworlds.png",
            docsUrl="https://posthog.com/docs/cdp/sources/finnworlds",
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
                        name="tickers",
                        sync_setting=True,
                        label="Tickers",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder="AAPL, MSFT, GOOGL",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="countries",
                        sync_setting=True,
                        label="Countries for macroeconomic and index data",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder="United States, United Kingdom, Germany",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="currencies",
                        sync_setting=True,
                        label="Base currencies for exchange rates",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder="USD, EUR",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="etf_tickers",
                        sync_setting=True,
                        label="ETF tickers for ETF holdings",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder="QQQ, SPY",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="mutual_fund_tickers",
                        sync_setting=True,
                        label="Mutual fund tickers for mutual fund holdings",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder="VFIAX, FXAIX",
                        secret=False,
                    ),
                ],
            ),
        )
