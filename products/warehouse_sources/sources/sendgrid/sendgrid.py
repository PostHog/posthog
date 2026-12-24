import io
import re
import csv
import gzip
import socket
import logging
import tempfile
import itertools
import threading
import contextlib
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import IO, Any, Optional, cast
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlsplit

from requests import Request, RequestException, Response

from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    EndpointResource,
    JobStatus,
    JSONResponsePaginator,
    OffsetPaginator,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    normalize_column_name,
    parse_datetime_value,
    poll_until_done,
    raise_for_retryable_status,
    redact_request_urls,
    rest_api_resource,
    validate_via_probe,
    vendor_retry,
)
from products.warehouse_sources.sources.sendgrid.settings import (
    CONTACTS_EXPORT_BATCH_SIZE,
    CONTACTS_EXPORT_POLL_BUDGET_SECONDS,
    CONTACTS_EXPORT_POLL_INTERVAL_SECONDS,
    MESSAGE_ACTIVITY_BACKFILL_DAYS,
    SENDGRID_ENDPOINTS,
    SendGridEndpointConfig,
)

logger = logging.getLogger(__name__)

SENDGRID_BASE_URL = "https://api.sendgrid.com/v3"

EXPORT_REQUEST_TIMEOUT_SECONDS = 30
EXPORT_DOWNLOAD_TIMEOUT_SECONDS = 300
# A slow file host must not hold the worker past this, also while it keeps sending bytes.
EXPORT_DOWNLOAD_BUDGET_SECONDS = 30 * 60
EXPORT_DOWNLOAD_CHUNK_BYTES = 64 * 1024
# SendGrid splits a larger export into several files, so each download needs at most this much disk.
EXPORT_MAX_FILE_SIZE_MB = 500
# A pre-signed file URL that expired, or whose object is gone, answers with one of these.
_EXPIRED_FILE_STATUSES = frozenset({400, 403, 404, 410})
_EXPORT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
_GZIP_MAGIC = b"\x1f\x8b"


@dataclasses.dataclass(frozen=False)
class SendGridResumeConfig:
    # Full next-page URL to fetch within the current sync. Set by metadata pagination (the API
    # hands us the whole next URL) and by pre-migration saved states (which stored the offset URL
    # for offset pagination too). Optional so old single-field states still parse.
    next_url: Optional[str] = None
    # Row offset of the next unfetched page (offset pagination).
    offset: Optional[int] = None
    # Remaining unfetched Email Activity window (activity pagination), both bounds as normalized
    # UTC ISO timestamps. Saved together so a resumed sync keeps walking the original window
    # instead of recomputing it from "now" and losing the oldest slice of a first backfill.
    activity_window_start: Optional[str] = None
    activity_window_end: Optional[str] = None
    # Fan-out progress in the shape the shared dependent-resource paginator emits
    # (`{"completed": [...], "current": ..., "child_state": ...}`).
    fanout_state: Optional[dict[str, Any]] = None
    # Contacts export job in progress (export pagination), and how many rows of its files are
    # already written, so a resumed sync reads the same export instead of starting a new one.
    export_id: Optional[str] = None
    export_rows_done: int = 0


class SendGridExportError(Exception):
    pass


class SendGridExportUnusableError(SendGridExportError):
    """The export cannot be read any more, so only a new export can work."""


def _get_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }


def _to_epoch_seconds(value: Any) -> int:
    """Coerce an incremental cursor value to Unix epoch seconds for the `start_time` filter.

    SendGrid's suppression `created` field is already epoch seconds, but the pipeline may hand
    the cursor back as a datetime/date depending on how it round-tripped through storage.
    """
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return int(dt.timestamp())
    if isinstance(value, date):
        return int(datetime.combine(value, datetime.min.time(), tzinfo=UTC).timestamp())
    return int(value)


def _to_date_string(value: Any) -> str:
    """Coerce an incremental cursor value to a `YYYY-MM-DD` string for the `start_date` filter.

    The stats `date` field is a bare date string, but the pipeline may hand the cursor back as a
    datetime/date depending on how it round-tripped through storage.
    """
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return dt.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=UTC).date().isoformat()
    # Already a string: trust the leading YYYY-MM-DD, tolerating a trailing time component.
    return str(value)[:10]


def _format_cursor(value: Any, param_format: str) -> Any:
    return _to_date_string(value) if param_format == "date" else _to_epoch_seconds(value)


def _default_backfill_value(config: SendGridEndpointConfig) -> Any:
    assert config.default_backfill_days is not None
    start = datetime.now(UTC) - timedelta(days=config.default_backfill_days)
    return _format_cursor(start, config.incremental_param_format)


def _flatten_daily_stats(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one `{date, stats: [{metrics: {...}}]}` bucket into a row per metrics entry, with the
    bucket `date` merged in. `aggregated_by=day` with no breakdown yields one row per date."""
    date_value = item.get("date")
    rows: list[dict[str, Any]] = []
    for entry in item.get("stats") or []:
        metrics = entry.get("metrics") or {}
        rows.append({"date": date_value, **metrics})
    return rows


def _flatten_breakdown_stats(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one `{date, stats: [{type, name, metrics: {...}}]}` bucket into a row per breakdown
    value (country, device, browser, ...), with the bucket `date` merged in."""
    return [
        {"date": item.get("date"), "type": entry.get("type"), "name": entry.get("name"), **(entry.get("metrics") or {})}
        for entry in item.get("stats") or []
    ]


def _parent_stats_flattener(parent_field: str) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """Flatten one `{date, stats: [{name, metrics: {...}}]}` bucket of a single-parent request
    into a row per metrics entry, keyed by the requested parent value (category, subuser)."""

    def _flatten(item: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"date": item.get("date"), parent_field: item.get(parent_field), **(entry.get("metrics") or {})}
            for entry in item.get("stats") or []
        ]

    return _flatten


_ACTIVITY_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _to_activity_timestamp(value: Any) -> str:
    """Normalize a cursor, resume, or response timestamp to the UTC second-precision form the
    Email Activity query's TIMESTAMP literal takes.

    Flooring sub-second parts is safe: both window bounds are inclusive, so a floored bound only
    re-fetches boundary rows and merge dedupes them on the primary key.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    elif isinstance(value, int | float):
        dt = datetime.fromtimestamp(value, tz=UTC)
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.strftime(_ACTIVITY_TIMESTAMP_FORMAT)


def _require_activity_timestamp(value: Any) -> str:
    # Re-normalizing rejects a tampered Redis value before it can smuggle arbitrary syntax into
    # the Email Activity query.
    try:
        return _to_activity_timestamp(value)
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError(f"SendGrid resume state contains an unexpected timestamp: {value!r}")


def _activity_query(window_start: str, window_end: str) -> str:
    # Both bounds are inclusive; `requests` URL-encodes the spaces and quotes.
    return f'last_event_time BETWEEN TIMESTAMP "{window_start}" AND TIMESTAMP "{window_end}"'


def _offset_from_url(url: str) -> int:
    """Recover the `offset` query param so a resumed offset-paginated sync keeps advancing."""
    values = parse_qs(urlparse(url).query).get("offset", ["0"])
    try:
        return int(values[0])
    except (ValueError, IndexError):
        return 0


def _is_sendgrid_url(url: Any) -> bool:
    # Only follow URLs that stay on the canonical SendGrid host, so a tampered or compromised API
    # response (or Redis resume state) can't point our authenticated request at an internal address
    # (SSRF) and leak the API key carried in the Authorization header.
    return isinstance(url, str) and url.startswith(SENDGRID_BASE_URL)


def _require_sendgrid_url(url: str) -> None:
    if not _is_sendgrid_url(url):
        raise ValueError(f"SendGrid resume state contains an unexpected URL: {url!r}")


class SendGridMetadataPaginator(JSONResponsePaginator):
    """Follow the absolute `_metadata.next` URL SendGrid returns, dropping any off-host next link
    (stop cleanly) rather than following it — the SSRF guard for marketing/asm metadata endpoints."""

    def __init__(self) -> None:
        super().__init__(next_url_path="_metadata.next")

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        if self._next_url is not None and not _is_sendgrid_url(self._next_url):
            self._next_url = None
            self._has_next_page = False

    def set_resume_state(self, state: dict[str, Any]) -> None:
        # A fan-out child seeds its page from Redis through this hook, not `_initial_paginator_state`.
        next_url = state.get("next_url")
        if next_url is not None:
            _require_sendgrid_url(next_url)
        super().set_resume_state(state)


class SendGridMessagesPaginator(BasePaginator):
    """Page the Email Activity API by narrowing its query window newest to oldest.

    `GET /v3/messages` exposes no cursor or offset — `limit` (max 1000) just caps how many of the
    most recent matches come back. Each full page therefore moves the window end back to the
    oldest `last_event_time` on the page (inclusive, so boundary rows re-appear and merge dedupes
    them on `msg_id`); a short page means the window is drained.
    """

    def __init__(self, window_start: str, window_end: str, limit: int) -> None:
        super().__init__()
        self._window_start = window_start
        self._window_end = window_end
        self._limit = limit

    def _apply_window(self, request: Request) -> None:
        if request.params is None:
            request.params = {}
        request.params["query"] = _activity_query(self._window_start, self._window_end)
        request.params["limit"] = self._limit

    def init_request(self, request: Request) -> None:
        self._apply_window(request)

    def update_request(self, request: Request) -> None:
        self._apply_window(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        rows = data or []
        if len(rows) < self._limit:
            self._has_next_page = False
            return

        oldest: Optional[str] = None
        for row in rows:
            raw = row.get("last_event_time") if isinstance(row, dict) else None
            if not raw:
                continue
            try:
                normalized = _to_activity_timestamp(raw)
            except (TypeError, ValueError):
                continue
            if oldest is None or normalized < oldest:
                oldest = normalized

        if oldest is None or oldest >= self._window_end:
            # A full page that can't narrow the window: more than `limit` messages share the
            # window-end second, or no row carried a parseable last_event_time. Stop instead of
            # refetching the same page until the activity times out; anything older is skipped.
            logger.warning(
                "SendGrid message activity window cannot advance; stopping pagination",
                extra={"window_start": self._window_start, "window_end": self._window_end},
            )
            self._has_next_page = False
            return

        self._window_end = oldest
        self._has_next_page = True

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        if not self._has_next_page:
            return None
        return {"activity_window_start": self._window_start, "activity_window_end": self._window_end}

    def set_resume_state(self, state: dict[str, Any]) -> None:
        window_start = state.get("activity_window_start")
        window_end = state.get("activity_window_end")
        if window_start is None or window_end is None:
            return
        self._window_start = _require_activity_timestamp(window_start)
        self._window_end = _require_activity_timestamp(window_end)
        self._has_next_page = True

    def __str__(self) -> str:
        return f"SendGridMessagesPaginator(window_start={self._window_start}, window_end={self._window_end})"


def _build_paginator(config: SendGridEndpointConfig) -> BasePaginator:
    if config.pagination == "offset":
        # No top-level `total`; termination is a short/empty page (OffsetPaginator default).
        return OffsetPaginator(limit=config.page_size, total_path=None)
    if config.pagination == "metadata":
        return SendGridMetadataPaginator()
    return SinglePagePaginator()


def _build_activity_paginator(
    config: SendGridEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: Optional[str],
) -> SendGridMessagesPaginator:
    now = datetime.now(UTC)
    if should_use_incremental_field and incremental_field and db_incremental_field_last_value is not None:
        # The window is inclusive of the watermark, so the boundary message re-appears and merge
        # updates it. Because the filter rides every request, pagination terminates at the
        # watermark by construction.
        window_start = _to_activity_timestamp(db_incremental_field_last_value)
    else:
        window_start = _to_activity_timestamp(now - timedelta(days=MESSAGE_ACTIVITY_BACKFILL_DAYS))
    return SendGridMessagesPaginator(
        window_start=window_start,
        window_end=_to_activity_timestamp(now),
        limit=config.page_size,
    )


def _build_params(
    config: SendGridEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: Optional[str],
) -> dict[str, Any]:
    params: dict[str, Any] = dict(config.extra_params)

    # Metadata endpoints carry the page size as a query param; offset endpoints get limit/offset
    # from the paginator, single endpoints take no pagination params.
    if config.pagination == "metadata" and config.send_page_size:
        params["page_size"] = config.page_size

    if config.incremental_param:
        cursor = (
            db_incremental_field_last_value
            if (should_use_incremental_field and incremental_field and db_incremental_field_last_value is not None)
            else None
        )
        if cursor is not None:
            # The filter is inclusive (e.g. created >= start_time); the boundary row re-appears but
            # merge dedupes it on the primary key.
            params[config.incremental_param] = _format_cursor(cursor, config.incremental_param_format)
        elif config.default_backfill_days is not None:
            # No cursor, but the API requires the start param (stats). Backfill a fixed window rather
            # than sending a request the API would reject.
            params[config.incremental_param] = _default_backfill_value(config)

    return params


def _initial_paginator_state(
    config: SendGridEndpointConfig,
    resumable_source_manager: ResumableSourceManager[SendGridResumeConfig],
) -> Optional[dict[str, Any]]:
    if not resumable_source_manager.can_resume():
        return None
    resume = resumable_source_manager.load_state()
    if resume is None:
        return None

    if config.pagination == "offset":
        if resume.offset is not None:
            return {"offset": resume.offset}
        if resume.next_url is not None:
            # Pre-migration state stored the offset inside a URL; re-check the host before trusting it.
            _require_sendgrid_url(resume.next_url)
            return {"offset": _offset_from_url(resume.next_url)}
        return None

    if config.pagination == "metadata" and resume.next_url is not None:
        _require_sendgrid_url(resume.next_url)
        return {"next_url": resume.next_url}

    if (
        config.pagination == "activity"
        and resume.activity_window_start is not None
        and resume.activity_window_end is not None
    ):
        # The paginator re-normalizes both bounds when seeded, rejecting tampered state.
        return {
            "activity_window_start": resume.activity_window_start,
            "activity_window_end": resume.activity_window_end,
        }

    return None


def _client_config(api_key: str, paginator: BasePaginator) -> ClientConfig:
    return {
        "base_url": SENDGRID_BASE_URL,
        # Auth (Bearer) goes through the framework auth config so its value is redacted from logs
        # and raised errors; only the non-secret Accept header is set here.
        "headers": {"Accept": "application/json"},
        "auth": {"type": "bearer", "token": api_key},
        "paginator": paginator,
    }


def _encoded_parent_field(source_field: str, target_field: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def _map(row: dict[str, Any]) -> dict[str, Any]:
        row[target_field] = quote(str(row[source_field]), safe="")
        return row

    return _map


def _fanout_resource(
    api_key: str,
    config: SendGridEndpointConfig,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[SendGridResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: Optional[str],
) -> Any:
    assert config.fanout is not None
    parent_config = SENDGRID_ENDPOINTS[config.fanout.parent_name]

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.fanout_state:
            initial_paginator_state = resume.fanout_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state is not None:
            resumable_source_manager.save_state(SendGridResumeConfig(fanout_state=state))

    child_params = _build_params(
        config, should_use_incremental_field, db_incremental_field_last_value, incremental_field
    )

    resource = build_dependent_resource(
        endpoint_configs=SENDGRID_ENDPOINTS,
        child_endpoint=config.name,
        fanout=config.fanout,
        client_config=_client_config(api_key, _build_paginator(config)),
        path_format_values={},
        team_id=team_id,
        job_id=job_id,
        db_incremental_field_last_value=None,
        should_use_incremental_field=should_use_incremental_field,
        incremental_field=incremental_field,
        # The cursor is already bound into `child_params` as the endpoint's start param.
        incremental_config_factory=lambda _field: None,
        # Offset parents get `limit` from their paginator, single-page children take no page size.
        page_size_param="page_size" if config.pagination == "metadata" and config.send_page_size else None,
        child_params_extra=child_params,
        parent_data_map=(
            _encoded_parent_field(config.encode_parent_field, config.fanout.resolve_field)
            if config.encode_parent_field
            else None
        ),
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
        parent_endpoint_extra={
            "paginator": _build_paginator(parent_config),
            "data_selector": parent_config.data_key,
            "data_selector_required": True,
        },
        child_endpoint_extra={
            "paginator": _build_paginator(config),
            "data_selector": config.data_key,
            "data_selector_required": True,
        },
    )
    if config.response_shape == "parent_stats":
        assert isinstance(resource, Resource)
        assert config.parent_stats_field is not None
        resource.add_map(_parent_stats_flattener(config.parent_stats_field))
    return resource


@dataclasses.dataclass(frozen=True)
class SendGridExportFiles:
    urls: list[str]
    contact_count: Optional[int]


class SendGridContactsExportClient:
    def __init__(self, api_key: str) -> None:
        # Export status bodies carry signed file URLs, so they stay out of sample capture.
        self.session = make_tracked_session(headers=_get_headers(api_key), redact_values=(api_key,), capture=False)

    def __enter__(self) -> "SendGridContactsExportClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.session.close()

    @vendor_retry()
    def create_export(self) -> str:
        url = f"{SENDGRID_BASE_URL}/marketing/contacts/exports"
        # Without `list_ids` or `segment_ids` the export holds every contact. SendGrid emails the account
        # when an export completes unless the request turns that off.
        body = {"file_type": "csv", "notifications": {"email": False}, "max_file_size": EXPORT_MAX_FILE_SIZE_MB}
        response = self.session.post(url, json=body, timeout=EXPORT_REQUEST_TIMEOUT_SECONDS, allow_redirects=False)
        raise_for_retryable_status(response, vendor="SendGrid", url=url)
        response.raise_for_status()
        payload = response.json()
        export_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(export_id, str) or not _EXPORT_ID_PATTERN.fullmatch(export_id):
            raise SendGridExportError("SendGrid returned no ID for the contacts export")
        return export_id

    def export_status(self, export_id: str) -> JobStatus[SendGridExportFiles]:
        url = f"{SENDGRID_BASE_URL}/marketing/contacts/exports/{quote(export_id, safe='')}"
        response = self.session.get(url, timeout=EXPORT_REQUEST_TIMEOUT_SECONDS, allow_redirects=False)
        if response.status_code == 404:
            return JobStatus(failed=True, message="not found")
        response.raise_for_status()
        job = response.json()
        status = str(job.get("status") or "") if isinstance(job, dict) else ""
        if status == "ready":
            expires_at = parse_datetime_value(job.get("expires_at"))
            if expires_at is not None and expires_at <= datetime.now(UTC):
                return JobStatus(failed=True, message="expired")
            return JobStatus(done=True, result=_export_files(job))
        if status == "failure":
            return JobStatus(failed=True, message=str(job.get("message") or status))
        return JobStatus(message=status or "pending")

    def wait_for_export(self, export_id: str, safe_point: Callable[[], None]) -> SendGridExportFiles:
        return poll_until_done(
            lambda: self.export_status(export_id),
            interval=CONTACTS_EXPORT_POLL_INTERVAL_SECONDS,
            budget_seconds=CONTACTS_EXPORT_POLL_BUDGET_SECONDS,
            safe_point=safe_point,
            failed_error=lambda status: SendGridExportUnusableError(
                f"SendGrid contacts export {export_id} cannot be read: {status.message}."
            ),
            timeout_error=lambda status: SendGridExportError(
                f"SendGrid contacts export {export_id} is still {status.message} after the polling budget"
            ),
        )


def _export_files(job: dict[str, Any]) -> SendGridExportFiles:
    count = job.get("contact_count")
    contact_count = count if isinstance(count, int) and not isinstance(count, bool) else None
    urls = job.get("urls") or []
    if not isinstance(urls, list) or not all(
        isinstance(url, str) and urlsplit(url).scheme.lower() == "https" for url in urls
    ):
        raise SendGridExportError("SendGrid returned a contacts export file URL that is not HTTPS")
    if not urls and contact_count != 0:
        raise SendGridExportUnusableError("SendGrid marked the contacts export ready without download URLs.")
    # A resumed sync counts rows across the files, so it must read them in the same order.
    return SendGridExportFiles(urls=sorted(urls, key=lambda url: urlsplit(url).path), contact_count=contact_count)


def _abort_download(download: Response, tripped: threading.Event) -> None:
    # The read timeout applies to each socket read, so a host that keeps sending a few bytes never
    # trips it. Shutting the socket down ends the read that is in progress.
    tripped.set()
    connection = getattr(download.raw, "_connection", None) or getattr(download.raw, "connection", None)
    sock = getattr(connection, "sock", None)
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(Exception):
        download.close()


def _download_export_file(url: str, file: IO[bytes], safe_point: Callable[[], None]) -> None:
    tripped = threading.Event()
    # The file sits on a pre-signed storage URL, so the download must not carry the API key, and its
    # URL stays out of the request logs in every serialized form.
    with make_tracked_session(redact_values=(url,), capture=False) as session, redact_request_urls():
        try:
            with session.get(url, stream=True, timeout=EXPORT_DOWNLOAD_TIMEOUT_SECONDS) as download:
                if download.status_code in _EXPIRED_FILE_STATUSES:
                    raise SendGridExportUnusableError(
                        f"The SendGrid contacts export file has expired (HTTP {download.status_code})."
                    )
                download.raise_for_status()
                watchdog = threading.Timer(EXPORT_DOWNLOAD_BUDGET_SECONDS, _abort_download, (download, tripped))
                watchdog.daemon = True
                watchdog.start()
                try:
                    for chunk in download.iter_content(chunk_size=EXPORT_DOWNLOAD_CHUNK_BYTES):
                        file.write(chunk)
                        safe_point()
                finally:
                    watchdog.cancel()
        except RequestException as error:
            if tripped.is_set():
                raise SendGridExportError("The SendGrid contacts export download took longer than 30 minutes") from None
            # The exception text holds the signed URL, so it must not reach logs or job errors.
            status = error.response.status_code if error.response is not None else None
            reason = f"HTTP {status}" if status is not None else type(error).__name__
            raise SendGridExportError(f"The SendGrid contacts export download failed ({reason})") from None
        if tripped.is_set():
            raise SendGridExportError("The SendGrid contacts export download took longer than 30 minutes")


def _column_names(header: list[str]) -> list[str]:
    columns: list[str] = []
    seen: dict[str, int] = {}
    for name in (normalize_column_name(cell) for cell in header):
        seen[name] = seen.get(name, 0) + 1
        columns.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    return columns


def _iter_export_file(url: str, header: list[str], safe_point: Callable[[], None]) -> Iterator[dict[str, Any]]:
    """Yield the contacts of one export file. `header` holds the header of the first file, because
    SendGrid does not say whether each file of a split export repeats it."""
    with tempfile.TemporaryFile() as file:
        _download_export_file(url, file, safe_point)
        file.seek(0)
        compressed = file.read(2) == _GZIP_MAGIC
        file.seek(0)
        binary = cast(IO[bytes], gzip.GzipFile(fileobj=file)) if compressed else file
        try:
            reader = csv.reader(io.TextIOWrapper(binary, encoding="utf-8-sig", newline=""), strict=True)
            first = [cell.strip() for cell in next(reader, [])]
            if not first:
                return
            if not header:
                header[:] = first
            columns = _column_names(header)
            if "contact_id" not in columns:
                raise SendGridExportError("The SendGrid contacts export has no CONTACT_ID column")
            for row in reader if first == header else itertools.chain([first], reader):
                if not row:
                    continue
                if len(row) != len(columns):
                    raise SendGridExportError(
                        f"A SendGrid contacts export row has {len(row)} values, but the header has {len(columns)}"
                    )
                yield _contact_row(dict(zip(columns, row)))
        except (csv.Error, EOFError, gzip.BadGzipFile, UnicodeDecodeError) as error:
            raise SendGridExportError(f"The SendGrid contacts export file cannot be read: {error}") from None


def _contact_row(row: dict[str, Any]) -> dict[str, Any]:
    if not row.get("contact_id"):
        raise SendGridExportError("The SendGrid contacts export has a row without a contact_id")
    return {key: None if value == "" else value for key, value in row.items()}


def _export_batches(
    client: SendGridContactsExportClient,
    manager: ResumableSourceManager[SendGridResumeConfig],
    export_id: Optional[str],
    rows_done: int,
) -> Iterator[tuple[SendGridResumeConfig, list[dict[str, Any]]]]:
    if export_id is None:
        export_id = client.create_export()
        rows_done = 0
        # Nothing is yielded yet, so the commit covers no unwritten rows, and a retry reuses the job.
        with manager.committing():
            manager.save_state(SendGridResumeConfig(export_id=export_id))
    elif not _EXPORT_ID_PATTERN.fullmatch(export_id):
        raise ValueError(f"SendGrid resume state contains an unexpected export ID: {export_id!r}")
    export = client.wait_for_export(export_id, manager.safe_point)

    index = 0
    header: list[str] = []
    batch: list[dict[str, Any]] = []
    for url in export.urls:
        for row in _iter_export_file(url, header, manager.safe_point):
            index += 1
            if index <= rows_done:
                continue
            batch.append(row)
            if len(batch) >= CONTACTS_EXPORT_BATCH_SIZE:
                yield SendGridResumeConfig(export_id=export_id, export_rows_done=index), batch
                batch = []
    if batch:
        yield SendGridResumeConfig(export_id=export_id, export_rows_done=index), batch
    if export.contact_count is not None and index != export.contact_count:
        raise SendGridExportUnusableError(
            f"The SendGrid contacts export holds {index} contacts, but SendGrid counts {export.contact_count}."
        )


def _contacts_export_rows(
    api_key: str, manager: ResumableSourceManager[SendGridResumeConfig]
) -> Iterator[list[dict[str, Any]]]:
    resume = manager.load_state() if manager.can_resume() else None
    export_id = resume.export_id if resume is not None else None
    rows_done = resume.export_rows_done if resume is not None and export_id is not None else 0

    with SendGridContactsExportClient(api_key) as client:
        try:
            # The last batch waits for the count check, so a short export never completes a sync.
            held: Optional[tuple[SendGridResumeConfig, list[dict[str, Any]]]] = None
            for item in _export_batches(client, manager, export_id, rows_done):
                if held is not None:
                    manager.save_state(held[0])
                    yield held[1]
                held = item
            if held is not None:
                manager.save_state(held[0])
                yield held[1]
        except SendGridExportUnusableError as error:
            # A resumed attempt appends to the table, so the rows of a new export would sit next to the
            # rows already loaded from this one. Dropping the saved state makes the next attempt replace
            # the table and start a new export.
            manager.clear_state()
            raise SendGridExportError(f"{error} The next attempt starts a new export.") from error


def _source_response(endpoint: str, config: SendGridEndpointConfig, resource: Any) -> SourceResponse:
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode=config.sort_mode,
    )


def sendgrid_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[SendGridResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: Optional[str] = None,
) -> SourceResponse:
    config = SENDGRID_ENDPOINTS[endpoint]

    if config.pagination == "export":
        return _source_response(endpoint, config, _contacts_export_rows(api_key, resumable_source_manager))

    if config.fanout is not None:
        return _source_response(
            endpoint,
            config,
            _fanout_resource(
                api_key,
                config,
                team_id,
                job_id,
                resumable_source_manager,
                should_use_incremental_field,
                db_incremental_field_last_value,
                incremental_field,
            ),
        )

    params = _build_params(config, should_use_incremental_field, db_incremental_field_last_value, incremental_field)

    resource_config: EndpointResource = {
        "name": endpoint,
        "endpoint": {
            "path": config.path,
            "params": params,
            # data_key wraps the array for metadata endpoints ("result"); None means the body
            # is the array itself (suppression/asm/stats). Fail loud on a shape change instead
            # of silently syncing 0 rows.
            "data_selector": config.data_key,
            "data_selector_required": True,
        },
    }

    if config.response_shape == "daily_stats":
        # stats rows are nested one level deeper than the bare array; flatten them into flat daily rows.
        resource_config["data_map"] = _flatten_daily_stats
    elif config.response_shape == "breakdown_stats":
        resource_config["data_map"] = _flatten_breakdown_stats

    # Activity pagination owns its own request params (`query` window + `limit`), including the
    # server-side incremental filter, so it is built with the cursor instead of via `params`.
    paginator: BasePaginator = (
        _build_activity_paginator(
            config, should_use_incremental_field, db_incremental_field_last_value, incremental_field
        )
        if config.pagination == "activity"
        else _build_paginator(config)
    )

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key, paginator),
        "resource_defaults": {},
        "resources": [resource_config],
    }

    initial_paginator_state = _initial_paginator_state(config, resumable_source_manager)

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields the
        # last page (merge dedupes) rather than skipping it.
        if not state:
            return
        if state.get("offset") is not None:
            resumable_source_manager.save_state(SendGridResumeConfig(offset=int(state["offset"])))
        elif state.get("activity_window_end") is not None:
            resumable_source_manager.save_state(
                SendGridResumeConfig(
                    activity_window_start=state.get("activity_window_start"),
                    activity_window_end=state["activity_window_end"],
                )
            )
        elif state.get("next_url"):
            resumable_source_manager.save_state(SendGridResumeConfig(next_url=state["next_url"]))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return _source_response(endpoint, config, resource)


def get_status_code(api_key: str, path: str, params: Optional[dict[str, Any]] = None) -> Optional[int]:
    """Probe an endpoint to classify the credentials. Returns the HTTP status, or None on a
    transport error."""
    query = urlencode(params if params is not None else {"limit": 1})
    separator = "&" if "?" in path else "?"
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{SENDGRID_BASE_URL}{path}{separator}{query}",
        headers=_get_headers(api_key),
    )
    return status


def _probe_params(config: SendGridEndpointConfig) -> dict[str, Any]:
    """Smallest valid request for a permission probe, using the endpoint's own pagination params so
    the probe is never rejected for a param that endpoint doesn't accept."""
    params: dict[str, Any] = dict(config.extra_params)
    if config.pagination == "offset":
        params["limit"] = 1
    elif config.pagination == "metadata" and config.send_page_size:
        params["page_size"] = 1
    elif config.pagination == "activity":
        # `query` is required on /messages, so probe a one-day window for one row. The 403 for a
        # missing add-on or scope fires regardless of the window.
        now = datetime.now(UTC)
        params["limit"] = 1
        params["query"] = _activity_query(_to_activity_timestamp(now - timedelta(days=1)), _to_activity_timestamp(now))
    if config.incremental_param and config.default_backfill_days is not None:
        # The start param is required, so a probe without it risks a 400 that hides a denial.
        params[config.incremental_param] = _format_cursor(datetime.now(UTC), config.incremental_param_format)
    return params


def get_endpoint_status_code(api_key: str, config: SendGridEndpointConfig) -> Optional[int]:
    if config.fanout is not None and config.probe_resolve_value is not None:
        path = config.path.replace(f"{{{config.fanout.resolve_param}}}", config.probe_resolve_value)
        return get_status_code(api_key, path, _probe_params(config))
    # Any other fan-out child path needs a parent id, and its parent reads with the same scope, so
    # the parent listing stands in for it.
    probe_config = config
    if config.fanout is not None:
        probe_config = SENDGRID_ENDPOINTS[config.fanout.parent_name]
    elif config.probe_endpoint is not None:
        probe_config = SENDGRID_ENDPOINTS[config.probe_endpoint]
    return get_status_code(api_key, probe_config.path, _probe_params(probe_config))


def permission_error_for(config: SendGridEndpointConfig) -> str:
    message = f"Your SendGrid API key is missing the `{config.required_scope}` scope."
    if config.permission_note:
        return f"{message} {config.permission_note}"
    return message


def get_endpoint_permissions(api_key: str, endpoints: list[str]) -> dict[str, str | None]:
    """Per-table scope probe for the schema picker: None when the key can read an endpoint, a short
    reason naming the missing scope when it can't.

    Only a definitive denial counts as unreachable. A throttle, 5xx, or transport error leaves the
    table selectable, since sending someone to change scopes that are already correct is worse than
    letting the sync report the real error.
    """
    results: dict[str, str | None] = {}
    for name in endpoints:
        config = SENDGRID_ENDPOINTS.get(name)
        if config is None:
            results[name] = None
            continue
        status = get_endpoint_status_code(api_key, config)
        if status == 401:
            results[name] = "Your SendGrid API key is invalid or expired."
        elif status == 403:
            results[name] = permission_error_for(config)
        else:
            results[name] = None
    return results
