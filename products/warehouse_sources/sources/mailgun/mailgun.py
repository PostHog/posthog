import re
import time
import dataclasses
from collections import Counter
from collections.abc import AsyncIterable, Callable, Iterable, Iterator
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

import orjson
import pyarrow as pa
import requests
import structlog
from asgiref.sync import async_to_sync
from structlog.types import FilteringBoundLogger
from tenacity import RetryCallState, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.mailgun.settings import (
    BOUNCE_CLASSIFICATION_DIMENSIONS,
    BOUNCE_CLASSIFICATION_ENDPOINT,
    BOUNCE_CLASSIFICATION_METRICS,
    BOUNCE_CLASSIFICATION_PATH,
    BOUNCE_CLASSIFICATION_PRIMARY_KEYS,
    LOGS_ENDPOINT,
    LOGS_PATH,
    MAILGUN_ENDPOINTS,
    MAILGUN_METRICS_ENDPOINTS,
    TEMPLATE_VERSIONS_ENDPOINT,
    TEMPLATE_VERSIONS_PATH,
    TEMPLATE_VERSIONS_PRIMARY_KEYS,
    WEBHOOK_EVENTS_ENDPOINT,
    WEBHOOK_TYPES,
    MailgunEndpointConfig,
    MailgunMetricsEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ExternalWebhookInfo,
    ResumableSourceManager,
    SourceResponse,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSourceManager,
    WebhookSyncResult,
    make_tracked_session,
    retry_with_deadline,
    to_epoch,
)
from products.warehouse_sources.sources.sdk.internals import table_from_py_list

REGION_BASE_URLS = {
    "us": "https://api.mailgun.net",
    "eu": "https://api.eu.mailgun.net",
}
REQUEST_TIMEOUT_SECONDS = 60
WEBHOOK_REQUEST_TIMEOUT_SECONDS = 30
# Mailgun rejects a fourth URL on a webhook type, so a domain already fanned out to three
# other consumers has to have one removed by hand before PostHog can be added.
MAX_WEBHOOK_URLS_PER_TYPE = 3
# Registration is one listing plus up to len(WEBHOOK_TYPES) writes per domain, so a very large
# account is bounded rather than left to issue thousands of calls inside one request.
MAX_WEBHOOK_DOMAINS = 100
# Webhook management runs outside a sync, so there is no per-job logger to thread through.
_WEBHOOK_LOGGER: FilteringBoundLogger = structlog.get_logger(__name__)
MAX_RETRIES = 5
MAX_RETRY_AFTER_SECONDS = 120
# Mailgun events are eventually consistent — the docs recommend treating the trailing
# ~30 minutes as incomplete. Bounding `end` keeps the incremental watermark behind the
# consistency horizon so late-arriving events aren't skipped on the next sync.
EVENTS_CONSISTENCY_LAG_SECONDS = 30 * 60
# Mailgun keeps events for its plan's retention, at most 30 days on standard plans. A sync with no
# watermark starts there, because the Events API needs an explicit `begin` for an ascending range.
EVENTS_LOOKBACK_DAYS = 30
# Backstop for a `paging.next` chain that never terminates and never repeats a URL, which the
# seen-URL guard below can't catch. Sized far above any real page count (the largest paging
# endpoint fetches 1000 rows a page) so it only trips on a runaway.
MAX_PAGES_PER_CHAIN = 100_000
# The Metrics API caps `limit` at 1000 for any dimension other than `time`.
METRICS_PAGE_SIZE = 1000
# Mailgun keeps daily metrics for one year.
METRICS_LOOKBACK_DAYS = 365
# A day's counts keep moving until Mailgun's event store settles, so incremental syncs re-read
# the days just before the watermark and merge over them.
METRICS_REFRESH_DAYS = 2
# Backstop for a Metrics API that ignores `skip` and keeps serving full pages for one day. Sized
# far above the distinct values any breakdown dimension reaches in a day.
MAX_METRICS_ROWS_PER_DAY = 1_000_000
# The bounce classification API caps `limit` at 50.
BOUNCE_CLASSIFICATION_PAGE_SIZE = 50
# A sync with no watermark reads the 30 days the event store keeps on standard plans. A plan with
# shorter retention rejects the earlier days, and the walk skips ahead to the first day it keeps.
BOUNCE_CLASSIFICATION_LOOKBACK_DAYS = 30
# Template version listings cap `limit` at 100.
TEMPLATE_VERSIONS_PAGE_SIZE = 100
# The Logs API caps `limit` at 100.
LOGS_PAGE_SIZE = 100
# Mailgun keeps logs for its plan's event retention, at most 30 days on standard plans, so a
# full refresh asks for the longest window any account can still hold.
LOGS_LOOKBACK_DAYS = 30
# Plans with shorter retention reject a window starting before it with a 400 naming the earliest
# time the account still holds, so the window is narrowed to that time instead of failing the sync.
# The time uses Go's default format, which adds fractional seconds only when they are non-zero.
LOGS_RETENTION_ERROR_PATTERN = re.compile(
    r"before log retention time (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(\.\d+)? ([+-]\d{4})"
)
# The daily analytics APIs (bounce classification, for one) reject a day before the plan's log
# retention with a 400 that names the retention as a Go duration, such as "24h0m0s". The walk then
# skips ahead to the first day inside retention instead of failing the sync.
DAILY_RETENTION_ERROR_PATTERN = re.compile(
    r"is out of permitted log retention\((?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?\)"
)


class MailgunRetryableError(Exception):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclasses.dataclass(frozen=False)
class MailgunResumeConfig:
    # URL of the next page to fetch for the in-flight chain (None = start the next parent).
    next_url: Optional[str] = None
    # Domain (or mailing list address, for list-scoped endpoints) the in-flight chain belongs to,
    # injected into each row of the resumed pages.
    current_domain: Optional[str] = None
    # Domains (or mailing list addresses) not yet started, in fan-out order.
    pending_domains: list[str] = dataclasses.field(default_factory=list)
    # Metrics tables: ISO date of the next daily window to query, and the offset within it.
    metrics_day: Optional[str] = None
    metrics_skip: int = 0
    # Logs table: the ISO window the run reads and the token of its next page. The window is
    # fixed per run because a page token only belongs to the query that issued it. An exhausted
    # window is saved with start equal to end.
    logs_start: Optional[str] = None
    logs_end: Optional[str] = None
    logs_token: Optional[str] = None
    # Template versions: the template whose versions the in-flight chain reads, and the templates of
    # `current_domain` not yet started.
    current_template: Optional[str] = None
    pending_templates: list[str] = dataclasses.field(default_factory=list)


def base_url_for_region(region: str) -> str:
    return REGION_BASE_URLS.get(region.lower(), REGION_BASE_URLS["us"])


def _to_epoch(value: Any) -> Optional[int]:
    """Coerce an incremental cursor value to UNIX epoch seconds for the `begin` filter."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, datetime | date):
        return to_epoch(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _epoch_to_datetime(value: Any) -> Any:
    """Convert Mailgun's float-epoch event timestamps into timezone-aware datetimes.

    Raw floats can't be used for datetime partitioning or DateTime incremental cursors,
    so the column is normalized; unparseable values pass through unchanged."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=UTC)
    return value


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(float(value), 0)
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        return max((retry_at - datetime.now(UTC)).total_seconds(), 0)
    except (TypeError, ValueError):
        return None


_exponential_wait = wait_exponential_jitter(initial=1, max=60)


def _retry_wait(retry_state: RetryCallState) -> float:
    exception = retry_state.outcome.exception() if retry_state.outcome else None
    if isinstance(exception, MailgunRetryableError) and exception.retry_after is not None:
        return min(exception.retry_after, MAX_RETRY_AFTER_SECONDS)
    return _exponential_wait(retry_state)


def _build_url(base_url: str, path: str, params: dict[str, Any]) -> str:
    clean_params = {key: value for key, value in params.items() if value is not None}
    if not clean_params:
        return f"{base_url}{path}"
    return f"{base_url}{path}?{urlencode(clean_params)}"


def _endpoint_path(config: MailgunEndpointConfig, parent: Optional[str]) -> str:
    if not config.domain_scoped and not config.list_scoped:
        return config.path
    if parent is None:
        raise ValueError(f"Mailgun endpoint {config.name} requires a {'domain' if config.domain_scoped else 'list'}")
    if config.list_scoped:
        return config.path.format(list_address=quote(parent, safe=""))
    return config.path.format(domain=quote(parent, safe=""))


def _initial_url(
    base_url: str,
    config: MailgunEndpointConfig,
    domain: Optional[str],
    begin: Optional[int] = None,
) -> Optional[str]:
    if config.pagination == "single":
        return _build_url(base_url, _endpoint_path(config, domain), {})

    params: dict[str, Any] = {"limit": config.page_size}

    if config.pagination == "skip":
        params["skip"] = 0

    if config.name == "events":
        # Ascending creation order keeps fetched pages stable and lets the incremental
        # watermark advance monotonically.
        params["ascending"] = "yes"
        now = int(time.time())
        end = now - EVENTS_CONSISTENCY_LAG_SECONDS
        if begin is None:
            begin = now - EVENTS_LOOKBACK_DAYS * 24 * 60 * 60
        elif begin >= end:
            # Watermark is already inside the consistency lag window; nothing safe to fetch.
            return None
        params["begin"] = begin
        params["end"] = end

    return _build_url(base_url, _endpoint_path(config, domain), params)


def _increment_skip(current_url: str, page_size: int) -> str:
    scheme, netloc, path, query, fragment = urlsplit(current_url)
    params = {key: values[-1] for key, values in parse_qs(query).items()}
    try:
        skip = int(params.get("skip", "0"))
    except ValueError:
        skip = 0
    params["skip"] = str(skip + page_size)
    return urlunsplit((scheme, netloc, path, urlencode(params), fragment))


def _next_page_url(
    config: MailgunEndpointConfig, current_url: str, data: dict[str, Any], items_count: int
) -> Optional[str]:
    if config.pagination == "single":
        return None

    if config.pagination == "skip":
        if items_count < config.page_size:
            return None
        return _increment_skip(current_url, config.page_size)

    # Paging-style endpoints terminate with an empty `items` page; the `next` URL of that
    # empty page would just return another empty page (or, for events, later events that
    # are out of this sync's scope).
    if items_count == 0:
        return None
    next_url = (data.get("paging") or {}).get("next")
    if not next_url or next_url == current_url:
        # Some endpoints (tags is the known one) hand back a stable cursor that points at the
        # page we just read instead of an empty page, so following it re-serves the same rows.
        return None
    return next_url


def _normalize_row(config: MailgunEndpointConfig, domain: Optional[str], item: dict[str, Any]) -> dict[str, Any]:
    row = dict(item)
    if config.domain_scoped:
        # Rows from different sending domains can collide on their natural key (e.g. the
        # same suppressed address), so the fan-out domain is part of every primary key.
        row["domain"] = domain
    if config.list_scoped:
        # Members are only unique within their list, and the list isn't on the member row.
        row["list_address"] = domain
    if config.name == "events":
        row["timestamp"] = _epoch_to_datetime(row.get("timestamp"))
    return row


@retry_with_deadline(
    retry=retry_if_exception_type((MailgunRetryableError, requests.ReadTimeout, requests.ConnectionError)),
    stop=stop_after_attempt(MAX_RETRIES),
    wait=_retry_wait,
    reraise=True,
)
def _fetch_page(
    url: str, api_key: str, logger: FilteringBoundLogger, json_body: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    # Mailgun auth is HTTP basic with the literal username "api" and the private API key
    # as the password. Rate limits are plan-dependent; 429s honor Retry-After when present.
    session = make_tracked_session()
    if json_body is None:
        response = session.get(
            url,
            auth=("api", api_key),
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    else:
        response = session.post(
            url,
            auth=("api", api_key),
            headers={"Accept": "application/json"},
            json=json_body,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    if response.status_code == 429 or response.status_code >= 500:
        raise MailgunRetryableError(
            f"Mailgun API error (retryable): status={response.status_code}, url={url}",
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )

    if not response.ok:
        logger.error(f"Mailgun API error: status={response.status_code}, body={response.text}, url={url}")
        response.raise_for_status()

    return response.json()


# Per-domain statuses that skip the domain instead of failing the fan-out. The account lists
# every domain on it (`/v4/domains`), but individual domains may be unqueryable: 400 for
# disabled / unverified / sandbox-like domains, and 401/403 when the key lacks access to a
# specific domain (e.g. a subaccount domain, or a restricted key). A global credential failure
# 401s the `/v4/domains` listing itself, which never reaches this fan-out and stays non-retryable.
SKIPPABLE_DOMAIN_STATUS_CODES = frozenset({400, 401, 403})


class MailgunAllDomainsSkippedError(Exception):
    pass


def _status_summary(status_counts: Counter[int]) -> str:
    return ", ".join(
        f"{status} on {count} {'domain' if count == 1 else 'domains'}"
        for status, count in sorted(status_counts.items())
    )


def _is_skippable_domain_error(config: MailgunEndpointConfig, domain: Optional[str], error: requests.HTTPError) -> bool:
    """Whether a failed domain-scoped request should skip that domain instead of failing the sync.

    The domain fan-out lists every domain on the account (`/v4/domains`), including ones that
    can't be queried for events/suppressions — disabled, unverified, sandbox-like, or domains
    the key has no access to. Those reject the domain-scoped request with a 400/401/403, so one
    bad domain would otherwise abort the whole fan-out and strand every other domain on the
    account."""
    if not config.domain_scoped or domain is None:
        return False
    response = error.response
    return response is not None and response.status_code in SKIPPABLE_DOMAIN_STATUS_CODES


def get_domain_names(api_key: str, base_url: str, logger: FilteringBoundLogger) -> list[str]:
    config = MAILGUN_ENDPOINTS["domains"]
    names: list[str] = []
    skip = 0

    while True:
        url = _build_url(base_url, config.path, {"limit": config.page_size, "skip": skip})
        data = _fetch_page(url, api_key, logger)
        items = data.get("items") or []
        names.extend(item["name"] for item in items if item.get("name"))

        if len(items) < config.page_size:
            return names

        skip += config.page_size


def get_mailing_list_addresses(api_key: str, base_url: str, logger: FilteringBoundLogger) -> list[str]:
    config = MAILGUN_ENDPOINTS["mailing_lists"]
    addresses: list[str] = []
    url = _initial_url(base_url, config, None)
    seen_urls: set[str] = set()

    while url is not None and url not in seen_urls and len(seen_urls) < MAX_PAGES_PER_CHAIN:
        seen_urls.add(url)
        data = _fetch_page(url, api_key, logger)
        items = data.get("items") or []
        addresses.extend(item["address"] for item in items if item.get("address"))
        url = _next_page_url(config, url, data, len(items))

    return addresses


# Mailgun keys are scoped to one region, so a good key checked against the wrong region is
# rejected exactly like a bad key. Naming both leaves something to act on either way.
INVALID_KEY_ERROR = (
    "Mailgun rejected the API key. Check that you copied the private API key from Settings > API "
    "security, and that the region matches where your account is hosted."
)
FORBIDDEN_ERROR = (
    "Mailgun denied access with this API key. Use a key that can read your sending domains, then try again."
)
UNREACHABLE_ERROR = (
    "Couldn't reach Mailgun to check your API key. This is usually temporary, so try again in a few minutes."
)


def validate_credentials(api_key: str, region: str) -> tuple[bool, str | None]:
    """Confirm the private API key is valid for the region. A 1-item domain listing is a cheap probe."""
    try:
        response = make_tracked_session().get(
            f"{base_url_for_region(region)}/v4/domains",
            params={"limit": 1},
            auth=("api", api_key),
            timeout=10,
        )
    except Exception:
        return False, UNREACHABLE_ERROR

    if response.status_code == 200:
        return True, None
    if response.status_code == 403:
        return False, FORBIDDEN_ERROR
    if response.status_code >= 500:
        return False, UNREACHABLE_ERROR
    return False, INVALID_KEY_ERROR


def get_rows(
    api_key: str,
    region: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> Iterator[list[dict[str, Any]]]:
    config = MAILGUN_ENDPOINTS[endpoint]
    base_url = base_url_for_region(region)

    begin: Optional[int] = None
    if should_use_incremental_field and (incremental_field is None or incremental_field == "timestamp"):
        begin = _to_epoch(db_incremental_field_last_value)

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    if resume_config is not None:
        pending_domains = list(resume_config.pending_domains)
        current_domain = resume_config.current_domain
        current_url = resume_config.next_url
        logger.debug(
            f"Mailgun: resuming {endpoint}. url={current_url}, domain={current_domain}, pending={len(pending_domains)}"
        )
    elif config.domain_scoped:
        pending_domains = get_domain_names(api_key, base_url, logger)
        current_domain = None
        current_url = None
    elif config.list_scoped:
        pending_domains = get_mailing_list_addresses(api_key, base_url, logger)
        current_domain = None
        current_url = None
    else:
        pending_domains = []
        current_domain = None
        current_url = _initial_url(base_url, config, None, begin)

    # Mailgun's `paging.next` cursors aren't guaranteed to advance — the tags endpoint returns a
    # stable `page=next&tag=<last>` URL that keeps re-serving the terminal page rather than an
    # empty one. Without this guard the chain re-yields the same rows until the activity is killed,
    # and every re-yielded row is billed as a synced row even though the merge dedupes them away.
    seen_urls: set[str] = set()
    # A resumed run can't see the domains an earlier attempt already read, so it doesn't count.
    count_domains = resume_config is None and config.domain_scoped
    queried_domains = 0
    skipped_statuses: Counter[int] = Counter()

    while current_url is not None or pending_domains:
        if current_url is None:
            seen_urls.clear()
            current_domain = pending_domains.pop(0)
            current_url = _initial_url(base_url, config, current_domain, begin)
            if current_url is None:
                current_domain = None
                resumable_source_manager.save_state(MailgunResumeConfig(pending_domains=pending_domains))
                continue
            queried_domains += 1

        loop_reason: Optional[str] = None
        if current_url in seen_urls:
            loop_reason = "the page URL repeated"
        elif len(seen_urls) >= MAX_PAGES_PER_CHAIN:
            loop_reason = f"the chain exceeded {MAX_PAGES_PER_CHAIN} pages"

        if loop_reason is not None:
            logger.warning(
                f"Mailgun: stopping pagination for {endpoint} because {loop_reason}; "
                f"domain={current_domain}, url={current_url}"
            )
            current_url = None
            current_domain = None
            resumable_source_manager.save_state(MailgunResumeConfig(pending_domains=pending_domains))
            continue

        seen_urls.add(current_url)

        try:
            data = _fetch_page(current_url, api_key, logger)
        except requests.HTTPError as error:
            if not _is_skippable_domain_error(config, current_domain, error):
                raise
            assert error.response is not None
            logger.warning(
                f"Mailgun: skipping domain {current_domain} for {endpoint}; "
                f"request returned {error.response.status_code}. url={current_url}"
            )
            skipped_statuses[error.response.status_code] += 1
            current_url = None
            current_domain = None
            resumable_source_manager.save_state(MailgunResumeConfig(pending_domains=pending_domains))
            continue

        items = data.get(config.data_key) or []

        if items:
            yield [_normalize_row(config, current_domain, item) for item in items]

        current_url = _next_page_url(config, current_url, data, len(items))
        if current_url is None:
            current_domain = None

        # Save after yielding so a crash re-yields the last batch (merge dedupes on
        # primary key) instead of skipping it.
        resumable_source_manager.save_state(
            MailgunResumeConfig(
                next_url=current_url,
                current_domain=current_domain,
                pending_domains=pending_domains,
            )
        )
        if not items:
            # A fan-out over many empty lists or domains yields nothing for a long stretch.
            resumable_source_manager.safe_point()

    if count_domains and queried_domains > 0 and skipped_statuses.total() == queried_domains:
        # Without this, a request Mailgun rejects for every domain ends as a successful sync of 0 rows.
        # A 400 points at disabled or unverified domains, a 401/403 at the API key's permissions.
        raise MailgunAllDomainsSkippedError(
            f"Mailgun rejected the request for every sending domain on the {endpoint} table ({_status_summary(skipped_statuses)}). "
            "A 400 means the domains are disabled or unverified. "
            "A 401 or 403 means the API key can't read them. "
            "Fix this in Mailgun, then re-enable the table."
        )


def _to_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return (value if value.tzinfo is None else value.astimezone(UTC)).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return _to_date(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _parse_rfc2822(value: Any) -> Any:
    """Parse the Metrics API's RFC 2822 `time` dimension; unparseable values pass through unchanged."""
    if not isinstance(value, str):
        return value
    try:
        return parsedate_to_datetime(value).astimezone(UTC)
    except (TypeError, ValueError):
        return value


def _metrics_request_body(config: MailgunMetricsEndpointConfig, day: date, skip: int) -> dict[str, Any]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    dimensions = ["time", config.dimension] if config.dimension else ["time"]
    body: dict[str, Any] = {
        "start": format_datetime(start),
        "end": format_datetime(start + timedelta(days=1) - timedelta(seconds=1)),
        "resolution": "day",
        "dimensions": dimensions,
        "metrics": list(config.metrics),
    }
    if config.paginated:
        # Within a single day the breakdown dimension is unique, so sorting on it keeps
        # skip/limit pages stable.
        body["pagination"] = {"sort": f"{dimensions[-1]}:asc", "skip": skip, "limit": METRICS_PAGE_SIZE}
    return body


def _metrics_row(item: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = dict(item.get("metrics") or {})
    for dimension in item.get("dimensions") or []:
        name = dimension.get("dimension")
        if not name:
            continue
        if name == "time":
            row["time"] = _parse_rfc2822(dimension.get("value"))
        else:
            row[name] = dimension.get("value")
            row[f"{name}_display_value"] = dimension.get("display_value")
    return row


def _daily_retention_start(error: requests.HTTPError, now: datetime) -> Optional[date]:
    response = error.response
    if response is None or response.status_code != 400:
        return None
    match = DAILY_RETENTION_ERROR_PATTERN.search(response.text)
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(group or 0) for group in match.groups())
    earliest = now - timedelta(hours=hours, minutes=minutes, seconds=seconds)
    # Each request starts at midnight, so the first usable day is the first midnight inside retention.
    day = earliest.date()
    if datetime.combine(day, datetime.min.time(), tzinfo=UTC) < earliest:
        day += timedelta(days=1)
    return day


def _daily_rows(
    url: str,
    api_key: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    lookback_days: int,
    page_size: Optional[int],
    request_body: Callable[[date, int], dict[str, Any]],
    to_row: Callable[[dict[str, Any]], dict[str, Any]],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    """Walk a POST analytics API one UTC day at a time, oldest first.

    One day per request keeps every page deterministic, since the day and the breakdown dimensions
    together are unique only within a day. A `page_size` of None means one response per day."""
    today = datetime.now(UTC).date()

    day = today - timedelta(days=lookback_days - 1)
    if should_use_incremental_field:
        last_day = _to_date(db_incremental_field_last_value)
        if last_day is not None:
            day = max(day, last_day - timedelta(days=METRICS_REFRESH_DAYS))
    skip = 0

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None and resume_config.metrics_day is not None:
        day = date.fromisoformat(resume_config.metrics_day)
        skip = resume_config.metrics_skip
        logger.debug(f"Mailgun: resuming {endpoint} at day={day}, skip={skip}")

    while day <= today:
        try:
            data = _fetch_page(url, api_key, logger, json_body=request_body(day, skip))
        except requests.HTTPError as error:
            retention_day = _daily_retention_start(error, datetime.now(UTC))
            # Requiring the day to move forward means a repeated rejection can't loop forever.
            if retention_day is None or retention_day <= day:
                raise
            logger.info(
                f"Mailgun: skipping {endpoint} ahead to the account's log retention, starting at {retention_day}"
            )
            day, skip = retention_day, 0
            continue
        items = data.get("items") or []

        if page_size is None or len(items) < page_size:
            day, skip = day + timedelta(days=1), 0
        elif skip + page_size >= MAX_METRICS_ROWS_PER_DAY:
            logger.warning(
                f"Mailgun: stopping {endpoint} for {day} after {MAX_METRICS_ROWS_PER_DAY} rows; "
                "the API kept returning full pages"
            )
            day, skip = day + timedelta(days=1), 0
        else:
            skip += page_size

        resumable_source_manager.save_state(MailgunResumeConfig(metrics_day=day.isoformat(), metrics_skip=skip))
        if items:
            yield [to_row(item) for item in items]
        else:
            resumable_source_manager.safe_point()


def get_metrics_rows(
    api_key: str,
    region: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    config = MAILGUN_METRICS_ENDPOINTS[endpoint]
    return _daily_rows(
        url=f"{base_url_for_region(region)}{config.path}",
        api_key=api_key,
        endpoint=endpoint,
        logger=logger,
        resumable_source_manager=resumable_source_manager,
        lookback_days=METRICS_LOOKBACK_DAYS,
        page_size=METRICS_PAGE_SIZE if config.paginated else None,
        request_body=lambda day, skip: _metrics_request_body(config, day, skip),
        to_row=_metrics_row,
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=db_incremental_field_last_value,
    )


def _bounce_classification_request_body(day: date, skip: int) -> dict[str, Any]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    return {
        "start": format_datetime(start),
        "end": format_datetime(start + timedelta(days=1) - timedelta(seconds=1)),
        "resolution": "day",
        "dimensions": list(BOUNCE_CLASSIFICATION_DIMENSIONS),
        "metrics": list(BOUNCE_CLASSIFICATION_METRICS),
        # The API sorts on one column only. Mailgun documents no tie order, so a day that spans
        # several pages can shift rows across a page boundary; merge on the primary key absorbs
        # duplicates from that.
        "pagination": {"sort": "domain.name:asc", "skip": skip, "limit": BOUNCE_CLASSIFICATION_PAGE_SIZE},
    }


def _bounce_classification_row(item: dict[str, Any]) -> dict[str, Any]:
    row = {key.replace(".", "_").replace("-", "_"): value for key, value in item.items() if key != "metrics"}
    row.update(item.get("metrics") or {})
    row["timestamp"] = _parse_rfc2822(row.get("timestamp"))
    return row


def get_bounce_classification_rows(
    api_key: str,
    region: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    return _daily_rows(
        url=f"{base_url_for_region(region)}{BOUNCE_CLASSIFICATION_PATH}",
        api_key=api_key,
        endpoint=BOUNCE_CLASSIFICATION_ENDPOINT,
        logger=logger,
        resumable_source_manager=resumable_source_manager,
        lookback_days=BOUNCE_CLASSIFICATION_LOOKBACK_DAYS,
        page_size=BOUNCE_CLASSIFICATION_PAGE_SIZE,
        request_body=_bounce_classification_request_body,
        to_row=_bounce_classification_row,
        should_use_incremental_field=should_use_incremental_field,
        db_incremental_field_last_value=db_incremental_field_last_value,
    )


def _list_template_names(api_key: str, base_url: str, domain: str, logger: FilteringBoundLogger) -> list[str]:
    config = MAILGUN_ENDPOINTS["templates"]
    names: list[str] = []
    url: Optional[str] = _initial_url(base_url, config, domain)
    seen_urls: set[str] = set()

    while url is not None and url not in seen_urls and len(seen_urls) < MAX_PAGES_PER_CHAIN:
        seen_urls.add(url)
        data = _fetch_page(url, api_key, logger)
        items = data.get("items") or []
        names.extend(item["name"] for item in items if item.get("name"))
        url = _next_page_url(config, url, data, len(items))

    return names


def _template_versions_url(base_url: str, domain: str, template: str) -> str:
    path = TEMPLATE_VERSIONS_PATH.format(domain=quote(domain, safe=""), template=quote(template, safe=""))
    return _build_url(base_url, path, {"limit": TEMPLATE_VERSIONS_PAGE_SIZE})


def get_template_version_rows(
    api_key: str,
    region: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Fan out over every sending domain, then over every template of that domain."""
    templates_config = MAILGUN_ENDPOINTS["templates"]
    base_url = base_url_for_region(region)

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None:
        pending_domains = list(resume_config.pending_domains)
        current_domain = resume_config.current_domain
        pending_templates = list(resume_config.pending_templates)
        current_template = resume_config.current_template
        current_url = resume_config.next_url
        logger.debug(
            f"Mailgun: resuming {TEMPLATE_VERSIONS_ENDPOINT}. url={current_url}, domain={current_domain}, "
            f"template={current_template}, pending_domains={len(pending_domains)}"
        )
    else:
        pending_domains = get_domain_names(api_key, base_url, logger)
        current_domain = None
        pending_templates = []
        current_template = None
        current_url = None

    def state(next_url: Optional[str]) -> MailgunResumeConfig:
        return MailgunResumeConfig(
            next_url=next_url,
            current_domain=current_domain,
            pending_domains=pending_domains,
            current_template=current_template,
            pending_templates=pending_templates,
        )

    seen_urls: set[str] = set()

    while current_url is not None or pending_templates or pending_domains:
        if current_url is None and not pending_templates:
            current_domain = pending_domains.pop(0)
            current_template = None
            try:
                pending_templates = _list_template_names(api_key, base_url, current_domain, logger)
            except requests.HTTPError as error:
                if not _is_skippable_domain_error(templates_config, current_domain, error):
                    raise
                assert error.response is not None
                logger.warning(
                    f"Mailgun: skipping domain {current_domain} for {TEMPLATE_VERSIONS_ENDPOINT}; "
                    f"listing its templates returned {error.response.status_code}"
                )
                pending_templates = []
            resumable_source_manager.save_state(state(None))
            resumable_source_manager.safe_point()
            continue

        if current_url is None:
            assert current_domain is not None
            current_template = pending_templates.pop(0)
            current_url = _template_versions_url(base_url, current_domain, current_template)
            seen_urls.clear()

        if current_url in seen_urls or len(seen_urls) >= MAX_PAGES_PER_CHAIN:
            logger.warning(
                f"Mailgun: stopping pagination for {TEMPLATE_VERSIONS_ENDPOINT}; domain={current_domain}, "
                f"template={current_template}, url={current_url}"
            )
            current_url = None
            resumable_source_manager.save_state(state(None))
            continue

        seen_urls.add(current_url)

        try:
            data = _fetch_page(current_url, api_key, logger)
        except requests.HTTPError as error:
            # A template deleted after the listing was read has no versions left to sync.
            if error.response is None or error.response.status_code != 404:
                raise
            data = {}

        items = (data.get("template") or {}).get("versions") or []
        next_url = _next_page_url(templates_config, current_url, data, len(items))
        resumable_source_manager.save_state(state(next_url))

        if items:
            yield [
                {**item, "domain": current_domain, "template_name": current_template}
                for item in items
                if isinstance(item, dict)
            ]
        else:
            resumable_source_manager.safe_point()

        current_url = next_url


def _parse_log_timestamp(value: Any) -> Any:
    """Parse a Logs API `@timestamp` (ISO 8601, or RFC 2822 as a fallback); unparseable values pass
    through unchanged."""
    if not isinstance(value, str):
        return value
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return _parse_rfc2822(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _logs_row(item: dict[str, Any]) -> dict[str, Any]:
    row = dict(item)
    # Renamed so the incremental cursor and partition key don't depend on how the pipeline
    # normalizes the leading `@`.
    row["timestamp"] = _parse_log_timestamp(row.pop("@timestamp", None))
    return row


def _logs_request_body(start: datetime, end: datetime, token: Optional[str]) -> dict[str, Any]:
    pagination: dict[str, Any] = {"sort": "timestamp:asc", "limit": LOGS_PAGE_SIZE}
    if token is not None:
        pagination["token"] = token
    # The Logs API's request schema marks `duration` required even though it only has an effect
    # (recomputing `start` from `end`) when non-empty, so an empty string satisfies the
    # requirement without overriding the explicit `start` our pagination depends on.
    return {
        "start": format_datetime(start),
        "end": format_datetime(end),
        "duration": "",
        "pagination": pagination,
    }


def _logs_retention_start(error: requests.HTTPError) -> Optional[datetime]:
    response = error.response
    if response is None or response.status_code != 400:
        return None
    match = LOGS_RETENTION_ERROR_PATTERN.search(response.text)
    if match is None:
        return None
    whole_seconds, fraction, offset = match.groups()
    retention_start = datetime.strptime(f"{whole_seconds} {offset}", "%Y-%m-%d %H:%M:%S %z").astimezone(UTC)
    # The request sends whole seconds, so a fractional retention time rounds up. Rounding down would
    # send a start just before the retention time, and Mailgun would reject it again.
    if fraction:
        retention_start += timedelta(seconds=1)
    return retention_start


def get_logs_rows(
    api_key: str,
    region: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    """Walk the account-wide Logs API across one time window, oldest first."""
    url = f"{base_url_for_region(region)}{LOGS_PATH}"

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None and resume_config.logs_start is not None and resume_config.logs_end is not None:
        start = datetime.fromisoformat(resume_config.logs_start)
        end = datetime.fromisoformat(resume_config.logs_end)
        token = resume_config.logs_token
        logger.debug(f"Mailgun: resuming {LOGS_ENDPOINT} at start={start}, end={end}, token={token}")
    else:
        now = datetime.now(UTC)
        # Logs come from the same eventually consistent store as the Events API.
        end = now - timedelta(seconds=EVENTS_CONSISTENCY_LAG_SECONDS)
        start = now - timedelta(days=LOGS_LOOKBACK_DAYS)
        if should_use_incremental_field:
            begin = _to_epoch(db_incremental_field_last_value)
            if begin is not None:
                start = max(start, datetime.fromtimestamp(begin, tz=UTC))
        token = None

    seen_tokens: set[str] = set()

    while start < end:
        try:
            data = _fetch_page(url, api_key, logger, json_body=_logs_request_body(start, end, token))
        except requests.HTTPError as error:
            retention_start = _logs_retention_start(error)
            # Requiring the start to move forward means a repeated rejection can't loop forever.
            if retention_start is None or retention_start <= start:
                raise
            logger.info(
                f"Mailgun: narrowing {LOGS_ENDPOINT} to the account's log retention, starting at {retention_start}"
            )
            # A page token only belongs to the window that issued it.
            start, token = min(retention_start, end), None
            seen_tokens.clear()
            continue
        items = data.get("items") or []
        next_token = (data.get("pagination") or {}).get("next")
        if token is not None:
            seen_tokens.add(token)

        if not items or not next_token or next_token == token or next_token in seen_tokens:
            start, token = end, None
        elif len(seen_tokens) >= MAX_PAGES_PER_CHAIN:
            logger.warning(f"Mailgun: stopping {LOGS_ENDPOINT} because the chain exceeded {MAX_PAGES_PER_CHAIN} pages")
            start, token = end, None
        else:
            token = next_token

        resumable_source_manager.save_state(
            MailgunResumeConfig(logs_start=start.isoformat(), logs_end=end.isoformat(), logs_token=token)
        )
        if items:
            yield [_logs_row(item) for item in items]
        else:
            resumable_source_manager.safe_point()


# Mailgun posts `{"signature": {...}, "event-data": {...}}`; `event-data` is the same event
# object the Events API returns in its `items` array.
WEBHOOK_PAYLOAD_EVENT_KEY = "event-data"


def _webhook_table_transformer(table: pa.Table) -> pa.Table:
    """Unwrap Mailgun's delivery envelope and keep one row per event id.

    Delta merge only dedupes across syncs, so a batch carrying Mailgun's retry of a delivery it
    already made would otherwise land the same event twice. The signature block is dropped: its
    timestamp and token are per-delivery values with no meaning on the stored event."""
    if WEBHOOK_PAYLOAD_EVENT_KEY not in table.column_names:
        return table_from_py_list([])

    best_by_id: dict[str, tuple[float, dict[str, Any]]] = {}
    for event_data in table.column(WEBHOOK_PAYLOAD_EVENT_KEY).to_pylist():
        if event_data is None:
            continue
        # Normally a pyarrow struct, but tolerate a JSON string if one is ever produced upstream.
        row = orjson.loads(event_data) if isinstance(event_data, str | bytes) else dict(event_data)
        event_id = row.get("id")
        if not event_id:
            continue

        raw_timestamp = row.get("timestamp")
        ordering = (
            float(raw_timestamp)
            if isinstance(raw_timestamp, int | float) and not isinstance(raw_timestamp, bool)
            else 0.0
        )
        row["timestamp"] = _epoch_to_datetime(raw_timestamp)

        existing = best_by_id.get(event_id)
        if existing is None or ordering >= existing[0]:
            best_by_id[event_id] = (ordering, row)

    return table_from_py_list([row for _, row in best_by_id.values()])


def _webhook_collection_url(base_url: str, domain: str) -> str:
    return f"{base_url}/v3/domains/{quote(domain, safe='')}/webhooks"


def _webhook_urls(entry: Any) -> list[str]:
    """Read the URLs off one webhook entry. Mailgun returns `urls` today and `url` on older
    single-URL webhooks, and can return both."""
    if not isinstance(entry, dict):
        return []
    urls = [url for url in (entry.get("urls") or []) if url]
    single = entry.get("url")
    if single and single not in urls:
        urls.append(single)
    return urls


def _list_domain_webhooks(session: requests.Session, base_url: str, api_key: str, domain: str) -> dict[str, list[str]]:
    response = session.get(
        _webhook_collection_url(base_url, domain),
        auth=("api", api_key),
        headers={"Accept": "application/json"},
        timeout=WEBHOOK_REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    webhooks = (response.json() or {}).get("webhooks") or {}
    return {name: _webhook_urls(entry) for name, entry in webhooks.items()}


def _put_webhook_urls(
    session: requests.Session, base_url: str, api_key: str, domain: str, webhook_type: str, urls: list[str]
) -> None:
    response = session.put(
        f"{_webhook_collection_url(base_url, domain)}/{webhook_type}",
        auth=("api", api_key),
        data=[("url", url) for url in urls],
        timeout=WEBHOOK_REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def _register_webhook(
    session: requests.Session,
    base_url: str,
    api_key: str,
    domain: str,
    webhook_type: str,
    webhook_url: str,
    existing_urls: list[str],
) -> None:
    """Add `webhook_url` to one webhook type on one domain, preserving any URLs already there."""
    if not existing_urls:
        response = session.post(
            _webhook_collection_url(base_url, domain),
            auth=("api", api_key),
            data={"id": webhook_type, "url": webhook_url},
            timeout=WEBHOOK_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return

    if len(existing_urls) >= MAX_WEBHOOK_URLS_PER_TYPE:
        raise ValueError(f"already has {MAX_WEBHOOK_URLS_PER_TYPE} URLs, remove one in Mailgun before adding PostHog")

    _put_webhook_urls(session, base_url, api_key, domain, webhook_type, [*existing_urls, webhook_url])


def _webhook_domains(api_key: str, base_url: str) -> list[str]:
    return get_domain_names(api_key, base_url, _WEBHOOK_LOGGER)[:MAX_WEBHOOK_DOMAINS]


def create_webhook(api_key: str, region: str, webhook_url: str) -> WebhookCreationResult:
    """Register PostHog on every Mailgun webhook type, on every sending domain of the account.

    Mailgun scopes webhooks per domain, so a source that syncs a whole account has to fan the
    registration out. Re-running is safe: a type already pointing at `webhook_url` is left alone."""
    base_url = base_url_for_region(region)
    session = make_tracked_session(redact_values=(api_key,))

    try:
        domains = _webhook_domains(api_key, base_url)
    except Exception as e:
        return WebhookCreationResult(
            success=False,
            error=f"Could not list your Mailgun sending domains: {e}. Please set the webhook up manually.",
        )

    if not domains:
        return WebhookCreationResult(
            success=False,
            error="This Mailgun account has no sending domains, so there is nothing to register a webhook on.",
        )

    registered = 0
    errors: list[str] = []

    for domain in domains:
        try:
            existing = _list_domain_webhooks(session, base_url, api_key, domain)
        except Exception as e:
            errors.append(f"{domain}: {e}")
            continue

        for webhook_type in WEBHOOK_TYPES:
            urls = existing.get(webhook_type, [])
            if webhook_url in urls:
                registered += 1
                continue
            try:
                _register_webhook(session, base_url, api_key, domain, webhook_type, webhook_url, urls)
                registered += 1
            except Exception as e:
                errors.append(f"{domain} / {webhook_type}: {e}")

    if registered == 0:
        return WebhookCreationResult(
            success=False,
            error=f"Mailgun refused every webhook registration: {'; '.join(errors[:5])}. "
            "Please set the webhook up manually.",
        )

    if errors:
        _WEBHOOK_LOGGER.warning(f"Mailgun: some webhook registrations failed: {'; '.join(errors[:10])}")

    # Mailgun never returns the account's HTTP webhook signing key over the API, so deliveries
    # can't be verified until the user pastes it in.
    return WebhookCreationResult(success=True, pending_inputs=["signing_secret"])


def sync_webhook_events(api_key: str, region: str, webhook_url: str) -> WebhookSyncResult:
    """Re-run registration so domains added since setup, and any type that failed first time
    round, get picked up. Registration is idempotent."""
    result = create_webhook(api_key, region, webhook_url)
    return WebhookSyncResult(success=result.success, error=result.error)


def get_external_webhook_info(api_key: str, region: str, webhook_url: str) -> ExternalWebhookInfo:
    base_url = base_url_for_region(region)
    session = make_tracked_session(redact_values=(api_key,))

    try:
        domains = _webhook_domains(api_key, base_url)
        enabled_types: set[str] = set()
        registered_domains = 0

        for domain in domains:
            types = [
                webhook_type
                for webhook_type, urls in _list_domain_webhooks(session, base_url, api_key, domain).items()
                if webhook_url in urls
            ]
            if types:
                registered_domains += 1
                enabled_types.update(types)

        if not enabled_types:
            return ExternalWebhookInfo(exists=False)

        return ExternalWebhookInfo(
            exists=True,
            url=webhook_url,
            enabled_events=sorted(enabled_types),
            status="enabled",
            description=f"Registered on {registered_domains} of {len(domains)} sending domains",
        )
    except Exception as e:
        return ExternalWebhookInfo(exists=False, error=str(e))


def delete_webhook(api_key: str, region: str, webhook_url: str) -> WebhookDeletionResult:
    """Remove PostHog from every webhook type it was registered on, leaving other consumers'
    URLs in place."""
    base_url = base_url_for_region(region)
    session = make_tracked_session(redact_values=(api_key,))

    try:
        domains = _webhook_domains(api_key, base_url)
    except Exception as e:
        return WebhookDeletionResult(success=False, error=f"Could not list your Mailgun sending domains: {e}")

    errors: list[str] = []

    for domain in domains:
        try:
            existing = _list_domain_webhooks(session, base_url, api_key, domain)
        except Exception as e:
            errors.append(f"{domain}: {e}")
            continue

        for webhook_type, urls in existing.items():
            if webhook_url not in urls:
                continue
            remaining = [url for url in urls if url != webhook_url]
            try:
                if remaining:
                    _put_webhook_urls(session, base_url, api_key, domain, webhook_type, remaining)
                else:
                    response = session.delete(
                        f"{_webhook_collection_url(base_url, domain)}/{webhook_type}",
                        auth=("api", api_key),
                        timeout=WEBHOOK_REQUEST_TIMEOUT_SECONDS,
                    )
                    response.raise_for_status()
            except Exception as e:
                errors.append(f"{domain} / {webhook_type}: {e}")

    if errors:
        return WebhookDeletionResult(success=False, error="; ".join(errors[:5]))
    return WebhookDeletionResult(success=True)


def mailgun_webhook_source(webhook_source_manager: WebhookSourceManager, endpoint: str) -> SourceResponse:
    """Webhook-only table: the poll has nothing to fetch, so it yields nothing and lets the
    webhook manager take over once the schema's first (empty) sync completes."""
    webhook_enabled = async_to_sync(webhook_source_manager.webhook_enabled)(webhook_only=True)

    def items() -> Iterable[Any] | AsyncIterable[Any]:
        if webhook_enabled:
            return webhook_source_manager.get_items(table_transformer=_webhook_table_transformer)
        return iter([])

    return SourceResponse(
        name=endpoint,
        items=items,
        # Mailgun event ids come from a single account-wide event store, so they are unique
        # without the sending-domain qualifier the polled `events` table needs.
        primary_keys=["id"],
        sort_mode="asc",
        webhook_only=True,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="day",
        partition_keys=["timestamp"],
    )


def mailgun_source(
    api_key: str,
    region: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[MailgunResumeConfig],
    webhook_source_manager: WebhookSourceManager,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    if endpoint == WEBHOOK_EVENTS_ENDPOINT:
        return mailgun_webhook_source(webhook_source_manager, endpoint)

    if endpoint in MAILGUN_METRICS_ENDPOINTS:
        return SourceResponse(
            name=endpoint,
            items=lambda: get_metrics_rows(
                api_key=api_key,
                region=region,
                endpoint=endpoint,
                logger=logger,
                resumable_source_manager=resumable_source_manager,
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=db_incremental_field_last_value,
            ),
            primary_keys=MAILGUN_METRICS_ENDPOINTS[endpoint].primary_keys,
            sort_mode="asc",
            partition_count=1,
            partition_size=1,
            partition_mode="datetime",
            partition_format="month",
            partition_keys=["time"],
        )

    if endpoint == BOUNCE_CLASSIFICATION_ENDPOINT:
        return SourceResponse(
            name=endpoint,
            items=lambda: get_bounce_classification_rows(
                api_key=api_key,
                region=region,
                logger=logger,
                resumable_source_manager=resumable_source_manager,
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=db_incremental_field_last_value,
            ),
            primary_keys=BOUNCE_CLASSIFICATION_PRIMARY_KEYS,
            sort_mode="asc",
            partition_count=1,
            partition_size=1,
            partition_mode="datetime",
            partition_format="month",
            partition_keys=["timestamp"],
        )

    if endpoint == TEMPLATE_VERSIONS_ENDPOINT:
        return SourceResponse(
            name=endpoint,
            items=lambda: get_template_version_rows(
                api_key=api_key,
                region=region,
                logger=logger,
                resumable_source_manager=resumable_source_manager,
            ),
            primary_keys=TEMPLATE_VERSIONS_PRIMARY_KEYS,
            partition_count=1,
            partition_size=1,
        )

    if endpoint == LOGS_ENDPOINT:
        return SourceResponse(
            name=endpoint,
            items=lambda: get_logs_rows(
                api_key=api_key,
                region=region,
                logger=logger,
                resumable_source_manager=resumable_source_manager,
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=db_incremental_field_last_value,
            ),
            # Log ids come from the same account-wide event store as webhook event ids.
            primary_keys=["id"],
            sort_mode="asc",
            partition_count=1,
            partition_size=1,
            partition_mode="datetime",
            partition_format="day",
            partition_keys=["timestamp"],
        )

    config = MAILGUN_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            api_key=api_key,
            region=region,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            incremental_field=incremental_field,
        ),
        primary_keys=list(config.primary_keys),
        sort_mode="asc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format=config.partition_format if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
