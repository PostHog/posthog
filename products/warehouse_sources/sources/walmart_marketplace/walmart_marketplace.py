import time
import uuid
import itertools
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import requests
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    coerce_date,
    format_datetime,
    from_epoch,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    raise_for_retryable_status,
    raise_for_status_redacted,
    vendor_retry,
)
from products.warehouse_sources.sources.walmart_marketplace.settings import (
    AVAILABLE_RECON_FILES_PATH,
    BASE_URL,
    MAX_ORDERS_PER_QUERY,
    MIN_ORDER_WINDOW_SECONDS,
    ORDER_HISTORY_DAYS,
    ORDER_WINDOW_DAYS,
    SERVICE_NAME,
    SHIP_NODE_TYPES,
    TOKEN_LIFETIME_SECONDS,
    TOKEN_PATH,
    WALMART_ENDPOINTS,
    WalmartEndpointConfig,
)

REQUEST_TIMEOUT_SECONDS = 120
ORDER_CAP_EXCEEDED = "Walmart order window over the 10,000-order cap"
# Probes run inside an interactive request, so they never retry and give up fast.
PROBE_TIMEOUT_SECONDS = 10


class WalmartOrderCapError(Exception):
    pass


@frozen
class WalmartResumeConfig:
    # Orders: the fulfillment type and the window to continue from.
    ship_node_type: str | None = None
    window_start: str | None = None
    # Orders and returns: the query string of the next page.
    next_cursor: str | None = None
    # Orders: the end of the window, so a resumed cursor continues the same query.
    window_end: str | None = None
    # Reconciliation report: the report date (MMDDYYYY), the byte offset of the next page inside it,
    # and the rows read before that offset.
    report_date: str | None = None
    offset: int = 0
    rows_read: int = 0


def _correlation_headers() -> dict[str, str]:
    return {"WM_QOS.CORRELATION_ID": str(uuid.uuid4())}


def _error_code(response: requests.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, dict):
        errors = errors.get("error")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        code = errors[0].get("code")
        return str(code) if code else None
    return None


def _raise_for_walmart_error(response: requests.Response) -> None:
    code = _error_code(response)
    try:
        raise_for_status_redacted(response)
    except requests.HTTPError as e:
        if code:
            raise requests.HTTPError(f"{e} (Walmart error: {code})", response=response) from e
        raise


class WalmartClient:
    def __init__(self, client_id: str, client_secret: str) -> None:
        self._auth = (client_id, client_secret)
        # Capture is off: the minted token rides in WM_SEC.ACCESS_TOKEN, which the sample scrubbers don't know.
        self._session = make_tracked_session(
            headers={"Accept": "application/json", "WM_SVC.NAME": SERVICE_NAME},
            redact_values=(client_secret,),
            capture=False,
        )
        self._token: str | None = None
        self._minted_at = 0.0

    def _mint_token(self) -> None:
        response = self._session.post(
            f"{BASE_URL}{TOKEN_PATH}",
            data={"grant_type": "client_credentials"},
            auth=self._auth,
            headers=_correlation_headers(),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        raise_for_retryable_status(response, vendor="Walmart")
        raise_for_status_redacted(response)
        self._token = str(response.json()["access_token"])
        self._minted_at = time.monotonic()

    def _send(self, path: str, params: dict[str, Any]) -> requests.Response:
        return self._session.get(
            f"{BASE_URL}{path}",
            params=params,
            headers={**_correlation_headers(), "WM_SEC.ACCESS_TOKEN": self._token or ""},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    @vendor_retry(attempts=5, backoff_max=60)
    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """The decoded body, or None when Walmart answers 404 because nothing matches the filters."""
        if self._token is None or time.monotonic() - self._minted_at > TOKEN_LIFETIME_SECONDS:
            self._mint_token()
        response = self._send(path, params)
        if response.status_code == 401:
            self._mint_token()
            response = self._send(path, params)
        if response.status_code == 404:
            return None
        raise_for_retryable_status(response, vendor="Walmart")
        _raise_for_walmart_error(response)
        body = response.json()
        return body if isinstance(body, dict) else {}


def _dig(body: dict[str, Any] | None, path: tuple[str, ...]) -> Any:
    value: Any = body
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _page_params(cursor: str | None, base: dict[str, Any]) -> dict[str, Any]:
    """The params of the next page: the cursor's own query string, plus any base param it leaves out."""
    if not cursor:
        return dict(base)
    params: dict[str, Any] = {key: values[0] for key, values in parse_qs(cursor.lstrip("?")).items()}
    for key, value in base.items():
        params.setdefault(key, value)
    return params


@frozen
class CursorPage:
    rows: list[dict[str, Any]]
    next_cursor: str | None
    # The number of rows that match the query, when Walmart reports it.
    total: Any


def _cursor_pages(
    client: WalmartClient, config: WalmartEndpointConfig, base: dict[str, Any], cursor: str | None
) -> Iterator[CursorPage]:
    """Yield each page until a page has no new cursor."""
    while True:
        body = client.get(config.path, _page_params(cursor, base))
        rows = _dig(body, config.rows_path) or []
        next_cursor = (_dig(body, config.cursor_path) or None) if rows else None
        if next_cursor == cursor:
            next_cursor = None
        yield CursorPage(rows=rows, next_cursor=next_cursor, total=_dig(body, (*config.cursor_path[:-1], "totalCount")))
        if not next_cursor:
            return
        cursor = next_cursor


def _order_rows(
    client: WalmartClient,
    config: WalmartEndpointConfig,
    manager: ResumableSourceManager[WalmartResumeConfig],
    resume: WalmartResumeConfig | None,
    should_use_incremental_field: bool,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    now = datetime.now(UTC)
    history_floor = now - timedelta(days=ORDER_HISTORY_DAYS)
    incremental = should_use_incremental_field and last_value is not None
    # An incremental run windows the modified date; a full refresh windows the created date.
    first_window = max(from_epoch(int(last_value), "ms"), history_floor) if incremental else history_floor
    start_param = config.modified_start_param if incremental else config.created_start_param
    end_param = config.modified_end_param if incremental else config.created_end_param
    assert start_param and end_param and config.created_start_param

    node_types = list(SHIP_NODE_TYPES)
    window_start, saved_end, cursor = first_window, None, None
    if resume is not None and resume.ship_node_type in node_types:
        node_types = node_types[node_types.index(resume.ship_node_type) :]
        window_start = datetime.fromisoformat(resume.window_start) if resume.window_start else first_window
        saved_end = datetime.fromisoformat(resume.window_end) if resume.window_end else None
        cursor = resume.next_cursor

    for node_type in node_types:
        step = timedelta(days=ORDER_WINDOW_DAYS)
        while window_start < now:
            window_end = saved_end or min(window_start + step, now)
            saved_end = None
            base = {
                "limit": config.page_size,
                "shipNodeType": node_type,
                start_param: format_datetime(window_start, "iso_z"),
                end_param: format_datetime(window_end, "iso_z"),
            }
            # Without a created range, the list only covers the last seven days.
            base.setdefault(config.created_start_param, format_datetime(history_floor, "iso_z"))
            pages = _cursor_pages(client, config, base, cursor)
            try:
                first_page = next(pages)
            except requests.HTTPError as error:
                status = error.response.status_code if error.response is not None else None
                # Unverified: a seller outside WFS or 3PL may be refused those types. It has no orders there.
                if cursor is None and node_type != SHIP_NODE_TYPES[0] and status in (400, 403):
                    break
                raise
            total = first_page.total
            if cursor is None and isinstance(total, int) and total > MAX_ORDERS_PER_QUERY:
                if window_end - window_start <= timedelta(seconds=MIN_ORDER_WINDOW_SECONDS):
                    # Reading on would skip the orders past the cap and still report success.
                    raise WalmartOrderCapError(f"{ORDER_CAP_EXCEEDED}: {total} orders from {window_start.isoformat()}")
                step = (window_end - window_start) / 2
                continue
            for page in itertools.chain([first_page], pages):
                rows, next_cursor = page.rows, page.next_cursor
                if next_cursor:
                    next_state = WalmartResumeConfig(
                        ship_node_type=node_type,
                        window_start=window_start.isoformat(),
                        next_cursor=next_cursor,
                        window_end=window_end.isoformat(),
                    )
                else:
                    next_state = WalmartResumeConfig(ship_node_type=node_type, window_start=window_end.isoformat())
                manager.save_state(next_state)
                if rows:
                    yield rows
                else:
                    manager.safe_point()
            window_start, cursor = window_end, None
        window_start, cursor = first_window, None


def _return_rows(
    client: WalmartClient,
    config: WalmartEndpointConfig,
    manager: ResumableSourceManager[WalmartResumeConfig],
    resume: WalmartResumeConfig | None,
    should_use_incremental_field: bool,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    base: dict[str, Any] = {"limit": config.page_size}
    window_end: str | None = None
    if should_use_incremental_field and last_value is not None:
        assert config.modified_start_param and config.modified_end_param
        start = parse_datetime_value(last_value)
        if start is None:
            raise ValueError(f"Cannot read the incremental cursor {last_value!r} as a datetime")
        # A resumed offset cursor only points at the same row if the window is the same.
        window_end = (resume.window_end if resume is not None else None) or datetime.now(UTC).isoformat()
        base[config.modified_start_param] = format_datetime(start, "iso_z")
        base[config.modified_end_param] = format_datetime(datetime.fromisoformat(window_end), "iso_z")

    cursor = resume.next_cursor if resume is not None else None
    for page in _cursor_pages(client, config, base, cursor):
        if page.next_cursor:
            manager.save_state(WalmartResumeConfig(next_cursor=page.next_cursor, window_end=window_end))
        if page.rows:
            yield page.rows


def _report_date(value: str) -> date:
    return datetime.strptime(value, "%m%d%Y").date()


def _recon_rows(
    client: WalmartClient,
    config: WalmartEndpointConfig,
    manager: ResumableSourceManager[WalmartResumeConfig],
    resume: WalmartResumeConfig | None,
    should_use_incremental_field: bool,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    listing = client.get(AVAILABLE_RECON_FILES_PATH, {"reportVersion": "v1"})
    dates = sorted(_dig(listing, ("availableApReportDates",)) or [], key=_report_date)
    since = coerce_date(last_value) if should_use_incremental_field and last_value is not None else None
    if since is not None:
        # The newest report is read again, in case Walmart added rows to it since the last run.
        dates = [value for value in dates if _report_date(value) >= since]

    offset, rows_read = 0, 0
    if resume is not None and resume.report_date in dates:
        dates = dates[dates.index(resume.report_date) :]
        offset, rows_read = resume.offset, resume.rows_read

    for index, report_date in enumerate(dates):
        iso_date = _report_date(report_date).isoformat()
        while True:
            body = client.get(
                config.path, {"reportDate": report_date, "offset": offset, "noOfRecords": config.page_size}
            )
            page = _dig(body, ("reportData",)) or []
            rows = [{**row, "report_date": iso_date, "row_number": rows_read + i} for i, row in enumerate(page)]
            # `nextOffset` is a byte position in the report file, and `totalRecords` counts only this
            # page, so a short page is the last one.
            next_offset = _dig(body, ("nextOffset",))
            more = len(page) >= config.page_size and isinstance(next_offset, int) and next_offset > offset
            if more:
                manager.save_state(
                    WalmartResumeConfig(report_date=report_date, offset=next_offset, rows_read=rows_read + len(rows))
                )
            elif index + 1 < len(dates):
                manager.save_state(WalmartResumeConfig(report_date=dates[index + 1]))
            if rows:
                yield rows
            else:
                manager.safe_point()
            if not more:
                break
            offset, rows_read = next_offset, rows_read + len(rows)
        offset, rows_read = 0, 0


def get_rows(
    client_id: str,
    client_secret: str,
    endpoint: str,
    manager: ResumableSourceManager[WalmartResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    config = WALMART_ENDPOINTS[endpoint]
    client = WalmartClient(client_id, client_secret)
    resume = manager.load_state() if manager.can_resume() else None
    walk = {"cursor_windows": _order_rows, "cursor": _return_rows, "recon": _recon_rows}[config.pagination]
    yield from walk(client, config, manager, resume, should_use_incremental_field, db_incremental_field_last_value)


def walmart_marketplace_source(
    client_id: str,
    client_secret: str,
    endpoint: str,
    manager: ResumableSourceManager[WalmartResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> SourceResponse:
    config = WALMART_ENDPOINTS[endpoint]
    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            client_id, client_secret, endpoint, manager, should_use_incremental_field, db_incremental_field_last_value
        ),
        primary_keys=config.primary_key,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        # Walmart documents no ascending order for any of these lists.
        sort_mode=None,
    )


def validate_credentials(client_id: str, client_secret: str) -> tuple[bool, str | None]:
    """Mint a token: that alone proves the client ID and secret."""
    session = make_tracked_session(
        retry=Retry(total=0),
        headers={"Accept": "application/json", "WM_SVC.NAME": SERVICE_NAME},
        redact_values=(client_secret,),
    )
    try:
        response = session.post(
            f"{BASE_URL}{TOKEN_PATH}",
            data={"grant_type": "client_credentials"},
            auth=(client_id, client_secret),
            headers=_correlation_headers(),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        return False, "PostHog couldn't reach Walmart. Wait a few minutes and try again."
    if response.status_code == 200:
        return True, None
    if response.status_code in (400, 401):
        return False, "Walmart rejected these credentials. Check the client ID and the client secret."
    return False, f"Walmart returned an unexpected status ({response.status_code}) while checking the credentials."
