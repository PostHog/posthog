import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.finnworlds.settings import (
    FINNWORLDS_ENDPOINTS,
    FanoutDimension,
    FinnworldsEndpointConfig,
    ResponseMode,
)
from products.warehouse_sources.sources.sdk import SourceResponse, make_tracked_session, retry_with_deadline

FINNWORLDS_BASE_URL = "https://api.finnworlds.com/api/v1"

# Finnworlds returns HTTP 200 even for an invalid key, signalling the failure only in the JSON body
# (e.g. {"error": "Invalid key"}). These substrings (lower-cased) mark a body-level error that retrying
# can never fix, so the sync fails fast via FinnworldsAuthError instead of treating the ticker as empty.
_AUTH_ERROR_MARKERS = ("invalid key", "forbidden", "unauthorized", "expired", "not authorized")

REQUEST_TIMEOUT_SECONDS = 60

# Every ticker costs one request per enabled ticker-backed table on each sync, so cap the list to bound
# the outbound fan-out (and the credit burn) a single config can trigger. 500 comfortably covers a large
# watchlist like the S&P 500 while rejecting paste-the-whole-exchange configs.
MAX_TICKERS = 500

# Macroeconomic indicators fan out over countries the same way, and Finnworlds covers 196 of them.
MAX_COUNTRIES = 200

# Exchange rates fan out over base currencies the same way.
MAX_CURRENCIES = 200

# The vendor's own historical bond example starts here, so every listed bond has coverage from this date.
HISTORICAL_BOND_YIELDS_START = "2000-01-01"


class FinnworldsRetryableError(Exception):
    """A transient API error (429 / 5xx) worth retrying."""


class FinnworldsAuthError(Exception):
    """A permanent authentication/authorization failure — surfaced via get_non_retryable_errors."""


def _parse_symbols(raw: str | None, limit: int, label: str) -> list[str]:
    """Split a free-text list into clean, de-duplicated, upper-cased symbols.

    Accepts commas, whitespace, and newlines as separators so users can paste a list in any common
    shape. Order is preserved (first occurrence wins) for stable, predictable sync output.

    Raises ``ValueError`` when more than ``limit`` distinct symbols are supplied so an oversized
    config is rejected before the pipeline starts scheduling a request per symbol per table.
    """
    if not raw:
        return []
    tokens = raw.replace(",", " ").split()
    seen: set[str] = set()
    symbols: list[str] = []
    for token in tokens:
        symbol = token.strip().upper()
        if symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)
    if len(symbols) > limit:
        raise ValueError(f"Too many {label}: at most {limit} are allowed per source.")
    return symbols


def parse_tickers(raw: str | None) -> list[str]:
    return _parse_symbols(raw, MAX_TICKERS, "tickers")


def parse_currencies(raw: str | None) -> list[str]:
    return _parse_symbols(raw, MAX_CURRENCIES, "currencies")


def parse_etf_tickers(raw: str | None) -> list[str]:
    return _parse_symbols(raw, MAX_TICKERS, "ETF tickers")


def parse_mutual_fund_tickers(raw: str | None) -> list[str]:
    return _parse_symbols(raw, MAX_TICKERS, "mutual fund tickers")


def parse_countries(raw: str | None) -> list[str]:
    """Split the user's country list into the underscore-joined names the macro endpoint expects.

    Only commas and newlines separate entries, so a space inside a name is kept as part of it and
    written the way the API spells it ("United Kingdom" becomes "United_Kingdom"). Matching is
    case-insensitive for de-duplication, but the user's spelling is what gets sent.
    """
    if not raw:
        return []
    seen: set[str] = set()
    countries: list[str] = []
    for token in re.split(r"[,\n]", raw):
        country = "_".join(token.split())
        if not country or country.casefold() in seen:
            continue
        seen.add(country.casefold())
        countries.append(country)
    if len(countries) > MAX_COUNTRIES:
        raise ValueError(f"Too many countries: at most {MAX_COUNTRIES} are allowed per source.")
    return countries


def _build_url(path: str, params: dict[str, str]) -> str:
    return f"{FINNWORLDS_BASE_URL}/{path}?{urlencode(params)}"


# The API key rides in the `key` query param, so it ends up in `response.url`. `raise_for_status()`
# embeds that URL in its message, which would otherwise leak the key into the sync's stored error and logs.
_KEY_RE = re.compile(r"(key=)[^&\s]+", re.IGNORECASE)


def _redact_key(text: str) -> str:
    return _KEY_RE.sub(r"\1REDACTED", text)


@retry_with_deadline(
    retry=retry_if_exception_type((FinnworldsRetryableError, requests.ReadTimeout, requests.ConnectionError)),
    stop=stop_after_attempt(5),
    wait=wait_exponential_jitter(initial=1, max=30),
    reraise=True,
)
def _fetch(session: requests.Session, url: str, logger: FilteringBoundLogger) -> dict[str, Any]:
    response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)

    if response.status_code == 429 or response.status_code >= 500:
        raise FinnworldsRetryableError(f"Finnworlds API error (retryable): status={response.status_code}")

    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        # Re-raise with the `key` redacted so the credential never reaches stored errors / logs, keeping the
        # `... for url: https://api.finnworlds.com` prefix intact for `get_non_retryable_errors()`.
        raise requests.HTTPError(_redact_key(str(exc)), response=exc.response) from None

    payload = response.json()
    if not isinstance(payload, dict):
        return {}
    return payload


def _payload_error(payload: dict[str, Any]) -> str | None:
    """Return the body-level error message, if any. Finnworlds reports failures in the body at 200."""
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error
    status = payload.get("status")
    if isinstance(status, dict):
        code = status.get("code")
        if code is not None and str(code) != "200":
            message = status.get("message") or status.get("details") or f"status {code}"
            return str(message)
    return None


def _raise_if_auth_error(error_message: str) -> None:
    lowered = error_message.lower()
    if any(marker in lowered for marker in _AUTH_ERROR_MARKERS):
        raise FinnworldsAuthError(f"Finnworlds authentication failed: {error_message}")


def _flatten_nested(row: dict[str, Any]) -> dict[str, Any]:
    """Merge one level of nested objects into the row, prefixing their keys with the object name."""
    flat: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, dict):
            for nested_key, nested_value in value.items():
                flat[f"{key}_{nested_key}"] = nested_value
        else:
            flat[key] = value
    return flat


def _insider_owner_fields(owner: dict[str, Any]) -> dict[str, Any]:
    owner_id = owner.get("owner_id")
    owner_id = owner_id if isinstance(owner_id, dict) else {}
    role = owner.get("owner_role")
    role = role if isinstance(role, dict) else {}
    return {
        "owner_cik": owner_id.get("owner_cik"),
        "owner_name": owner_id.get("name"),
        "owner_is_director": role.get("is_director"),
        "owner_is_officer": role.get("is_officer"),
        "owner_is_ten_percent_owner": role.get("is_ten_percent_owner"),
        "owner_is_other": role.get("is_other"),
        "owner_title": role.get("insider"),
    }


def _insider_filing_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand SEC Form 4 filings into one row per reported transaction line.

    A date range can return either one filing object or a list of them, so both are accepted. Joint
    filers report the same lines, so a line is emitted once per reporting owner. The line index runs
    across the whole response, because the API exposes no filing identifier to separate two filings
    that share a period and an owner.
    """
    result = payload.get("result")
    filings = result if isinstance(result, list) else [result]

    rows: list[dict[str, Any]] = []
    index = 0
    for filing in filings:
        if not isinstance(filing, dict):
            continue
        owners = [owner for owner in filing.get("reporting_owner") or [] if isinstance(owner, dict)] or [{}]
        period_of_report = filing.get("period_of_report")

        for table in ("non_derivative_table", "derivative_table"):
            entries = filing.get(table)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                # Derivative lines wrap the transaction in a "derivatives" object; non-derivative ones don't.
                inner = entry.get("derivatives", entry)
                if not isinstance(inner, dict):
                    continue
                line = _flatten_nested(inner)
                index += 1
                rows.extend(
                    {
                        **line,
                        **_insider_owner_fields(owner),
                        "period_of_report": period_of_report,
                        "transaction_table": table.removesuffix("_table"),
                        "transaction_index": index,
                    }
                    for owner in owners
                )
    return rows


# Filing attributes that a holding also carries; the fund's values get a prefix so they don't overwrite them.
_FUND_ATTRIBUTE_CLASHES = frozenset({"ticker", "isin"})


def _fund_holding_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand fund filings into one row per holding, carrying the fund and filing fields on each row.

    The index runs across the whole response, because a holding has no identifier of its own and a
    response can hold more than one filing.
    """
    basics = result.get("basics")
    basics = basics if isinstance(basics, dict) else {}
    fund = {key if key.startswith("fund_") else f"fund_{key}": value for key, value in basics.items()}

    filings = result.get("output")
    rows: list[dict[str, Any]] = []
    index = 0
    for filing in filings if isinstance(filings, list) else []:
        if not isinstance(filing, dict):
            continue
        attributes = filing.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        filing_fields = {
            f"fund_{key}" if key in _FUND_ATTRIBUTE_CLASHES else key: value for key, value in attributes.items()
        }
        holdings = filing.get("holdings")
        for holding in holdings if isinstance(holdings, list) else []:
            security = holding.get("investment_security", holding) if isinstance(holding, dict) else None
            if not isinstance(security, dict):
                continue
            index += 1
            rows.append({**fund, **filing_fields, **security, "holding_index": index})
    return rows


def _bond_history_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    output = result.get("output")
    if not isinstance(output, dict):
        return []
    basics = result.get("basics")
    frequency = basics.get("frequency") if isinstance(basics, dict) else None
    series = {key: value for key, value in output.items() if key != "prices"}
    prices = output.get("prices")
    return [
        {**series, "frequency": frequency, **price}
        for price in (prices if isinstance(prices, list) else [])
        if isinstance(price, dict)
    ]


def _extract_rows(payload: dict[str, Any], config: FinnworldsEndpointConfig) -> list[dict[str, Any]]:
    result = payload.get("result", {})
    result = result if isinstance(result, dict) else {}

    rows: Any
    if config.response_mode == ResponseMode.OUTPUT_ARRAY:
        output = result.get("output", {})
        rows = output.get(config.data_key, []) if isinstance(output, dict) and config.data_key else []
    elif config.response_mode == ResponseMode.OUTPUT_OBJECT:
        output = result.get("output", {})
        rows = [output] if isinstance(output, dict) and output else []
    elif config.response_mode == ResponseMode.OUTPUT_BARE:
        output = result.get("output", [])
        rows = output if isinstance(output, list) else []
    elif config.response_mode == ResponseMode.RESULT_KEY:
        rows = result.get(config.data_key, []) if config.data_key else []
    elif config.response_mode == ResponseMode.INSIDER_FILING:
        rows = _insider_filing_rows(payload)
    elif config.response_mode == ResponseMode.FUND_HOLDINGS:
        rows = _fund_holding_rows(result)
    elif config.response_mode == ResponseMode.BOND_HISTORY:
        rows = _bond_history_rows(result)
    else:  # TOP_LEVEL
        rows = payload.get(config.data_key, []) if config.data_key else []

    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _fanout_param(config: FinnworldsEndpointConfig) -> str:
    return config.fanout_param or config.fanout.value


def _normalize_row(
    row: dict[str, Any], config: FinnworldsEndpointConfig, identifier: str | None, period: str | None
) -> dict[str, Any]:
    """Flatten configured nested objects and inject the identifiers the primary key relies on."""
    for nested_key in config.flatten_keys:
        nested = row.pop(nested_key, None)
        if isinstance(nested, dict):
            # Injected identifier/period below take precedence, so merge the nested object first.
            row = {**nested, **row}
    if config.fanout != FanoutDimension.NONE and identifier is not None:
        row[_fanout_param(config)] = identifier
    if config.include_period:
        row["period"] = period or "annual"
    return row


def _fetch_or_skip(
    session: requests.Session,
    config: FinnworldsEndpointConfig,
    url: str,
    description: str,
    logger: FilteringBoundLogger,
) -> dict[str, Any] | None:
    """Fetch a payload, returning None when the body reports a non-auth error for this request."""
    payload = _fetch(session, url, logger)

    error_message = _payload_error(payload)
    if error_message is not None:
        _raise_if_auth_error(error_message)
        # A non-auth error usually means "no data for this identifier" or a tier-gated endpoint; skip
        # the identifier rather than failing the whole sync.
        logger.warning(f"Finnworlds {config.name}: skipping {description} due to API error: {error_message}")
        return None
    return payload


def _bond_country_key(country: str) -> str:
    """Match the bond listing's "united states" against a configured "United_States" or "United States"."""
    return "_".join(country.split()).lower()


def _get_historical_bond_rows(
    session: requests.Session,
    config: FinnworldsEndpointConfig,
    api_key: str,
    countries: list[str],
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    if not countries:
        logger.warning(f"Finnworlds {config.name}: no country configured, so nothing to sync")
        return

    listing_config = FINNWORLDS_ENDPOINTS["bond_yields"]
    listing = _fetch_or_skip(
        session, listing_config, _build_url(listing_config.path, {"key": api_key}), "bond listing", logger
    )
    if listing is None:
        return

    wanted = {_bond_country_key(country) for country in countries}
    bonds: list[tuple[str, str]] = []
    for bond in _extract_rows(listing, listing_config):
        country, bond_type = bond.get("country"), bond.get("type")
        if not isinstance(country, str) or not isinstance(bond_type, str):
            continue
        key = (_bond_country_key(country), bond_type.lower())
        if key[0] in wanted and key not in bonds:
            bonds.append(key)

    date_to = datetime.now(UTC).date().isoformat()
    for country, bond_type in bonds:
        params = {
            "key": api_key,
            "country": country,
            "type": bond_type,
            "frequency": "day",
            "date_from": HISTORICAL_BOND_YIELDS_START,
            "date_to": date_to,
        }
        payload = _fetch_or_skip(
            session, config, _build_url(config.path, params), f"country={country} type={bond_type}", logger
        )
        rows = _extract_rows(payload, config) if payload is not None else []
        if rows:
            yield rows


def _fetch_endpoint_rows(
    session: requests.Session,
    config: FinnworldsEndpointConfig,
    api_key: str,
    identifier: str | None,
    logger: FilteringBoundLogger,
) -> list[dict[str, Any]]:
    params: dict[str, str] = {"key": api_key}
    if identifier is not None:
        params[_fanout_param(config)] = identifier.lower() if config.lowercase_fanout_param else identifier
    payload = _fetch_or_skip(
        session, config, _build_url(config.path, params), f"{config.fanout.value}={identifier}", logger
    )
    if payload is None:
        return []

    period = None
    if config.include_period:
        result_dict = payload.get("result", {})
        basics = result_dict.get("basics", {}) if isinstance(result_dict, dict) else {}
        period = basics.get("period") if isinstance(basics, dict) else None
        if period is None:
            # The primary key for fundamentals is (ticker, period, date); without a real period every row
            # falls back to "annual", which would silently merge quarterly rows. Surface it when it happens.
            logger.warning(
                f"Finnworlds {config.name}: no period in response for ticker={identifier}; "
                "defaulting to 'annual' (quarterly rows may collide on the primary key)",
            )

    rows = _extract_rows(payload, config)
    return [_normalize_row(row, config, identifier, period) for row in rows]


def get_rows(
    api_key: str,
    endpoint: str,
    tickers: list[str],
    countries: list[str],
    currencies: list[str],
    logger: FilteringBoundLogger,
    *,
    etf_tickers: list[str] | None = None,
    mutual_fund_tickers: list[str] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    config = FINNWORLDS_ENDPOINTS[endpoint]
    # One session reused across every request so urllib3 keeps the connection alive. The API key
    # rides in the query string, so redact it from logged URLs and captured samples.
    session = make_tracked_session(redact_values=(api_key,))

    if config.response_mode == ResponseMode.BOND_HISTORY:
        yield from _get_historical_bond_rows(session, config, api_key, countries, logger)
        return

    if config.fanout == FanoutDimension.NONE:
        rows = _fetch_endpoint_rows(session, config, api_key, None, logger)
        if rows:
            yield rows
        return

    identifiers = {
        FanoutDimension.TICKER: tickers,
        FanoutDimension.COUNTRY: countries,
        FanoutDimension.CURRENCY: currencies,
        FanoutDimension.ETF: etf_tickers or [],
        FanoutDimension.MUTUAL_FUND: mutual_fund_tickers or [],
    }[config.fanout]
    if not identifiers:
        logger.warning(f"Finnworlds {config.name}: no {config.fanout.value} configured, so nothing to sync")

    for identifier in identifiers:
        rows = _fetch_endpoint_rows(session, config, api_key, identifier, logger)
        if rows:
            # Yield one batch per identifier; the pipeline buffers and re-batches across them.
            yield rows


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    """Probe a cheap ticker-keyed endpoint. The key is valid when the body carries no error.

    Returns (is_valid, error_message). A transient network failure during setup is reported distinctly
    from a bad key so a brief connectivity blip isn't mistaken for an invalid credential — the sync path
    retries the same transient errors via tenacity.
    """
    url = _build_url("information", {"key": api_key, "ticker": "AAPL"})
    try:
        response = make_tracked_session(redact_values=(api_key,)).get(url, timeout=10)
    except (requests.ConnectionError, requests.Timeout) as exc:
        return False, f"Could not reach the Finnworlds API: {type(exc).__name__}. Please try again."
    except Exception:
        # Any other unexpected failure stays fail-closed as a bad key rather than crashing setup.
        return False, "Invalid Finnworlds API key"

    if not response.ok:
        return False, "Invalid Finnworlds API key"
    try:
        payload = response.json()
    except ValueError:
        return False, "Invalid Finnworlds API key"

    if not isinstance(payload, dict):
        return False, "Invalid Finnworlds API key"
    if _payload_error(payload) is not None:
        return False, "Invalid Finnworlds API key"
    return True, None


def finnworlds_source(
    api_key: str,
    endpoint: str,
    tickers: list[str],
    countries: list[str],
    currencies: list[str],
    logger: FilteringBoundLogger,
    *,
    etf_tickers: list[str] | None = None,
    mutual_fund_tickers: list[str] | None = None,
) -> SourceResponse:
    config = FINNWORLDS_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            api_key=api_key,
            endpoint=endpoint,
            tickers=tickers,
            countries=countries,
            currencies=currencies,
            logger=logger,
            etf_tickers=etf_tickers,
            mutual_fund_tickers=mutual_fund_tickers,
        ),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
