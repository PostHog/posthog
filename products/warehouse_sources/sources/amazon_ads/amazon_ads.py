import io
import gzip
import json
import hashlib
import datetime as dt
import tempfile
from collections.abc import Callable, Iterator, Sequence
from itertools import batched
from typing import IO, Any, Optional, cast
from urllib.parse import parse_qsl, quote, urlparse, urlsplit

import requests
from structlog.types import FilteringBoundLogger
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.amazon_ads.settings import (
    AMAZON_ADS_ENDPOINTS,
    HISTORY_EVENT_TYPES,
    HISTORY_LOOKBACK_MS,
    HISTORY_RETENTION_DAYS,
    AmazonAdsEndpointConfig,
    AmazonAdsReportConfig,
)
from products.warehouse_sources.sources.sdk import (
    JobStatus,
    ResumableSourceManager,
    SourceResponse,
    SyncWindow,
    capture_exception,
    frozen,
    make_tracked_session,
    poll_until_done,
    request_deadline,
    stop_at_request_deadline,
)

AMAZON_ADS_HOSTS = {
    "na": "https://advertising-api.amazon.com",
    "eu": "https://advertising-api-eu.amazon.com",
    "fe": "https://advertising-api-fe.amazon.com",
}
# Login with Amazon token endpoint is global.
LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
REQUEST_TIMEOUT_SECONDS = 120
MAX_RETRY_ATTEMPTS = 5

# The vendor's own examples send this on both the create and the status call, and no Accept.
REPORT_MEDIA_TYPE = "application/vnd.createasyncreportrequest.v3+json"
REPORT_POLL_INTERVAL_SECONDS = 30
REPORT_POLL_BUDGET_SECONDS = 20 * 60
REPORT_DOWNLOAD_TIMEOUT_SECONDS = 300
REPORT_READ_CHUNK_BYTES = 1024 * 1024
REPORT_ROWS_PER_BATCH = 2000
# The generated file sits on presigned Amazon storage rather than the API host. Pinning the host
# keeps a tampered `url` from pointing the download somewhere else.
REPORT_URL_HOST_SUFFIXES = (".amazonaws.com", ".amazon.com")

INVALID_REGION_MESSAGE = (
    "Your Amazon Ads region isn't supported. Pick North America, Europe or Far East, then reconnect."
)
LWA_REJECTED_MESSAGE = (
    "Login with Amazon rejected your client ID, client secret or refresh token. "
    "Check that all three come from the same LWA app, then reconnect."
)
PROFILES_DENIED_MESSAGE = (
    "Your credentials can't read Amazon Ads profiles. "
    "Check that your LWA app has Advertising API access and the region matches your account, then reconnect."
)
UNAVAILABLE_MESSAGE = "PostHog couldn't check your Amazon Ads credentials. Try again in a few minutes."


class AmazonAdsRetryableError(Exception):
    pass


class AmazonAdsReportError(Exception):
    """Amazon finished generating a report and marked it failed."""


class AmazonAdsFanOutDeniedError(Exception):
    """Every parent of a fan-out table refused its child call, so the credentials lack the access."""


@frozen
class AmazonAdsResumeConfig:
    """Where a retried activity picks up.

    For a report, the report Amazon is generating right now, so a retry re-polls it. Asking twice
    for a report with identical parameters is answered with a 425 until the first one finishes, so
    a retry that starts over would wait out the report it abandoned.

    For change history, the profile, the query window (`window_start` holds `fromDate`) and the
    next page token.
    """

    profile_id: str
    window_start: str
    report_id: str = ""
    history_to_ms: Optional[int] = None
    next_token: Optional[str] = None


def _get_session(
    client_secret: str,
    refresh_token: str,
    client_id: str,
    capture: bool = True,
    extra_redact: tuple[str, ...] = (),
) -> requests.Session:
    return make_tracked_session(
        headers={"Amazon-Advertising-API-ClientId": client_id},
        redact_values=(client_secret, refresh_token, *extra_redact),
        capture=capture,
    )


def presigned_secret_values(url: str) -> tuple[str, ...]:
    """The signing material AWS puts in a presigned URL.

    Anyone holding it can download the report until it expires, and the shared scrubber
    masks query values by name, which does not cover `X-Amz-Signature` and its siblings.
    """
    return tuple(
        value for name, value in parse_qsl(urlsplit(url).query) if name.lower().startswith("x-amz-") and len(value) >= 8
    )


def _base_url(region: str) -> str:
    host = AMAZON_ADS_HOSTS.get(region)
    if host is None:
        raise ValueError(f"Invalid Amazon Ads region: {region}")
    return host


def _mint_token(session: requests.Session, client_id: str, client_secret: str, refresh_token: str) -> str:
    """Exchange the LWA refresh token for a ~1h access token."""
    response = session.post(
        LWA_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def validate_credentials(
    region: str, client_id: str, client_secret: str, refresh_token: str
) -> tuple[bool, str | None]:
    """Confirm the LWA credentials are valid by minting a token and listing profiles."""
    try:
        base_url = _base_url(region)
    except ValueError:
        return False, INVALID_REGION_MESSAGE

    session = _get_session(client_secret, refresh_token, client_id)
    try:
        token = _mint_token(session, client_id, client_secret, refresh_token)
        response = session.get(
            f"{base_url}/v2/profiles",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
    except requests.HTTPError as e:
        # Only the token exchange raises an HTTPError here; a 4xx means LWA refused the credentials.
        if e.response is not None and 400 <= e.response.status_code < 500:
            return False, LWA_REJECTED_MESSAGE
        return False, UNAVAILABLE_MESSAGE
    except requests.RequestException:
        return False, UNAVAILABLE_MESSAGE
    except Exception as e:
        capture_exception(e)
        return False, UNAVAILABLE_MESSAGE

    if response.status_code == 200:
        return True, None
    if response.status_code in (401, 403):
        return False, PROFILES_DENIED_MESSAGE
    return False, UNAVAILABLE_MESSAGE


def as_report_date(value: Any) -> Optional[dt.date]:
    """Read the stored `date` cursor, which arrives as a date, a datetime, or a YYYY-MM-DD string."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value:
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def report_windows(start: dt.date, end: dt.date, max_window_days: int) -> Iterator[SyncWindow[dt.date]]:
    while start <= end:
        window_end = min(start + dt.timedelta(days=max_window_days - 1), end)
        yield SyncWindow(start=start, end=window_end)
        start = window_end + dt.timedelta(days=1)


def report_request_body(report: AmazonAdsReportConfig, start: dt.date, end: dt.date) -> dict[str, Any]:
    return {
        "name": f"PostHog {report.report_type_id} {start.isoformat()} to {end.isoformat()}",
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "configuration": {
            "adProduct": report.ad_product,
            "groupBy": list(report.group_by),
            "columns": list(report.columns),
            "reportTypeId": report.report_type_id,
            "timeUnit": report.time_unit,
            "format": "GZIP_JSON",
        },
    }


def iter_json_array(stream: IO[bytes], chunk_size: int = REPORT_READ_CHUNK_BYTES) -> Iterator[Any]:
    """Yield the elements of a top-level JSON array, holding one chunk and one element at a time.

    A report can hold millions of rows, so the file is never parsed as one document.
    """
    decoder = json.JSONDecoder()
    text = io.TextIOWrapper(stream, encoding="utf-8")
    buffer = ""
    position = 0
    opened = False
    eof = False
    while True:
        while position < len(buffer) and buffer[position] in " \t\r\n,":
            position += 1
        if position < len(buffer):
            if not opened:
                if buffer[position] != "[":
                    return
                opened = True
                position += 1
                continue
            if buffer[position] == "]":
                return
            try:
                value, end = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                if eof:
                    raise
            else:
                # A value that ends at the buffer edge can be a number cut short by the chunk.
                if end < len(buffer) or eof:
                    yield value
                    position = end
                    continue
        elif eof:
            if opened:
                raise ValueError("Amazon Ads report file ended before its JSON array closed")
            return
        chunk = text.read(chunk_size)
        eof = not chunk
        buffer = buffer[position:] + chunk
        position = 0


def download_report_rows(url: str, client_id: str, client_secret: str, refresh_token: str) -> Iterator[dict[str, Any]]:
    host = (urlparse(url).hostname or "").lower()
    if not host.endswith(REPORT_URL_HOST_SUFFIXES):
        raise ValueError(f"Amazon Ads report download URL points outside Amazon: host={host}")

    session = _get_session(
        client_secret, refresh_token, client_id, capture=False, extra_redact=presigned_secret_values(url)
    )
    # The file goes to disk before parsing, so the download connection is not held open while the
    # pipeline writes each batch.
    with tempfile.TemporaryFile() as spool:
        with session.get(url, timeout=REPORT_DOWNLOAD_TIMEOUT_SECONDS, stream=True) as response:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=REPORT_READ_CHUNK_BYTES):
                spool.write(chunk)
        spool.seek(0)
        with gzip.GzipFile(fileobj=spool) as unzipped:
            for row in iter_json_array(cast(IO[bytes], unzipped)):
                if isinstance(row, dict):
                    yield row


class AmazonAdsClient:
    """Authenticated Amazon Ads calls for one endpoint: headers, retry rules, token renewal, report polling."""

    def __init__(
        self,
        region: str,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        config: AmazonAdsEndpointConfig,
        logger: FilteringBoundLogger,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.config = config
        self.logger = logger
        self.base_url = _base_url(region)
        self.session = _get_session(client_secret, refresh_token, client_id)
        # A report status body carries the presigned download URL, so those calls stay out of
        # sample capture.
        self.report_session = _get_session(client_secret, refresh_token, client_id, capture=False)
        self.token = _mint_token(self.session, client_id, client_secret, refresh_token)
        # Built per client rather than as a decorator, so a test can swap the wait policy out.
        self._retrying = Retrying(
            retry=retry_if_exception_type((AmazonAdsRetryableError, requests.ReadTimeout, requests.ConnectionError)),
            stop=stop_after_attempt(MAX_RETRY_ATTEMPTS) | stop_at_request_deadline(),
            wait=wait_exponential_jitter(initial=2, max=120),
            reraise=True,
        )

    def _headers(
        self, method: str, path: str, profile_id: Optional[str], extra_headers: Optional[dict[str, str]]
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Authorization": f"Bearer {self.token}"}
        if profile_id is not None:
            headers["Amazon-Advertising-API-Scope"] = profile_id
        # The media type belongs to the table's own endpoint. Profile discovery serves plain JSON only.
        if self.config.media_type is not None and path == self.config.path:
            if method == "POST":
                headers["Content-Type"] = self.config.media_type
            headers["Accept"] = self.config.media_type
        if self.config.ads_api:
            # The unified Ads API reads the client id from its own header rather than the
            # `Amazon-Advertising-API-ClientId` one the session already sends.
            headers["Amazon-Ads-ClientId"] = self.client_id
        if extra_headers is not None:
            headers.update(extra_headers)
        return headers

    def _send(
        self,
        method: str,
        path: str,
        profile_id: Optional[str],
        body: Optional[dict[str, Any]],
        extra_headers: Optional[dict[str, str]],
        http: Optional[requests.Session],
        params: Optional[dict[str, Any]],
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        client = http if http is not None else self.session

        def _do() -> requests.Response:
            headers = self._headers(method, path, profile_id, extra_headers)
            if method == "POST":
                return client.post(url, json=body or {}, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            return client.get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)

        response = _do()
        # Access tokens last ~1h; re-mint once if the sync outlives one.
        if response.status_code == 401:
            self.token = _mint_token(self.session, self.client_id, self.client_secret, self.refresh_token)
            response = _do()

        # 425 says an identical report is still generating, so the wait is worth repeating.
        if response.status_code in (425, 429) or response.status_code >= 500:
            raise AmazonAdsRetryableError(f"Amazon Ads API error (retryable): status={response.status_code}, url={url}")

        if not response.ok:
            # A fan-out child call can skip its parent on these statuses, and logs the refusal itself.
            if path != self.config.path or response.status_code not in self.config.fan_out_skip_http_statuses:
                self.logger.error(
                    f"Amazon Ads API error: status={response.status_code}, body={response.text}, url={url}"
                )
            response.raise_for_status()

        return response

    def request(
        self,
        method: str,
        path: str,
        profile_id: Optional[str] = None,
        body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        http: Optional[requests.Session] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> requests.Response:
        with request_deadline():
            return self._retrying(self._send, method, path, profile_id, body, extra_headers, http, params)

    def list_profiles(self, params: Optional[dict[str, str]] = None) -> list[dict[str, Any]]:
        body = self.request("GET", "/v2/profiles", params=params).json()
        return body if isinstance(body, list) else []

    def create_report(self, report: AmazonAdsReportConfig, profile_id: str, window: SyncWindow[dt.date]) -> str:
        created = self.request(
            "POST",
            self.config.path,
            profile_id=profile_id,
            body=report_request_body(report, window.start, window.end),
            extra_headers={"Content-Type": REPORT_MEDIA_TYPE},
        ).json()
        return created["reportId"]

    def download_report(self, url: str) -> Iterator[dict[str, Any]]:
        return download_report_rows(url, self.client_id, self.client_secret, self.refresh_token)

    def await_report_url(
        self,
        report: AmazonAdsReportConfig,
        profile_id: str,
        report_id: str,
        safe_point: Optional[Callable[[], None]] = None,
    ) -> Optional[str]:
        def check() -> JobStatus[Optional[str]]:
            body = self.request(
                "GET",
                f"{self.config.path}/{report_id}",
                profile_id=profile_id,
                extra_headers={"Content-Type": REPORT_MEDIA_TYPE},
                http=self.report_session,
            ).json()
            status = body.get("status")
            if status == "COMPLETED":
                return JobStatus(done=True, result=body.get("url"))
            if status == "FAILED":
                return JobStatus(failed=True, message=str(body.get("failureReason")))
            return JobStatus(message=str(status))

        return poll_until_done(
            check,
            interval=REPORT_POLL_INTERVAL_SECONDS,
            budget_seconds=REPORT_POLL_BUDGET_SECONDS,
            safe_point=safe_point,
            failed_error=lambda status: AmazonAdsReportError(
                f"Amazon Ads could not generate the {report.report_type_id} report: {status.message}"
            ),
            timeout_error=lambda status: AmazonAdsRetryableError(
                f"Amazon Ads {report.report_type_id} report {report_id} still {status.message} after the polling budget"
            ),
        )


def _report_start_date(
    report: AmazonAdsReportConfig,
    today: dt.date,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> dt.date:
    earliest = today - dt.timedelta(days=report.retention_days - 1)
    if not should_use_incremental_field:
        return earliest
    cursor = as_report_date(db_incremental_field_last_value)
    return max(cursor, earliest) if cursor is not None else earliest


def _report_row_id(row: dict[str, Any], key_columns: tuple[str, ...]) -> str:
    return hashlib.sha256(json.dumps([row.get(column) for column in key_columns], default=str).encode()).hexdigest()


def _batched_report_rows(
    rows: Iterator[dict[str, Any]], profile_id: str, report: AmazonAdsReportConfig
) -> Iterator[list[dict[str, Any]]]:
    for chunk in batched(rows, REPORT_ROWS_PER_BATCH, strict=False):
        if report.key_columns:
            yield [
                {**row, "_profile_id": profile_id, "_row_id": _report_row_id(row, report.key_columns)} for row in chunk
            ]
        else:
            yield [{**row, "_profile_id": profile_id} for row in chunk]


def _report_rows(
    client: AmazonAdsClient,
    report: AmazonAdsReportConfig,
    profile_ids: list[str],
    resumable_source_manager: Optional[ResumableSourceManager[AmazonAdsResumeConfig]],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> Iterator[list[dict[str, Any]]]:
    today = dt.datetime.now(dt.UTC).date()
    start = _report_start_date(report, today, should_use_incremental_field, db_incremental_field_last_value)

    pending = (
        resumable_source_manager.load_state()
        if resumable_source_manager is not None and resumable_source_manager.can_resume()
        else None
    )

    for window in report_windows(start, today, report.max_window_days):
        for profile_id in profile_ids:
            if (
                pending is not None
                and pending.profile_id == profile_id
                and pending.window_start == window.start.isoformat()
            ):
                report_id = pending.report_id
                pending = None
            else:
                report_id = client.create_report(report, profile_id, window)

            if resumable_source_manager is not None:
                # Persist before the first poll — a retry that created a second report would
                # be answered with a 425 until this one finished anyway.
                with resumable_source_manager.committing():
                    resumable_source_manager.save_state(
                        AmazonAdsResumeConfig(
                            profile_id=profile_id,
                            window_start=window.start.isoformat(),
                            report_id=report_id,
                        )
                    )

            # The report id is committed and earlier windows are yielded, so a shutdown can hand the run over here.
            url = client.await_report_url(
                report,
                profile_id,
                report_id,
                safe_point=resumable_source_manager.safe_point if resumable_source_manager is not None else None,
            )
            if not url:
                continue

            rows = client.download_report(url)
            yield from _batched_report_rows(rows, profile_id, report)

    if resumable_source_manager is not None:
        resumable_source_manager.clear_state()


def _list_page(
    client: AmazonAdsClient,
    profile_id: Optional[str],
    query: dict[str, Any],
    next_token: Optional[str],
    config: Optional[AmazonAdsEndpointConfig] = None,
    path: Optional[str] = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    config = config or client.config
    path = path or config.path
    query = dict(query)
    if next_token:
        query[config.next_token_key] = next_token
        if not config.page_size_with_token:
            query.pop(config.page_size_key, None)
    headers = dict(extra_headers or {})
    # The client sends only its own table's media type, so a fan-out parent brings its own.
    if config is not client.config and config.media_type is not None:
        headers["Accept"] = config.media_type
        if config.method == "POST":
            headers["Content-Type"] = config.media_type
    if config.method == "GET":
        response = client.request("GET", path, profile_id=profile_id, params=query, extra_headers=headers or None)
    else:
        response = client.request("POST", path, profile_id=profile_id, body=query, extra_headers=headers or None)

    data = response.json()
    if not isinstance(data, dict):
        return {}
    # The billing guide shows the invoice list wrapped in a `payload` object, the spec shows it bare.
    payload = data.get("payload")
    return payload if isinstance(payload, dict) else data


def _page_items(data: dict[str, Any], config: AmazonAdsEndpointConfig) -> list[dict[str, Any]]:
    rows = data.get(config.data_key) if config.data_key is not None else None
    return [row for row in (rows or []) if isinstance(row, dict)]


def _paged_rows(
    client: AmazonAdsClient,
    profile_id: Optional[str],
    query: dict[str, Any],
    config: Optional[AmazonAdsEndpointConfig] = None,
    path: Optional[str] = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> Iterator[list[dict[str, Any]]]:
    config = config or client.config
    next_token_key = config.next_token_response_key or config.next_token_key
    next_token: Optional[str] = None
    while True:
        data = _list_page(client, profile_id, query, next_token, config, path, extra_headers)
        items = _page_items(data, config)
        if profile_id is not None:
            items = [{**item, "_profile_id": profile_id} for item in items]

        if items:
            yield items

        next_token = data.get(next_token_key)
        if not next_token or not items:
            break


def _list_query(config: AmazonAdsEndpointConfig) -> dict[str, Any]:
    query: dict[str, Any] = dict(config.filters or {})
    if config.page_size is not None:
        query[config.page_size_key] = config.page_size
    return query


def _entity_rows(client: AmazonAdsClient, profile_ids: list[str]) -> Iterator[list[dict[str, Any]]]:
    """Entity list endpoints, fanned out per profile."""
    for profile_id in profile_ids:
        yield from _paged_rows(client, profile_id, _list_query(client.config))


def _fan_out_rows(
    client: AmazonAdsClient,
    parent: AmazonAdsEndpointConfig,
    parent_key: str,
    profile_ids: Sequence[Optional[str]],
    resumable_source_manager: Optional[ResumableSourceManager[AmazonAdsResumeConfig]],
) -> Iterator[list[dict[str, Any]]]:
    """A child endpoint read once per parent row, in each profile (or once, for an unscoped parent)."""
    config = client.config
    read = 0
    denial: Optional[requests.HTTPError] = None
    denied = 0
    for profile_id in profile_ids:
        for parent_page in _paged_rows(client, profile_id, _list_query(parent), parent):
            for parent_row in parent_page:
                parent_id = parent_row.get(parent_key)
                found = False
                if parent_id is not None and parent_row.get("status") not in config.fan_out_skip_statuses:
                    path = config.path.format(parent_id=quote(str(parent_id), safe=""))
                    headers = {config.fan_out_parent_header: str(parent_id)} if config.fan_out_parent_header else None
                    read += 1
                    try:
                        for page in _paged_rows(client, profile_id, _list_query(config), config, path, headers):
                            found = True
                            yield [{**row, parent_key: parent_id} for row in page]
                    except requests.HTTPError as e:
                        status = e.response.status_code if e.response is not None else None
                        if status not in config.fan_out_skip_http_statuses:
                            raise
                        body = e.response.text if e.response is not None else ""
                        client.logger.warning(
                            f"Amazon Ads refused {config.name} for {parent_key}={parent_id}: status={status}, body={body}"
                        )
                        # A denial after some pages would leave this parent's rows cut short.
                        if found:
                            raise
                        denial, denied = e, denied + 1
                # Nothing is staged for this full refresh table, so a hand-off here only restarts it.
                if not found and resumable_source_manager is not None:
                    resumable_source_manager.safe_point()
    if denial is not None and denied == read:
        status = denial.response.status_code if denial.response is not None else None
        raise AmazonAdsFanOutDeniedError(
            f"Amazon Ads refused {config.name} for every {parent_key}: status={status}"
        ) from denial


def _history_event_id(event: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True, default=str).encode()).hexdigest()


def _history_query(config: AmazonAdsEndpointConfig, from_ms: int, to_ms: int) -> dict[str, Any]:
    return {
        **_list_query(config),
        # `useProfileIdAdvertiser` asks for every event of the advertiser behind the scoped profile,
        # rather than the events of named campaigns or ad groups.
        "eventTypes": {
            event_type: {"parents": [{"useProfileIdAdvertiser": True}]} for event_type in HISTORY_EVENT_TYPES
        },
        "fromDate": from_ms,
        "toDate": to_ms,
        "sort": {"key": "DATE", "direction": "ASC"},
    }


def _history_from_ms(
    now: dt.datetime, should_use_incremental_field: bool, db_incremental_field_last_value: Optional[Any]
) -> int:
    earliest = int((now - dt.timedelta(days=HISTORY_RETENTION_DAYS)).timestamp() * 1000)
    if not should_use_incremental_field or db_incremental_field_last_value is None:
        return earliest
    try:
        cursor = int(db_incremental_field_last_value)
    except (TypeError, ValueError):
        return earliest
    return max(cursor - HISTORY_LOOKBACK_MS, earliest)


def _history_rows(
    client: AmazonAdsClient,
    profile_ids: list[str],
    resumable_source_manager: Optional[ResumableSourceManager[AmazonAdsResumeConfig]],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> Iterator[list[dict[str, Any]]]:
    config = client.config
    pending = (
        resumable_source_manager.load_state()
        if resumable_source_manager is not None and resumable_source_manager.can_resume()
        else None
    )
    next_token: Optional[str] = None
    if pending is not None and pending.history_to_ms is not None and pending.profile_id in profile_ids:
        from_ms, to_ms = int(pending.window_start), pending.history_to_ms
        profile_ids = profile_ids[profile_ids.index(pending.profile_id) :]
        next_token = pending.next_token
    else:
        now = dt.datetime.now(dt.UTC)
        from_ms = _history_from_ms(now, should_use_incremental_field, db_incremental_field_last_value)
        to_ms = int(now.timestamp() * 1000)

    query = _history_query(config, from_ms, to_ms)
    for index, profile_id in enumerate(profile_ids):
        while True:
            data = _list_page(client, profile_id, query, next_token)
            events = _page_items(data, config)
            next_token = data.get(config.next_token_key) if events else None

            if resumable_source_manager is not None:
                if next_token:
                    resume_at: Optional[tuple[str, Optional[str]]] = (profile_id, next_token)
                elif index + 1 < len(profile_ids):
                    resume_at = (profile_ids[index + 1], None)
                else:
                    resume_at = None
                if resume_at is not None:
                    resumable_source_manager.save_state(
                        AmazonAdsResumeConfig(
                            profile_id=resume_at[0],
                            window_start=str(from_ms),
                            history_to_ms=to_ms,
                            next_token=resume_at[1],
                        )
                    )

            if events:
                yield [{**event, "_profile_id": profile_id, "_event_id": _history_event_id(event)} for event in events]
            elif resumable_source_manager is not None:
                resumable_source_manager.safe_point()

            if not next_token:
                break

    if resumable_source_manager is not None:
        resumable_source_manager.clear_state()


def get_rows(
    region: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: Optional[ResumableSourceManager[AmazonAdsResumeConfig]] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> Iterator[list[dict[str, Any]]]:
    config = AMAZON_ADS_ENDPOINTS[endpoint]
    client = AmazonAdsClient(region, client_id, client_secret, refresh_token, config, logger)

    if endpoint == "profiles":
        profiles = client.list_profiles()
        if profiles:
            yield profiles
        return

    if not config.profile_scoped:
        if config.fan_out_parent is not None and config.fan_out_parent_key is not None:
            yield from _fan_out_rows(
                client,
                AMAZON_ADS_ENDPOINTS[config.fan_out_parent],
                config.fan_out_parent_key,
                [None],
                resumable_source_manager,
            )
        else:
            yield from _paged_rows(client, None, _list_query(config))
        return

    profile_ids = [str(profile["profileId"]) for profile in client.list_profiles(config.profile_discovery_params)]

    if config.history:
        yield from _history_rows(
            client,
            profile_ids,
            resumable_source_manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        )
        return

    if config.fan_out_parent is not None and config.fan_out_parent_key is not None:
        yield from _fan_out_rows(
            client,
            AMAZON_ADS_ENDPOINTS[config.fan_out_parent],
            config.fan_out_parent_key,
            profile_ids,
            resumable_source_manager,
        )
        return

    if config.report is not None:
        yield from _report_rows(
            client,
            config.report,
            profile_ids,
            resumable_source_manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        )
        return

    yield from _entity_rows(client, profile_ids)


def amazon_ads_source(
    region: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: Optional[ResumableSourceManager[AmazonAdsResumeConfig]] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = AMAZON_ADS_ENDPOINTS[endpoint]
    is_report = config.report is not None

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            region=region,
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=list(config.primary_keys),
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if is_report else None,
        partition_format="day" if is_report else None,
        partition_keys=["date"] if is_report else None,
    )
