import re
import time
import datetime as dt
import threading
import dataclasses
import collections.abc
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

from django.db import OperationalError, close_old_connections

import requests
import structlog
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials as OAuthCredentials

from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.sources.common import credentials_service
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http import make_tracked_adapter
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.googlesearchconsole import (
    GoogleSearchConsoleSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.google_search_console.settings import (
    DEFAULT_SEARCH_TYPE,
    PROPERTY_SCHEMAS,
    SEARCH_ANALYTICS_SCHEMAS,
    split_schema_name,
)

logger = structlog.get_logger(__name__)

GSC_API_BASE = "https://searchconsole.googleapis.com/webmasters/v3"

# Two stacked Google-side limits affect Search Analytics result completeness:
#
# 1. `rowLimit` per request maxes at 25,000 (we use that here). Pagination via
#    `startRow` lets us page through more, but only up to limit (2).
# 2. There is a per-(property, date, dimension-set) cap of ~50,000 rows total
#    that Google will *ever* return, regardless of pagination. When hit, Google
#    sorts by clicks descending and silently drops the tail — no error, just a
#    truncated result.
#
# Impact by schema:
#   - by_date / by_country / by_device: tiny row counts, never sampled.
#   - by_query / by_page: typical sites unaffected; very large sites lose tail.
#   - by_query_page: cartesian over (query × page); hits the cap fastest. Top
#     50K rows by clicks are kept, the rest are dropped silently.
#
# Workarounds when sampling matters:
#   - Add a filter (e.g. country/device) to split a high-row table into smaller
#     buckets that each fit under the cap.
#   - Switch to Google's BigQuery bulk export (no row cap). Out of scope here;
#     would be a separate `_via_bigquery` source path.
#
# Separately, Google anonymizes queries from <100 unique users in a 2-3 month
# window. Those rows never appear in the API at all (but show up in chart
# totals). This is a privacy filter, independent of the 50K cap.
ROW_LIMIT = 25000

HISTORY_DAYS = 16 * 30  # Google retains ~16 months of Search Analytics data
FRESHNESS_LAG_DAYS = 3  # GSC publishes data with a 2-3 day lag
DEFAULT_DATA_STATE = "final"  # complete data only; the hourly table overrides this

# Search Analytics is rate-limited at 1,200 QPM per site and per user, plus a
# per-second (QPS) burst cap. Paginating day-by-day across ~16 months of history
# fires requests back-to-back and trips the QPS cap, which Google reports as an
# HTTP 403 (not 429) with domain `usageLimits`. These are transient — back off
# and retry rather than failing the whole job.
# Quotas: https://developers.google.com/webmaster-tools/limits#qps-quota
QUOTA_ERROR_REASONS = frozenset({"quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded"})
# dailyLimitExceeded resets at midnight, so let Temporal retry the activity instead of blocking inline.
DAILY_QUOTA_REASONS = frozenset({"dailyLimitExceeded"})
QUOTA_MAX_RETRIES = 5
QUOTA_BACKOFF_BASE_SECONDS = 2.0  # exponential: ~2, 4, 8, 16, 32s — QPS windows reset within seconds

# Proactive client-side throttle to stay under the per-site QPS burst cap before
# Google rejects us. Spaces consecutive requests to the same property; the limit
# is 1,200 QPM (20 QPS) but we leave headroom for the undocumented per-second
# burst cap. Per-process only — across workers the reactive backoff above and
# Temporal's activity retry handle the remainder.
MAX_REQUESTS_PER_SECOND_PER_SITE = 5.0
_MIN_REQUEST_INTERVAL_SECONDS = 1.0 / MAX_REQUESTS_PER_SECOND_PER_SITE
_throttle_lock = threading.Lock()
_next_request_at: dict[str, float] = {}


def _throttle(site_url: str) -> None:
    """Block until this site's next request slot, spacing calls under the QPS cap."""
    with _throttle_lock:
        now = time.monotonic()
        scheduled = max(now, _next_request_at.get(site_url, 0.0))
        _next_request_at[site_url] = scheduled + _MIN_REQUEST_INTERVAL_SECONDS
        wait = scheduled - now
    if wait > 0:
        time.sleep(wait)


class GoogleSearchConsoleQuotaExceededError(Exception):
    """Raised when Search Analytics quota stays exhausted after in-line retries.

    Deliberately NOT matched by `get_non_retryable_errors` so Temporal retries
    the activity later (the resumable source picks up from the last saved date),
    which is the right recovery for the longer 10-minute / daily load quotas. Its
    messages carry a `(retryable)` marker that `get_retryable_errors` matches, so
    the self-recovering failure is logged as a warning instead of tracked as noise.
    """


class GoogleSearchConsoleServerError(Exception):
    """Raised when a transient Google-side 5xx outlasts whatever inline retry budget the caller has.

    `list_sites`/`list_sitemaps` have no inline retry budget at all; `_query_search_analytics`
    raises this once its own `QUOTA_MAX_RETRIES` backoff is spent. Either way, a bare
    `raise_for_status()` would reach `get_non_retryable_errors`/error tracking as an unmarked
    HTTPError. Its messages carry a `(retryable)` marker that `get_retryable_errors`
    matches, so Temporal retries the activity and the self-recovering failure is logged as
    a warning instead of tracked as noise.
    """


class GoogleSearchConsoleNetworkError(Exception):
    """Raised when a network failure outlasts `_query_search_analytics`'s inline retry budget.

    Covers dropped connections, read timeouts, truncated bodies and token-refresh transport
    failures. Re-raising the original error would reach error tracking as an unmarked exception,
    even though Temporal retries the activity and the resumable source picks up from the last
    saved date. The message keeps the original error text and carries the `(retryable)` marker
    that `get_retryable_errors` matches.
    """


def _network_retries_exhausted(site_url: str, error: Exception) -> GoogleSearchConsoleNetworkError:
    return GoogleSearchConsoleNetworkError(
        f"Google Search Console network error querying Search Analytics for '{site_url}' after "
        f"{QUOTA_MAX_RETRIES} retries ({type(error).__name__}: {error}); retrying (retryable)"
    )


@dataclasses.dataclass
class GoogleSearchConsoleResumeConfig:
    current_date: str  # ISO date currently being fetched
    start_row: int  # next startRow within current_date


SEARCH_CONSOLE_UI_PREFIX = "https://search.google.com/"


def is_search_console_ui_url(site: str) -> bool:
    """True when the value addresses Search Console itself rather than one of the account's properties.

    ``normalize_site_url`` lifts the property out of a UI URL that carries a ``resource_id``.
    Whatever is left on ``search.google.com`` names no property and never will, so no amount of
    re-checking account access can make it validate.
    """
    return site.strip().lower().startswith(SEARCH_CONSOLE_UI_PREFIX)


_PASTED_QUOTES = "'\"`\u2018\u2019\u201c\u201d"

_DOMAIN_PROPERTY_PATTERN = re.compile(r"sc-domain\s*:(.*)", re.IGNORECASE | re.DOTALL)


def normalize_site_url(raw: str) -> str:
    """Coerce a user-entered property URL toward Google's canonical form.

    Search Console identifies a property as either ``https://example.com/`` (URL-prefix,
    trailing slash required) or ``sc-domain:example.com`` (domain). The API matches these
    strings byte-for-byte, but users routinely enter values that don't: a percent-encoded
    string copied from a URL bar (``sc-domain%3Aexample.com``), the full Search Console UI
    URL, a value still wrapped in the quotes it was copied with, or a URL-prefix property
    with the trailing slash dropped. Resolve the cases we can handle unambiguously and leave
    the rest untouched — a bare hostname (no scheme, no ``sc-domain:`` prefix) stays as-is
    because we can't tell which property type was meant.
    """
    site = raw.strip()
    # A value that opens with a quote was copied with its quotes. A quote elsewhere can belong
    # to a URL path, so only a leading one triggers the strip.
    if site[:1] in _PASTED_QUOTES:
        site = site.strip(_PASTED_QUOTES).strip()

    # The Search Console UI URL carries the property in its `resource_id` query param.
    if is_search_console_ui_url(site):
        resource_id = parse_qs(urlparse(site).query).get("resource_id")
        if resource_id:
            site = resource_id[0].strip()

    # Decode percent-encoding ('sc-domain%3A...', 'https%3A%2F%2F...%2F') copied from a URL.
    if "%" in site:
        site = unquote(site).strip()

    # Google lists domain properties as 'sc-domain:<lowercase domain>' and matches byte for byte.
    # Mobile keyboards capitalise the prefix, and domain names are case-insensitive, so rewrite it.
    # A domain name can't hold a quote, so a stray one (often the closing quote of a value copied
    # from one of our own error messages) is always safe to drop.
    domain_match = _DOMAIN_PROPERTY_PATTERN.fullmatch(site)
    if domain_match:
        domain = domain_match.group(1).strip().strip(_PASTED_QUOTES).rstrip("/").strip()
        return "sc-domain:" + domain.lower()

    # URL-prefix properties are canonically stored with a lowercase scheme and host and a
    # trailing slash. Schemes and hostnames are case-insensitive, so a value like
    # "Https://Example.com/" never matches Google's lowercase form on an exact lookup — lower
    # both (leaving the path alone, which can be case-sensitive) and add the trailing slash.
    parsed = urlparse(site)
    if parsed.scheme.lower() in ("http", "https"):
        site = urlunparse(parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower()))
        if not site.endswith("/"):
            site = site + "/"

    return site


def suggest_registered_site(site_url: str, registered: collections.abc.Iterable[str]) -> str | None:
    """Return the registered property an unmatched entry most likely meant, else None.

    ``normalize_site_url`` deliberately leaves a bare hostname (e.g. ``example.com``)
    untouched because it can't tell a URL-prefix property (``https://example.com/``) from
    a domain property (``sc-domain:example.com``). When such an entry matches no property,
    check whether either canonical form *is* registered and point the user at it, so a
    dead-end "not visible" error becomes "enter this exact value instead".

    A ``www.`` hostname, with or without a scheme, also matches the domain property of the bare
    domain, because that property covers every subdomain.

    A site's root URL entered where only its domain property is registered gets the domain
    property suggested. A URL with a path doesn't: the domain property covers the whole
    site, so syncing it would import more than the entry asked for.

    A domain property entered where only the site's root URL-prefix property is registered
    gets that URL-prefix property suggested.
    """
    if site_url.startswith("sc-domain:"):
        domain = site_url.removeprefix("sc-domain:").strip().strip("/").lower()
        if not domain:
            return None
        registered_set = set(registered)
        for scheme in ("https", "http"):
            for host in (domain, f"www.{domain}"):
                if f"{scheme}://{host}/" in registered_set:
                    return f"{scheme}://{host}/"
        return None
    parsed = urlparse(site_url)
    if parsed.scheme:
        if parsed.path not in ("", "/") or parsed.query or not parsed.hostname:
            return None
        registered_set = set(registered)
        host = parsed.hostname.lower()
        for domain in (host, host.removeprefix("www.")):
            if f"sc-domain:{domain}" in registered_set:
                return f"sc-domain:{domain}"
        return None
    host = site_url.strip().strip("/").lower()
    if not host:
        return None
    registered_set = set(registered)
    for candidate in (
        f"https://{host}/",
        f"http://{host}/",
        f"sc-domain:{host}",
        f"sc-domain:{host.removeprefix('www.')}",
    ):
        if candidate in registered_set:
            return candidate
    return None


def _backoff_sleep(attempt: int) -> None:
    """Sleep before the next retry: linear growth capped at 30s (2s, 4s, 6s, ...)."""
    time.sleep(min(2 * attempt, 30))


_MAX_INTEGRATION_FETCH_ATTEMPTS = 4


def _get_integration(integration_id: int, team_id: int) -> IntegrationRecord:
    """Fetch the OAuth ``Integration`` row, retrying a transient DB failure with backoff.

    Temporal activities run in a long-lived worker outside Django's request cycle, and this
    read happens lazily inside `get_rows` after the connection has often sat idle for minutes.
    A pooled Postgres connection can be closed server-side while idle, or the connection pooler
    can reject the query with a wait timeout (`query_wait_timeout`) when the pool is saturated.
    Both surface as a transient ``OperationalError`` that clears once a healthy connection is
    used. ``close_old_connections()`` evicts connections already known to be stale (and, after a
    failed query marks one unusable, drops it), so each attempt runs on a fresh connection; the
    short backoff also gives a saturated pool time to drain rather than retrying straight back
    into the same wait timeout. This read is idempotent, so repeating it is safe.
    A missing row raises ``IntegrationNotFound`` with the text "Integration not found: <id>".
    """
    attempt = 0
    while True:
        close_old_connections()
        try:
            return IntegrationManager.google_search_console.oauth.get(team_id, integration_id)
        except IntegrationNotFound as error:
            # A fixed text, because the error maps match on it. The SDK message is not part of its contract.
            raise IntegrationNotFound(f"Integration not found: {integration_id}") from error
        except OperationalError:
            attempt += 1
            if attempt >= _MAX_INTEGRATION_FETCH_ATTEMPTS:
                raise
            _backoff_sleep(attempt)


def _credentials(integration_id: int, team_id: int) -> OAuthCredentials:
    integration = _get_integration(integration_id, team_id)
    resolved = credentials_service.get_secrets(
        ["GOOGLE_SEARCH_CONSOLE_APP_CLIENT_ID", "GOOGLE_SEARCH_CONSOLE_APP_CLIENT_SECRET"]
    )
    return OAuthCredentials(
        token=None,
        refresh_token=integration.refresh_token,
        client_id=resolved["GOOGLE_SEARCH_CONSOLE_APP_CLIENT_ID"],
        client_secret=resolved["GOOGLE_SEARCH_CONSOLE_APP_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        # No `scopes=` on purpose. With a refresh-token grant, google-auth forwards the
        # requested scopes to Google's token endpoint, which rejects anything that isn't an
        # exact subset of what the original consent granted — surfacing as
        # "invalid_scope: Bad Request" and failing every sync/validation. Omitting it
        # refreshes with the originally-granted scopes (matching the Google Ads client). A
        # genuinely missing scope then shows up as a 403 on the sites call, which we map to
        # an actionable "reconnect" message instead.
    )


def google_search_console_session(integration_id: int, team_id: int) -> AuthorizedSession:
    creds = _credentials(integration_id, team_id)
    session = AuthorizedSession(creds)
    adapter = make_tracked_adapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def list_sites(session: AuthorizedSession) -> list[dict[str, Any]]:
    response = session.get(f"{GSC_API_BASE}/sites")
    response.raise_for_status()
    return response.json().get("siteEntry", [])


def list_sitemaps(session: AuthorizedSession, site_url: str) -> list[dict[str, Any]]:
    response = session.get(f"{GSC_API_BASE}/sites/{quote(site_url, safe='')}/sitemaps")
    response.raise_for_status()
    return response.json().get("sitemap", [])


def _is_quota_error(response: requests.Response) -> bool:
    """Whether a failed response is a transient rate-limit/quota error worth retrying.

    Google reports Search Analytics QPS/QPM exhaustion as a 403 with
    `error.errors[].domain == "usageLimits"` (not a 429), which is why the
    generic 403-is-fatal handling misfires. A genuine permission failure uses
    domain `global` with reason `forbidden`/`insufficientPermissions`.
    """
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError, TypeError):
        return False
    return any(e.get("domain") == "usageLimits" or e.get("reason") in QUOTA_ERROR_REASONS for e in errors)


def _is_daily_quota_error(response: requests.Response) -> bool:
    if response.status_code != 403:
        return False
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError, TypeError):
        return False
    return any(e.get("reason") in DAILY_QUOTA_REASONS for e in errors)


def _is_server_error(response: requests.Response) -> bool:
    """Whether a failed response is a transient Google-side 5xx worth retrying.

    Search Analytics intermittently returns 500/503 for a property even on a well-formed
    request. These clear on their own, so retry inline like a quota error rather than
    failing the sync on the first blip.
    """
    return response.status_code >= 500


def _is_transient_refresh_error(error: RefreshError) -> bool:
    """Whether an OAuth token-refresh failure is a transient server-side blip worth retrying.

    `AuthorizedSession` refreshes the access token before the Search Analytics request, so a
    failing token endpoint raises `RefreshError` from `session.post` before any response object
    exists — the 5xx handling on the response never sees it. google-auth flags 500/503/504/408/429
    (and JSON `server_error`/`temporarily_unavailable`) as retryable, but omits 502 from its
    retryable status codes, so a Bad Gateway from the token endpoint surfaces as a
    `RefreshError(retryable=False)` carrying an HTML error page. Treat those as transient too.
    Permanent failures (`invalid_grant`, `invalid_scope`) stay non-transient so they bubble up to
    `get_non_retryable_errors`.
    """
    if getattr(error, "retryable", False):
        return True
    message = str(error)
    return "502" in message and "Server Error" in message


def _quota_backoff_seconds(response: requests.Response, attempt: int) -> float:
    """Seconds to wait before retrying a quota error: honor `Retry-After`, else exponential."""
    retry_after = response.headers.get("Retry-After")
    if retry_after is not None:
        try:
            return float(retry_after)
        except ValueError:
            pass
    return QUOTA_BACKOFF_BASE_SECONDS * (2**attempt)


def _query_search_analytics(
    session: AuthorizedSession,
    site_url: str,
    start_date: str,
    end_date: str,
    dimensions: list[str],
    start_row: int,
    row_limit: int = ROW_LIMIT,
    data_state: str = DEFAULT_DATA_STATE,
    search_type: str = DEFAULT_SEARCH_TYPE,
) -> list[dict[str, Any]]:
    body = {
        "startDate": start_date,
        "endDate": end_date,
        "dimensions": dimensions,
        "rowLimit": row_limit,
        "startRow": start_row,
        "dataState": data_state,
        # Sent even for "web". That's Google's own default, so existing web tables are
        # unaffected, and the request stays explicit about which surface it reads.
        "type": search_type,
    }
    url = f"{GSC_API_BASE}/sites/{quote(site_url, safe='')}/searchAnalytics/query"

    for attempt in range(QUOTA_MAX_RETRIES + 1):
        _throttle(site_url)
        try:
            response = session.post(url, json=body)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as e:
            # A dropped connection (RemoteDisconnected / connection reset), a read timeout, or a
            # chunked response body cut off mid-read are all raised directly from `session.post`
            # itself: `stream=True` is never passed, so `requests` reads the whole body before
            # `post` returns, and a truncated chunked transfer surfaces here rather than later on
            # `response.json()`. None of the three is a `ConnectionError` subclass (`Timeout`
            # covers `ReadTimeout`; `ChunkedEncodingError` is a bare `RequestException`), so the
            # quota/5xx handling below never sees any of them, and the tracked adapter's retry
            # skips them because searchAnalytics.query is a POST. All three are transient, so
            # retry inline like a 5xx; once the inline budget is spent, raise it marked so
            # Temporal retries the activity (resuming from the last saved date).
            if attempt == QUOTA_MAX_RETRIES:
                raise _network_retries_exhausted(site_url, e) from e
            wait = QUOTA_BACKOFF_BASE_SECONDS * (2**attempt)
            logger.warning(
                "GSC request connection/timeout error, backing off",
                site_url=site_url,
                attempt=attempt,
                wait_seconds=wait,
            )
            time.sleep(wait)
            continue
        except RefreshError as e:
            # A transient 5xx from Google's OAuth token endpoint (notably a 502, which google-auth
            # doesn't count as retryable) is raised here while AuthorizedSession refreshes the access
            # token. It clears on its own, so retry inline like a 5xx; permanent failures
            # (invalid_grant / invalid_scope) bubble up so get_non_retryable_errors can stop the sync.
            if not _is_transient_refresh_error(e):
                raise
            if attempt == QUOTA_MAX_RETRIES:
                raise _network_retries_exhausted(site_url, e) from e
            wait = QUOTA_BACKOFF_BASE_SECONDS * (2**attempt)
            logger.warning(
                "GSC token refresh transient error, backing off",
                site_url=site_url,
                attempt=attempt,
                wait_seconds=wait,
            )
            time.sleep(wait)
            continue
        except TransportError as e:
            # Raised by AuthorizedSession's internal token-refresh request when the underlying
            # HTTP call itself fails (connection reset, proxy error, DNS failure, timeout) before
            # any response exists — google-auth wraps `requests.RequestException` in this class
            # rather than raising it directly, so it never reaches the ConnectionError/Timeout
            # handling above. Always a network-layer failure, same transient class, so retry
            # inline like a 5xx rather than crashing the activity on the first blip.
            if attempt == QUOTA_MAX_RETRIES:
                raise _network_retries_exhausted(site_url, e) from e
            wait = QUOTA_BACKOFF_BASE_SECONDS * (2**attempt)
            logger.warning(
                "GSC token refresh transport error, backing off",
                site_url=site_url,
                attempt=attempt,
                wait_seconds=wait,
            )
            time.sleep(wait)
            continue

        if response.ok:
            try:
                return response.json().get("rows", [])
            except requests.exceptions.ChunkedEncodingError as e:
                # The body streams via chunked transfer-encoding and can still be cut off
                # mid-read after a 200 with a good `response` object — a dropped connection
                # after headers rather than before, so it lands here instead of the
                # ConnectionError/Timeout handling above. Same transient class; retry inline,
                # then let Temporal retry the activity once the inline budget is spent.
                if attempt == QUOTA_MAX_RETRIES:
                    raise _network_retries_exhausted(site_url, e) from e
                wait = QUOTA_BACKOFF_BASE_SECONDS * (2**attempt)
                logger.warning(
                    "GSC response body truncated, backing off",
                    site_url=site_url,
                    attempt=attempt,
                    wait_seconds=wait,
                )
                time.sleep(wait)
                continue

        # Surface Google's real reason (e.g. usageLimits/quotaExceeded vs forbidden) —
        # raise_for_status() discards the body where that distinction lives.
        logger.warning(
            "GSC searchAnalytics.query failed",
            site_url=site_url,
            status_code=response.status_code,
            body=response.text,
        )

        if _is_daily_quota_error(response):
            raise GoogleSearchConsoleQuotaExceededError(
                f"Search Analytics daily quota for '{site_url}' exhausted; retrying at the activity level (retryable)"
            )

        # Quota (403 usageLimits / 429) and transient Google-side 5xx both clear on their own,
        # so retry inline with backoff. Permission / other client errors are fatal — let the
        # HTTPError bubble up so `get_non_retryable_errors` can match "403 Client Error" /
        # "401 Client Error".
        if not _is_quota_error(response) and not _is_server_error(response):
            response.raise_for_status()

        if attempt == QUOTA_MAX_RETRIES:
            if _is_server_error(response):
                # Still 5xx after the inline budget. A bare `raise_for_status()` here would reach
                # `get_non_retryable_errors`/error tracking as an unmarked HTTPError and get
                # reported as a bug even though Temporal retries it anyway (resuming from the last
                # saved date) — same reason `_property_rows` raises `GoogleSearchConsoleServerError`
                # for its own un-budgeted 5xx.
                raise GoogleSearchConsoleServerError(
                    f"Google Search Console server error querying Search Analytics for '{site_url}'; "
                    "retrying (retryable)"
                )
            raise GoogleSearchConsoleQuotaExceededError(
                f"Search Analytics quota for '{site_url}' still exhausted after {QUOTA_MAX_RETRIES} retries (retryable)"
            )

        wait = _quota_backoff_seconds(response, attempt)
        logger.warning(
            "GSC request failed, backing off",
            site_url=site_url,
            status_code=response.status_code,
            attempt=attempt,
            wait_seconds=wait,
        )
        time.sleep(wait)

    # Unreachable: the loop either returns, raises for status, or raises the quota error.
    raise GoogleSearchConsoleQuotaExceededError(f"Search Analytics quota for '{site_url}' exhausted (retryable)")


def _parse_api_datetime(value: Any) -> dt.datetime | None:
    """Parse an RFC 3339 timestamp from the API, returning None for anything unparseable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_int(value: Any) -> int:
    """Coerce an API counter to int. Google serializes int64 fields as JSON strings."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _row_to_dict(
    row: dict[str, Any],
    dimensions: list[str],
    iter_date: dt.date | None = None,
    search_type: str = DEFAULT_SEARCH_TYPE,
) -> dict[str, Any]:
    keys = row["keys"]
    out: dict[str, Any] = {dim: keys[i] if i < len(keys) else None for i, dim in enumerate(dimensions)}
    if "hour" in out:
        # The `hour` dimension comes back as an ISO-8601 offset date-time in Pacific time.
        out["hour"] = _parse_api_datetime(out["hour"])
    if "date" in out and out["date"] is not None:
        out["date"] = dt.date.fromisoformat(out["date"])
    elif "date" not in out and iter_date is not None:
        # Schemas that can't include `date` in dimensions (e.g. `searchAppearance`,
        # which Google refuses to group with any other dimension) still want a per-day
        # partition in the warehouse. The iterator already calls one day at a time, so
        # any row returned belongs to that day — inject it explicitly here.
        out["date"] = iter_date
    # Pin each metric to its numeric type. Google serializes an exact-zero `ctr`/`position` as a
    # JSON integer (`0`, not `0.0`), so a day where every row has zero clicks yields an all-int
    # column that the pipeline stores as int64. A later day's fractional rate then arrives as
    # double and can't cast into that int64 column, failing the sync until a full reset. Coercing
    # the rates to float (and the counts to int) keeps the stored Delta type stable across days.
    out["clicks"] = int(row.get("clicks", 0))
    out["impressions"] = int(row.get("impressions", 0))
    out["ctr"] = float(row.get("ctr", 0.0))
    out["position"] = float(row.get("position", 0.0))
    # Constant per table, but carried on the row so the per-type tables can be unioned.
    out["search_type"] = search_type
    return out


def _today() -> dt.date:
    return dt.date.today()


def _initial_start_date(today: dt.date, history_days: int = HISTORY_DAYS) -> dt.date:
    return today - dt.timedelta(days=history_days)


def _resolve_window(
    today: dt.date,
    db_incremental_field_last_value: Any,
    history_days: int = HISTORY_DAYS,
    end_lag_days: int = FRESHNESS_LAG_DAYS,
) -> tuple[dt.date, dt.date]:
    end_date = today - dt.timedelta(days=end_lag_days)
    if db_incremental_field_last_value is None:
        return _initial_start_date(today, history_days), end_date

    if isinstance(db_incremental_field_last_value, dt.datetime):
        last = db_incremental_field_last_value.date()
    elif isinstance(db_incremental_field_last_value, dt.date):
        last = db_incremental_field_last_value
    else:
        last = dt.date.fromisoformat(str(db_incremental_field_last_value)[:10])

    start = max(last, _initial_start_date(today, history_days))
    return start, end_date


def _iter_dates(start: dt.date, end: dt.date) -> collections.abc.Iterator[dt.date]:
    if start > end:
        return
    current = start
    while current <= end:
        yield current
        current += dt.timedelta(days=1)


def _site_to_dict(site: dict[str, Any]) -> dict[str, Any]:
    return {
        "siteUrl": site.get("siteUrl"),
        "permissionLevel": site.get("permissionLevel"),
    }


def _sitemap_to_dict(sitemap: dict[str, Any]) -> dict[str, Any]:
    # Booleans and counters are omitted by Google when they're false/zero. Filling them in
    # keeps the stored Delta column types stable across syncs, the same reason `_row_to_dict`
    # pins its metric types.
    return {
        "path": sitemap.get("path"),
        "type": sitemap.get("type"),
        "lastSubmitted": _parse_api_datetime(sitemap.get("lastSubmitted")),
        "lastDownloaded": _parse_api_datetime(sitemap.get("lastDownloaded")),
        "errors": _as_int(sitemap.get("errors", 0)),
        "warnings": _as_int(sitemap.get("warnings", 0)),
        "isPending": bool(sitemap.get("isPending", False)),
        "isSitemapsIndex": bool(sitemap.get("isSitemapsIndex", False)),
    }


def _sitemap_content_rows(sitemap: dict[str, Any]) -> list[dict[str, Any]]:
    # `indexed` is on the API response but marked deprecated ("do not use"), so it is not synced.
    return [
        {
            "path": sitemap.get("path"),
            "type": content.get("type"),
            "submitted": _as_int(content.get("submitted", 0)),
        }
        for content in sitemap.get("contents", [])
    ]


def _property_rows(
    config: GoogleSearchConsoleSourceConfig,
    resource_name: str,
    team_id: int,
) -> collections.abc.Iterator[list[dict[str, Any]]]:
    session = google_search_console_session(config.google_search_console_integration_id, team_id)

    try:
        if resource_name == "sites":
            rows = [_site_to_dict(site) for site in list_sites(session)]
        else:
            sitemaps = list_sitemaps(session, normalize_site_url(config.site_url))
            if resource_name == "sitemaps":
                rows = [_sitemap_to_dict(sitemap) for sitemap in sitemaps]
            else:
                rows = [row for sitemap in sitemaps for row in _sitemap_content_rows(sitemap)]
    except requests.HTTPError as e:
        # `list_sites` and `list_sitemaps` call `raise_for_status` directly, so a spent quota
        # arrives here as a bare "403 Client Error". `get_non_retryable_errors` matches that
        # string and the table is disabled, even though the quota refills on its own. Google
        # answers a spent quota and a real permission failure with the same status, and only the
        # body separates them, which is what `_is_quota_error` reads. A real permission failure
        # still raises unchanged, so it keeps disabling the table as before.
        if e.response is not None and _is_quota_error(e.response):
            raise GoogleSearchConsoleQuotaExceededError(
                f"Search Console quota exhausted while listing {resource_name}; the next sync picks it up (retryable)"
            ) from e
        # A transient Google-side 5xx, same class `_query_search_analytics` retries inline — these
        # two calls have no inline retry budget of their own, so mark it the same way rather than
        # letting a bare HTTPError fall through and get logged as an exception.
        if e.response is not None and _is_server_error(e.response):
            raise GoogleSearchConsoleServerError(
                f"Google Search Console server error while listing {resource_name}; retrying (retryable)"
            ) from e
        raise
    except RefreshError as e:
        # `list_sites`/`list_sitemaps` call out through `AuthorizedSession`, which refreshes the
        # access token first — a failing token endpoint raises here before any response exists, the
        # same OAuth-refresh class `_query_search_analytics` retries inline. These two calls have no
        # inline retry budget of their own, so mark a transient failure (e.g. the token endpoint's own
        # 502) the same way rather than letting a bare RefreshError fall through and get logged as an
        # exception. A permanent failure (invalid_grant/invalid_scope) still raises unchanged, so it
        # keeps reaching `get_non_retryable_errors`.
        if _is_transient_refresh_error(e):
            raise GoogleSearchConsoleServerError(
                f"Google Search Console server error refreshing credentials while listing {resource_name}; "
                "retrying (retryable)"
            ) from e
        raise

    if rows:
        yield rows


def _property_source(
    config: GoogleSearchConsoleSourceConfig,
    resource_name: str,
    team_id: int,
) -> SourceResponse:
    return SourceResponse(
        name=NamingConvention.normalize_identifier(resource_name),
        items=lambda: _property_rows(config, resource_name, team_id),
        primary_keys=list(PROPERTY_SCHEMAS[resource_name]["primary_key"]),
        # A snapshot of the current state, with no timestamp to order or partition on.
        # Google documents no ordering for either list endpoint, so no sort mode is declared.
        sort_mode=None,
    )


def google_search_console_source(
    config: GoogleSearchConsoleSourceConfig,
    resource_name: str,
    team_id: int,
    resumable_source_manager: ResumableSourceManager[GoogleSearchConsoleResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    if resource_name in PROPERTY_SCHEMAS:
        return _property_source(config, resource_name, team_id)

    base_name, search_type = split_schema_name(resource_name)
    if base_name not in SEARCH_ANALYTICS_SCHEMAS:
        raise ValueError(f"Unknown Google Search Console schema: {resource_name}")

    schema = SEARCH_ANALYTICS_SCHEMAS[base_name]
    if search_type != DEFAULT_SEARCH_TYPE and schema.get("web_only"):
        raise ValueError(f"Google Search Console schema {base_name} is only available for web search")

    dimensions = schema["dimensions"]
    primary_keys = list(schema["primary_key"])
    data_state = schema.get("data_state", DEFAULT_DATA_STATE)
    history_days = schema.get("history_days", HISTORY_DAYS)
    end_lag_days = schema.get("end_lag_days", FRESHNESS_LAG_DAYS)
    ignore_watermark = schema.get("ignore_incremental_watermark", False)

    # Match the canonicalization done at validation time so a property that validated (e.g. a
    # percent-encoded or trailing-slash-less entry) resolves to the same string Google expects.
    site_url = normalize_site_url(config.site_url)

    name = NamingConvention.normalize_identifier(resource_name)

    def get_rows() -> collections.abc.Iterator[list[dict[str, Any]]]:
        today = _today()
        start_date, end_date = _resolve_window(
            today,
            db_incremental_field_last_value if (should_use_incremental_field and not ignore_watermark) else None,
            history_days=history_days,
            end_lag_days=end_lag_days,
        )

        resume_date: str | None = None
        resume_start_row = 0
        if resumable_source_manager.can_resume():
            resume = resumable_source_manager.load_state()
            if resume is not None:
                resume_date = resume.current_date
                resume_start_row = resume.start_row

        session = google_search_console_session(config.google_search_console_integration_id, team_id)

        if "searchAppearance" in dimensions:
            # A property without rich results never gets a watermark, so the walk below would make one
            # slow call per day of the full history. One call over the window says whether any day has rows.
            probe_start = max(start_date.isoformat(), resume_date or "")
            probe_end = end_date.isoformat()
            if probe_start > probe_end:
                return
            if probe_start < probe_end and not _query_search_analytics(
                session=session,
                site_url=site_url,
                start_date=probe_start,
                end_date=probe_end,
                dimensions=dimensions,
                start_row=0,
                data_state=data_state,
                search_type=search_type,
            ):
                return

        for current in _iter_dates(start_date, end_date):
            iso = current.isoformat()
            # Skip past dates already fully fetched on resume.
            if resume_date is not None and iso < resume_date:
                continue

            start_row = resume_start_row if (resume_date is not None and iso == resume_date) else 0

            while True:
                # A safe point keeps the cursor saved after the last yield. The source holds no rows here.
                resumable_source_manager.safe_point()
                rows = _query_search_analytics(
                    session=session,
                    site_url=site_url,
                    start_date=iso,
                    end_date=iso,
                    dimensions=dimensions,
                    start_row=start_row,
                    data_state=data_state,
                    search_type=search_type,
                )
                if not rows:
                    break

                yield [_row_to_dict(row, dimensions, iter_date=current, search_type=search_type) for row in rows]

                next_start_row = start_row + len(rows)
                if len(rows) < ROW_LIMIT:
                    # Advance to the next date; persist its starting state so a restart
                    # picks up at the next date with start_row=0.
                    next_iso = (current + dt.timedelta(days=1)).isoformat()
                    resumable_source_manager.save_state(
                        GoogleSearchConsoleResumeConfig(current_date=next_iso, start_row=0)
                    )
                    break

                resumable_source_manager.save_state(
                    GoogleSearchConsoleResumeConfig(current_date=iso, start_row=next_start_row)
                )
                start_row = next_start_row

            # Once we've moved past the resume date, the resume offset no longer applies.
            resume_date = None
            resume_start_row = 0

    return SourceResponse(
        name=name,
        items=get_rows,
        primary_keys=primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="day",
        partition_keys=["date"],
    )
