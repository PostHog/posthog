import re
import math
import time
import random
import decimal
import datetime
import zoneinfo
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from typing import Any, Optional, TypeVar, cast
from urllib.parse import quote

import gspread
import requests
import structlog
from babel.core import Locale, UnknownLocaleError
from babel.numbers import NumberFormatError, get_decimal_symbol, get_group_symbol, parse_decimal
from cachetools import Cache, TTLCache, cached
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from gspread.utils import absolute_range_name, fill_gaps, numericise

from products.warehouse_sources.sources.google_sheets._config import GoogleSheetsSourceConfig
from products.warehouse_sources.sources.sdk import (
    CredentialsSecretError,
    IncrementalField,
    IncrementalFieldType,
    SourceResponse,
    credentials_service,
    frozen,
    make_tracked_adapter,
)
from products.warehouse_sources.sources.sdk.internals import NamingConvention, table_from_py_list

logger = structlog.get_logger(__name__)

# (connect, read) timeout for every Sheets API request, in seconds. gspread defaults to no
# timeout, so a stalled connection blocks the worker thread indefinitely. Because the sync
# activities are threaded, a blocked thread can't be interrupted cleanly — Temporal eventually
# hits the activity's `start_to_close_timeout` and raises a `CancelledError` into the thread mid
# socket-read, which surfaces as a noisy "Cancelled" error. A bounded timeout turns a stall into a
# fast, retryable `requests.Timeout` instead. The read timeout is the max gap between received
# bytes (not total download time), so it stays safe for large sheets that stream in steadily.
_REQUEST_TIMEOUT_SECONDS: tuple[float, float] = (30.0, 120.0)

# Google Sheets exposes a single current stable REST API version — v4 — which gspread targets for
# every request (its base URL is pinned in gspread.urls and is not per-client configurable); v3 and
# earlier are retired. The resolved version is threaded down to `_get_worksheet`, where it keys the
# worksheet-handle cache, so a future version whose client differs can't reuse another version's
# handle; every supported label resolves to the same v4 calls today. The framework's legacy
# UNVERSIONED default ("v1") predates this metadata and was never Google's v3, so sources created
# before this change keep issuing identical requests.
GOOGLE_SHEETS_API_VERSION_V4 = "v4"


class GoogleSheetsServiceAccountKeyInvalidError(CredentialsSecretError):
    """PostHog's own Google Sheets service account key does not parse, for example it is not valid PEM.

    Not reportable: the key is PostHog's, so the customer can't fix it, and a bad read clears when
    the key is good again. The sync activities log it as a warning and Temporal retries them.
    """

    reportable = False

    def __init__(self) -> None:
        key = "GOOGLE_SHEETS_SERVICE_ACCOUNT_PRIVATE_KEY"
        super().__init__(key, f"{key} is not a valid service account key")


def google_sheets_client() -> gspread.Client:
    resolved = credentials_service.get_secrets(
        [
            "GOOGLE_SHEETS_SERVICE_ACCOUNT_PRIVATE_KEY",
            "GOOGLE_SHEETS_SERVICE_ACCOUNT_PRIVATE_KEY_ID",
            "GOOGLE_SHEETS_SERVICE_ACCOUNT_TOKEN_URI",
            "GOOGLE_SHEETS_SERVICE_ACCOUNT_CLIENT_EMAIL",
        ]
    )
    try:
        credentials = service_account.Credentials.from_service_account_info(
            {
                "private_key": resolved["GOOGLE_SHEETS_SERVICE_ACCOUNT_PRIVATE_KEY"],
                "private_key_id": resolved["GOOGLE_SHEETS_SERVICE_ACCOUNT_PRIVATE_KEY_ID"],
                "token_uri": resolved["GOOGLE_SHEETS_SERVICE_ACCOUNT_TOKEN_URI"],
                "client_email": resolved["GOOGLE_SHEETS_SERVICE_ACCOUNT_CLIENT_EMAIL"],
            },
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"],
        )
    except ValueError as e:
        # google-auth raises a bare ValueError for a malformed key, for example not valid PEM.
        raise GoogleSheetsServiceAccountKeyInvalidError() from e
    # gspread skips wrapping any session you pass in with `AuthorizedSession`, so a plain
    # `requests.Session` would send unauthenticated requests and Google returns 403. Build the
    # `AuthorizedSession` ourselves and mount the tracked adapter to keep request metering.
    session = AuthorizedSession(credentials)
    adapter = make_tracked_adapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    client = gspread.authorize(credentials, session=session)
    client.set_timeout(_REQUEST_TIMEOUT_SECONDS)
    return client


cache: Cache[Any, Any] = TTLCache(maxsize=500, ttl=120)  # 120 seconds


@frozen
class _RetryBudget:
    max_attempts: int
    sleep_per_attempt_in_seconds: float
    jitter_in_seconds: float


# Syncs run in Temporal activities, so they can wait out a per-minute quota (429) window.
_SYNC_RETRY_BUDGET = _RetryBudget(max_attempts=10, sleep_per_attempt_in_seconds=30, jitter_in_seconds=10)
# Schema discovery runs inside a web request while the user waits on the source wizard. A long
# backoff only holds the request open, so fail fast and let the user try again.
_DISCOVERY_RETRY_BUDGET = _RetryBudget(max_attempts=3, sleep_per_attempt_in_seconds=2, jitter_in_seconds=1)

# Transient Google Sheets API failures worth retrying: 429 (per-minute quota exhausted), the
# 5xx server-side errors Google returns intermittently (e.g. "[500]: Internal error encountered."),
# and 409 ("[409]: The operation was aborted.") — Google's ABORTED code, a concurrency conflict
# (e.g. another process editing the same spreadsheet) rather than a problem with our request.
# Google's API guidance is to retry these with backoff — they usually clear on the next attempt,
# so re-raising immediately turns a blip into a failed sync.
_RETRYABLE_API_ERROR_CODES = {409, 429, 500, 502, 503, 504}

# gspread raises a bare `PermissionError` (with no message) when the Google Sheets
# API returns 403 — see gspread/client.py: `raise PermissionError from ex`.
# `str(PermissionError())` is an empty string, which means the non-retryable error
# matcher (substring match over `str(e)`) has nothing to match on. Re-raise with a
# stable, descriptive message so downstream matching can identify it.
_PERMISSION_DENIED_MESSAGE = "Spreadsheet access denied. Please share the spreadsheet with the PostHog service account."

# gspread converts the Sheets API 404 into `SpreadsheetNotFound` — see gspread/client.py
# `open_by_key`: `raise SpreadsheetNotFound(ex.response) from ex`. Its `str()` is just the bare
# response repr (`<Response [404]>`); the "Requested entity was not found" text lives only on the
# chained APIError cause. The non-retryable matcher does a substring match over `str(e)`, so it has
# nothing to match on and a deleted/moved/unshared sheet gets retried indefinitely. Re-raise with a
# stable, descriptive message (mirroring `_PERMISSION_DENIED_MESSAGE` above) so it stops retrying.
_SPREADSHEET_NOT_FOUND_MESSAGE = (
    "Spreadsheet not found. The Google Sheet could not be found — it may have been deleted or "
    "moved, or is no longer shared with the PostHog service account."
)

T = TypeVar("T")


def _assert_unique_normalized_column_names(headers: list[str]) -> None:
    """Fail early when two header cells collapse to the same column name.

    Sheet headers become table column names via `NamingConvention`, which is case-insensitive and
    collapses spaces/punctuation — so headers that look distinct ("Task ID" vs "task_id") map to the
    same column. gspread only rejects *exact* duplicate headers, so these near-duplicates slip past it
    and fail much later with an opaque "duplicate column name" deep in table creation, after the sync
    has already started. Detect the collision up front and raise an actionable message naming the
    offending headers instead. Exact duplicates are left to `_resolve_column_names`."""
    seen: dict[str, str] = {}
    for header in headers:
        if not header or not header.strip():
            continue
        normalized = NamingConvention.normalize_identifier(header)
        previous = seen.get(normalized)
        if previous is not None and previous != header:
            raise Exception(
                f'Column headers "{previous}" and "{header}" collapse to the same column name '
                f'"{normalized}" when synced. Column headers must stay unique after PostHog normalizes '
                f"them (it ignores case and punctuation, and drops characters outside a-z and 0-9, so "
                f"headers written entirely in another script all end up with the same name). Give one of "
                f"them a name that differs in its letters or digits, then resync."
            )
        seen[normalized] = header


def _resolve_column_names(headers: list[str]) -> list[str]:
    """Turn a worksheet's header row into a usable column name per position.

    Header cells are routinely blank: the Sheets API pads every row out to the width of the widest
    row, so a single stray value typed to the right of the header row invents columns with nothing
    in their header cell. gspread keys its records straight off the raw cells, which turns one blank
    header into a column literally named "" (rejected later by the naming convention with an empty
    error message) and two or more into its "contains duplicates" error. Name the unnamed columns
    after their position instead, so the sync completes with the data intact. Duplicated *named*
    headers still fail: there the user has two real names, and only they can decide which is which."""
    named = [header for header in headers if header and header.strip()]
    duplicates = sorted({header for header, count in Counter(named).items() if count > 1})
    if duplicates:
        # Keep gspread's wording — the source registers its user-facing message against this text.
        raise Exception(f"the header row in the worksheet contains duplicates: {duplicates}")

    taken = set(named)
    resolved: list[str] = []

    for position, header in enumerate(headers, start=1):
        if header and header.strip():
            resolved.append(header)
            continue

        name = f"column_{position}"
        while name in taken:
            name = f"_{name}"
        taken.add(name)
        resolved.append(name)

    return resolved


_GROUP_SPACES = (" ", " ", " ")


def _spreadsheet_locale(spreadsheet: gspread.Spreadsheet) -> Locale | None:
    try:
        return Locale.parse(spreadsheet.locale)
    except (KeyError, UnknownLocaleError, ValueError, TypeError):
        return None


def _parse_number_text(text: str, locale: Locale | None) -> int | float | str | None:
    if locale is None or get_decimal_symbol(locale) == ".":
        # default_blank defaults to "", which turns empty cells into strings and breaks numeric
        # columns that legitimately have gaps. None lets blank cells import as null instead.
        return numericise(text, default_blank=None)
    if text == "":
        return None
    # Decimal accepts underscores between digits, but numericise keeps such text as text. Keep it as
    # text here too, so that the same cell gets the same type in every locale.
    if "_" in text:
        return text
    # `strict` rejects text the locale would not write, so "1.5" in de_DE stays text instead of
    # becoming 15, while "1.200" reads as 1200. It also accepts only the one space that the locale
    # data uses as the group symbol, so every space is changed to that symbol first.
    group_symbol = get_group_symbol(locale)
    number_text = text
    if group_symbol in _GROUP_SPACES:
        for space in _GROUP_SPACES:
            number_text = number_text.replace(space, group_symbol)
    try:
        number = parse_decimal(number_text, locale, strict=True)
    except (NumberFormatError, decimal.DecimalException):
        return text
    # float() refuses a signaling NaN, and numericise keeps "sNaN" as text.
    if number.is_snan():
        return text
    # numericise returns a float for an exponent, and int() fails on an infinite value.
    if (
        number.is_finite()
        and number == number.to_integral_value()
        and "e" not in text.lower()
        and get_decimal_symbol(locale) not in text
    ):
        return int(number)
    return float(number)


# Google Sheets stores a date as the number of days since this day, with the time of day as the
# fraction. See https://developers.google.com/sheets/api/reference/rest/v4/DateTimeRenderOption.
_SHEETS_SERIAL_EPOCH = datetime.datetime(1899, 12, 30)
_MILLISECONDS_PER_DAY = 24 * 60 * 60 * 1000

_DATE_NUMBER_FORMAT_TYPES = frozenset({"DATE", "DATE_TIME"})

# The date read returns one JSON object per cell, so its response is much larger than the values
# read, and Google stops a request that runs for more than 180 seconds. Above this many cells, date
# cells keep their display text so that the read cannot stall the sync.
_DATE_CELLS_MAX_GRID_CELLS = 200_000

# Sheets names a time zone that has no IANA name by its offset, for example "GMT-07:00".
_GMT_OFFSET_TIME_ZONE_RE = re.compile(r"GMT([+-])(\d{1,2}):(\d{2})")

_GRID_READ_ATTEMPTS = 3


class GoogleSheetsRowsMovedError(Exception):
    """Rows moved between the values read and the date read, so the two grids do not line up.

    Retryable: the move comes from an edit while the sync runs. Display text in place of the dates
    would change the type of each date column, and an incremental table rejects that change."""

    def __init__(self) -> None:
        super().__init__(
            "Rows in the worksheet moved while PostHog read it, for example because someone inserted, "
            "deleted or sorted rows. The sync will try again."
        )


@frozen
class _CellPosition:
    # Zero-based, counted from A1, so the header row is row 0.
    row: int
    column: int


_DATE_CELLS_FIELDS = "sheets(data(startRow,startColumn,rowData(values(formattedValue,effectiveValue(numberValue),effectiveFormat(numberFormat(type))))))"


def _spreadsheet_time_zone(worksheet: gspread.Worksheet) -> datetime.tzinfo:
    try:
        name = worksheet.spreadsheet.timezone
    except KeyError:
        return datetime.UTC
    try:
        return zoneinfo.ZoneInfo(name)
    except (KeyError, ValueError, TypeError):
        pass
    match = _GMT_OFFSET_TIME_ZONE_RE.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        return datetime.UTC
    sign, hours, minutes = match.groups()
    offset = datetime.timedelta(hours=int(hours), minutes=int(minutes))
    try:
        return datetime.timezone(-offset if sign == "-" else offset)
    except ValueError:
        return datetime.UTC


def _date_from_serial(serial: float, number_format_type: str) -> datetime.date | None:
    # Round to milliseconds, which is the finest unit a Sheets time format can show. Without this,
    # float error turns 13:30:00 into 13:29:59.999999.
    try:
        moment = _SHEETS_SERIAL_EPOCH + datetime.timedelta(milliseconds=round(serial * _MILLISECONDS_PER_DAY))
    except OverflowError:
        return None
    return moment.date() if number_format_type == "DATE" else moment


def _read_date_cells(worksheet: gspread.Worksheet, grid: list[list[str]]) -> dict[_CellPosition, datetime.date]:
    """Find the date and date-time cells of a worksheet, keyed by their position in `grid`.

    The values read returns the text that each cell shows, so a date in a format such as "dd-mm"
    loses its year. The display format does not change the value that the cell holds, so read that
    value and the number format type of every cell in one request. A date-time is the wall-clock
    time in the spreadsheet's time zone."""
    params: dict[str, str | int | bool | float | list[str] | None] = {
        "ranges": absolute_range_name(worksheet.title),
        "fields": _DATE_CELLS_FIELDS,
    }
    response = _retry_on_transient_api_error(lambda: worksheet.spreadsheet.fetch_sheet_metadata(params))

    dates: dict[_CellPosition, datetime.date] = {}
    for sheet in response.get("sheets", []):
        for grid_data in sheet.get("data", []):
            start_row = grid_data.get("startRow", 0)
            start_column = grid_data.get("startColumn", 0)
            for row_offset, row_data in enumerate(grid_data.get("rowData", [])):
                for column_offset, cell in enumerate(row_data.get("values", [])):
                    number_format_type = cell.get("effectiveFormat", {}).get("numberFormat", {}).get("type")
                    serial = cell.get("effectiveValue", {}).get("numberValue")
                    if number_format_type not in _DATE_NUMBER_FORMAT_TYPES or serial is None:
                        continue
                    value = _date_from_serial(serial, number_format_type)
                    if value is None:
                        continue
                    position = _CellPosition(row=start_row + row_offset, column=start_column + column_offset)
                    # A row inserted, deleted or sorted between the values read and this read moves
                    # the cells of one grid against the other. A date cell whose text differs from
                    # the grid at its position shows that move.
                    if cell.get("formattedValue", "") != _grid_text(grid, position):
                        raise GoogleSheetsRowsMovedError()
                    dates[position] = value
    return dates


def _grid_text(grid: list[list[str]], position: _CellPosition) -> str:
    if position.row >= len(grid) or position.column >= len(grid[position.row]):
        return ""
    return grid[position.row][position.column]


def _date_cells(worksheet: gspread.Worksheet, grid: list[list[str]]) -> dict[_CellPosition, datetime.date]:
    if len(grid) < 2:
        return {}
    grid_cells = len(grid) * max(len(row) for row in grid)
    if grid_cells > _DATE_CELLS_MAX_GRID_CELLS:
        logger.info("google_sheets_date_cells_grid_too_large", worksheet_id=worksheet.id, grid_cells=grid_cells)
        return {}
    try:
        return _read_date_cells(worksheet, grid)
    except gspread.exceptions.APIError as e:
        # A transient error that outlasts the retries fails the sync, the same as for the values
        # read, so that one bad request does not change a Date column to String for one sync. Any
        # other error repeats on every sync, so the date cells keep their display text.
        if _is_retryable_api_error(e):
            raise
        logger.warning("google_sheets_date_cells_read_failed", worksheet_id=worksheet.id, code=e.code)
        return {}


def _as_utc_date_time(value: datetime.date | datetime.datetime, time_zone: datetime.tzinfo) -> datetime.datetime:
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time.min)
    return value.replace(tzinfo=time_zone).astimezone(datetime.UTC)


def _value_kind(value: Any) -> type:
    # A datetime is also a date, so check it first. Integers and floats share one numeric column.
    if isinstance(value, datetime.datetime):
        return datetime.datetime
    if isinstance(value, datetime.date):
        return datetime.date
    if isinstance(value, int | float):
        return float
    return str


def _records_from_grid(
    grid: list[list[str]],
    locale: Locale | None,
    date_cells: dict[_CellPosition, datetime.date],
    time_zone: datetime.tzinfo,
) -> list[dict[str, Any]]:
    if not grid or grid == [[]]:
        return []

    column_names = _resolve_column_names(list(grid[0]))

    def cell_value(cell: str, position: _CellPosition) -> Any:
        date = date_cells.get(position)
        return date if date is not None else _parse_number_text(cell, locale)

    records = [
        dict(
            zip(
                column_names,
                [
                    cell_value(cell, _CellPosition(row=row_index, column=column_index))
                    for column_index, cell in enumerate(row)
                ],
            )
        )
        for row_index, row in enumerate(grid[1:], start=1)
    ]

    # A column that holds more than one kind of value (numbers, text, dates or date-times) must stay
    # text. The pipeline JSON-encodes a column of mixed Python types, which stores each text cell
    # wrapped in double quotes.
    for index, name in enumerate(column_names):
        kinds = {_value_kind(record[name]) for record in records if record.get(name) is not None}
        if kinds == {datetime.date, datetime.datetime}:
            kinds = {datetime.datetime}

        if len(kinds) > 1:
            for raw_row, record in zip(grid[1:], records):
                if name in record:
                    record[name] = raw_row[index] or None
        elif kinds == {datetime.datetime}:
            for record in records:
                if record.get(name) is not None:
                    record[name] = _as_utc_date_time(record[name], time_zone)

    return records


# Google's frontend returns this stable "That's an error" doodle page — an HTML body, not the JSON
# `{"error": ...}` an OAuth rejection (e.g. invalid_grant) returns — when its infra has a transient
# outage in front of the token endpoint. `google-auth`'s own `RefreshError.retryable` flag doesn't
# cover this: it only recognizes 500/503/504/408/429 as retryable and treats an HTML body's implied
# 502 as not retryable (see `google.oauth2._client._can_retry`), so key off the page's title instead.
_GOOGLE_FRONTEND_ERROR_RE = re.compile(r"Error 5\d\d \(")


# A `requests` failure that reached us without an HTTP response: a dropped connection, a read or
# TLS-handshake timeout, or a reset mid-body. `ChunkedEncodingError` is a sibling of
# `ConnectionError` in the `requests` hierarchy, not a subclass, so it is listed on its own.
_TRANSIENT_NETWORK_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


def _has_transient_network_cause(e: BaseException) -> bool:
    # google-auth wraps the `requests` failure in a `TransportError` with `raise ... from`, and some
    # refresh paths wrap that again in a `RefreshError`, so walk the whole cause chain.
    seen: set[int] = set()
    cause = e.__cause__
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, _TRANSIENT_NETWORK_ERRORS):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _is_transient_refresh_error(e: BaseException) -> bool:
    return bool(_GOOGLE_FRONTEND_ERROR_RE.search(str(e))) or _has_transient_network_cause(e)


def _is_retryable_api_error(e: gspread.exceptions.APIError) -> bool:
    """Decide whether a gspread APIError is a transient error worth retrying.

    We deliberately key off the HTTP status on the response rather than `e.code`.
    gspread derives `e.code` from the JSON error body (`error.code`), which is not a
    reliable signal for transient failures: when Google (or a gateway/proxy in front of
    it) returns a 5xx/429 with a non-JSON body, gspread falls back to `code = -1`, and
    some error envelopes carry the code as a string. In those cases the underlying request
    is still a transient 5xx/429 that should be retried, but a `code`-based check misses it
    and fails the sync on the first attempt. `response.status_code` is always the real HTTP
    status, so prefer it and fall back to `e.code` only when it is unavailable."""

    status_code = getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(status_code, int):
        return status_code in _RETRYABLE_API_ERROR_CODES

    try:
        return int(e.code) in _RETRYABLE_API_ERROR_CODES
    except (TypeError, ValueError):
        return False


def _retry_on_transient_api_error(execute: Callable[[], T], budget: _RetryBudget = _SYNC_RETRY_BUDGET) -> T:
    """Run `execute` with linear backoff, retrying transient Google Sheets API
    errors. Google Sheets has a 300 request quota per minute, and also returns
    transient 5xx server errors (see `_RETRYABLE_API_ERROR_CODES`). We retry both
    and add a +- 10s jitter to the sleep per attempt so that multiple jobs blocked
    by quota limits dont all retry at the same time.

    This wraps every gspread call that hits the API — worksheet acquisition *and* the
    cell-reading calls (`get_all_values`/`get`). The reads issue their own
    requests, so a transient 5xx there must be retried too rather than failing the sync."""

    attempts = 1

    while True:
        try:
            return execute()
        except (
            gspread.exceptions.APIError,
            google_auth_exceptions.RefreshError,
            google_auth_exceptions.TransportError,
            *_TRANSIENT_NETWORK_ERRORS,
        ) as e:
            # A dropped connection or read timeout is raised by `requests` before gspread can wrap
            # it in an APIError, so the status-code check never sees it, and the tracked adapter's
            # transport retries are already spent by the time it reaches us. It's a transient
            # network blip, so retry inline like a 5xx; APIErrors still gate on their status. Once
            # the budget is spent, let it bubble so Temporal retries the activity.
            #
            # `RefreshError`/`TransportError` come from `AuthorizedSession` refreshing our own
            # service-account token as a side effect of this call. `TransportError` only ever
            # wraps a failure in the HTTP layer itself (a dropped connection, a read timeout, a
            # TLS error) — google-auth reports an actual credential rejection (e.g. invalid_grant)
            # as a `RefreshError` instead, never as a `TransportError` — so it can't represent a
            # persistent problem with our key and is always a transient blip, like the raw
            # `requests` network errors above. `RefreshError` can mean either, so gate it on the
            # frontend-error signature or a network failure in its cause chain (see
            # `_is_transient_refresh_error`) rather than treating every auth failure as transient,
            # since a persistent problem (e.g. a rotated/invalid key) should still fail fast instead
            # of spending the whole retry budget first.
            if isinstance(e, gspread.exceptions.APIError):
                is_retryable = _is_retryable_api_error(e)
            elif isinstance(e, google_auth_exceptions.TransportError):
                is_retryable = True
            elif isinstance(e, google_auth_exceptions.RefreshError):
                is_retryable = _is_transient_refresh_error(e)
            else:
                is_retryable = True
            if not is_retryable or attempts >= budget.max_attempts:
                raise

            jitter = random.uniform(-budget.jitter_in_seconds, budget.jitter_in_seconds)
            sleep_with_jitter = budget.sleep_per_attempt_in_seconds + jitter

            time.sleep(sleep_with_jitter * attempts)
            attempts = attempts + 1


def _open_spreadsheet(client: gspread.Client, spreadsheet_url: str) -> gspread.Spreadsheet:
    try:
        return client.open_by_url(spreadsheet_url)
    except PermissionError as e:
        raise PermissionError(_PERMISSION_DENIED_MESSAGE) from e
    except gspread.exceptions.SpreadsheetNotFound as e:
        raise gspread.exceptions.SpreadsheetNotFound(_SPREADSHEET_NOT_FOUND_MESSAGE) from e


@cached(cache)
def _get_worksheet(
    spreadsheet_url: str, worksheet_id: int, api_version: str = GOOGLE_SHEETS_API_VERSION_V4
) -> gspread.Worksheet:
    # `api_version` participates in the memoization key so a future version whose client differs
    # can't collide with a cached handle built for another version.
    def execute() -> gspread.Worksheet:
        return _open_spreadsheet(google_sheets_client(), spreadsheet_url).get_worksheet_by_id(worksheet_id)

    return _retry_on_transient_api_error(execute)


@frozen
class DiscoveredWorksheet:
    # The normalized title, which names the schema and its table.
    name: str
    # The title as the spreadsheet shows it.
    title: str
    # The sheet id (gid). It does not change when the worksheet is renamed.
    worksheet_id: int


def get_schemas(config: GoogleSheetsSourceConfig) -> list[tuple[str, int]]:
    """Returns a tuple of worksheets in the form of (title, id)"""
    return [(worksheet.name, worksheet.worksheet_id) for worksheet in get_worksheets(config)]


def get_worksheets(config: GoogleSheetsSourceConfig) -> list[DiscoveredWorksheet]:
    _, worksheets = _list_worksheets(config, _SYNC_RETRY_BUDGET)
    return [_discovered_worksheet(worksheet) for worksheet in worksheets]


def _list_worksheets(
    config: GoogleSheetsSourceConfig, budget: _RetryBudget
) -> tuple[gspread.Spreadsheet, list[gspread.Worksheet]]:
    client = google_sheets_client()

    # `open_by_url` and `worksheets()` hit the Sheets API and so are subject to the same
    # transient quota (429) and 5xx server errors as `_get_worksheet` — retry them with backoff
    # rather than letting a transient blip fail the whole sync during schema discovery.
    def execute() -> tuple[gspread.Spreadsheet, list[gspread.Worksheet]]:
        spreadsheet = _open_spreadsheet(client, config.spreadsheet_url)
        return spreadsheet, spreadsheet.worksheets()

    return _retry_on_transient_api_error(execute, budget)


def _discovered_worksheet(worksheet: gspread.Worksheet) -> DiscoveredWorksheet:
    return DiscoveredWorksheet(
        name=NamingConvention.normalize_identifier(worksheet.title),
        title=worksheet.title,
        worksheet_id=worksheet.id,
    )


@frozen
class DiscoveredWorksheetSchema:
    worksheet: DiscoveredWorksheet
    incremental_fields: list[IncrementalField]


def discover_worksheet_schemas(
    config: GoogleSheetsSourceConfig, names: Collection[str] | None = None
) -> list[DiscoveredWorksheetSchema]:
    """List the worksheets once and read the header rows in as few batched requests as the URL allows.

    Discovery runs while the user waits in the source wizard, and every Sheets request spends a quota
    that all PostHog customers share. One read per worksheet lets a spreadsheet with many tabs outlast
    the request timeout."""
    spreadsheet, handles = _list_worksheets(config, _DISCOVERY_RETRY_BUDGET)
    selected = [handle for handle in handles if names is None or _discovered_worksheet(handle).name in names]
    header_rows = _read_header_rows(spreadsheet, selected, _DISCOVERY_RETRY_BUDGET)
    locale = _spreadsheet_locale(spreadsheet)
    return [
        DiscoveredWorksheetSchema(
            worksheet=_discovered_worksheet(handle),
            incremental_fields=_incremental_fields_from_rows(rows, locale),
        )
        for handle, rows in zip(selected, header_rows, strict=True)
    ]


def _is_unparseable_range_error(e: gspread.exceptions.APIError) -> bool:
    return e.code == 400 and "Unable to parse range" in str(e)


# `values:batchGet` is a GET, so every range goes into the URL, and Google rejects a URL much past
# 16 KB. A spreadsheet with hundreds of long tab names needs several batches.
_MAX_BATCH_RANGES_URL_LENGTH = 8000


def _header_range(worksheet: gspread.Worksheet) -> str:
    return absolute_range_name(worksheet.title, "1:2")


def _header_read_batches(worksheets: list[gspread.Worksheet]) -> Iterator[list[gspread.Worksheet]]:
    batch: list[gspread.Worksheet] = []
    batch_length = 0
    for worksheet in worksheets:
        length = len("&ranges=") + len(quote(_header_range(worksheet), safe=""))
        if batch and batch_length + length > _MAX_BATCH_RANGES_URL_LENGTH:
            yield batch
            batch, batch_length = [], 0
        batch.append(worksheet)
        batch_length += length
    if batch:
        yield batch


def _read_header_rows(
    spreadsheet: gspread.Spreadsheet, worksheets: list[gspread.Worksheet], budget: _RetryBudget
) -> list[list[list[Any]]]:
    rows: list[list[list[Any]]] = []
    for batch in _header_read_batches(worksheets):
        rows.extend(_read_header_rows_batch(spreadsheet, batch, budget))
    return rows


def _read_header_rows_batch(
    spreadsheet: gspread.Spreadsheet, worksheets: list[gspread.Worksheet], budget: _RetryBudget
) -> list[list[list[Any]]]:
    ranges = [_header_range(worksheet) for worksheet in worksheets]
    try:
        response = _retry_on_transient_api_error(lambda: spreadsheet.values_batch_get(ranges), budget)
    except gspread.exceptions.APIError as e:
        if not _is_unparseable_range_error(e):
            raise
        # One unreadable worksheet fails the whole batch, so read each worksheet on its own to find it.
        return [_read_worksheet_header_rows(worksheet, budget) for worksheet in worksheets]
    return [_padded_rows(value_range.get("values", [[]])) for value_range in response.get("valueRanges", [])]


def _padded_rows(rows: list[list[Any]]) -> list[list[Any]]:
    # Mirrors `Worksheet.get_all_values`, which pads short rows to the widest one.
    try:
        return fill_gaps(rows)
    except KeyError:
        return [[]]


def _resolve_worksheet_id(
    config: GoogleSheetsSourceConfig, worksheet_name: str, worksheet_id: int | None, api_version: str
) -> int:
    # A renamed worksheet keeps its sheet id, so the stored id still finds it after the stored name
    # stops matching any title. The name is the fallback for a schema stored before ids were, and for
    # a worksheet that was deleted and then re-created under the same title.
    if worksheet_id is not None:
        try:
            _get_worksheet(config.spreadsheet_url, worksheet_id, api_version)
            return worksheet_id
        except gspread.exceptions.WorksheetNotFound:
            pass

    selected_worksheet = [id for name, id in get_schemas(config) if name == worksheet_name]
    if len(selected_worksheet) == 0:
        raise Exception(f'Worksheet titled "{worksheet_name}" can\'t be found')
    return selected_worksheet[0]


def _read_worksheet_header_rows(worksheet: gspread.Worksheet, budget: _RetryBudget) -> list[list[Any]]:
    try:
        return _retry_on_transient_api_error(lambda: worksheet.get_all_values("1:2"), budget)  # Get the first two rows
    except gspread.exceptions.APIError as e:
        # Google rejects the unbounded "1:2" row range with a 400 "Unable to parse range" for
        # some worksheets (e.g. empty sheets, or sheets resized to have no columns). This is
        # deterministic, so retrying never helps. We're only probing the first rows to detect an
        # incremental "id" column here, so a worksheet we can't read simply has no detectable
        # incremental field — return [] rather than letting one odd sheet break schema discovery
        # for the entire spreadsheet. Other API errors (e.g. transient 5xx) still propagate so
        # they can be retried.
        if _is_unparseable_range_error(e):
            return []
        raise


def _incremental_fields_from_rows(rows: list[list[Any]], locale: Locale | None) -> list[IncrementalField]:
    if len(rows) < 2 or rows[0].count("id") != 1:
        return []
    index_of_id = rows[0].index("id")
    if index_of_id >= len(rows[1]):
        return []

    value_of_id_col = rows[1][index_of_id]
    # Sheets' default FORMATTED_VALUE response returns formula results such as =ROW() as
    # strings. Use the same locale-aware conversion as the sync itself, not a float cast
    # that can lose precision in large integer IDs.
    if isinstance(value_of_id_col, str):
        value_of_id_col = _parse_number_text(value_of_id_col, locale)
    if isinstance(value_of_id_col, bool) or not isinstance(value_of_id_col, int | float):
        return []
    if isinstance(value_of_id_col, float) and not math.isfinite(value_of_id_col):
        return []

    return [
        {
            "label": "id",
            "field": "id",
            "type": IncrementalFieldType.Numeric,
            "field_type": IncrementalFieldType.Numeric,
        }
    ]


def _read_grid(worksheet: gspread.Worksheet) -> list[list[str]]:
    # Read the raw grid and build the records ourselves rather than calling
    # `get_all_records`, which can't cope with a blank header cell. `pad_values=True` mirrors
    # what `get_all_records` asks for, so every row is the same width as the widest one.
    # Cells stay formatted so that percent and currency cells keep the text the sheet shows.
    # The number text is then parsed in the spreadsheet locale, because it uses that locale's separators.
    try:
        return cast(list[list[str]], _retry_on_transient_api_error(lambda: worksheet.get(pad_values=True)))
    except gspread.exceptions.APIError as e:
        # Same deterministic 400 handled above for the header/incremental-field reads (e.g. an
        # empty sheet, or a sheet resized to have no columns) — this call has no explicit range,
        # so Google rejects the bare sheet-name reference as "Invalid range: '<title>'" instead
        # of "Unable to parse range". Treat it as an empty grid rather than failing the sync.
        if e.code == 400 and "Invalid range" in str(e):
            return []
        raise


@frozen
class _WorksheetCells:
    grid: list[list[str]]
    date_cells: dict[_CellPosition, datetime.date]


def _read_worksheet_cells(worksheet: gspread.Worksheet) -> _WorksheetCells:
    # No wait between attempts, because a worker shutdown cannot interrupt a raw sleep. When the
    # last attempt still sees moved rows, the error fails the sync and Temporal retries it later.
    for attempt in range(1, _GRID_READ_ATTEMPTS):
        grid = _read_grid(worksheet)
        try:
            return _WorksheetCells(grid=grid, date_cells=_date_cells(worksheet, grid))
        except GoogleSheetsRowsMovedError:
            logger.info("google_sheets_rows_moved_during_read", worksheet_id=worksheet.id, attempt=attempt)
    grid = _read_grid(worksheet)
    return _WorksheetCells(grid=grid, date_cells=_date_cells(worksheet, grid))


def google_sheets_source(
    config: GoogleSheetsSourceConfig,
    worksheet_name: str,
    db_incremental_field_last_value: Optional[Any],
    api_version: str,
    should_use_incremental_field: bool = False,
    worksheet_id: int | None = None,
) -> SourceResponse:
    worksheet_id = _resolve_worksheet_id(config, worksheet_name, worksheet_id, api_version)
    worksheet = _get_worksheet(config.spreadsheet_url, worksheet_id, api_version)

    try:
        headers = _retry_on_transient_api_error(lambda: worksheet.get_all_values("1:1"))  # Get the first row
    except gspread.exceptions.APIError as e:
        # Same deterministic 400 handled in `_incremental_fields_from_header` above (e.g. empty
        # sheets, or sheets resized to have no columns) — treat it as a worksheet with no header
        # row rather than failing the sync.
        if e.code == 400 and "Unable to parse range" in str(e):
            headers = []
        else:
            raise
    if len(headers) > 0:
        _assert_unique_normalized_column_names(headers[0])
    primary_keys = None
    if len(headers) > 0 and "id" in headers[0]:
        primary_keys = ["id"]

    # Note: this source intentionally remains a SimpleSource rather than a ResumableSource.
    # The grid read below performs a single Sheets API call that returns every row at once,
    # with no pagination cursor, continuation token, or range handle exposed to the caller.
    # The loop below yields exactly one batch, so there is no intermediate checkpoint
    # where some rows have been emitted and others are still pending — the two states are
    # "nothing yielded yet" and "fully done". A ResumableSource would have no cursor to
    # persist and would still have to re-download the entire sheet on restart, so it adds no
    # value. Converting this to a ResumableSource would require first introducing client-side
    # range-based batching (e.g. A2:Z1001, A1002:Z2001, ...), which is a behavior change to
    # the sync itself and is out of scope for restart-safety alone.
    def get_rows():
        worksheet = _get_worksheet(config.spreadsheet_url, worksheet_id, api_version)
        cells = _read_worksheet_cells(worksheet)
        values = _records_from_grid(
            cells.grid, _spreadsheet_locale(worksheet.spreadsheet), cells.date_cells, _spreadsheet_time_zone(worksheet)
        )

        if should_use_incremental_field and db_incremental_field_last_value is not None:
            values = [value for value in values if value.get("id", 0) > db_incremental_field_last_value]

        yield table_from_py_list(values)

    return SourceResponse(name=worksheet_name, items=get_rows, primary_keys=primary_keys)
