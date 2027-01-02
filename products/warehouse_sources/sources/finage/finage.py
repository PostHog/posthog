import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.finage.settings import (
    FINAGE_ENDPOINTS,
    FinageAssetClass,
    FinageEndpointConfig,
    FinageEndpointKind,
)
from products.warehouse_sources.sources.sdk import SourceResponse, frozen, make_tracked_session, retry_with_deadline

# Finage returns a wrapper object for the quote and aggregate endpoints and a bare array for the
# fundamentals ones, so every caller narrows the body before reading it.
JsonBody = dict[str, Any] | list[Any]

FINAGE_BASE_URL = "https://api.finage.co.uk"

# Daily OHLCV bars are the canonical historical-price grain. Finer intervals (minute/hour) explode row
# counts and are better served by the WebSocket feed, so the aggregate window is fixed to daily here.
AGG_MULTIPLIER = 1
AGG_TIMESPAN = "day"
# Finage caps `limit` at 50000. A symbol can't accumulate that many daily bars (~200 years), so one
# request per symbol covers the whole window without pagination.
AGG_LIMIT = 50000
DEFAULT_START_DATE = "2020-01-01"

# Statement endpoints return the most recent filings first and cap the response with `limit`. 100
# filings reaches back further than any statement stays comparable, for annual and quarterly alike.
STATEMENT_LIMIT = 100

# The calendar endpoints require `from` and `to` on every request and cover every listed company
# rather than the configured symbols, so the backfill window is walked in slices. The slice length
# bounds how many rows one response has to hold in memory.
CALENDAR_WINDOW_DAYS = 30
# Both calendars publish events once they are declared, which is weeks before they take effect. The
# window runs past today so a sync picks up the events that are already scheduled.
CALENDAR_FORWARD_DAYS = 90

# The symbol list is page-numbered with no total count, so the walk stops on an empty page. The cap
# bounds it anyway: an API that ignores `page` would otherwise re-serve page one for ever.
SYMBOL_LIST_MAX_PAGES = 500

# The snapshot API sends quotes by default and trades only when asked, so both are requested
# explicitly. Leaving out `symbols` returns every symbol in the market.
SNAPSHOT_PARAMS = {"quotes": "true", "trades": "true"}
SNAPSHOT_SECTIONS = (("lastQuotes", "quote"), ("lastTrades", "trade"))

REQUEST_TIMEOUT_SECONDS = 60

# Each symbol costs one request per point-in-time sync and one 50k-row fetch per aggregate sync, so the
# list is a fan-out multiplier. Cap it so a member can't save thousands of symbols and blow up every sync.
MAX_SYMBOLS = 100
# US tickers are short and alphanumeric; dots/hyphens cover class shares (e.g. BRK.B, BF-B).
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
# Forex and crypto symbols are concatenated currency pairs (GBPUSD, BTCUSD, MATICUSDT) — no separators.
PAIR_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{4,20}$")
# Finage's US stock history doesn't meaningfully predate this; a floor rejects typos and unbounded ranges.
MIN_START_DATE = "2000-01-01"


class FinageRetryableError(Exception):
    """Raised for 429 / 5xx so tenacity retries; terminal statuses (401/403/404) are not wrapped."""


class FinageConfigError(ValueError):
    """Raised when the user-supplied symbols / start_date fail validation."""


def parse_symbols(symbols: str) -> list[str]:
    """Split the user's comma-separated symbol field into a clean, de-duplicated, upper-cased list."""
    seen: set[str] = set()
    parsed: list[str] = []
    for raw in symbols.split(","):
        symbol = raw.strip().upper()
        if symbol and symbol not in seen:
            seen.add(symbol)
            parsed.append(symbol)
    return parsed


def _validate_symbol_list(
    symbols: list[str], pattern: re.Pattern[str], *, label: str, example: str, allow_empty: bool
) -> None:
    """Reject an oversized or malformed symbol list for one asset class."""
    if not symbols:
        if allow_empty:
            return
        raise FinageConfigError(f"Enter at least one {label} symbol to sync.")
    if len(symbols) > MAX_SYMBOLS:
        raise FinageConfigError(
            f"Too many {label} symbols ({len(symbols)}). Enter at most {MAX_SYMBOLS} comma-separated symbols."
        )
    invalid = [s for s in symbols if not pattern.match(s)]
    if invalid:
        preview = ", ".join(invalid[:5])
        raise FinageConfigError(f"Invalid {label} symbol(s): {preview}. Use symbols like {example}.")


def validate_source_config(
    symbols: list[str],
    start_date: str,
    forex_symbols: list[str] | None = None,
    crypto_symbols: list[str] | None = None,
) -> None:
    """Reject oversized symbol lists, malformed tickers, and out-of-range start dates before a sync runs.

    Each symbol fans out into its own Finage request (and, for aggregates, up to a 50k-row fetch), so an
    unbounded symbol list or a start date in the distant past is a resource-exhaustion vector. Raises
    `FinageConfigError` with a user-facing message on the first problem found.

    Only the stock list is required; forex and crypto are opt-in, and their tables sync nothing when
    the matching list is empty.
    """
    _validate_symbol_list(symbols, SYMBOL_PATTERN, label="stock", example="AAPL, MSFT, BRK.B", allow_empty=False)
    _validate_symbol_list(
        forex_symbols or [], PAIR_SYMBOL_PATTERN, label="forex", example="GBPUSD, EURUSD", allow_empty=True
    )
    _validate_symbol_list(
        crypto_symbols or [], PAIR_SYMBOL_PATTERN, label="crypto", example="BTCUSD, ETHUSD", allow_empty=True
    )

    try:
        parsed_start = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=UTC).date()
    except ValueError:
        raise FinageConfigError(f"Invalid backfill start date '{start_date}'. Use the format YYYY-MM-DD.")
    floor = datetime.strptime(MIN_START_DATE, "%Y-%m-%d").date()
    today = datetime.now(UTC).date()
    if parsed_start < floor:
        raise FinageConfigError(f"Backfill start date must be on or after {MIN_START_DATE}.")
    if parsed_start > today:
        raise FinageConfigError("Backfill start date can't be in the future.")


def _ms_to_date(timestamp_ms: Any) -> str | None:
    """Convert a Finage millisecond epoch timestamp to an ISO date string for partitioning."""
    if timestamp_ms is None:
        return None
    try:
        return datetime.fromtimestamp(int(timestamp_ms) / 1000, tz=UTC).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _is_iso_date(value: Any) -> bool:
    """True only for a canonical `YYYY-MM-DD` string.

    `strptime` accepts a date with the leading zeros left off, so "2021-1-8" parses. Left alone it
    would key the same day two ways and merge as two rows, hence the round-trip comparison.
    """
    if not isinstance(value, str):
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat() == value
    except ValueError:
        return False


@retry_with_deadline(
    retry=retry_if_exception_type((FinageRetryableError, requests.ReadTimeout, requests.ConnectionError)),
    stop=stop_after_attempt(5),
    wait=wait_exponential_jitter(initial=1, max=30),
    reraise=True,
)
def _fetch_json(
    session: requests.Session,
    path: str,
    api_key: str,
    logger: FilteringBoundLogger,
    params: Optional[dict[str, Any]] = None,
) -> JsonBody:
    request_params: dict[str, Any] = {"apikey": api_key, **(params or {})}
    url = f"{FINAGE_BASE_URL}{path}"
    response = session.get(url, params=request_params, timeout=REQUEST_TIMEOUT_SECONDS)

    if response.status_code == 429 or response.status_code >= 500:
        raise FinageRetryableError(f"Finage API error (retryable): status={response.status_code}, path={path}")

    # 401 (bad/missing key) and 403 (plan doesn't cover this data) are permanent — surface them as an
    # HTTPError so `get_non_retryable_errors` can match and stop the sync. The URL query carries the raw
    # apikey, so strip it: the default `raise_for_status` message embeds the full URL (credential and all)
    # into the exception, which is then written to error logs. Dropping the query keeps the matchable
    # `... for url: https://api.finage.co.uk/<path>` prefix without leaking the key.
    if response.status_code >= 400:
        safe_url = (response.url or "").split("?", 1)[0]
        raise requests.HTTPError(
            f"{response.status_code} Client Error: {response.reason} for url: {safe_url}",
            response=response,
        )

    return response.json()


def validate_credentials(api_key: str) -> int | None:
    """Probe a basic stock endpoint and return the HTTP status code (or None on a transport error).

    `/last/stock/AAPL` needs only a stocks subscription, so it's the cheapest genuine token check.
    """
    try:
        # Redact the key so the probe URL is never persisted raw in tracked logs / sample capture.
        response = make_tracked_session(redact_values=(api_key,)).get(
            f"{FINAGE_BASE_URL}/last/stock/AAPL", params={"apikey": api_key}, timeout=10
        )
        return response.status_code
    except Exception:
        return None


def _handle_symbol_http_error(exc: requests.HTTPError, logger: FilteringBoundLogger, what: str) -> None:
    """Re-raise auth/plan failures (401/403) to stop the whole sync; warn-and-skip any other per-symbol error."""
    status = exc.response.status_code if exc.response is not None else None
    if status in (401, 403):
        raise exc
    logger.warning(f"Finage: {what} failed (status={status}), skipping")


def _iter_point_in_time_rows(
    session: requests.Session,
    api_key: str,
    symbols: list[str],
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield the single current quote/trade object per symbol.

    A per-symbol error (unknown ticker, no data) is logged and skipped so one bad symbol doesn't fail
    the whole sync; auth/plan failures (401/403) propagate from `_fetch_json` and stop it.
    """
    for symbol in symbols:
        path = config.path.format(symbol=symbol)
        try:
            data = _fetch_json(session, path, api_key, logger)
        except requests.HTTPError as exc:
            _handle_symbol_http_error(exc, logger, f"{config.name} request for {symbol}")
            continue

        if not isinstance(data, dict) or not data or data.get("error"):
            logger.warning(f"Finage: {config.name} returned no data for {symbol}, skipping")
            continue

        # The endpoint already returns `symbol`, but pin it from our request so the key is never empty.
        data.setdefault("symbol", symbol)
        yield [data]


def _iter_aggregate_rows(
    session: requests.Session,
    api_key: str,
    symbols: list[str],
    config: FinageEndpointConfig,
    start_date: str,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield historical OHLCV bars for each symbol over [start_date, today].

    Full refresh: the whole window is re-fetched every sync and de-duplicated on `[symbol, t]` at
    merge time. `sort=asc` matches `SourceResponse.sort_mode`.
    """
    to_date = _today()
    for symbol in symbols:
        path = config.path.format(
            symbol=symbol,
            multiplier=AGG_MULTIPLIER,
            timespan=AGG_TIMESPAN,
            from_date=start_date,
            to_date=to_date,
        )
        try:
            params: dict[str, Any] = {"limit": AGG_LIMIT, "sort": "asc", **config.extra_params}
            data = _fetch_json(session, path, api_key, logger, params=params)
        except requests.HTTPError as exc:
            _handle_symbol_http_error(exc, logger, f"aggregates request for {symbol}")
            continue

        if not isinstance(data, dict):
            continue
        results = data.get("results")
        if not results:
            continue

        if len(results) >= AGG_LIMIT:
            logger.warning(f"Finage: aggregates for {symbol} hit the {AGG_LIMIT}-row limit; older bars truncated")

        yield _bar_rows(results, data.get("symbol", symbol), "aggregates")


def _bar_rows(results: list[dict[str, Any]], symbol: str, label: str) -> list[dict[str, Any]]:
    """Return OHLCV bars with `symbol` and a `date` derived from the bar timestamp `t`."""
    rows = []
    for bar in results:
        # `t` is the primary/partition key. A missing key raises KeyError; a present-but-unparseable
        # value converts to None, which `datetime` partitioning would silently bucket into the fallback
        # 1970-01 partition. Reject both so corrupt upstream data fails fast instead of misbucketing.
        date = _ms_to_date(bar["t"])
        if date is None:
            raise ValueError(f"Finage {label} for {symbol} returned a bar with an invalid timestamp: {bar['t']!r}")
        rows.append({**bar, "symbol": symbol, "date": date})
    return rows


def _iter_previous_close_rows(
    session: requests.Session,
    api_key: str,
    symbols: list[str],
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield the previous trading day's bar per symbol.

    The bar is keyed by the symbol we asked for, like the fundamentals tables, so a response cannot
    relabel one company's close under another company's key.
    """
    for symbol in symbols:
        path = config.path.format(symbol=symbol)
        try:
            data = _fetch_json(session, path, api_key, logger)
        except requests.HTTPError as exc:
            _handle_symbol_http_error(exc, logger, f"{config.name} request for {symbol}")
            continue

        results = data.get("results") if isinstance(data, dict) else None
        if not results:
            logger.warning(f"Finage: {config.name} returned no data for {symbol}, skipping")
            continue

        yield _bar_rows(results, symbol, config.name)


def _records(data: JsonBody, what: str, logger: FilteringBoundLogger) -> list[dict[str, Any]]:
    """Narrow a fundamentals response to its record list.

    These endpoints answer with a bare JSON array. Finage reports a symbol it has no data for with an
    object instead, so a non-list body means there is nothing to sync for this request.
    """
    if not isinstance(data, list):
        logger.warning(f"Finage: {what} returned no records, skipping")
        return []
    if not all(isinstance(record, dict) for record in data):
        raise ValueError(f"Finage {what} returned an array element that is not a record")
    return data


def _symbol_keyed_row(
    record: dict[str, Any], config: FinageEndpointConfig, *, pinned_symbol: str | None, what: str
) -> dict[str, Any]:
    """Return the record with `symbol` pinned, rejecting records that can't supply one.

    `symbol` is part of the primary key on every fundamentals endpoint, and a missing one merges
    unrelated companies onto the same key.

    A per-symbol request passes `pinned_symbol` so the row is keyed by the symbol we asked for. The
    response cannot then relabel one company's history under another company's key, and the
    per-symbol tables key the same way whether or not the response repeats the symbol. A calendar
    request passes `None`, because only the record says which company it is about.
    """
    symbol = pinned_symbol if pinned_symbol is not None else record.get("symbol")
    symbol = symbol.strip() if isinstance(symbol, str) else ""
    if not symbol:
        raise ValueError(f"Finage {config.name} for {what} returned a record with no symbol")

    return {**record, "symbol": symbol}


def _keyed_row(
    record: dict[str, Any], config: FinageEndpointConfig, *, pinned_symbol: str | None, what: str
) -> dict[str, Any]:
    """Return the record with `symbol` and `date` pinned, rejecting records that can't supply them.

    `date` completes the primary key and is also the partition key, so a missing or malformed one
    buckets the row into the fallback 1970-01 partition. Fail the sync rather than corrupt the table.
    """
    row = _symbol_keyed_row(record, config, pinned_symbol=pinned_symbol, what=what)

    date = record.get("date")
    if not _is_iso_date(date):
        raise ValueError(f"Finage {config.name} for {what} returned a record with an invalid date: {date!r}")

    return {**row, "date": date}


def _symbol_history_params(config: FinageEndpointConfig) -> list[Optional[dict[str, Any]]]:
    """One request's params per fiscal period, or a single unparameterized request."""
    if not config.periods:
        return [None]
    return [{"limit": STATEMENT_LIMIT, "period": period} for period in config.periods]


def _iter_symbol_history_rows(
    session: requests.Session,
    api_key: str,
    symbols: list[str],
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield one company's historical dividends, splits or financial statements, per symbol.

    Full refresh: Finage exposes no time filter on these paths, so the whole history is re-fetched
    every sync and de-duplicated on the endpoint's primary key at merge time. A per-symbol error
    (unknown ticker, no fundamentals for that company) is logged and skipped; auth and plan failures
    (401/403) propagate from `_fetch_json` and stop the sync.
    """
    for symbol in symbols:
        path = config.path.format(symbol=symbol)
        for params in _symbol_history_params(config):
            try:
                data = _fetch_json(session, path, api_key, logger, params=params)
            except requests.HTTPError as exc:
                _handle_symbol_http_error(exc, logger, f"{config.name} request for {symbol}")
                continue

            records = _records(data, f"{config.name} for {symbol}", logger)
            if not records:
                continue

            yield [_keyed_row(record, config, pinned_symbol=symbol, what=symbol) for record in records]


def _iter_symbol_profile_rows(
    session: requests.Session,
    api_key: str,
    symbols: list[str],
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield one company profile row per symbol.

    Finage wraps the single profile object in an array. The row carries no date, so `symbol` alone
    is the key and the table holds the current profile rather than a history.
    """
    for symbol in symbols:
        path = config.path.format(symbol=symbol)
        try:
            data = _fetch_json(session, path, api_key, logger)
        except requests.HTTPError as exc:
            _handle_symbol_http_error(exc, logger, f"{config.name} request for {symbol}")
            continue

        records = _records(data, f"{config.name} for {symbol}", logger)
        if not records:
            continue

        yield [_symbol_keyed_row(record, config, pinned_symbol=symbol, what=symbol) for record in records]


def _iter_symbol_list_rows(
    session: requests.Session,
    api_key: str,
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield the tradeable symbols of each configured market, one page at a time.

    A symbol is only unique within its market, so the requested market is pinned onto every row and
    is part of the key. The response reports no total, so the walk ends on the first empty page.
    """
    for market in config.markets:
        path = config.path.format(market=market)
        for page in range(1, SYMBOL_LIST_MAX_PAGES + 1):
            what = f"{config.name} for {market} page {page}"
            try:
                data = _fetch_json(session, path, api_key, logger, params={"page": page})
            except requests.HTTPError as exc:
                _handle_symbol_http_error(exc, logger, what)
                break

            if not isinstance(data, dict):
                logger.warning(f"Finage: {what} returned no symbols, skipping")
                break
            symbols = data.get("symbols")
            if not symbols:
                break
            if not all(isinstance(record, dict) for record in symbols):
                raise ValueError(f"Finage {what} returned a symbol entry that is not a record")

            yield [
                {**_symbol_keyed_row(record, config, pinned_symbol=None, what=what), "market": market}
                for record in symbols
            ]
        else:
            logger.warning(
                f"Finage: {config.name} for {market} hit the {SYMBOL_LIST_MAX_PAGES}-page cap; later symbols skipped"
            )


@frozen
class _CalendarWindow:
    """One inclusive `from` / `to` pair for a calendar request."""

    start: str
    end: str

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"Finage calendar window starts after it ends: {self.start} to {self.end}")


def _calendar_windows(start_date: str) -> Iterator[_CalendarWindow]:
    """Walk [start_date, today + CALENDAR_FORWARD_DAYS] as contiguous, non-overlapping date windows.

    Finage treats `from` and `to` as inclusive, so each window starts the day after the previous one
    ends. Overlapping windows would re-fetch rows the merge then has to de-duplicate, and a gap would
    lose every event in it.
    """
    window_start = datetime.strptime(start_date, "%Y-%m-%d").date()
    last_day = datetime.now(UTC).date() + timedelta(days=CALENDAR_FORWARD_DAYS)
    while window_start <= last_day:
        window_end = min(window_start + timedelta(days=CALENDAR_WINDOW_DAYS - 1), last_day)
        yield _CalendarWindow(start=window_start.isoformat(), end=window_end.isoformat())
        window_start = window_end + timedelta(days=1)


def _iter_calendar_rows(
    session: requests.Session,
    api_key: str,
    config: FinageEndpointConfig,
    start_date: str,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield market-wide calendar events (dividends, splits, earnings, IPOs) one date window at a time.

    These endpoints list every listed company, not the configured symbols, so each row carries its own
    symbol. A window that fails is logged and skipped so one bad request doesn't lose the rest of the
    backfill; auth and plan failures (401/403) still stop the sync.
    """
    for window in _calendar_windows(start_date):
        what = f"{config.name} between {window.start} and {window.end}"
        try:
            data = _fetch_json(session, config.path, api_key, logger, params={"from": window.start, "to": window.end})
        except requests.HTTPError as exc:
            _handle_symbol_http_error(exc, logger, what)
            continue

        records = _records(data, what, logger)
        rows = [_keyed_row(record, config, pinned_symbol=None, what=what) for record in records]
        if config.filter_to_window:
            rows = [row for row in rows if window.start <= row["date"] <= window.end]
        if rows:
            yield rows


def _iter_snapshot_rows(
    session: requests.Session,
    api_key: str,
    config: FinageEndpointConfig,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Yield the latest quote and the latest trade of every symbol in one market.

    The quote and the trade of a symbol carry different fields and timestamps, so each is its own
    row, told apart by `type`. The response names the symbol in `s`, which is copied to `symbol`.
    """
    try:
        data = _fetch_json(session, config.path, api_key, logger, params=SNAPSHOT_PARAMS)
    except requests.HTTPError as exc:
        _handle_symbol_http_error(exc, logger, f"{config.name} request")
        return

    if not isinstance(data, dict):
        logger.warning(f"Finage: {config.name} returned no snapshot, skipping")
        return

    for section, row_type in SNAPSHOT_SECTIONS:
        records = data.get(section) or []
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            raise ValueError(f"Finage {config.name} returned a {section} entry that is not a record")

        rows = []
        for record in records:
            symbol = record.get("s")
            symbol = symbol.strip() if isinstance(symbol, str) else ""
            if not symbol:
                raise ValueError(f"Finage {config.name} returned a {section} entry with no symbol")
            rows.append({**record, "symbol": symbol, "type": row_type})
        if rows:
            yield rows


def get_rows(
    api_key: str,
    endpoint: str,
    symbols: list[str],
    start_date: str,
    logger: FilteringBoundLogger,
    forex_symbols: list[str] | None = None,
    crypto_symbols: list[str] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    config = FINAGE_ENDPOINTS[endpoint]
    endpoint_symbols = {
        FinageAssetClass.STOCK: symbols,
        FinageAssetClass.FOREX: forex_symbols or [],
        FinageAssetClass.CRYPTO: crypto_symbols or [],
    }[config.asset_class]
    if config.asset_class is not FinageAssetClass.STOCK and not endpoint_symbols:
        # Nothing to fan out over. Say so, otherwise the table just syncs empty with no explanation.
        logger.warning(f"Finage: no {config.asset_class} symbols configured, so {endpoint} has nothing to sync")
        return

    # One session reused across every symbol so urllib3 keeps the connection alive. Redact the key
    # so the `apikey` query value is never persisted raw in tracked logs / sample capture. Disable the
    # adapter's default retry policy: `_fetch_json` already retries 429/5xx with tenacity, and stacking a
    # second urllib3 retry layer would multiply backoff and let long `Retry-After` waits bypass its cap.
    session = make_tracked_session(redact_values=(api_key,), retry=Retry(total=0))

    match config.kind:
        case FinageEndpointKind.AGGREGATE:
            yield from _iter_aggregate_rows(session, api_key, endpoint_symbols, config, start_date, logger)
        case FinageEndpointKind.SYMBOL_HISTORY:
            yield from _iter_symbol_history_rows(session, api_key, endpoint_symbols, config, logger)
        case FinageEndpointKind.SYMBOL_PROFILE:
            yield from _iter_symbol_profile_rows(session, api_key, endpoint_symbols, config, logger)
        case FinageEndpointKind.CALENDAR:
            yield from _iter_calendar_rows(session, api_key, config, start_date, logger)
        case FinageEndpointKind.SYMBOL_LIST:
            yield from _iter_symbol_list_rows(session, api_key, config, logger)
        case FinageEndpointKind.POINT_IN_TIME:
            yield from _iter_point_in_time_rows(session, api_key, endpoint_symbols, config, logger)
        case FinageEndpointKind.PREVIOUS_CLOSE:
            yield from _iter_previous_close_rows(session, api_key, endpoint_symbols, config, logger)
        case FinageEndpointKind.SNAPSHOT:
            yield from _iter_snapshot_rows(session, api_key, config, logger)


def finage_source(
    api_key: str,
    endpoint: str,
    symbols: list[str],
    start_date: str,
    logger: FilteringBoundLogger,
    forex_symbols: list[str] | None = None,
    crypto_symbols: list[str] | None = None,
) -> SourceResponse:
    config = FINAGE_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            api_key=api_key,
            endpoint=endpoint,
            symbols=symbols,
            start_date=start_date,
            logger=logger,
            forex_symbols=forex_symbols,
            crypto_symbols=crypto_symbols,
        ),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode="asc",
    )
