from dataclasses import field
from datetime import date

from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field

# The endpoints that fan out over the configured coin list rather than being fetched once, named so
# the fan-out and row-shaping paths reference them without repeating the string.
TICKERS_ENDPOINT = "coins_tickers"
MARKET_CHART_ENDPOINT = "coins_market_chart"
OHLC_ENDPOINT = "coins_ohlc"
SUPPLY_BREAKDOWN_ENDPOINT = "coins_supply_breakdown"

# The endpoints that fan out over the configured exchange list.
EXCHANGE_TICKERS_ENDPOINT = "exchanges_tickers"
EXCHANGE_VOLUME_CHART_ENDPOINT = "exchanges_volume_chart"

# Top-level endpoints whose body has to be reshaped into rows rather than being a row list already,
# named so the row builders and the routing in coingecko.py reference them without repeating the
# string.
EXCHANGE_RATES_ENDPOINT = "exchange_rates"
GLOBAL_MARKET_CAP_CHART_ENDPOINT = "global_market_cap_chart"
FEAR_AND_GREED_CHART_ENDPOINT = "global_fear_and_greed_chart"
SUPPORTED_VS_CURRENCIES_ENDPOINT = "supported_vs_currencies"

# /global/market_cap_chart takes a relative `days` window from a fixed enum rather than a from/to
# range. `days=1` is served at hourly granularity and every larger value at daily, so 1 is left out:
# a shorter window would return hourly points that don't line up with the daily rows already synced.
# /global/fear_and_greed_chart takes the same enum and is always daily, so it reuses these options.
GLOBAL_CHART_DAYS_OPTIONS = ("7", "14", "30", "90", "180", "365", "max")

# /coins/{id}/tickers and /exchanges/{id}/tickers are fixed at 100 items per page, unlike the 250 the
# other list endpoints take.
TICKERS_PAGE_SIZE = 100

# Days per request for the timeseries endpoints. /coins/{id}/ohlc/range caps a daily-interval
# request at 180 candles; market_chart/range publishes no cap, so it reuses the same window rather
# than guessing a larger one.
CHART_WINDOW_DAYS = 180

# /exchanges/{id}/volume_chart/range refuses a from/to range longer than 31 days.
EXCHANGE_VOLUME_CHART_WINDOW_DAYS = 31

# Each coin costs a request per page (tickers) or per date window (timeseries), so an unbounded
# coin list can burn a whole month of credits in one sync. CoinGecko lists far more coins than a
# sync can walk, so the coin list is a deliberate pick rather than a slice of the whole catalog.
MAX_COINS = 25

# The same request cost applies to the exchange fan-out, so the exchange list is capped the same way.
MAX_EXCHANGES = 25

# How far back the timeseries endpoints reach on a first sync when no start date is set. The Demo
# plan only serves the past 365 days, so this default is the most history every plan can fetch.
DEFAULT_HISTORY_DAYS = 365

# Floor for any configured start date, including one stored before this floor existed. CoinGecko's
# granular history begins in early 2018, so an earlier date buys no rows while fanning out into an
# unbounded number of empty request windows and Redis checkpoints.
MINIMUM_START_DATE = date(2018, 1, 1)


@frozen
class CoinGeckoEndpointConfig:
    name: str
    path: str
    # Per-endpoint primary keys. CoinGecko ids are globally unique within a resource type, so a
    # single id column is enough for the catalog/snapshot endpoints we expose.
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Whether the endpoint supports page/per_page pagination. Reference endpoints (e.g. /coins/list)
    # return the whole collection in one response and ignore pagination params.
    paginated: bool = False
    # Page size. None means the source default (250). Some endpoints cap it lower (e.g. /insights
    # allows at most 20), so it is overridable per endpoint. Sent as `per_page` where the endpoint
    # takes it; /coins/{id}/tickers has no such parameter, so there it only tells the paginator how
    # wide a full page is.
    page_size: int | None = None
    # Hard cap on the page number to request, for endpoints the API refuses to page past
    # (e.g. /insights rejects page > 20). None means walk until a short/empty page.
    max_pages: int | None = None
    # Extra static query params (e.g. vs_currency for /coins/markets).
    extra_params: dict[str, str] = field(default_factory=dict)
    should_sync_default: bool = True
    # jsonpath to the rows inside the response envelope. None means the body is a bare array.
    data_selector: str | None = None
    # Whether ``path`` carries an ``{id}`` placeholder filled from the configured coin list, making
    # the endpoint a fan-out instead of a single top-level fetch.
    per_coin: bool = False
    # The same fan-out, over the configured exchange list instead.
    per_exchange: bool = False
    # Date-range size per request for the timeseries endpoints, so a long backfill is split into
    # windows the API accepts. None for the snapshot endpoints.
    window_days: int | None = None
    # Timestamp column the timeseries endpoints are keyed, partitioned and filtered on.
    date_field: str | None = None
    # Whether the timeseries endpoint takes its from/to range as UNIX seconds rather than ISO dates.
    epoch_range: bool = False
    # Days before the watermark an incremental run re-reads, for endpoints whose recent values are
    # revised after they are first served.
    revision_days: int = 0
    # Whether CoinGecko serves the endpoint only to paid plans. A Demo key gets a 401 back, so these
    # endpoints are gated on the configured plan rather than offered to everyone.
    pro_only: bool = False


COINGECKO_ENDPOINTS: dict[str, CoinGeckoEndpointConfig] = {
    # Full catalog of every coin tracked by CoinGecko (id/symbol/name). Reference data, one response.
    "coins_list": CoinGeckoEndpointConfig(
        name="coins_list",
        path="/coins/list",
    ),
    # Market snapshot (price, market cap, volume, supply, ATH/ATL, ...) for every coin, in USD.
    # Paginated up to 250 per page. Snapshot data — full refresh only (no server-side updated filter).
    "coins_markets": CoinGeckoEndpointConfig(
        name="coins_markets",
        path="/coins/markets",
        paginated=True,
        extra_params={"vs_currency": "usd"},
    ),
    # Category market data (market cap, 24h volume, top coins, ...). Single response.
    "coins_categories": CoinGeckoEndpointConfig(
        name="coins_categories",
        path="/coins/categories",
    ),
    # Reference list of category id/name pairs. Single response.
    "coins_categories_list": CoinGeckoEndpointConfig(
        name="coins_categories_list",
        path="/coins/categories/list",
        primary_keys=["category_id"],
    ),
    # Exchange metadata (name, country, trust score, 24h BTC volume, ...). Paginated.
    "exchanges": CoinGeckoEndpointConfig(
        name="exchanges",
        path="/exchanges",
        paginated=True,
    ),
    # Reference list of exchange id/name pairs. Single response.
    "exchanges_list": CoinGeckoEndpointConfig(
        name="exchanges_list",
        path="/exchanges/list",
    ),
    # Blockchain platforms (Ethereum, Solana, ...) coins can live on. Single response.
    "asset_platforms": CoinGeckoEndpointConfig(
        name="asset_platforms",
        path="/asset_platforms",
    ),
    # Latest coin insights published on CoinGecko (Pro/Enterprise). Paginated, but the API caps both
    # per_page and page at 20. Insight rows carry no id, so key on title + posted_at.
    "insights": CoinGeckoEndpointConfig(
        name="insights",
        path="/insights",
        paginated=True,
        page_size=20,
        max_pages=20,
        primary_keys=["title", "posted_at"],
    ),
    # Market pairs for a coin across centralized and decentralized exchanges, which is the join
    # between the coins and exchanges we already sync. Paginated at a fixed 100 per page, wrapped in a
    # ``tickers`` envelope. A ticker carries no id, so key on the coin, the exchange and the pair.
    TICKERS_ENDPOINT: CoinGeckoEndpointConfig(
        name=TICKERS_ENDPOINT,
        path="/coins/{id}/tickers",
        per_coin=True,
        paginated=True,
        page_size=TICKERS_PAGE_SIZE,
        data_selector="tickers",
        primary_keys=["coin_id", "market_identifier", "base", "target"],
        should_sync_default=False,
    ),
    # Daily price, market cap and volume history per coin, in USD. Fetched in date windows, so the
    # `from`/`to` filter makes this a genuinely incremental endpoint.
    MARKET_CHART_ENDPOINT: CoinGeckoEndpointConfig(
        name=MARKET_CHART_ENDPOINT,
        path="/coins/{id}/market_chart/range",
        per_coin=True,
        window_days=CHART_WINDOW_DAYS,
        date_field="timestamp",
        primary_keys=["coin_id", "timestamp"],
        # Without `interval` the API picks granularity from the window length, so a shorter
        # incremental window would return hourly points that don't line up with the daily ones
        # already synced. Pin it so every window returns the same grain.
        extra_params={"vs_currency": "usd", "interval": "daily"},
        should_sync_default=False,
    ),
    # Daily OHLC candles per coin, in USD. Requires a Pro key on the Analyst plan or above.
    OHLC_ENDPOINT: CoinGeckoEndpointConfig(
        name=OHLC_ENDPOINT,
        path="/coins/{id}/ohlc/range",
        per_coin=True,
        window_days=CHART_WINDOW_DAYS,
        date_field="timestamp",
        primary_keys=["coin_id", "timestamp"],
        # `interval` is required here, and `daily` is what the 180-day window above is sized for.
        extra_params={"vs_currency": "usd", "interval": "daily"},
        should_sync_default=False,
    ),
    # Circulating and non-circulating supply per coin, with the wallets that hold the non-circulating
    # supply. One object per coin, so one row per coin per sync. Requires a Pro key on the Analyst
    # plan or above.
    SUPPLY_BREAKDOWN_ENDPOINT: CoinGeckoEndpointConfig(
        name=SUPPLY_BREAKDOWN_ENDPOINT,
        path="/coins/{id}/supply_breakdown",
        per_coin=True,
        primary_keys=["coin_id"],
        should_sync_default=False,
        pro_only=True,
    ),
    # Trading pairs listed on each configured exchange, which is the exchange side of the
    # coin-to-exchange lookup that coins_tickers covers from the coin side. Paginated at a fixed 100
    # per page under a ``tickers`` envelope. A ticker carries no id, so key on the exchange and the
    # pair.
    EXCHANGE_TICKERS_ENDPOINT: CoinGeckoEndpointConfig(
        name=EXCHANGE_TICKERS_ENDPOINT,
        path="/exchanges/{id}/tickers",
        per_exchange=True,
        paginated=True,
        page_size=TICKERS_PAGE_SIZE,
        data_selector="tickers",
        primary_keys=["exchange_id", "base", "target"],
        # The default volume_desc order shifts while a sync pages through it. CoinGecko documents
        # base_target as the order that keeps pagination stable.
        extra_params={"order": "base_target"},
        should_sync_default=False,
    ),
    # Daily trading volume in BTC per configured exchange. A bare array of [timestamp, volume] points.
    # Requires a Pro key on the Analyst plan or above.
    EXCHANGE_VOLUME_CHART_ENDPOINT: CoinGeckoEndpointConfig(
        name=EXCHANGE_VOLUME_CHART_ENDPOINT,
        path="/exchanges/{id}/volume_chart/range",
        per_exchange=True,
        window_days=EXCHANGE_VOLUME_CHART_WINDOW_DAYS,
        date_field="timestamp",
        epoch_range=True,
        # CoinGecko revises a day's volume for up to 2 days after it is first served.
        revision_days=2,
        primary_keys=["exchange_id", "timestamp"],
        should_sync_default=False,
        pro_only=True,
    ),
    # Market-wide totals: active coins, exchange count, total market cap and volume per currency,
    # and per-coin market cap dominance. One object under a `data` envelope, so one row per sync.
    "global_market_data": CoinGeckoEndpointConfig(
        name="global_market_data",
        path="/global",
        data_selector="data",
        primary_keys=["updated_at"],
    ),
    # Historical market-wide market cap and volume, which is the timeseries behind global_market_data.
    # Two parallel [timestamp, value] series under a `market_cap_chart` envelope, zipped into one row
    # per timestamp. Requires a Pro key on the Analyst plan or above.
    GLOBAL_MARKET_CAP_CHART_ENDPOINT: CoinGeckoEndpointConfig(
        name=GLOBAL_MARKET_CAP_CHART_ENDPOINT,
        path="/global/market_cap_chart",
        data_selector="market_cap_chart",
        date_field="timestamp",
        primary_keys=["timestamp"],
        extra_params={"vs_currency": "usd"},
        pro_only=True,
    ),
    # Daily Fear & Greed index history, from 2024-08-14 onwards. A bare array of
    # [timestamp, value, sentiment] points under a `fear_and_greed` envelope, mapped onto a row per
    # day. Requires a Pro key on the Analyst plan or above.
    FEAR_AND_GREED_CHART_ENDPOINT: CoinGeckoEndpointConfig(
        name=FEAR_AND_GREED_CHART_ENDPOINT,
        path="/global/fear_and_greed_chart",
        data_selector="fear_and_greed",
        date_field="timestamp",
        primary_keys=["timestamp"],
        pro_only=True,
    ),
    # BTC-to-currency rates, which normalise the BTC-denominated columns on the derivatives and
    # exchanges tables into any other currency. One object keyed by currency code under a `rates`
    # envelope, flattened into a row per currency.
    EXCHANGE_RATES_ENDPOINT: CoinGeckoEndpointConfig(
        name=EXCHANGE_RATES_ENDPOINT,
        path="/exchange_rates",
        data_selector="rates",
    ),
    # Every currency code that the vs_currency parameter of the price endpoints accepts. A bare array
    # of codes, mapped onto a row per code.
    SUPPORTED_VS_CURRENCIES_ENDPOINT: CoinGeckoEndpointConfig(
        name=SUPPORTED_VS_CURRENCIES_ENDPOINT,
        path="/simple/supported_vs_currencies",
    ),
    # Derivatives venues with open interest, 24h volume and contract counts. Paginated.
    "derivatives_exchanges": CoinGeckoEndpointConfig(
        name="derivatives_exchanges",
        path="/derivatives/exchanges",
        paginated=True,
    ),
    # Every perpetual and futures contract across those venues, with price, funding rate, open
    # interest and 24h volume. One bare array with no pagination params. A ticker carries no id, so
    # key on the venue and the contract symbol.
    "derivatives_tickers": CoinGeckoEndpointConfig(
        name="derivatives_tickers",
        path="/derivatives",
        primary_keys=["market", "symbol"],
    ),
    # NFT collections with floor price, market cap and 24h volume. Paginated. Requires a Pro key on
    # the Analyst plan or above.
    "nfts_markets": CoinGeckoEndpointConfig(
        name="nfts_markets",
        path="/nfts/markets",
        paginated=True,
        pro_only=True,
    ),
    # Tokenized real-world assets (stocks, commodities, ETFs) with aggregated onchain price, market
    # cap and volume in USD under a nested `tokenized_market_data` object. Paginated.
    "rwas_markets": CoinGeckoEndpointConfig(
        name="rwas_markets",
        path="/rwas/markets",
        paginated=True,
        # The default market_cap_desc order shifts while a sync pages through it, which can skip or
        # repeat rows at page boundaries. Sorting on the id keeps every page stable.
        extra_params={"order": "id_asc"},
    ),
    # Reference list of RWA id/symbol/name/asset_type rows. Single response.
    "rwas_list": CoinGeckoEndpointConfig(
        name="rwas_list",
        path="/rwas/list",
    ),
    # Reference list of RWA issuer id/name pairs. Single response.
    "rwas_issuers_list": CoinGeckoEndpointConfig(
        name="rwas_issuers_list",
        path="/rwas/issuers/list",
    ),
}

ENDPOINTS = tuple(COINGECKO_ENDPOINTS.keys())

# Only the timeseries endpoints take a server-side date filter. Every catalog and snapshot endpoint
# exposes no updated_after/since parameter, so those stay full refresh with an empty candidate list.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: [incremental_field(config.date_field)] if config.date_field else []
    for name, config in COINGECKO_ENDPOINTS.items()
}

# The timeseries endpoints re-read the window holding the last synced day, so the still-moving
# current day is restated instead of frozen at whatever it was first imported as. Append would
# write a second row for every day in that overlap, so merge is the only valid incremental mode.
MERGE_ONLY_ENDPOINTS = tuple(name for name, config in COINGECKO_ENDPOINTS.items() if config.date_field)

# The per-coin and per-exchange endpoints can only sync once their IDs are configured, so they start
# disabled rather than queueing a sync that can only fail.
SHOULD_SYNC_DEFAULT = {name: config.should_sync_default for name, config in COINGECKO_ENDPOINTS.items()}

PER_COIN_ENDPOINTS = tuple(name for name, config in COINGECKO_ENDPOINTS.items() if config.per_coin)
PER_EXCHANGE_ENDPOINTS = tuple(name for name, config in COINGECKO_ENDPOINTS.items() if config.per_exchange)

# Endpoints a Demo key can't reach at all, so they are offered only to a source configured with a
# Pro key rather than queueing a sync that can only 401.
PRO_ONLY_ENDPOINTS = tuple(name for name, config in COINGECKO_ENDPOINTS.items() if config.pro_only)
