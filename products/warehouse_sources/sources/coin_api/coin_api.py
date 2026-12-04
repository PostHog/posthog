import re
import dataclasses
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import urlencode

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.coin_api.settings import COIN_API_ENDPOINTS, CoinApiEndpointConfig
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    retry_with_deadline,
)

# CoinAPI serves all REST market data from a single host. The key rides in the `X-CoinAPI-Key` header.
#
# NOTE: response shapes, the ascending time ordering of the history endpoints, and that `time_start`
# filters server-side are taken from the public CoinAPI v1 docs and Airbyte's CoinAPI connector. CoinAPI
# no longer offers a free tier, so these could not be re-verified with a live curl smoke test — the
# pagination/merge logic is kept conservative (boundary re-fetch deduped on the primary key) to stay
# safe if the ordering ever differs from documented.
BASE_URL = "https://rest.coinapi.io"

# CoinAPI's time-series endpoints accept up to 100000 rows per request. We request a large page to
# keep the request (and billing — each 100 output items is one request) count down while staying
# comfortably under the limit.
PAGE_LIMIT = 10000
REQUEST_TIMEOUT_SECONDS = 60
MAX_RETRY_ATTEMPTS = 6
# How far back the first sync of a time-series table reaches when the user leaves `start_date` blank.
DEFAULT_LOOKBACK_DAYS = 365
# Windowed history endpoints return every symbol of an exchange per request, so the window also shrinks
# with the period to hold each symbol to this many candles and keep one response's memory bounded.
CANDLES_PER_WINDOW = 100

_PERIOD_PATTERN = re.compile(r"^(\d+)(SEC|MIN|HRS|DAY|MTH|YRS)$")
_PERIOD_UNIT_SECONDS = {"SEC": 1, "MIN": 60, "HRS": 3600, "DAY": 86400}


class CoinApiRetryableError(Exception):
    pass


@dataclasses.dataclass
class CoinApiResumeConfig:
    # Next `time_start` (ISO 8601) to request for time-series endpoints. None for the
    # single-response reference/snapshot endpoints, which aren't resumable mid-table.
    time_start: str | None = None


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-CoinAPI-Key"] = api_key
    return headers


def _build_url(path: str, params: dict[str, Any]) -> str:
    if not params:
        return f"{BASE_URL}{path}"
    return f"{BASE_URL}{path}?{urlencode(params)}"


def _format_time(value: Any) -> str:
    """Format an incremental cursor value as an ISO 8601 string CoinAPI accepts for `time_start`."""
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def _fetch(session: requests.Session, url: str, headers: dict[str, str], logger: FilteringBoundLogger) -> Any:
    response = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)

    # CoinAPI returns 429 when the daily credit or concurrency limit is hit, and may include a
    # Retry-After header. Both 429 and transient 5xx are safe to retry.
    if response.status_code == 429 or response.status_code >= 500:
        raise CoinApiRetryableError(f"CoinAPI error (retryable): status={response.status_code}, url={url}")

    if not response.ok:
        logger.error(f"CoinAPI error: status={response.status_code}, body={response.text}, url={url}")
        response.raise_for_status()

    return response.json()


def validate_credentials(api_key: str) -> bool:
    """Confirm the key is genuine with one cheap request. A valid key returns 200; an invalid or
    malformed key returns 401."""
    url = _build_url("/v1/exchangerate/BTC/USD", {})
    try:
        session = make_tracked_session(redact_values=(api_key,) if api_key else ())
        response = session.get(url, headers=_headers(api_key), timeout=10)
        # A valid key with a plan that gates this endpoint returns 403 — the key itself is genuine,
        # so accept it at source-create and let per-table sync surface any real access problem.
        return response.status_code in (200, 403)
    except Exception:
        return False


def _initial_time_start(
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    start_date: str,
) -> str:
    if should_use_incremental_field and db_incremental_field_last_value:
        return _format_time(db_incremental_field_last_value)
    if start_date:
        return start_date
    return _format_time(datetime.now(UTC) - timedelta(days=DEFAULT_LOOKBACK_DAYS))


@frozen
class CoinApiTimeseriesRequest:
    path: str
    # Query params constant across every page of the sync.
    params: dict[str, Any]
    # Columns injected into each row because the response omits them.
    row_defaults: dict[str, Any]


def _resolve_timeseries_request(
    config: CoinApiEndpointConfig,
    symbol_id: str,
    period_id: str,
    metric_id: str,
    exchange_rate_base_asset: str,
    exchange_rate_quote_asset: str,
    time_end: str,
    exchange_id: str = "",
    asset_id: str = "",
) -> CoinApiTimeseriesRequest:
    path = config.path
    params: dict[str, Any] = {}
    row_defaults: dict[str, Any] = {}

    if config.requires_symbol:
        if "{symbol_id}" in path:
            path = path.replace("{symbol_id}", symbol_id)
        else:
            params["symbol_id"] = symbol_id
        row_defaults["symbol_id"] = symbol_id
    if config.requires_exchange:
        if "{exchange_id}" in path:
            path = path.replace("{exchange_id}", exchange_id)
        else:
            params["exchange_id"] = exchange_id
        row_defaults["exchange_id"] = exchange_id
    if config.requires_asset:
        params["asset_id"] = asset_id
        row_defaults["asset_id"] = asset_id
    if config.requires_metric:
        params["metric_id"] = metric_id
        row_defaults["metric_id"] = metric_id
    if config.requires_quote_asset:
        path = path.replace("{base}", exchange_rate_base_asset).replace("{quote}", exchange_rate_quote_asset)
        row_defaults["asset_id_base"] = exchange_rate_base_asset
        row_defaults["asset_id_quote"] = exchange_rate_quote_asset
    if config.needs_period:
        params["period_id"] = period_id
        row_defaults["period_id"] = period_id
    if config.needs_time_end:
        params["time_end"] = time_end

    return CoinApiTimeseriesRequest(path=path, params=params, row_defaults=row_defaults)


def _window_for_period(endpoint: str, period_id: str, max_window: timedelta) -> timedelta:
    match = _PERIOD_PATTERN.match(period_id)
    unit_seconds = _PERIOD_UNIT_SECONDS.get(match.group(2)) if match else None
    if match is None or unit_seconds is None or int(match.group(1)) * unit_seconds > max_window.total_seconds():
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' only accepts a Period ID of 1DAY or shorter (e.g. 1HRS or 1DAY), "
            f"but the source has '{period_id}'. Change the Period ID field on the source to sync this table."
        )
    return min(max_window, timedelta(seconds=int(match.group(1)) * unit_seconds * CANDLES_PER_WINDOW))


def _flatten_options(groups: Any, exchange_id: str) -> list[dict[str, Any]]:
    """One row per call or put contract, carrying its strike and the fields of its expiry group."""
    rows: list[dict[str, Any]] = []
    if not isinstance(groups, list):
        return rows
    for group in groups:
        group_fields = {key: value for key, value in group.items() if key != "strikes"}
        for strike in group.get("strikes") or []:
            for option_type in ("call", "put"):
                quote = strike.get(option_type)
                if not quote:
                    continue
                rows.append(
                    {
                        **group_fields,
                        **quote,
                        "exchange_id": exchange_id,
                        "strike_price": strike.get("strike_price"),
                        "option_type": option_type.upper(),
                    }
                )
    return rows


def _get_windowed_rows(
    fetch: Any,
    path: str,
    extra_params: dict[str, Any],
    row_defaults: dict[str, Any],
    window: timedelta,
    initial_time_start: str,
    sync_time_end: datetime,
    resumable_source_manager: ResumableSourceManager[CoinApiResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    start_value = resume.time_start if resume is not None and resume.time_start else initial_time_start
    window_start = parse_datetime_value(start_value)
    if window_start is None:
        raise ValueError(
            f"CoinAPI: cannot read '{start_value}' as a start time. Use ISO 8601, e.g. 2024-01-01T00:00:00."
        )

    while window_start < sync_time_end:
        window_end = min(window_start + window, sync_time_end)
        data = fetch(
            _build_url(
                path, {**extra_params, "time_start": _format_time(window_start), "time_end": _format_time(window_end)}
            )
        )
        resumable_source_manager.save_state(CoinApiResumeConfig(time_start=_format_time(window_end)))
        if isinstance(data, list) and data:
            for row in data:
                row.update(row_defaults)
            yield data
        else:
            # Quiet stretches of an exchange return no rows, so let a shutdown hand the run over here.
            resumable_source_manager.safe_point()
        window_start = window_end


def _get_timeseries_rows(
    config: CoinApiEndpointConfig,
    logger: FilteringBoundLogger,
    fetch: Any,
    path: str,
    extra_params: dict[str, Any],
    row_defaults: dict[str, Any],
    incremental_field: str,
    initial_time_start: str,
    resumable_source_manager: ResumableSourceManager[CoinApiResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    page_limit = config.page_limit or PAGE_LIMIT
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    time_start = resume.time_start if resume is not None and resume.time_start else initial_time_start
    if resume is not None and resume.time_start:
        logger.debug(f"CoinAPI: resuming {config.name} from time_start={time_start}")

    while True:
        params: dict[str, Any] = {**extra_params, "time_start": time_start, "limit": page_limit}

        data = fetch(_build_url(path, params))
        if not isinstance(data, list) or not data:
            break

        # Aggregated history rows omit the symbol / period / metric / assets they belong to; injecting
        # them keeps the primary key columns present and the table self-describing.
        for row in data:
            row.update(row_defaults)

        yield data

        # A short page is the last page.
        if len(data) < page_limit:
            break

        next_time_start = _format_time(data[-1][incremental_field])
        # `time_start` is inclusive, so the boundary row is re-fetched and deduped on merge. If a full
        # page shares one timestamp (e.g. a microsecond burst of trades), advancing wouldn't progress —
        # stop rather than loop forever. ISO 8601 strings in CoinAPI's fixed format compare chronologically.
        if next_time_start <= time_start:
            logger.warning(
                f"CoinAPI: {config.name} page boundary did not advance past time_start={time_start}; stopping"
            )
            break

        time_start = next_time_start
        # Save AFTER yielding so a crash re-yields the last page (deduped on the primary key) rather
        # than skipping it.
        resumable_source_manager.save_state(CoinApiResumeConfig(time_start=time_start))


def get_rows(
    api_key: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CoinApiResumeConfig],
    symbol_id: str = "",
    period_id: str = "1DAY",
    metric_id: str = "",
    exchange_rate_base_asset: str = "USD",
    exchange_rate_quote_asset: str = "",
    exchange_id: str = "",
    asset_id: str = "",
    start_date: str = "",
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> Iterator[list[dict[str, Any]]]:
    config = COIN_API_ENDPOINTS[endpoint]
    session = make_tracked_session(redact_values=(api_key,) if api_key else ())
    headers = _headers(api_key)

    @retry_with_deadline(
        retry=retry_if_exception_type((CoinApiRetryableError, requests.ReadTimeout, requests.ConnectionError)),
        stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
        wait=wait_exponential_jitter(initial=2, max=120),
        reraise=True,
    )
    def fetch(url: str) -> Any:
        return _fetch(session, url, headers, logger)

    if config.requires_symbol and not symbol_id:
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' requires a symbol_id. Set the Symbol ID field on the source "
            f"(e.g. BITSTAMP_SPOT_BTC_USD) to sync this table."
        )
    if config.requires_exchange and not exchange_id:
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' requires an exchange_id. Set the Exchange ID field on the source "
            f"(e.g. BINANCE, from the exchanges table) to sync this table."
        )
    if config.requires_asset and not asset_id:
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' requires an asset_id. Set the Asset ID field on the source "
            f"(e.g. BTC, from the assets table) to sync this table."
        )
    if config.requires_metric and not metric_id:
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' requires a metric_id. Set the Metric ID field on the source "
            f"(e.g. FUNDING_RATE, from the metrics_listing table) to sync this table."
        )
    if config.requires_quote_asset and not exchange_rate_quote_asset:
        raise ValueError(
            f"CoinAPI endpoint '{endpoint}' requires a quote asset. Set the Exchange rate quote asset field "
            f"on the source (e.g. BTC) to sync this table."
        )
    window = (
        _window_for_period(endpoint, period_id or "1DAY", config.max_window) if config.max_window is not None else None
    )

    if config.kind == "reference":
        data = fetch(_build_url(config.path.replace("{exchange_id}", exchange_id), {}))
        if isinstance(data, list) and data:
            if config.requires_exchange:
                for row in data:
                    row["exchange_id"] = exchange_id
            yield data
        return

    if config.kind == "options_chain":
        rows = _flatten_options(fetch(_build_url(config.path.replace("{exchange_id}", exchange_id), {})), exchange_id)
        if rows:
            yield rows
        return

    if config.kind == "exchange_rate":
        base = exchange_rate_base_asset or "USD"
        data = fetch(_build_url(config.path.replace("{base}", base), {}))
        rates = data.get("rates", []) if isinstance(data, dict) else []
        base_asset = data.get("asset_id_base", base) if isinstance(data, dict) else base
        rows = [{**rate, "asset_id_base": base_asset} for rate in rates]
        if rows:
            yield rows
        return

    sync_time_end = datetime.now(UTC)
    request = _resolve_timeseries_request(
        config=config,
        symbol_id=symbol_id,
        period_id=period_id or "1DAY",
        metric_id=metric_id,
        exchange_rate_base_asset=exchange_rate_base_asset or "USD",
        exchange_rate_quote_asset=exchange_rate_quote_asset,
        exchange_id=exchange_id,
        asset_id=asset_id,
        # Bounded once per sync. Rows arriving after this point are picked up by the next sync,
        # which starts from the watermark this one leaves behind.
        time_end=_format_time(sync_time_end),
    )

    cursor = incremental_field or config.incremental_fields[0]["field"]
    initial_time_start = _initial_time_start(should_use_incremental_field, db_incremental_field_last_value, start_date)

    if window is not None:
        yield from _get_windowed_rows(
            fetch=fetch,
            path=request.path,
            extra_params=request.params,
            row_defaults=request.row_defaults,
            window=window,
            initial_time_start=initial_time_start,
            sync_time_end=sync_time_end,
            resumable_source_manager=resumable_source_manager,
        )
        return

    yield from _get_timeseries_rows(
        config=config,
        logger=logger,
        fetch=fetch,
        path=request.path,
        extra_params=request.params,
        row_defaults=request.row_defaults,
        incremental_field=cursor,
        initial_time_start=initial_time_start,
        resumable_source_manager=resumable_source_manager,
    )


def coin_api_source(
    api_key: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CoinApiResumeConfig],
    symbol_id: str = "",
    period_id: str = "1DAY",
    metric_id: str = "",
    exchange_rate_base_asset: str = "USD",
    exchange_rate_quote_asset: str = "",
    exchange_id: str = "",
    asset_id: str = "",
    start_date: str = "",
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    config = COIN_API_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            api_key=api_key,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            symbol_id=symbol_id,
            period_id=period_id,
            metric_id=metric_id,
            exchange_rate_base_asset=exchange_rate_base_asset,
            exchange_rate_quote_asset=exchange_rate_quote_asset,
            exchange_id=exchange_id,
            asset_id=asset_id,
            start_date=start_date,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            incremental_field=incremental_field,
        ),
        primary_keys=config.primary_keys,
        partition_count=1 if config.partition_key else None,
        partition_size=1 if config.partition_key else None,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode="asc",
    )
