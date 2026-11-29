import re
import dataclasses
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.instagram.settings import (
    ACCOUNT_INSIGHTS_WINDOW_DAYS,
    DEFAULT_INSIGHTS_LOOKBACK_DAYS,
    DEFAULT_MEDIA_INSIGHT_METRICS,
    ENDPOINTS_REREAD_EVERY_SYNC,
    GRAPH_API_HOST,
    INSTAGRAM_ENDPOINTS,
    MAX_INSIGHTS_LOOKBACK_DAYS,
    MEDIA_FIELDS,
    MEDIA_INSIGHT_BREAKDOWNS,
    MEDIA_INSIGHT_METRICS,
    MEDIA_PAGE_SAFE_FIELDS,
    MEDIA_PARENT_FIELDS,
    MEDIA_REFUSABLE_FIELDS,
    PAGE_FIELDS,
    PAGE_SIZE,
    TOP_LEVEL_COMMENT_FIELDS,
    InstagramEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    capture_exception,
    make_tracked_session,
)

REQUEST_TIMEOUT_SECONDS = 60
DAY_SECONDS = 24 * 60 * 60
MAX_RETRY_ATTEMPTS = 5

# Instagram account node IDs are plain integers. Anything else spliced into the Graph path
# risks retargeting the request at a different object or injecting path/query segments.
_NUMERIC_ACCOUNT_ID = re.compile(r"^[0-9]+$")

# The account field accepts an ID typed by hand, which is the only way to reach an account a
# Business portfolio owns (see `list_professional_accounts`). Someone typing there usually reaches
# for the username, so name the value the Graph API needs instead of sending them back to a list
# their account is missing from.
_ACCOUNT_ID_NOT_NUMERIC_ERROR = (
    "Instagram professional accounts use a numeric ID, not a username. Pick the account from the "
    "list, or enter its numeric ID from your Meta business settings."
)

# The media edge tops out at 10K posts; at PAGE_SIZE per page that is 100 pages. The cap
# is a runaway guard for a paginator that never signals the end, not a real limit.
MAX_PAGES_PER_STREAM = 500
# Comment threads are unbounded, so each parent post gets its own page budget.
MAX_PAGES_PER_PARENT = 50
# Ceiling on the Graph calls a single sync may issue, drawn down by every request the run
# makes. The two page caps above each bound one loop in isolation, which bounds nothing on
# the fan-out endpoints because they multiply: a parent listing of N posts each paging its
# own child edge is N * MAX_PAGES_PER_PARENT requests. This budget is what actually bounds
# a sync's share of the account's Meta rate limit and of the worker's time. It sits well
# above what a full sync of the documented 10K-post media edge needs, so it only bites on a
# runaway fan-out; whatever it cuts short is picked up by the next sync.
MAX_REQUESTS_PER_SYNC = 25_000

# Substrings the source's `get_non_retryable_errors` matches on. Meta reports an expired
# token as an HTTP 400 with `error.code` 190 as often as it does a 401, so the source
# can't key its permanent failures off the status line alone.
AUTH_ERROR_PREFIX = "Instagram API authentication failed"
PERMISSION_ERROR_PREFIX = "Instagram API permission denied"

# https://developers.facebook.com/docs/graph-api/guides/error-handling
META_AUTH_ERROR_CODES = frozenset({102, 190, 458, 459, 460, 463, 464, 467})
META_THROTTLE_ERROR_CODES = frozenset({4, 17, 32, 613})
META_TRANSIENT_ERROR_CODES = frozenset({1, 2})
META_PERMISSION_ERROR_CODE = 10
# Meta error code 9005, "Video content was not found": a media page asks a video post that Meta can
# no longer find for one of `MEDIA_REFUSABLE_FIELDS`.
META_VIDEO_NOT_FOUND_ERROR_CODE = 9005
# Posts on a refused media page whose refusable-field read may fail with a retryable error, in a row, before
# the sync fails. A throttle or an outage fails many posts, a post Meta cannot serve fails alone. A degraded
# Meta fails posts at random, so the skips on the page may also not exceed a tenth of its posts.
MEDIA_MAX_CONSECUTIVE_RETRYABLE_SKIPS = 3
MEDIA_MAX_RETRYABLE_SKIP_SHARE = 0.1
# Media pages per sync that Meta may refuse with a transient code before the sync fails. Each one costs a
# request per post, and the checkpoint lets the retry go on from the last page.
MEDIA_MAX_TRANSIENT_REFUSED_PAGES = 3


class InstagramAPIError(Exception):
    pass


class InstagramRetryableError(InstagramAPIError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class InstagramAuthError(InstagramAPIError):
    pass


class InstagramPermissionError(InstagramAPIError):
    pass


class InstagramBadRequestError(InstagramAPIError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class InstagramRequestBudgetError(InstagramAPIError):
    pass


@dataclasses.dataclass(frozen=False)
class InstagramResumeConfig:
    # Fully-built next request URL. Every stream — plain edges, the parent listing of a
    # fan-out, and the per-metric insight windows — checkpoints as a URL, so one field
    # covers all of them.
    next_url: str


@dataclasses.dataclass(frozen=True)
class _InsightRequest:
    metric: str
    url: str
    # End of the one-day span for a `total_value` request, which carries no `end_time` of
    # its own. None for a time series, whose points each name their day.
    day_end: Optional[int] = None
    # Dimension Meta splits the `total_value` by. None for an unsplit metric.
    breakdown: Optional[str] = None


def _is_permission_code(code: Any) -> bool:
    if not isinstance(code, int):
        return False
    return code == META_PERMISSION_ERROR_CODE or 200 <= code < 300


def _normalize_timestamp(value: Any) -> Any:
    """Rewrite Meta's `2024-03-01T18:10:00+0000` into ISO 8601 with an offset colon.

    These columns are the incremental cursors and partition keys, and the compact-offset
    form is not what downstream Arrow/Delta type inference recognises as a timestamp.
    """
    if not isinstance(value, str) or not value:
        return value
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return datetime.strptime(value, fmt).astimezone(UTC).isoformat()
        except ValueError:
            continue
    return value


def _normalize_row(row: dict[str, Any], timestamp_fields: Sequence[str]) -> dict[str, Any]:
    normalized = dict(row)
    for name in timestamp_fields:
        if name in normalized:
            normalized[name] = _normalize_timestamp(normalized[name])
    return normalized


def _to_unix_seconds(value: Any) -> Optional[int]:
    """Coerce an incremental watermark or a user-supplied start date to Unix seconds."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return int(aware.timestamp())
    if isinstance(value, date):
        return int(datetime.combine(value, datetime.min.time(), tzinfo=UTC).timestamp())
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        parsed = _normalize_timestamp(text)
        try:
            return int(datetime.fromisoformat(parsed).timestamp())
        except ValueError:
            pass
        try:
            return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
        except ValueError:
            return None
    return None


def _with_query_param(url: str, name: str, value: str) -> str:
    parts = urlparse(url)
    params = [(key, item) for key, item in parse_qsl(parts.query, keep_blank_values=True) if key != name]
    params.append((name, value))
    return urlunparse(parts._replace(query=urlencode(params)))


class InstagramClient:
    """Thin Graph API client.

    Hand-rolled rather than declarative because a single Instagram sync has to walk insight
    windows and demote a metric Meta has retired, neither of which the shared `rest_source`
    endpoint config can express.
    """

    def __init__(
        self,
        access_token: str,
        api_version: str,
        logger: FilteringBoundLogger,
        max_requests: Optional[int] = None,
    ) -> None:
        self._base_url = f"{GRAPH_API_HOST}/{api_version}"
        self._access_token = access_token
        self._logger = logger
        # One client is built per stream, so its counter is the whole sync's request budget.
        self._max_requests = MAX_REQUESTS_PER_SYNC if max_requests is None else max_requests
        self._requests_made = 0
        self._budget_exhausted_logged = False
        # The transport's status retries are disabled so they don't compound with the
        # tenacity loop below, which also has to catch Meta's throttling error codes
        # (delivered as HTTP 400 bodies, invisible to a status-code retry).
        self._session = make_tracked_session(
            headers={"Accept": "application/json"},
            retry=Retry(total=0),
            redact_values=(access_token,),
            # Graph API responses carry user-authored content — bios, captions, comments,
            # usernames — that the name-based scrubbers can't recognise, so keep these
            # bodies out of the shared HTTP sample bucket while still metering the calls.
            capture=False,
        )

    def build_url(self, path: str, params: Optional[dict[str, str]] = None) -> str:
        query = urlencode(dict(params or {}))
        url = f"{self._base_url}/{path.strip('/')}"
        return f"{url}?{query}" if query else url

    @property
    def requests_made(self) -> int:
        return self._requests_made

    def has_request_budget(self) -> bool:
        """Whether this sync may still spend Graph calls.

        Every loop that can fan out asks before issuing a request and stops cleanly when the
        answer is no, leaving the last checkpoint pointing at the page it was draining.
        """
        if self._requests_made < self._max_requests:
            return True

        if not self._budget_exhausted_logged:
            self._budget_exhausted_logged = True
            self._logger.warning(
                f"Instagram: this sync has spent its budget of {self._max_requests} Graph API requests, "
                "stopping early. The rows it did not reach are picked up by the next sync."
            )
        return False

    @retry(
        retry=retry_if_exception_type(
            (
                InstagramRetryableError,
                requests.ReadTimeout,
                requests.ConnectionError,
                # Raised instead of ConnectionError when the reset lands mid-body on a
                # chunked response (see requests.models.Response.generate) — the same
                # transient network blip, just caught at a different layer of urllib3.
                requests.exceptions.ChunkedEncodingError,
            )
        ),
        stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
        wait=wait_exponential_jitter(initial=2, max=120),
        reraise=True,
    )
    def get(self, url: str) -> dict[str, Any]:
        return self.get_once(url)

    def get_once(self, url: str) -> dict[str, Any]:
        """Send one request, without the retries of `get`."""
        if self._requests_made >= self._max_requests:
            # Backstop only: every loop that can fan out checks `has_request_budget` and
            # stops cleanly before it gets here, so reaching this is a caller bug and the
            # sync should fail loudly rather than keep drawing on the account's quota.
            raise InstagramRequestBudgetError(f"Instagram API request budget of {self._max_requests} requests spent")
        # Counted per attempt, retries included: a retry costs the account's quota too.
        self._requests_made += 1

        response = self._session.get(
            url,
            headers={"Authorization": f"Bearer {self._access_token}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        self._raise_for_error(response)
        try:
            body = response.json()
        except ValueError as e:
            # Every Graph API success path returns JSON, so a 2xx with an empty or non-JSON body is a
            # truncated response or an edge server answering in Meta's place, not real output. The body
            # stays out of the message: it can carry user-authored content or an HTML error page.
            raise InstagramRetryableError(
                f"Instagram API error (retryable): status={response.status_code}, message=response body was not JSON"
            ) from e
        return body if isinstance(body, dict) else {"data": body}

    def _raise_for_error(self, response: requests.Response) -> None:
        if response.ok:
            return

        error: dict[str, Any] = {}
        try:
            payload = response.json()
            if isinstance(payload, dict):
                error = payload.get("error") or {}
        except ValueError:
            error = {}

        code = error.get("code")
        message = error.get("message") or response.text[:500]
        detail = f"status={response.status_code}, code={code}, message={message}"

        if (
            response.status_code == 429
            or response.status_code >= 500
            or code in META_THROTTLE_ERROR_CODES
            or code in META_TRANSIENT_ERROR_CODES
        ):
            raise InstagramRetryableError(f"Instagram API error (retryable): {detail}", code=code)

        if response.status_code == 401 or code in META_AUTH_ERROR_CODES:
            raise InstagramAuthError(f"{AUTH_ERROR_PREFIX}: {detail}")

        if response.status_code == 403 or _is_permission_code(code):
            raise InstagramPermissionError(f"{PERMISSION_ERROR_PREFIX}: {detail}")

        self._logger.error(f"Instagram API error: {detail}")
        raise InstagramBadRequestError(f"Instagram API error: {detail}", code=code)


def _iter_pages(
    client: InstagramClient,
    url: str,
    max_pages: int,
    get: Optional[Callable[[str], dict[str, Any]]] = None,
) -> Iterator[tuple[list[dict[str, Any]], Optional[str]]]:
    """Yield `(rows, next_url)` per page of a cursor-paginated edge.

    Meta hands back both a ready-made `paging.next` and the raw `after` cursor. We rebuild
    the URL from the cursor instead of following `paging.next`, so the resume checkpoint is
    a URL we constructed and Meta can't echo the access token into our saved state.
    """
    pages = 0
    current: Optional[str] = url
    while current is not None and pages < max_pages and client.has_request_budget():
        body = (get or client.get)(current)
        rows = body.get("data")
        rows = rows if isinstance(rows, list) else []
        paging = body.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        next_url = _with_query_param(current, "after", str(after)) if paging.get("next") and after else None

        yield rows, next_url

        current = next_url
        pages += 1


def _account_path(instagram_account_id: str, edge: str = "") -> str:
    # A Facebook Login token is scoped to a person, so `me` would resolve to the Facebook
    # user rather than the Instagram account. Every request names the account node.
    node = instagram_account_id.strip()
    return f"{node}/{edge}" if edge else node


def _insight_points(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one insight entry into `(value, end_time)` points.

    Meta returns `time_series` for `metric_type=time_series`, `values` for the legacy
    shape, and a bare `total_value` for lifetime metrics.
    """
    for key in ("time_series", "values"):
        points = entry.get(key)
        if isinstance(points, list) and points:
            return [point for point in points if isinstance(point, dict)]

    total_value = entry.get("total_value")
    if isinstance(total_value, dict) and "value" in total_value:
        return [{"value": total_value["value"], "end_time": None}]

    return []


@dataclasses.dataclass
class _MediaRefusals:
    transient_pages: int = 0


def _media_page(
    client: InstagramClient, url: str, logger: FilteringBoundLogger, refusals: _MediaRefusals
) -> dict[str, Any]:
    """Read one page of the media edge, reading it again without the refusable fields if Meta refuses it.

    Each post on a refused page then reads the refusable fields on its own, so only the post Meta
    cannot serve keeps them empty. The next page asks for every field again.
    """
    transient_refusal = False
    try:
        return client.get(url)
    except InstagramBadRequestError as error:
        if error.code != META_VIDEO_NOT_FOUND_ERROR_CODE:
            raise
        logger.warning(f"Instagram: re-reading a media page without its refusable fields: {error}")
    except InstagramRetryableError as error:
        # Meta can also refuse such a page with a transient code on every retry.
        if (
            error.code not in META_TRANSIENT_ERROR_CODES
            or refusals.transient_pages >= MEDIA_MAX_TRANSIENT_REFUSED_PAGES
        ):
            raise
        refusals.transient_pages += 1
        transient_refusal = True
        logger.warning(f"Instagram: re-reading a media page without its refusable fields: {error}")

    body = client.get(_with_query_param(url, "fields", MEDIA_PAGE_SAFE_FIELDS))
    if transient_refusal:
        # An outage fails the read above too. Meta answered it, so try the full page once more:
        # a short outage that ended during the retries then costs one request, not one per post.
        try:
            return client.get_once(url)
        except InstagramBadRequestError as error:
            if error.code != META_VIDEO_NOT_FOUND_ERROR_CODE:
                raise
        except InstagramRetryableError as error:
            if error.code not in META_TRANSIENT_ERROR_CODES:
                raise

    rows = body.get("data")
    rows = rows if isinstance(rows, list) else []
    max_retryable_skips = max(MEDIA_MAX_CONSECUTIVE_RETRYABLE_SKIPS, int(len(rows) * MEDIA_MAX_RETRYABLE_SKIP_SHARE))
    consecutive_retryable_skips = 0
    retryable_skips = 0
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if not client.has_request_budget():
            # Without a cursor the checkpoint stays on this page, so a resumed attempt reads it again.
            body.pop("paging", None)
            break
        media_id = str(row["id"])
        try:
            extra = client.get(client.build_url(media_id, {"fields": MEDIA_REFUSABLE_FIELDS}))
        except InstagramBadRequestError as error:
            consecutive_retryable_skips = 0
            logger.warning(f"Instagram: skipping refusable fields for media {media_id}: {error}")
            continue
        except InstagramRetryableError as error:
            # Meta already refused this page, so a post it cannot serve can answer with a transient error
            # instead of 9005. Many point at a throttle or an outage: fail so the sync retries.
            consecutive_retryable_skips += 1
            retryable_skips += 1
            if (
                consecutive_retryable_skips >= MEDIA_MAX_CONSECUTIVE_RETRYABLE_SKIPS
                or retryable_skips > max_retryable_skips
            ):
                raise
            logger.warning(f"Instagram: skipping refusable fields for media {media_id}: {error}")
            continue
        consecutive_retryable_skips = 0
        row.update({name: value for name, value in extra.items() if name != "id"})
    return body


def _media_rows(
    client: InstagramClient,
    instagram_account_id: str,
    config: InstagramEndpointConfig,
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    logger: FilteringBoundLogger,
    since: Optional[int],
) -> Iterator[list[dict[str, Any]]]:
    """Page a plain edge hung off the account node (media, stories)."""
    params: dict[str, str] = {"fields": config.fields, "limit": str(PAGE_SIZE)}
    if config.supports_time_window and since is not None:
        params["since"] = str(since)

    url = _resume_url(resumable_source_manager, logger, config.name) or client.build_url(
        _account_path(instagram_account_id, config.edge), params
    )

    refusals = _MediaRefusals()
    get_page = (
        (lambda page_url: _media_page(client, page_url, logger, refusals)) if config.fields == MEDIA_FIELDS else None
    )
    for rows, next_url in _iter_pages(client, url, MAX_PAGES_PER_STREAM, get=get_page):
        if rows:
            yield [_normalize_row(row, config.timestamp_fields) for row in rows]
        # Checkpoint after the yield: a crash then re-yields the last page instead of
        # skipping it, and the merge dedupes on the primary key.
        if next_url is not None:
            resumable_source_manager.save_state(InstagramResumeConfig(next_url=next_url))


def _account_row(
    client: InstagramClient,
    instagram_account_id: str,
    config: InstagramEndpointConfig,
) -> Iterator[list[dict[str, Any]]]:
    body = client.get(client.build_url(_account_path(instagram_account_id), {"fields": config.fields}))
    if body.get("id"):
        yield [_normalize_row(body, config.timestamp_fields)]


def _fanout_rows(
    client: InstagramClient,
    instagram_account_id: str,
    config: InstagramEndpointConfig,
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Walk the media edge, then query one child edge per post.

    The checkpoint is the parent page, saved once its children are drained, so a resume
    replays at most one page of posts.
    """
    parent_params: dict[str, str] = {"fields": MEDIA_PARENT_FIELDS, "limit": str(PAGE_SIZE)}
    url = _resume_url(resumable_source_manager, logger, config.name) or client.build_url(
        _account_path(instagram_account_id, config.edge), parent_params
    )

    for media_page, next_url in _iter_pages(client, url, MAX_PAGES_PER_STREAM):
        for media in media_page:
            media_id = media.get("id")
            if not media_id:
                continue

            if not client.has_request_budget():
                # Return without checkpointing: the saved state still points at the page
                # being drained, so a resumed attempt replays it instead of skipping the
                # posts whose children were never fetched.
                return

            if config.name == "media_insights_breakdowns":
                rows = _media_insight_breakdown_rows(client, media, logger)
            elif config.child_edge == "insights":
                rows = _media_insight_rows(client, media, logger)
            else:
                rows = _media_comment_rows(client, media, config, logger)

            if rows:
                yield rows

        if next_url is not None:
            resumable_source_manager.save_state(InstagramResumeConfig(next_url=next_url))


def _media_comment_rows(
    client: InstagramClient,
    media: dict[str, Any],
    config: InstagramEndpointConfig,
    logger: FilteringBoundLogger,
) -> list[dict[str, Any]]:
    media_id = str(media["id"])
    url = client.build_url(f"{media_id}/comments", {"fields": TOP_LEVEL_COMMENT_FIELDS, "limit": str(PAGE_SIZE)})

    rows: list[dict[str, Any]] = []
    try:
        for page, _ in _iter_pages(client, url, MAX_PAGES_PER_PARENT):
            for comment in page:
                replies = comment.pop("replies", None)
                rows.append(_normalize_row({**comment, "media_id": media_id}, config.timestamp_fields))
                comment_id = comment.get("id")
                if comment_id and isinstance(replies, dict):
                    rows.extend(
                        _normalize_row(
                            {**reply, "media_id": media_id, "parent_id": str(comment_id)}, config.timestamp_fields
                        )
                        for reply in _comment_replies(client, str(comment_id), replies, config)
                    )
    except InstagramBadRequestError as error:
        # Comments are disabled or the post was deleted mid-sync. Neither is fixable by
        # retrying and neither should sink the whole table.
        logger.warning(f"Instagram: skipping comments for media {media_id}: {error}")
        return []

    return rows


def _comment_replies(
    client: InstagramClient,
    comment_id: str,
    first_page: dict[str, Any],
    config: InstagramEndpointConfig,
) -> Iterator[dict[str, Any]]:
    """Yield every reply in a thread, starting from the page expanded inline on the comment."""
    replies = first_page.get("data")
    yield from (reply for reply in (replies if isinstance(replies, list) else []) if isinstance(reply, dict))

    paging = first_page.get("paging") or {}
    after = (paging.get("cursors") or {}).get("after")
    if not (paging.get("next") and after):
        return

    url = client.build_url(
        f"{comment_id}/replies", {"fields": config.fields, "limit": str(PAGE_SIZE), "after": str(after)}
    )
    for page, _ in _iter_pages(client, url, MAX_PAGES_PER_PARENT):
        yield from page


def _media_insight_rows(
    client: InstagramClient,
    media: dict[str, Any],
    logger: FilteringBoundLogger,
) -> list[dict[str, Any]]:
    media_id = str(media["id"])
    product_type = str(media.get("media_product_type") or "")
    metrics = MEDIA_INSIGHT_METRICS.get(product_type, DEFAULT_MEDIA_INSIGHT_METRICS)
    media_timestamp = _normalize_timestamp(media.get("timestamp"))

    url = client.build_url(f"{media_id}/insights", {"metric": ",".join(metrics)})
    try:
        body = client.get(url)
    except InstagramBadRequestError as error:
        # Meta retires metrics per Graph version and rejects the whole request when one
        # of them doesn't apply to this post. Skip the post rather than the table.
        logger.warning(f"Instagram: skipping insights for media {media_id}: {error}")
        return []

    entries = body.get("data")
    entries = entries if isinstance(entries, list) else []

    rows: list[dict[str, Any]] = []
    for entry in entries:
        points = _insight_points(entry)
        if not points:
            continue
        rows.append(
            {
                "media_id": media_id,
                "media_timestamp": media_timestamp,
                "media_product_type": product_type or None,
                "metric": entry.get("name"),
                "period": entry.get("period"),
                "title": entry.get("title"),
                "description": entry.get("description"),
                # Media insights are lifetime totals, so there is exactly one point.
                "value": points[0].get("value"),
            }
        )

    return rows


def _media_insight_breakdown_rows(
    client: InstagramClient,
    media: dict[str, Any],
    logger: FilteringBoundLogger,
) -> list[dict[str, Any]]:
    media_id = str(media["id"])
    product_type = str(media.get("media_product_type") or "")
    media_timestamp = _normalize_timestamp(media.get("timestamp"))

    rows: list[dict[str, Any]] = []
    for metric, breakdown in MEDIA_INSIGHT_BREAKDOWNS.get(product_type, ()):
        if not client.has_request_budget():
            break

        url = client.build_url(f"{media_id}/insights", {"metric": metric, "breakdown": breakdown})
        try:
            body = client.get(url)
        except InstagramBadRequestError as error:
            # Meta refuses some breakdowns on old or deleted posts. Skip this pair only.
            logger.warning(f"Instagram: skipping {metric} by {breakdown} for media {media_id}: {error}")
            continue

        entries = body.get("data")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            for breakdown_value, value in _breakdown_points(entry):
                rows.append(
                    {
                        "media_id": media_id,
                        "media_timestamp": media_timestamp,
                        "media_product_type": product_type or None,
                        "metric": entry.get("name") or metric,
                        "breakdown": breakdown,
                        "breakdown_value": breakdown_value,
                        "period": entry.get("period"),
                        "title": entry.get("title"),
                        "description": entry.get("description"),
                        "value": value,
                    }
                )

    return rows


def _breakdown_points(entry: dict[str, Any]) -> list[tuple[str, Any]]:
    """Flatten `total_value.breakdowns[].results[]` into `(breakdown_value, value)` pairs."""
    total_value = entry.get("total_value")
    breakdowns = total_value.get("breakdowns") if isinstance(total_value, dict) else None

    points: list[tuple[str, Any]] = []
    for breakdown_set in breakdowns if isinstance(breakdowns, list) else []:
        results = breakdown_set.get("results") if isinstance(breakdown_set, dict) else None
        for result in results if isinstance(results, list) else []:
            dimension_values = result.get("dimension_values") if isinstance(result, dict) else None
            # Each request names one breakdown, so each result has one dimension value.
            if isinstance(dimension_values, list) and dimension_values:
                points.append((str(dimension_values[0]), result.get("value")))
    return points


def _insight_windows(
    since: int, until: int, window_days: int = ACCOUNT_INSIGHTS_WINDOW_DAYS
) -> list[tuple[int, int]]:  # nosemgrep: tuple-return-prefer-dataclass -- pre-existing, file moved
    """Split a range into windows Meta will accept (it rejects spans over 30 days)."""
    if until <= since:
        return []

    step = window_days * DAY_SECONDS
    windows: list[tuple[int, int]] = []
    start = since
    while start < until:
        end = min(start + step, until)
        windows.append((start, end))
        start = end
    return windows


def _account_insight_plan(
    client: InstagramClient,
    instagram_account_id: str,
    config: InstagramEndpointConfig,
    since: int,
    until: int,
) -> list[list[_InsightRequest]]:
    """Build the request plan as one group of requests per time window.

    Window-major, not metric-major: every metric for a window is fetched together so the
    rows for that window can be emitted in date order. Walking metric by metric instead
    would rewind the stream to the start of the range on each new metric, which breaks
    the ascending watermark the pipeline checkpoints after every batch.

    A window opens with its time series requests, then one `total_value` request per
    metric for each complete day in the window. A day that has not ended yet is left
    for the next sync.
    """
    path = _account_path(instagram_account_id, "insights")
    plan: list[list[_InsightRequest]] = []
    for window_since, window_until in _insight_windows(since, until):
        window = [
            _InsightRequest(
                metric=metric,
                url=client.build_url(
                    path,
                    {
                        "metric": metric,
                        "period": "day",
                        "metric_type": "time_series",
                        "since": str(window_since),
                        "until": str(window_until),
                    },
                ),
            )
            for metric in config.insight_time_series_metrics
        ]
        day_start = window_since
        while day_start + DAY_SECONDS <= window_until:
            day_end = day_start + DAY_SECONDS
            window.extend(
                _InsightRequest(
                    metric=metric,
                    url=client.build_url(
                        path,
                        {
                            "metric": metric,
                            "period": "day",
                            "metric_type": "total_value",
                            **({"breakdown": breakdown} if breakdown else {}),
                            "since": str(day_start),
                            "until": str(day_end),
                        },
                    ),
                    day_end=day_end,
                    breakdown=breakdown,
                )
                for metric, breakdown in config.insight_total_value_metrics
            )
            day_start = day_end
        # A trailing window shorter than a day has no requests when there is no time series.
        if window:
            plan.append(window)
    return plan


def _insight_row(
    instagram_account_id: str, request: _InsightRequest, entry: dict[str, Any], day: str, value: Any, **extra: Any
) -> dict[str, Any]:
    return {
        "instagram_account_id": instagram_account_id,
        "metric": entry.get("name") or request.metric,
        **extra,
        "period": entry.get("period"),
        "date": day,
        "value": value,
        "title": entry.get("title"),
        "description": entry.get("description"),
    }


def _breakdown_rows(instagram_account_id: str, request: _InsightRequest, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per breakdown value in a `total_value` entry requested with a `breakdown`."""
    total_value = entry.get("total_value")
    if not isinstance(total_value, dict) or request.day_end is None:
        return []
    breakdowns = total_value.get("breakdowns")
    day = datetime.fromtimestamp(request.day_end, UTC).isoformat()

    rows: list[dict[str, Any]] = []
    for breakdown in breakdowns if isinstance(breakdowns, list) else []:
        results = breakdown.get("results") if isinstance(breakdown, dict) else None
        for result in results if isinstance(results, list) else []:
            dimension_values = result.get("dimension_values") if isinstance(result, dict) else None
            if not isinstance(dimension_values, list) or not dimension_values:
                continue
            rows.append(
                _insight_row(
                    instagram_account_id,
                    request,
                    entry,
                    day,
                    result.get("value"),
                    breakdown=request.breakdown,
                    breakdown_value=",".join(str(value) for value in dimension_values),
                )
            )
    return rows


def _account_insight_rows(
    client: InstagramClient,
    instagram_account_id: str,
    config: InstagramEndpointConfig,
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    logger: FilteringBoundLogger,
    since: Optional[int],
) -> Iterator[list[dict[str, Any]]]:
    now = datetime.now(UTC)
    until = int(now.timestamp())
    # Clamp the (user-controlled) start date to Meta's retention horizon: a date like
    # `0001-01-01` would otherwise fan out into tens of thousands of empty 30-day windows.
    earliest = int((now - timedelta(days=MAX_INSIGHTS_LOOKBACK_DAYS)).timestamp())
    start = (
        max(since, earliest)
        if since is not None
        else int((now - timedelta(days=DEFAULT_INSIGHTS_LOOKBACK_DAYS)).timestamp())
    )
    # Start on a UTC day boundary so each `total_value` request covers one whole day. Step
    # back one more day: a `reach` point can move the watermark into a day whose totals
    # this table does not have yet.
    start = start - start % DAY_SECONDS - DAY_SECONDS

    plan = _account_insight_plan(client, instagram_account_id, config, start, until)

    resume_url = _resume_url(resumable_source_manager, logger, config.name)
    if resume_url is not None:
        # A window is identified by the URL of its first request.
        heads = [window[0].url for window in plan]
        if resume_url in heads:
            plan = plan[heads.index(resume_url) :]
        else:
            logger.warning(f"Instagram: saved {config.name} checkpoint is outside this run's window, restarting")

    # A metric Meta rejects once is rejected for every day, so stop asking for it.
    rejected_metrics: set[str] = set()

    for index, window in enumerate(plan):
        rows: list[dict[str, Any]] = []
        for request in window:
            if request.metric in rejected_metrics:
                continue
            if not client.has_request_budget():
                # Drop the part of the window fetched so far: emitting it would move the
                # watermark past days that are missing other metrics. The checkpoint saved
                # by the previous window already points here, so a resumed attempt fetches
                # this window again.
                return
            try:
                body = client.get(request.url)
            except (InstagramBadRequestError, InstagramPermissionError) as error:
                # `impressions` was retired in v22.0 and Meta rejects the whole request
                # for a metric the account can't serve. Drop the metric, keep the window.
                logger.warning(f"Instagram: skipping account insight metric '{request.metric}': {error}")
                rejected_metrics.add(request.metric)
                continue

            entries = body.get("data")
            entries = entries if isinstance(entries, list) else []

            for entry in entries:
                if request.breakdown is not None:
                    rows.extend(_breakdown_rows(instagram_account_id, request, entry))
                    continue
                for point in _insight_points(entry):
                    end_time = point.get("end_time")
                    if end_time is not None:
                        day = _normalize_timestamp(end_time)
                    elif request.day_end is not None:
                        day = datetime.fromtimestamp(request.day_end, UTC).isoformat()
                    else:
                        continue
                    rows.append(_insight_row(instagram_account_id, request, entry, day, point.get("value")))

        if rows:
            # Sorted so the batch is genuinely ascending by date, which is what
            # `sort_mode="asc"` promises the pipeline.
            rows.sort(key=lambda row: (str(row["date"]), str(row["metric"])))
            yield rows

        next_index = index + 1
        if next_index < len(plan):
            resumable_source_manager.save_state(InstagramResumeConfig(next_url=plan[next_index][0].url))


def _resume_url(
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    logger: FilteringBoundLogger,
    endpoint: str,
) -> Optional[str]:
    if not resumable_source_manager.can_resume():
        return None

    state = resumable_source_manager.load_state()
    if state is None or not state.next_url:
        return None

    logger.debug(f"Instagram: resuming {endpoint} from saved checkpoint")
    return state.next_url


def list_professional_accounts(
    access_token: str,
    api_version: str,
    logger: FilteringBoundLogger,
) -> list[dict[str, Any]]:
    """Every Instagram professional account reachable through the connected Facebook user's pages.

    A page with no linked professional account is skipped rather than offered as a choice that
    can never sync.

    Accounts owned by a Business portfolio stay invisible here even when the page really is linked:
    Meta omits `instagram_business_account` rather than erroring unless the token carries
    `business_management`, which this integration deliberately does not request. Syncing such an
    account works once its ID is known, so the account field also accepts an ID typed by hand.
    """
    client = InstagramClient(access_token=access_token, api_version=api_version, logger=logger)
    url = client.build_url("me/accounts", {"fields": PAGE_FIELDS, "limit": str(PAGE_SIZE)})

    accounts: list[dict[str, Any]] = []
    for pages, _ in _iter_pages(client, url, MAX_PAGES_PER_STREAM):
        for page in pages:
            linked = page.get("instagram_business_account")
            if not isinstance(linked, dict) or not linked.get("id"):
                continue
            accounts.append(
                {
                    "id": str(linked["id"]),
                    "username": linked.get("username"),
                    "name": linked.get("name"),
                    "page_name": page.get("name"),
                }
            )

    return accounts


def validate_credentials(
    access_token: str,
    api_version: str,
    logger: FilteringBoundLogger,
    instagram_account_id: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Probe the account node to confirm the token can read the chosen Instagram account."""
    account_id = (instagram_account_id or "").strip()
    if not account_id:
        return False, "Choose the Instagram account you want to sync."
    # The account ID is spliced straight into the Graph API path, so anything but the plain
    # numeric node ID could select a different object or inject extra path/query segments.
    if not _NUMERIC_ACCOUNT_ID.match(account_id):
        return False, _ACCOUNT_ID_NOT_NUMERIC_ERROR

    client = InstagramClient(access_token=access_token, api_version=api_version, logger=logger)

    try:
        body = client.get(client.build_url(_account_path(account_id), {"fields": "id,username"}))
    except InstagramAuthError:
        return False, "The Instagram connection has expired. Reconnect your Instagram account and try again."
    except InstagramPermissionError:
        return False, (
            "The Instagram connection is missing permissions this source needs. Reconnect it and grant "
            "access to your page, Instagram insights and comments."
        )
    except (InstagramRetryableError, InstagramRequestBudgetError):
        return False, "Instagram is busy or temporarily unavailable. Wait a few minutes and try again."
    except InstagramBadRequestError:
        return False, (
            "Instagram rejected the request for that account. Check the account is an Instagram "
            "professional account linked to your Facebook page, then try again."
        )
    except Exception as e:
        # Anything left is a transport failure or a bug on our side. The probe returns a message
        # rather than raising, so nothing above the source would record it otherwise.
        capture_exception(e)
        return (
            False,
            "PostHog couldn't check this Instagram connection. Reconnect your Instagram account and try again.",
        )

    if not body.get("id"):
        return False, "That account is not an Instagram professional account. Pick a different account."

    return True, None


def get_rows(
    access_token: str,
    api_version: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    instagram_account_id: str,
    start_date: Optional[str] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    config = INSTAGRAM_ENDPOINTS[endpoint]
    client = InstagramClient(access_token=access_token, api_version=api_version, logger=logger)

    since: Optional[int] = None
    if config.supports_time_window:
        if (
            should_use_incremental_field
            and db_incremental_field_last_value is not None
            and endpoint not in ENDPOINTS_REREAD_EVERY_SYNC
        ):
            since = _to_unix_seconds(db_incremental_field_last_value)
        if since is None:
            since = _to_unix_seconds(start_date)

    if endpoint == "account":
        yield from _account_row(client, instagram_account_id, config)
    elif config.edge == "insights":
        yield from _account_insight_rows(
            client=client,
            instagram_account_id=instagram_account_id,
            config=config,
            resumable_source_manager=resumable_source_manager,
            logger=logger,
            since=since,
        )
    elif config.child_edge is not None:
        yield from _fanout_rows(client, instagram_account_id, config, resumable_source_manager, logger)
    else:
        yield from _media_rows(client, instagram_account_id, config, resumable_source_manager, logger, since)


def instagram_source(
    access_token: str,
    api_version: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[InstagramResumeConfig],
    instagram_account_id: str,
    start_date: Optional[str] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    config = INSTAGRAM_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            access_token=access_token,
            api_version=api_version,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            instagram_account_id=instagram_account_id,
            start_date=start_date,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=config.primary_keys,
        sort_mode=config.sort_mode,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
