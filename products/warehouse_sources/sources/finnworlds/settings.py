from dataclasses import dataclass, field
from enum import StrEnum
from typing import Optional


class FanoutDimension(StrEnum):
    """The identifier a full sync iterates to cover an endpoint."""

    # One request per configured ticker (most endpoints are keyed on a single company).
    TICKER = "ticker"
    # One request per configured country (macroeconomic indicators are keyed on a country).
    COUNTRY = "country"
    # One request per configured base currency (exchange rates are listed per base currency).
    CURRENCY = "currency"
    # One request per configured ETF ticker (fund holdings are listed per fund).
    ETF = "etf"
    # One request per configured mutual fund ticker.
    MUTUAL_FUND = "mutual_fund"
    # A single request returns the whole dataset (bond yields).
    NONE = "none"


class ResponseMode(StrEnum):
    """How rows are extracted from a Finnworlds JSON response.

    Finnworlds wraps almost everything in ``{"status": ..., "result": {"basics": {...}, "output": ...}}``,
    but ``output`` is sometimes a named array, sometimes a bare list, and sometimes a single flat object.
    A handful of endpoints break the envelope entirely (e.g. SEC filings keep the array at the top level).
    These shapes are taken from the public docs and have not been curl-verified end to end, so the
    extractor degrades to an empty row set when the documented path is absent.
    """

    # result.output[<data_key>] is a list of records (fundamentals, dividends, splits, OHLC).
    OUTPUT_ARRAY = "output_array"
    # result.output is a single flat object → emitted as one row (financial ratios, company info).
    OUTPUT_OBJECT = "output_object"
    # result.output is itself a bare list of records (bond yields).
    OUTPUT_BARE = "output_bare"
    # result[<data_key>] is a list of records (analyst/company ratings live under result.analysts).
    RESULT_KEY = "result_key"
    # result is an SEC Form 4 document (or a list of them); rows are its transaction lines.
    INSIDER_FILING = "insider_filing"
    # <data_key> is a top-level list, outside the result envelope (SEC filings).
    TOP_LEVEL = "top_level"
    # result.output is a list of fund filings; rows are each filing's holdings (ETF and mutual fund holdings).
    FUND_HOLDINGS = "fund_holdings"
    # result.output is one bond's series; rows are its dated prices (historical bond yields).
    BOND_HISTORY = "bond_history"


@dataclass(frozen=True)
class FinnworldsEndpointConfig:
    name: str  # warehouse table name (and ExternalDataSchema.name)
    path: str  # API path segment under https://api.finnworlds.com/api/v1/
    response_mode: ResponseMode
    data_key: Optional[str] = None  # array/object key for OUTPUT_ARRAY / RESULT_KEY / TOP_LEVEL
    # Most endpoints return data for a single identifier per call, so a full sync fans out over the
    # identifiers the user configured. The fan-out value is injected onto every row.
    fanout: FanoutDimension = FanoutDimension.TICKER
    # Query param and row column for the fan-out value, when it differs from the dimension name.
    fanout_param: Optional[str] = None
    # Send the fan-out value lower-cased. The benchmark endpoint documents lower-case country names.
    lowercase_fanout_param: bool = False
    # Inject result.basics.period into each row so fundamentals from different reporting periods don't
    # collide on the (ticker, period, date) primary key.
    include_period: bool = False
    # Nested object keys whose contents are merged up into the row before primary keys are read
    # (e.g. company ratings nest the rating under a "rating" object).
    flatten_keys: list[str] = field(default_factory=list)
    primary_keys: list[str] = field(default_factory=lambda: ["ticker"])
    partition_key: Optional[str] = None  # stable date field for datetime partitioning
    should_sync_default: bool = True


FINNWORLDS_ENDPOINTS: dict[str, FinnworldsEndpointConfig] = {
    "company_information": FinnworldsEndpointConfig(
        name="company_information",
        path="information",
        response_mode=ResponseMode.OUTPUT_OBJECT,
        primary_keys=["ticker"],
    ),
    "income_statements": FinnworldsEndpointConfig(
        name="income_statements",
        path="incomestatements",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="income_statement",
        include_period=True,
        primary_keys=["ticker", "period", "date"],
        partition_key="date",
    ),
    "balance_sheets": FinnworldsEndpointConfig(
        name="balance_sheets",
        path="balancesheets",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="balance_sheet",
        include_period=True,
        primary_keys=["ticker", "period", "date"],
        partition_key="date",
    ),
    "cash_flows": FinnworldsEndpointConfig(
        name="cash_flows",
        path="cashflows",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="cash_flow",
        include_period=True,
        primary_keys=["ticker", "period", "date"],
        partition_key="date",
    ),
    "financial_ratios": FinnworldsEndpointConfig(
        name="financial_ratios",
        path="financialratios",
        response_mode=ResponseMode.OUTPUT_OBJECT,
        primary_keys=["ticker", "date"],
        partition_key="date",
    ),
    "dividends": FinnworldsEndpointConfig(
        name="dividends",
        path="dividends",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="dividends",
        primary_keys=["ticker", "date"],
        partition_key="date",
    ),
    "stock_splits": FinnworldsEndpointConfig(
        name="stock_splits",
        path="stocksplits",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="stocksplits",
        primary_keys=["ticker", "date"],
        partition_key="date",
    ),
    "stock_prices": FinnworldsEndpointConfig(
        name="stock_prices",
        path="historicalcandlestick",
        response_mode=ResponseMode.OUTPUT_ARRAY,
        data_key="daily_stock_data",
        primary_keys=["ticker", "date"],
        partition_key="date",
    ),
    "company_ratings": FinnworldsEndpointConfig(
        name="company_ratings",
        path="companyratings",
        response_mode=ResponseMode.RESULT_KEY,
        data_key="analysts",
        flatten_keys=["rating"],
        # No single natural key — a ticker has many analysts, each with dated ratings.
        primary_keys=["ticker", "analyst_name", "analyst_firm", "date_rating"],
        partition_key="date_rating",
    ),
    "sec_filings": FinnworldsEndpointConfig(
        name="sec_filings",
        path="secfilings",
        response_mode=ResponseMode.TOP_LEVEL,
        data_key="sec_filings",
        # The EDGAR index URL is the most stable unique value per filing.
        primary_keys=["ticker", "url"],
        partition_key="date",
    ),
    "company_identifiers": FinnworldsEndpointConfig(
        name="company_identifiers",
        path="identifiers",
        response_mode=ResponseMode.OUTPUT_OBJECT,
        primary_keys=["ticker"],
    ),
    "insider_transactions": FinnworldsEndpointConfig(
        name="insider_transactions",
        path="insidertransactions",
        response_mode=ResponseMode.INSIDER_FILING,
        # Transaction lines repeat security, date and code, and a ticker can file more than once in a
        # period, so the line's position in the whole response is what separates them.
        primary_keys=["ticker", "period_of_report", "owner_cik", "transaction_table", "transaction_index"],
        partition_key="activity_date",
    ),
    "macroeconomic_indicators": FinnworldsEndpointConfig(
        name="macroeconomic_indicators",
        path="macroindicator",
        response_mode=ResponseMode.OUTPUT_BARE,
        fanout=FanoutDimension.COUNTRY,
        primary_keys=["country", "report_name", "report_date"],
        should_sync_default=False,
    ),
    "economic_calendar": FinnworldsEndpointConfig(
        name="economic_calendar",
        path="macrocalendar",
        response_mode=ResponseMode.OUTPUT_BARE,
        fanout=FanoutDimension.COUNTRY,
        primary_keys=["country", "datetime", "report_name"],
        partition_key="datetime",
        should_sync_default=False,
    ),
    "stock_market_indices": FinnworldsEndpointConfig(
        name="stock_market_indices",
        path="benchmark",
        response_mode=ResponseMode.OUTPUT_BARE,
        fanout=FanoutDimension.COUNTRY,
        lowercase_fanout_param=True,
        # A snapshot of the latest level of each index, so one row per index.
        primary_keys=["country", "benchmark"],
        should_sync_default=False,
    ),
    "currency_exchange_rates": FinnworldsEndpointConfig(
        name="currency_exchange_rates",
        path="currencypairs",
        response_mode=ResponseMode.OUTPUT_BARE,
        fanout=FanoutDimension.CURRENCY,
        # A snapshot of the latest quote of each pair. The pair already names its base currency.
        primary_keys=["pair"],
        should_sync_default=False,
    ),
    "bond_yields": FinnworldsEndpointConfig(
        name="bond_yields",
        path="bonds",
        response_mode=ResponseMode.OUTPUT_BARE,
        fanout=FanoutDimension.NONE,
        primary_keys=["country", "type", "datetime"],
        partition_key="datetime",
        should_sync_default=False,
    ),
    "historical_bond_yields": FinnworldsEndpointConfig(
        name="historical_bond_yields",
        path="bondshistorical",
        response_mode=ResponseMode.BOND_HISTORY,
        # The history endpoint takes one country and bond type per call, so the bonds of each configured
        # country are listed first through the bond_yields endpoint.
        fanout=FanoutDimension.COUNTRY,
        primary_keys=["country", "bond_type", "date_time"],
        partition_key="date_time",
        should_sync_default=False,
    ),
    "etf_holdings": FinnworldsEndpointConfig(
        name="etf_holdings",
        path="etfholdings",
        response_mode=ResponseMode.FUND_HOLDINGS,
        fanout=FanoutDimension.ETF,
        fanout_param="ticker",
        # Holdings carry no identifier of their own (cash and derivatives have no ISIN or CUSIP), so the
        # holding's position in the response separates them.
        primary_keys=["ticker", "holding_index"],
        should_sync_default=False,
    ),
    "mutual_fund_holdings": FinnworldsEndpointConfig(
        name="mutual_fund_holdings",
        path="mutualfundholdings",
        response_mode=ResponseMode.FUND_HOLDINGS,
        fanout=FanoutDimension.MUTUAL_FUND,
        fanout_param="ticker",
        primary_keys=["ticker", "holding_index"],
        should_sync_default=False,
    ),
}

ENDPOINTS = tuple(FINNWORLDS_ENDPOINTS.keys())
