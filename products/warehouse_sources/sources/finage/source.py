from typing import Optional, cast

from products.warehouse_sources.sources.finage._config import FinageSourceConfig
from products.warehouse_sources.sources.finage.finage import (
    DEFAULT_START_DATE,
    FinageConfigError,
    finage_source,
    parse_symbols,
    validate_credentials as validate_finage_credentials,
    validate_source_config,
)
from products.warehouse_sources.sources.finage.settings import ENDPOINTS, FINAGE_ENDPOINTS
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

_ENDPOINT_DESCRIPTIONS = {
    "last_quote": "Latest bid/ask quote per symbol. Point-in-time snapshot, full refresh.",
    "last_trade": "Latest trade (price and size) per symbol. Point-in-time snapshot, full refresh.",
    "aggregates": "Historical daily OHLCV bars per symbol from the backfill start date. Full refresh.",
    "stock_details": "Company profile per symbol: name, exchange, sector, industry, CEO and market cap. One current row per symbol, full refresh.",
    "historical_dividends": "Past dividends per symbol, with the declaration, record and payment dates. Full refresh.",
    "historical_stock_splits": "Past stock splits per symbol, with the split ratio and the date it took effect. Full refresh.",
    "balance_sheet_statements": "Annual and quarterly balance sheet filings per symbol. Full refresh.",
    "cash_flow_statement": "Annual and quarterly cash flow filings per symbol. Full refresh.",
    "income_statement": "Annual and quarterly income statement filings per symbol. Full refresh.",
    "dividend_calendar": "Declared dividends across the whole market, not only your symbols. Full refresh.",
    "stock_split_calendar": "Declared stock splits across the whole market, not only your symbols. Full refresh.",
    "financial_ratios": "Valuation, profitability, liquidity and leverage ratios per symbol and fiscal period. Full refresh.",
    "earnings_calendar": "Earnings releases across the whole market, with reported and estimated EPS and revenue. Full refresh.",
    "ipo_calendar": "Recent and upcoming IPOs across the whole market, with exchange, status, shares and price range. Full refresh.",
    "previous_close": "Previous trading day's OHLCV bar per symbol. Full refresh.",
    "stock_snapshot": "Latest quote and latest trade of every US stock, in one request. Point-in-time snapshot, full refresh.",
    "forex_snapshot": "Latest quote and latest trade of every forex pair, in one request. Point-in-time snapshot, full refresh.",
    "crypto_snapshot": "Latest quote and latest trade of every crypto pair, in one request. Point-in-time snapshot, full refresh.",
    "symbol_list": "Every tradeable symbol in the US stock, forex and crypto markets, with its name. Full refresh.",
    "forex_last_quote": "Latest bid/ask quote per forex pair. Needs forex symbols. Point-in-time snapshot, full refresh.",
    "forex_aggregates": "Historical daily OHLCV bars per forex pair from the backfill start date. Needs forex symbols. Full refresh.",
    "crypto_last_trade": "Latest trade price per crypto pair. Needs crypto symbols. Point-in-time snapshot, full refresh.",
    "crypto_aggregates": "Historical daily OHLCV bars per crypto pair from the backfill start date. Needs crypto symbols. Full refresh.",
}


@SourceRegistry.register
class FinageSource(SimpleSource[FinageSourceConfig]):
    codebase_detection = detect(env=("^FINAGE_",))

    # `get_schemas` iterates a static endpoint catalog with no I/O, so the table list is safe to render
    # in public docs without credentials.
    lists_tables_without_credentials = True
    api_docs_url = "https://finage.co.uk/docs"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.FINAGE

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.FINAGE,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            label="Finage",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Enter your Finage API key and the symbols you want to sync to pull market data into the PostHog Data warehouse.

You can find your API key in the [Finage dashboard](https://finage.co.uk/dashboard) after subscribing to a plan. The key needs access to the **US stocks** endpoints, plus **fundamentals** for the dividend, split, profile and financial statement tables, and **forex** or **crypto** if you sync those tables.""",
            iconPath="/static/services/finage.png",
            docsUrl="https://posthog.com/docs/cdp/sources/finage",
            keywords=["stocks", "market data", "ohlcv", "finance"],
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
                        label="Symbols",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="AAPL,MSFT,TSLA",
                        secret=False,
                        caption="Comma-separated list of US stock symbols to sync, e.g. `AAPL,MSFT,TSLA`.",
                    ),
                    SourceFieldInputConfig(
                        name="forex_symbols",
                        sync_setting=True,
                        label="Forex symbols",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="GBPUSD,EURUSD",
                        secret=False,
                        caption="Comma-separated list of forex pairs to sync, e.g. `GBPUSD,EURUSD`. Leave blank to skip the forex tables.",
                    ),
                    SourceFieldInputConfig(
                        name="crypto_symbols",
                        sync_setting=True,
                        label="Crypto symbols",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="BTCUSD,ETHUSD",
                        secret=False,
                        caption="Comma-separated list of crypto pairs to sync, e.g. `BTCUSD,ETHUSD`. Leave blank to skip the crypto tables.",
                    ),
                    SourceFieldInputConfig(
                        name="start_date",
                        sync_setting=True,
                        label="Backfill start date",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder=DEFAULT_START_DATE,
                        secret=False,
                        caption=f"Earliest date (`YYYY-MM-DD`) to pull historical aggregate bars from. Defaults to `{DEFAULT_START_DATE}`.",
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.finage.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://api.finage.co.uk": "Your Finage API key is invalid or has been revoked. Generate a new key in your Finage dashboard, then reconnect.",
            "403 Client Error: Forbidden for url: https://api.finage.co.uk": "Your Finage plan does not include access to this data. Upgrade your Finage subscription or remove the affected tables, then reconnect.",
        }

    def get_schemas(
        self,
        config: FinageSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        def _build_schema(endpoint: str) -> SourceSchema:
            endpoint_config = FINAGE_ENDPOINTS[endpoint]
            return SourceSchema(
                name=endpoint,
                supports_incremental=False,
                supports_append=False,
                incremental_fields=[],
                should_sync_default=endpoint_config.should_sync_default,
                detected_primary_keys=endpoint_config.primary_keys,
                description=_ENDPOINT_DESCRIPTIONS.get(endpoint),
            )

        schemas = [_build_schema(endpoint) for endpoint in ENDPOINTS]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: FinageSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            validate_source_config(
                parse_symbols(config.symbols),
                config.start_date or DEFAULT_START_DATE,
                forex_symbols=parse_symbols(config.forex_symbols or ""),
                crypto_symbols=parse_symbols(config.crypto_symbols or ""),
            )
        except FinageConfigError as exc:
            return False, str(exc)

        status = validate_finage_credentials(config.api_key)

        if status == 200:
            return True, None
        if status == 401:
            return False, "Invalid Finage API key. Generate a new key in your Finage dashboard and try again."
        if status == 403:
            # Valid token, but the plan doesn't cover this endpoint. Accept at source-create (the user
            # can upgrade later); only fail when validating a specific schema.
            if schema_name is None:
                return True, None
            return False, "Your Finage plan does not include access to this data. Upgrade your subscription to sync it."

        return False, "Could not validate Finage credentials. Please check your API key and try again."

    def source_for_pipeline(self, config: FinageSourceConfig, inputs: SourceInputs) -> SourceResponse:
        symbols = parse_symbols(config.symbols)
        forex_symbols = parse_symbols(config.forex_symbols or "")
        crypto_symbols = parse_symbols(config.crypto_symbols or "")
        start_date = config.start_date or DEFAULT_START_DATE
        # Re-validate here so a source saved before these guards existed can't fan out a runaway sync.
        validate_source_config(symbols, start_date, forex_symbols=forex_symbols, crypto_symbols=crypto_symbols)
        return finage_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            symbols=symbols,
            start_date=start_date,
            logger=inputs.logger,
            forex_symbols=forex_symbols,
            crypto_symbols=crypto_symbols,
        )
