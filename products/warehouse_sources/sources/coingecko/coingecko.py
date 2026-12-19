import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Optional

from requests import Response
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.coingecko.settings import (
    CHART_WINDOW_DAYS,
    COINGECKO_ENDPOINTS,
    DEFAULT_HISTORY_DAYS,
    EXCHANGE_RATES_ENDPOINT,
    EXCHANGE_TICKERS_ENDPOINT,
    EXCHANGE_VOLUME_CHART_ENDPOINT,
    FEAR_AND_GREED_CHART_ENDPOINT,
    GLOBAL_CHART_DAYS_OPTIONS,
    GLOBAL_MARKET_CAP_CHART_ENDPOINT,
    MARKET_CHART_ENDPOINT,
    MAX_COINS,
    MAX_EXCHANGES,
    MINIMUM_START_DATE,
    OHLC_ENDPOINT,
    SUPPLY_BREAKDOWN_ENDPOINT,
    SUPPORTED_VS_CURRENCIES_ENDPOINT,
    TICKERS_ENDPOINT,
    CoinGeckoEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    PageNumberPaginator,
    ResponseAction,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    create_auth,
    create_response_hooks,
    lift_nested,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

# Two distinct hosts: the free Demo plan (and keyless public access) live on api.coingecko.com,
# paid Pro plans on pro-api.coingecko.com. The plan also selects which API-key header to send.
DEMO_BASE_URL = "https://api.coingecko.com/api/v3"
PRO_BASE_URL = "https://pro-api.coingecko.com/api/v3"

PLAN_DEMO = "demo"
PLAN_PRO = "pro"

# /coins/markets allows up to 250 per page; other paginated endpoints accept it too.
PAGE_SIZE = 250
MAX_RETRY_ATTEMPTS = 6
# Per-request (connect, read) ceiling. Left unset, a server that accepts the connection and then
# never answers holds an import worker open for the whole run. The per-coin endpoints issue one
# request per coin per page or per window, so one stalled request blocks every coin behind it.
REQUEST_TIMEOUT_SECONDS = 60

NO_COINS_ERROR = "No coin IDs configured"
NO_EXCHANGES_ERROR = "No exchange IDs configured"
NO_SUPPLY_BREAKDOWN_ERROR = "No configured coin has a supply breakdown"

# CoinGecko signals rate limiting via a 429 status (retried by the client on status alone) and, on the
# keyless/demo tier, via a 200/4xx body carrying ``{"status":{"error_code":429}}``. The client only
# retries on 429/5xx status, so classify that in-body envelope as retryable by content substring. Both
# whitespace variants are matched so the classification survives a compact- vs spaced-JSON server, the
# same way the old structural ``status.error_code == 429`` check was whitespace-agnostic.
RATE_LIMIT_BODY_MARKERS = ('"error_code":429', '"error_code": 429')

_RATE_LIMIT_RESPONSE_ACTIONS: list[ResponseAction] = [
    {"content": marker, "action": "retry"} for marker in RATE_LIMIT_BODY_MARKERS
]

# Column each of the three parallel series in a market chart response lands in.
_MARKET_CHART_SERIES = {"prices": "price", "market_caps": "market_cap", "total_volumes": "total_volume"}

# The global market cap chart answers with two parallel series already named as we want the columns.
_GLOBAL_CHART_SERIES = {"market_cap": "market_cap", "volume": "volume"}

_OHLC_COLUMNS = ("open", "high", "low", "close")

# CoinGecko has a supply breakdown for only some coins (its /coins/{id} `has_supply_breakdown` flag),
# so a configured coin without one is skipped rather than failing the whole table.
_SNAPSHOT_RESPONSE_ACTIONS: list[ResponseAction] = [
    *_RATE_LIMIT_RESPONSE_ACTIONS,
    {"status_code": 404, "action": "ignore"},
]


@dataclasses.dataclass(frozen=True)
class CoinGeckoResumeConfig:
    # Next page to fetch for paginated endpoints. Unused for single-response reference endpoints.
    page: int = 1
    # Index into the configured coin or exchange list of the item the fan-out resumes at. Only the
    # paginated ticker endpoints checkpoint mid-list; the timeseries endpoints resume whole windows.
    coin_index: int = 0
    # ISO date (YYYY-MM-DD) of the first day the next window should fetch, for the timeseries
    # endpoints. None for the endpoints that fetch no date range.
    next_start: str | None = None


def _base_url(plan: str) -> str:
    return PRO_BASE_URL if plan == PLAN_PRO else DEMO_BASE_URL


def _api_key_header(plan: str) -> str:
    return "x-cg-pro-api-key" if plan == PLAN_PRO else "x-cg-demo-api-key"


def _headers(plan: str, api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers[_api_key_header(plan)] = api_key
    return headers


def _client_config(plan: str, api_key: str) -> ClientConfig:
    return {
        "base_url": _base_url(plan),
        # Only non-secret headers here; the API key rides in the framework auth config so its
        # value is redacted from logs and raised error messages.
        "headers": {"Accept": "application/json"},
        "auth": {
            "type": "api_key",
            "api_key": api_key,
            "name": _api_key_header(plan),
            "location": "header",
        },
        "max_retries": MAX_RETRY_ATTEMPTS,
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def _rest_client(plan: str, api_key: str) -> RESTClient:
    """Client for the per-coin endpoints, whose fan-out over the configured coin list can't be
    expressed declaratively. Read off the same config as the declarative path so the two can't
    drift apart."""
    config = _client_config(plan, api_key)
    return RESTClient(
        base_url=config["base_url"],
        headers=config["headers"],
        auth=create_auth(config["auth"]),
        max_retry_attempts=config["max_retries"],
        request_timeout=config["request_timeout"],
    )


class CoinGeckoPagePaginator(PageNumberPaginator):
    """CoinGecko paginates with ``page``/``per_page``. A short page (fewer than ``per_page`` items) or
    an empty page is the last one — stop without paying an extra empty-page request, since the free
    tier's tight rate limits make sparing that request worthwhile. Resume replays the last full page
    (merge dedupes on the primary key).

    ``max_pages`` caps the page number for endpoints the API refuses to page past (e.g. /insights
    rejects page > 20); the base class stops once the next page would exceed it."""

    def __init__(self, page_size: int, max_pages: Optional[int] = None) -> None:
        super().__init__(base_page=1, page_param="page", maximum_page=max_pages)
        self._page_size = page_size

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        if self._has_next_page and data is not None and len(data) < self._page_size:
            self._has_next_page = False


def _parse_ids(ids: Optional[str], max_count: int) -> list[str]:
    if not ids:
        return []
    # Split one part further than the cap so the cap check downstream can still see that the list
    # overflowed, while a pathological string can never materialize more than that many parts.
    parsed: list[str] = []
    seen: set[str] = set()
    for raw in ids.split(",", max_count + 1)[: max_count + 1]:
        item = raw.strip().lower()
        if item and item not in seen:
            seen.add(item)
            parsed.append(item)
    return parsed


def _parse_coin_ids(coin_ids: Optional[str]) -> list[str]:
    return _parse_ids(coin_ids, MAX_COINS)


def _parse_exchange_ids(exchange_ids: Optional[str]) -> list[str]:
    return _parse_ids(exchange_ids, MAX_EXCHANGES)


def _ids_for_fanout(
    config: CoinGeckoEndpointConfig,
    coin_ids: Optional[str],
    exchange_ids: Optional[str],
    logger: FilteringBoundLogger,
) -> list[str]:
    if config.per_exchange:
        ids, max_count, empty_error, label = (
            _parse_exchange_ids(exchange_ids),
            MAX_EXCHANGES,
            NO_EXCHANGES_ERROR,
            "exchange",
        )
    else:
        ids, max_count, empty_error, label = _parse_coin_ids(coin_ids), MAX_COINS, NO_COINS_ERROR, "coin"
    if not ids:
        raise ValueError(empty_error)
    if len(ids) > max_count:
        logger.warning(f"CoinGecko: more than {max_count} {label} IDs configured, syncing only the first {max_count}")
        ids = ids[:max_count]
    return ids


def _coerce_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def default_start_date() -> date:
    return datetime.now(UTC).date() - timedelta(days=DEFAULT_HISTORY_DAYS)


def start_date_error(start_date: Optional[str]) -> Optional[str]:
    """Validation-time check for an unusable `start_date`.

    A value earlier than `MINIMUM_START_DATE` is rejected here (credential validation) so a new
    source can't be configured to run away, and re-checked in `_chart_pages` so a previously stored
    configuration can't either. A value that doesn't parse is rejected too, because the sync falls
    back to the default window and would otherwise sync a different range than the one asked for.
    """
    if not start_date or not start_date.strip():
        return None

    parsed = _coerce_date(start_date)
    if parsed is None:
        return f"Couldn't read '{start_date}' as a date. Use the format YYYY-MM-DD, for example 2025-01-01."
    if parsed < MINIMUM_START_DATE:
        return f"CoinGecko has no data before {MINIMUM_START_DATE.isoformat()}. Enter that date or a later one."
    return None


def _from_millis(value: Any) -> Optional[datetime]:
    """Chart timestamps arrive as UNIX milliseconds. A non-numeric value means the point isn't
    usable as a cursor or a key, so callers drop it rather than writing a column of mixed types."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def _ticker_row(row: dict[str, Any], coin_id: str) -> dict[str, Any]:
    """Pin the queried coin onto the row and lift the exchange id out of the nested ``market``
    object, so every part of the primary key is a flat, always-present column."""
    ticker = dict(row)
    ticker["coin_id"] = coin_id
    market = ticker.get("market")
    ticker["market_identifier"] = market.get("identifier") if isinstance(market, dict) else None
    return ticker


def _exchange_ticker_row(row: dict[str, Any], exchange_id: str) -> dict[str, Any]:
    """Pin the queried exchange onto the row, so the primary key never depends on the nested
    ``market`` object. The row already carries the ``coin_id`` of its base coin."""
    return {**row, "exchange_id": exchange_id}


def _supply_breakdown_row(body: dict[str, Any], coin_id: str) -> dict[str, Any]:
    """Lift the ``supply_data`` totals into columns. The wallet list stays one column, because a coin
    has any number of non-circulating wallets."""
    if not isinstance(body.get("supply_data"), dict) or not isinstance(body.get("non_circulating_wallets"), list):
        raise ValueError(
            "Required a supply breakdown object with supply_data and non_circulating_wallets. "
            "The API response shape may have changed."
        )
    return {**lift_nested(body, "supply_data"), "coin_id": coin_id}


def _single_object_body(page: list[Any], expected: str) -> dict[str, Any]:
    """These endpoints answer with a single object, which the client hands over as a one-item page.
    Anything else is a changed response shape rather than a row."""
    if len(page) == 1 and isinstance(page[0], dict):
        return page[0]
    raise ValueError(f"Required {expected}. The API response shape may have changed.")


def _zip_series(body: dict[str, Any], series: dict[str, str], base: dict[str, Any]) -> list[dict[str, Any]]:
    """Zip parallel ``[timestamp, value]`` series into one row per timestamp, ordered ascending."""
    rows: dict[datetime, dict[str, Any]] = {}
    for key, column in series.items():
        for point in body.get(key) or []:
            if not isinstance(point, list) or len(point) < 2:
                continue
            timestamp = _from_millis(point[0])
            if timestamp is None:
                continue
            rows.setdefault(timestamp, {**base, "timestamp": timestamp})[column] = point[1]
    return [rows[timestamp] for timestamp in sorted(rows)]


def _market_chart_rows(page: list[Any], coin_id: str) -> list[dict[str, Any]]:
    body = _single_object_body(page, "a market chart object carrying price, market cap and volume series")
    return _zip_series(body, _MARKET_CHART_SERIES, {"coin_id": coin_id})


def _global_market_cap_chart_rows(page: list[Any]) -> list[dict[str, Any]]:
    body = _single_object_body(page, "a global market cap chart object carrying market cap and volume series")
    return _zip_series(body, _GLOBAL_CHART_SERIES, {})


def _fear_and_greed_rows(page: list[Any]) -> list[dict[str, Any]]:
    """Map each ``[timestamp, value, sentiment]`` point onto a row.

    The ``fear_and_greed`` envelope holds a bare array of points, which is the page itself."""
    rows: list[dict[str, Any]] = []
    for point in page:
        if not isinstance(point, list):
            raise ValueError("Required a fear and greed array of points. The API response shape may have changed.")
        if len(point) < 3:
            continue
        timestamp = _from_millis(point[0])
        if timestamp is None:
            continue
        rows.append({"timestamp": timestamp, "value": point[1], "sentiment": point[2]})
    return sorted(rows, key=lambda row: row["timestamp"])


def _exchange_rate_rows(page: list[Any]) -> list[dict[str, Any]]:
    """Flatten the ``rates`` object, which is keyed by currency code rather than being a row list,
    into a row per currency with the code as its id."""
    body = _single_object_body(page, "an exchange rates object keyed by currency code")
    return [{"id": code, **rate} for code, rate in body.items() if isinstance(rate, dict)]


def _global_chart_days(should_use_incremental_field: bool, db_incremental_field_last_value: Any) -> str:
    """Pick the smallest `days` window that still covers everything since the watermark.

    The endpoint takes no from/to range, so the window is how far back an incremental run reads.
    The day holding the watermark is re-read rather than skipped: it was still moving when it first
    landed, and merge dedupes the overlap.
    """
    last_value = _coerce_date(db_incremental_field_last_value) if should_use_incremental_field else None
    if last_value is None:
        return "max"

    days_since = (datetime.now(UTC).date() - last_value).days + 1
    for option in GLOBAL_CHART_DAYS_OPTIONS:
        if option != "max" and days_since <= int(option):
            return option
    return "max"


def _exchange_volume_rows(page: list[Any], exchange_id: str) -> list[dict[str, Any]]:
    """Map each ``[timestamp, volume_in_btc]`` point onto a row.

    CoinGecko sends the volume as a decimal string, and documents a number too, so it is
    normalised to a float to keep one column type."""
    rows: list[dict[str, Any]] = []
    for point in page:
        if not isinstance(point, list):
            raise ValueError("Required a volume chart array of points. The API response shape may have changed.")
        if len(point) < 2:
            continue
        timestamp = _from_millis(point[0])
        if timestamp is None:
            continue
        try:
            volume = float(point[1])
        except (TypeError, ValueError):
            continue
        rows.append({"exchange_id": exchange_id, "timestamp": timestamp, "volume_btc": volume})
    return rows


def _supported_currency_rows(page: list[Any]) -> list[dict[str, Any]]:
    """Map the bare array of currency codes onto a row per code."""
    if not all(isinstance(code, str) for code in page):
        raise ValueError("Required an array of currency codes. The API response shape may have changed.")
    return [{"id": code} for code in page]


def _ohlc_rows(page: list[Any], coin_id: str) -> list[dict[str, Any]]:
    """Map each ``[timestamp, open, high, low, close]`` candle onto a row.

    ``/coins/{id}/ohlc/range`` answers with a bare array of candles, which is the page itself."""
    rows: list[dict[str, Any]] = []
    for candle in page:
        if not isinstance(candle, list) or len(candle) < 5:
            continue
        timestamp = _from_millis(candle[0])
        if timestamp is None:
            continue
        rows.append({"coin_id": coin_id, "timestamp": timestamp, **dict(zip(_OHLC_COLUMNS, candle[1:5]))})
    return rows


_CHART_ROW_BUILDERS: dict[str, Callable[[list[Any], str], list[dict[str, Any]]]] = {
    MARKET_CHART_ENDPOINT: _market_chart_rows,
    OHLC_ENDPOINT: _ohlc_rows,
    EXCHANGE_VOLUME_CHART_ENDPOINT: _exchange_volume_rows,
}

# Per-coin endpoints that answer with one object per coin, keyed to the builder that turns it into a row.
_SNAPSHOT_ROW_BUILDERS: dict[str, Callable[[dict[str, Any], str], dict[str, Any]]] = {
    SUPPLY_BREAKDOWN_ENDPOINT: _supply_breakdown_row,
}

_TICKER_ROW_BUILDERS: dict[str, Callable[[dict[str, Any], str], dict[str, Any]]] = {
    TICKERS_ENDPOINT: _ticker_row,
    EXCHANGE_TICKERS_ENDPOINT: _exchange_ticker_row,
}

# Top-level endpoints whose body is a single object rather than a row list, keyed to the builder
# that reshapes it. Membership also routes them away from the declarative top-level path.
_TOP_LEVEL_ROW_BUILDERS: dict[str, Callable[[list[Any]], list[dict[str, Any]]]] = {
    GLOBAL_MARKET_CAP_CHART_ENDPOINT: _global_market_cap_chart_rows,
    FEAR_AND_GREED_CHART_ENDPOINT: _fear_and_greed_rows,
    EXCHANGE_RATES_ENDPOINT: _exchange_rate_rows,
    SUPPORTED_VS_CURRENCIES_ENDPOINT: _supported_currency_rows,
}


def _ticker_pages(
    client: RESTClient,
    config: CoinGeckoEndpointConfig,
    parent_ids: list[str],
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    hooks = create_response_hooks(_RATE_LIMIT_RESPONSE_ACTIONS, resource_name=config.name)
    build_row = _TICKER_ROW_BUILDERS[config.name]
    page_size = config.page_size or PAGE_SIZE
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    start_index = resume.coin_index if resume is not None else 0

    for index in range(start_index, len(parent_ids)):
        parent_id = parent_ids[index]
        initial_paginator_state = {"page": resume.page} if resume is not None and index == start_index else None

        def save_checkpoint(state: Optional[dict[str, Any]], coin_index: int = index) -> None:
            # Persist AFTER a page is yielded so a crash re-yields the last page rather than
            # skipping it. No next page means this coin or exchange is done, so the checkpoint moves on.
            if state and state.get("page") is not None:
                resumable_source_manager.save_state(
                    CoinGeckoResumeConfig(page=int(state["page"]), coin_index=coin_index)
                )
            else:
                resumable_source_manager.save_state(CoinGeckoResumeConfig(coin_index=coin_index + 1))

        for page in client.paginate(
            path=config.path.format(id=parent_id),
            # The ticker endpoints take no per_page parameter, because their page size is fixed at
            # 100, which only feeds the paginator's short-page check.
            params=dict(config.extra_params),
            paginator=CoinGeckoPagePaginator(page_size, config.max_pages),
            data_selector=config.data_selector,
            data_selector_required=True,
            hooks=hooks,
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_paginator_state,
        ):
            yield [build_row(row, parent_id) for row in page]


def _snapshot_pages(
    client: RESTClient,
    config: CoinGeckoEndpointConfig,
    parent_ids: list[str],
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    hooks = create_response_hooks(_SNAPSHOT_RESPONSE_ACTIONS, resource_name=config.name)
    build_row = _SNAPSHOT_ROW_BUILDERS[config.name]
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    start_index = resume.coin_index if resume is not None else 0

    yielded = False

    for index in range(start_index, len(parent_ids)):
        parent_id = parent_ids[index]
        # An ignored 404 yields no page at all, unlike an empty 200 body, which must fail loud below.
        page: Optional[list[Any]] = next(
            client.paginate(
                path=config.path.format(id=parent_id),
                params=dict(config.extra_params),
                paginator=SinglePagePaginator(),
                hooks=hooks,
            ),
            None,
        )
        resumable_source_manager.save_state(CoinGeckoResumeConfig(coin_index=index + 1))
        if page is None:
            resumable_source_manager.safe_point()
            continue
        yield [build_row(_single_object_body(page, f"a {config.name} object"), parent_id)]
        yielded = True

    # A full refresh that writes no rows leaves the last snapshot in place, so a coin list with no
    # breakdown at all must fail rather than keep showing stale supply figures.
    if not yielded and start_index == 0:
        raise ValueError(NO_SUPPLY_BREAKDOWN_ERROR)


def _fetch_single_page(
    client: RESTClient,
    path: str,
    params: dict[str, Any],
    data_selector: Optional[str],
    hooks: Optional[dict[str, Any]],
    data_selector_required: bool = False,
) -> list[Any]:
    # One request, so the paginator yields at most one page. Walked with a loop rather than next():
    # a StopIteration escaping into the calling generator surfaces as a RuntimeError.
    for page in client.paginate(
        path=path,
        params=params,
        paginator=SinglePagePaginator(),
        data_selector=data_selector,
        data_selector_required=data_selector_required,
        hooks=hooks,
    ):
        return page
    return []


def _window_params(config: CoinGeckoEndpointConfig, start: date, end: date) -> dict[str, Any]:
    if config.epoch_range:
        # UNIX seconds from the start of the first day to the last second of the last day.
        start_at = datetime.combine(start, time.min, tzinfo=UTC)
        end_at = datetime.combine(end + timedelta(days=1), time.min, tzinfo=UTC) - timedelta(seconds=1)
        return {**config.extra_params, "from": int(start_at.timestamp()), "to": int(end_at.timestamp())}
    return {**config.extra_params, "from": start.isoformat(), "to": end.isoformat()}


def _chart_pages(
    client: RESTClient,
    config: CoinGeckoEndpointConfig,
    parent_ids: list[str],
    start_date: Optional[str],
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    hooks = create_response_hooks(_RATE_LIMIT_RESPONSE_ACTIONS, resource_name=config.name)
    build_rows = _CHART_ROW_BUILDERS[config.name]
    window_days = config.window_days or CHART_WINDOW_DAYS

    # Re-checked here (not just at credential validation) so a configuration stored before this
    # floor existed can't schedule a runaway backfill either.
    base_start = max(_coerce_date(start_date) or default_start_date(), MINIMUM_START_DATE)
    if should_use_incremental_field:
        last_value = _coerce_date(db_incremental_field_last_value)
        if last_value is not None:
            # Start at the last synced day rather than the day after: that day was still moving
            # when it first landed, so re-reading it restates it and merge dedupes the overlap.
            # Endpoints that revise older days re-read those too.
            base_start = max(base_start, last_value - timedelta(days=config.revision_days))

    end_boundary = datetime.now(UTC).date()

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    cursor = base_start
    if resume is not None:
        resumed_start = _coerce_date(resume.next_start)
        if resumed_start is not None:
            cursor = resumed_start
            logger.debug(f"CoinGecko: resuming {config.name} from {cursor.isoformat()}")

    while cursor <= end_boundary:
        window_end = min(cursor + timedelta(days=window_days - 1), end_boundary)
        params = _window_params(config, cursor, window_end)

        # One batch per window, holding every coin's (or exchange's) rows for it. The pipeline
        # commits the incremental watermark to the highest timestamp it has seen after each batch, so a batch
        # must never carry one coin past a window another coin has not been fetched for: the next
        # job starts from that watermark and would skip the coin left behind. Whole windows keep
        # the watermark behind every coin, and make `sort_mode="asc"` true batch over batch.
        # A window is one daily point per coin per day, so it stays small enough to hold.
        window_rows: list[dict[str, Any]] = []
        for parent_id in parent_ids:
            page = _fetch_single_page(client, config.path.format(id=parent_id), params, config.data_selector, hooks)
            window_rows.extend(build_rows(page, parent_id))

        if window_rows:
            yield window_rows

        cursor = window_end + timedelta(days=1)
        # Saved AFTER yielding so a crash re-fetches the last window (merge dedupes it) instead of
        # skipping it.
        resumable_source_manager.save_state(CoinGeckoResumeConfig(next_start=cursor.isoformat()))


def _fan_out_source(
    plan: str,
    api_key: str,
    config: CoinGeckoEndpointConfig,
    coin_ids: Optional[str],
    exchange_ids: Optional[str],
    start_date: Optional[str],
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    client = _rest_client(plan, api_key)

    if config.name in _SNAPSHOT_ROW_BUILDERS:
        return SourceResponse(
            name=config.name,
            items=lambda: _snapshot_pages(
                client=client,
                config=config,
                parent_ids=_ids_for_fanout(config, coin_ids, exchange_ids, logger),
                resumable_source_manager=resumable_source_manager,
            ),
            primary_keys=config.primary_keys,
            # A point-in-time snapshot carries no stable created_at to partition on.
            partition_count=None,
            partition_size=None,
        )

    if config.date_field is None:
        return SourceResponse(
            name=config.name,
            items=lambda: _ticker_pages(
                client=client,
                config=config,
                parent_ids=_ids_for_fanout(config, coin_ids, exchange_ids, logger),
                resumable_source_manager=resumable_source_manager,
            ),
            primary_keys=config.primary_keys,
            # A market-pair snapshot carries no stable created_at to partition on.
            partition_count=None,
            partition_size=None,
        )

    return SourceResponse(
        name=config.name,
        items=lambda: _chart_pages(
            client=client,
            config=config,
            parent_ids=_ids_for_fanout(config, coin_ids, exchange_ids, logger),
            start_date=start_date,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=[config.date_field],
        sort_mode="asc",
    )


def _reshaped_pages(
    client: RESTClient,
    config: CoinGeckoEndpointConfig,
    params: dict[str, Any],
    build_rows: Callable[[list[Any]], list[dict[str, Any]]],
) -> Iterator[list[dict[str, Any]]]:
    hooks = create_response_hooks(_RATE_LIMIT_RESPONSE_ACTIONS, resource_name=config.name)
    page = _fetch_single_page(client, config.path, params, config.data_selector, hooks, data_selector_required=True)
    rows = build_rows(page)
    if rows:
        yield rows


def _reshaped_top_level_source(
    plan: str,
    api_key: str,
    config: CoinGeckoEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    client = _rest_client(plan, api_key)
    build_rows = _TOP_LEVEL_ROW_BUILDERS[config.name]
    params: dict[str, Any] = dict(config.extra_params)

    if config.date_field is None:
        return SourceResponse(
            name=config.name,
            items=lambda: _reshaped_pages(client, config, params, build_rows),
            primary_keys=config.primary_keys,
            # A rate snapshot carries no stable created_at to partition on.
            partition_count=None,
            partition_size=None,
        )

    # The endpoint takes a relative `days` window instead of a from/to range, so an incremental run
    # narrows that window rather than moving a cursor.
    params["days"] = _global_chart_days(should_use_incremental_field, db_incremental_field_last_value)
    return SourceResponse(
        name=config.name,
        items=lambda: _reshaped_pages(client, config, params, build_rows),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=[config.date_field],
        sort_mode="asc",
    )


def _top_level_source(
    plan: str,
    api_key: str,
    config: CoinGeckoEndpointConfig,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    page_size = config.page_size or PAGE_SIZE
    params: dict[str, Any] = dict(config.extra_params)
    if config.paginated:
        params["per_page"] = page_size

    rest_config: RESTAPIConfig = {
        "client": _client_config(plan, api_key),
        "resources": [
            {
                "name": config.name,
                "endpoint": {
                    "path": config.path,
                    "params": params,
                    # Bare-array bodies, or the rows under the endpoint's envelope key. A body that
                    # carries neither means the response shape changed (or an unexpected error
                    # envelope) — fail loud rather than syncing a garbage row.
                    "data_selector": config.data_selector,
                    "data_selector_required": True,
                    "paginator": CoinGeckoPagePaginator(page_size, config.max_pages)
                    if config.paginated
                    else SinglePagePaginator(),
                    # The keyless/demo tier reports rate limiting inside a success-status body; the
                    # client retries on status only, so promote that in-body signal to a retry.
                    "response_actions": _RATE_LIMIT_RESPONSE_ACTIONS,
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if config.paginated and resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"page": resume.page}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields the
        # last page (merge dedupes) rather than skipping it.
        if state and state.get("page") is not None:
            resumable_source_manager.save_state(CoinGeckoResumeConfig(page=int(state["page"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=config.name,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        # Snapshot/reference endpoints expose no stable created_at, so there's nothing to partition on.
        partition_count=None,
        partition_size=None,
        column_hints=resource.column_hints,
    )


def coingecko_source(
    plan: str,
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CoinGeckoResumeConfig],
    coin_ids: Optional[str] = None,
    exchange_ids: Optional[str] = None,
    start_date: Optional[str] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = COINGECKO_ENDPOINTS[endpoint]

    if config.name in _TOP_LEVEL_ROW_BUILDERS:
        return _reshaped_top_level_source(
            plan=plan,
            api_key=api_key,
            config=config,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        )

    if config.per_coin or config.per_exchange:
        return _fan_out_source(
            plan=plan,
            api_key=api_key,
            config=config,
            coin_ids=coin_ids,
            exchange_ids=exchange_ids,
            start_date=start_date,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        )

    return _top_level_source(
        plan=plan,
        api_key=api_key,
        config=config,
        team_id=team_id,
        job_id=job_id,
        resumable_source_manager=resumable_source_manager,
        db_incremental_field_last_value=db_incremental_field_last_value,
    )


def validate_credentials(plan: str, api_key: str) -> bool:
    """Confirm the key is genuine by pinging with the plan's auth header. A valid key returns 200;
    an invalid one returns 401. Transient/network failures also map to False (not validated)."""
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,) if api_key else ()),
        f"{_base_url(plan)}/ping",
        headers=_headers(plan, api_key),
    )
    return ok
