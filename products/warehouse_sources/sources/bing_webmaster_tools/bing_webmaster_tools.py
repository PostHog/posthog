import re
import json
import datetime as dt
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import requests
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.bing_webmaster_tools.settings import BASE_URL, ENDPOINT_CONFIGS
from products.warehouse_sources.sources.sdk import (
    RetryableHTTPError,
    SourceResponse,
    make_tracked_session,
    vendor_retry,
)
from products.warehouse_sources.sources.sdk.internals import NamingConvention

REQUEST_TIMEOUT_SECONDS = 60

# Credential validation runs synchronously on a web worker during source setup, so bound it more
# tightly than a background sync request.
VALIDATION_TIMEOUT_SECONDS = 30

# Caps how many near-miss sites one error names, so an account with many verified paths on one host
# doesn't produce an unreadable message.
MAX_SUGGESTED_SITES = 3

# `page_query_stats` sends one GetPageQueryStats request per top page, and GetPageStats can list
# hundreds of pages for a busy site. Only the pages with the most clicks are fanned out, so one
# table cannot use up the per-key quota that every other table of the source shares.
MAX_PAGE_QUERY_STATS_PAGES = 100

# `url_links` sends GetUrlLinks once per page of results for each linked page, so it is capped the
# same way: only the site's pages with the most inbound links, and a bounded number of result pages
# for each one. The GetLinkCounts walk that ranks the pages is bounded too, so one sync cannot spend
# the per-key quota on ranking alone.
MAX_URL_LINKS_PAGES = 100
MAX_URL_LINKS_RESULT_PAGES = 10
MAX_URL_LINKS_RANKING_PAGES = 100

# ThrottleUser counts requests per API key and ThrottleIP per caller address. Neither fault says
# when its window resets, and an immediate retry only spends more of the same quota. Wait this long
# before the next activity attempt instead (the activity clamps it to its own maximum).
THROTTLE_FAULTS = ("ThrottleUser", "ThrottleIP")
THROTTLE_RETRY_AFTER_SECONDS = 60 * 60

# The part of a non-JSON body that its error quotes, so the error shows what Bing sent.
NON_JSON_BODY_EXCERPT_CHARS = 200


class BingWebmasterToolsError(Exception):
    """API-level failure carrying the ApiFault ``Message`` (e.g. InvalidApiKey, NotAuthorized).

    The fault message is part of the exception text so ``get_non_retryable_errors`` can match on
    it. Faults not in that map (e.g. throttling) stay retryable at the activity level.
    """


class BingWebmasterToolsThrottledError(BingWebmasterToolsError, RetryableHTTPError):
    """A ThrottleUser or ThrottleIP fault.

    Its `retry_after` is longer than `vendor_retry` waits in process, so the request is not sent
    again in this attempt, and the activity defers its next attempt by that much.
    """


class BingWebmasterToolsNonJSONError(BingWebmasterToolsError):
    """A response whose body is not JSON, often an empty body.

    Bing sends these now and then for calls that succeed on the next try, so `_request_payload`
    retries them in process. Per-page calls can also get one for a page that Bing refuses every time.
    """


# The API key rides the `apikey` query param, so it ends up in the request URL that
# `raise_for_status()` embeds in its message. Redact it so the key never reaches stored errors.
_APIKEY_RE = re.compile(r"([?&]apikey=)[^&\s]+", re.IGNORECASE)

# WCF JSON date, e.g. `/Date(1316156400000-0700)/`: milliseconds since the Unix epoch (UTC),
# optionally followed by the local UTC offset the value was recorded in.
_WCF_DATE_RE = re.compile(r"^/Date\((-?\d+)(?:([+-])(\d{2})(\d{2}))?\)/$")


def _redact_api_key(text: str) -> str:
    return _APIKEY_RE.sub(r"\1REDACTED", text)


def parse_wcf_date(value: Any) -> dt.date | None:
    """Parse a WCF JSON date into the calendar date the API meant.

    The milliseconds are the UTC epoch instant of local midnight, so the embedded offset must be
    applied before truncating to a date; dropping it would shift dates recorded in timezones east
    of UTC onto the previous day. Returns None for anything unparseable.
    """
    if not isinstance(value, str):
        return None
    match = _WCF_DATE_RE.match(value.strip())
    if match is None:
        return None
    moment = dt.datetime.fromtimestamp(int(match.group(1)) / 1000, tz=dt.UTC)
    if match.group(2) is not None:
        sign = 1 if match.group(2) == "+" else -1
        moment += sign * dt.timedelta(hours=int(match.group(3)), minutes=int(match.group(4)))
    return moment.date()


def _api_fault_message(response: requests.Response) -> str | None:
    """Extract the ApiFault ``Message`` (e.g. "InvalidApiKey") from an error body, if present."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    for candidate in (body, body.get("d")):
        if isinstance(candidate, dict):
            message = candidate.get("Message")
            if isinstance(message, str) and message:
                return message
    return None


def _non_json_error(method: str, response: requests.Response) -> BingWebmasterToolsNonJSONError:
    content_type = response.headers.get("Content-Type") or "none"
    excerpt = _redact_api_key(response.text[:NON_JSON_BODY_EXCERPT_CHARS])
    return BingWebmasterToolsNonJSONError(
        f"Bing Webmaster Tools {method} returned a non-JSON response "
        f"(status {response.status_code}, Content-Type {content_type}, body {excerpt!r})"
    )


def _fetch_payload(
    session: requests.Session,
    api_key: str,
    method: str,
    params: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> Any:
    try:
        response = session.get(
            f"{BASE_URL}/{method}",
            params={"apikey": api_key, **(params or {})},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        # Connection and timeout errors embed the full request URL (including `apikey`) in their
        # message, and `str(error)` ends up in logs and the schema's stored error. Re-raise the
        # same type with the key redacted; preserving the type keeps retry classification intact.
        raise type(exc)(_redact_api_key(str(exc))) from None

    if not response.ok:
        fault = _api_fault_message(response)
        if fault is not None:
            message = f"Bing Webmaster Tools {method} failed with status {response.status_code}: {fault}"
            if fault.rstrip().endswith(THROTTLE_FAULTS):
                raise BingWebmasterToolsThrottledError(
                    message, status=response.status_code, retry_after=THROTTLE_RETRY_AFTER_SECONDS
                )
            raise BingWebmasterToolsError(message)
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            # Keep the `... for url: https://ssl.bing.com` shape intact for non-retryable matching,
            # with the key redacted out of the embedded URL.
            raise requests.HTTPError(_redact_api_key(str(exc)), response=exc.response) from None

    try:
        payload = response.json()
    except ValueError:
        raise _non_json_error(method, response) from None

    # Successful responses wrap the result in WCF's `d` envelope: `{"d": [...]}`.
    return payload.get("d") if isinstance(payload, dict) else None


# `suspend_adapter=False`: the status handling in `_fetch_payload` doesn't raise `RetryableHTTPError`,
# so suspending the adapter's own 429/5xx retries would drop that coverage. The decorator only
# adds retry for `NETWORK_ERRORS` (e.g. `ChunkedEncodingError` from a chunked response that gets
# cut off mid-stream), which the adapter never retries: the body is read lazily, after urllib3's
# own retry loop around connecting and the headers has already returned.
@vendor_retry(suspend_adapter=False, retry_on=(BingWebmasterToolsNonJSONError,))
def _request_payload(
    session: requests.Session,
    api_key: str,
    method: str,
    params: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> Any:
    return _fetch_payload(session, api_key, method, params, timeout)


# Without the non-JSON retry: a per-page call skips a page that Bing refuses with a non-JSON body,
# and credential validation runs on a web worker, so neither sends the same request again for one.
@vendor_retry(suspend_adapter=False)
def _request_payload_once_on_non_json(
    session: requests.Session,
    api_key: str,
    method: str,
    params: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> Any:
    return _fetch_payload(session, api_key, method, params, timeout)


def _request(
    session: requests.Session,
    api_key: str,
    method: str,
    params: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
    retry_non_json: bool = True,
) -> list[dict[str, Any]]:
    fetch = _request_payload if retry_non_json else _request_payload_once_on_non_json
    data = fetch(session, api_key, method, params, timeout)
    if not isinstance(data, list):
        raise BingWebmasterToolsError(f"Bing Webmaster Tools {method} returned an unexpected response shape")
    return [item for item in data if isinstance(item, dict)]


def _site_key(url: str) -> str:
    """Comparison key for site URLs: hosts are case-insensitive and Bing usually lists sites with a
    trailing slash, so compare lowercased and without one."""
    return url.strip().rstrip("/").lower()


def verified_sites_for_host(filter_url: str, verified: list[str]) -> list[str]:
    """The verified sites a bare-hostname filter entry could mean, in the order Bing lists them.

    Bing lists every site with a scheme (e.g. ``https://example.com/``), so an entry that omits the
    scheme (``example.com``) matches nothing on the scheme-sensitive site key even when that host is
    verified. Returns empty for an entry that already carries a scheme, since that one is matched
    exactly."""
    stripped = filter_url.strip()
    if not stripped or "://" in stripped:
        return []
    host = stripped.strip("/").lower()
    if not host:
        return []
    return [url for url in verified if urlparse(url).netloc.lower() == host]


def _loose_host(url: str) -> str:
    """Host without scheme, port or a leading ``www.``, so near-misses such as ``https://www.example.com``
    against ``http://example.com/`` or ``https://example.com/blog/`` compare equal."""
    stripped = url.strip()
    host = (urlparse(stripped if "://" in stripped else f"//{stripped}").hostname or "").lower()
    return host.removeprefix("www.")


def _quoted(urls: list[str]) -> str:
    return " and ".join(repr(url) for url in urls[:MAX_SUGGESTED_SITES])


def _missing_site_hint(entry: str, sites: list[dict[str, Any]], verified: list[str]) -> str | None:
    """Point a filter entry that matched no verified site at what the account actually lists: the
    same site still awaiting ownership verification, or verified sites on the same host."""
    unverified = [url for site in sites if not site.get("IsVerified") and isinstance(url := site.get("Url"), str)]
    host = _loose_host(entry)
    awaiting = [url for url in unverified if _site_key(url) == _site_key(entry)]
    if not awaiting and host:
        candidates = verified_sites_for_host(entry, verified) or [url for url in verified if _loose_host(url) == host]
        if candidates:
            return f"For '{entry}', your account has {_quoted(candidates)}."
        awaiting = [url for url in unverified if _loose_host(url) == host]
    if awaiting:
        return f"Bing hasn't verified {_quoted(awaiting)} on your account yet. Verify ownership in Bing Webmaster Tools first."
    return None


def parse_site_urls(raw: str | None) -> list[str]:
    """Parse the optional site filter field: one URL per line, blanks skipped, duplicates dropped."""
    if not raw:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        key = _site_key(stripped)
        if key in seen:
            continue
        seen.add(key)
        urls.append(stripped)
    return urls


def select_site_urls(sites: list[dict[str, Any]], site_url_filters: list[str]) -> list[str]:
    """Pick the verified site URLs to sync, honoring the user's optional filter list.

    Stats calls against unverified sites fail, so only verified sites are eligible. A filter entry
    matching no verified site raises: a silent skip would read as "synced fine, zero rows" for a
    site the user explicitly asked for.
    """
    verified = [url for site in sites if site.get("IsVerified") and (url := site.get("Url"))]
    if not site_url_filters:
        return verified

    by_key = {_site_key(url): url for url in verified}
    selected: list[str] = []
    missing: list[str] = []
    for filter_url in site_url_filters:
        matched = by_key.get(_site_key(filter_url))
        if matched is None:
            # A bare hostname misses the scheme-sensitive key even when Bing verified that exact
            # host. Resolve it when the host names one verified site; leave it missing when it
            # names several, rather than guessing which scheme the user meant.
            candidates = verified_sites_for_host(filter_url, verified)
            matched = candidates[0] if len(candidates) == 1 else None
        if matched is None:
            missing.append(filter_url)
        elif matched not in selected:
            # Two spellings of the same site (e.g. "example.com" and "https://example.com/")
            # resolve to one registered URL; syncing it twice would seed duplicate primary keys.
            selected.append(matched)
    if missing:
        hints = " ".join(hint for entry in missing if (hint := _missing_site_hint(entry, sites, verified)))
        raise ValueError(
            f"These site URLs are not verified sites on the connected account: {', '.join(missing)}. "
            f"{hints + ' ' if hints else ''}"
            "Enter each site exactly as Bing Webmaster Tools lists it, or clear the field to sync "
            "every verified site."
        )
    return selected


def _site_row(site: dict[str, Any]) -> dict[str, Any]:
    # AuthenticationCode and DnsVerificationCode are site-ownership verification tokens with no
    # analytics value, so they stay out of the warehouse.
    return {"url": site.get("Url"), "is_verified": bool(site.get("IsVerified", False))}


def _normalized_row(item: dict[str, Any], site_url: str) -> dict[str, Any]:
    row = {NamingConvention.normalize_identifier(key): value for key, value in item.items() if key != "__type"}
    row["site_url"] = site_url
    return row


def _stats_row(item: dict[str, Any], site_url: str) -> dict[str, Any] | None:
    """Turn one API stats object into a row: snake_case keys, parsed date, stamped site URL.

    Keys are normalized with the same convention the pipeline applies to column names, so the
    declared primary/partition keys match the yielded rows exactly. `date` is part of every stats
    table's primary key, so it is indexed directly: a missing field is a structural API change that
    should fail loudly, while a present-but-malformed value skips the row so a null key never flows
    into the merge.
    """
    row = _normalized_row(item, site_url)
    date = parse_wcf_date(row["date"])
    if date is None:
        return None
    row["date"] = date
    return row


def _stats_rows(
    items: list[dict[str, Any]], site_url: str, endpoint: str, logger: FilteringBoundLogger
) -> list[dict[str, Any]]:
    rows = []
    dropped = 0
    for item in items:
        row = _stats_row(item, site_url)
        if row is None:
            dropped += 1
        else:
            rows.append(row)
    if dropped:
        logger.warning(
            "Dropped Bing Webmaster Tools rows with unparseable dates",
            endpoint=endpoint,
            site_url=site_url,
            dropped=dropped,
        )
    return rows


def _url_rows(items: list[dict[str, Any]], site_url: str) -> list[dict[str, Any]]:
    # `url` is part of the primary key, so entries without one are skipped.
    return [_normalized_row(item, site_url) for item in items if item.get("Url")]


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _top_pages(page_stats: list[dict[str, Any]], limit: int) -> list[str]:
    """The `limit` pages with the most clicks over the window, then the most impressions.

    GetPageStats has one row per page and date, so totals are summed per page. Ties keep the order
    Bing lists the pages in.
    """
    totals: dict[str, tuple[int, int]] = {}
    for item in page_stats:
        page = item.get("Query")
        if not isinstance(page, str) or not page:
            continue
        clicks, impressions = totals.get(page, (0, 0))
        totals[page] = (clicks + _count(item.get("Clicks")), impressions + _count(item.get("Impressions")))
    return sorted(totals, key=lambda page: totals[page], reverse=True)[:limit]


def _is_rejected_page(exc: BingWebmasterToolsError) -> bool:
    """Whether Bing refused a per-page call for a page that another call just listed.

    GetPageStats and GetPageQueryStats can disagree about which of a site's pages are valid: Bing
    rejects some pages GetPageStats itself just listed, either with an ApiFault or with a non-JSON
    (often empty) body for that one page. Callers skip that one page rather than losing every other
    page's rows to a page Bing won't serve. `_fetch_payload` appends the fault message verbatim
    (observed as the API's own "ERROR!!! InvalidUrl" wording), so anchor on the suffix rather than a
    bare substring match that could also catch an unrelated fault mentioning a URL.
    """
    return isinstance(exc, BingWebmasterToolsNonJSONError) or str(exc).endswith("InvalidUrl")


def _page_query_stats_batches(
    session: requests.Session, api_key: str, site_url: str, logger: FilteringBoundLogger
) -> Iterator[list[dict[str, Any]]]:
    """Fan out GetPageQueryStats over the site's top pages, as listed by GetPageStats."""
    page_stats = _request(session, api_key, "GetPageStats", {"siteUrl": site_url})
    for page in _top_pages(page_stats, MAX_PAGE_QUERY_STATS_PAGES):
        # The JSON endpoint documents `page` as a quoted JSON string literal, unlike `siteUrl`.
        try:
            items = _request(
                session,
                api_key,
                "GetPageQueryStats",
                {"siteUrl": site_url, "page": json.dumps(page)},
                retry_non_json=False,
            )
        except BingWebmasterToolsError as exc:
            if not _is_rejected_page(exc):
                raise
            logger.warning("Bing Webmaster Tools rejected a page", site_url=site_url, page=page, reason=str(exc))
            continue
        rows = _stats_rows(items, site_url, "page_query_stats", logger)
        for row in rows:
            row["page"] = page
        if rows:
            yield rows


def _paged_items(
    session: requests.Session,
    api_key: str,
    method: str,
    items_key: str,
    params: dict[str, str],
    max_pages: int | None = None,
    logger: FilteringBoundLogger | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Walk a method that pages through `{items_key: [...], "TotalPages": n}` with a zero-based `page`."""
    page = 0
    while True:
        data = _request_payload(session, api_key, method, {**params, "page": str(page)})
        items = data.get(items_key) if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise BingWebmasterToolsError(f"Bing Webmaster Tools {method} returned an unexpected response shape")
        yield [item for item in items if isinstance(item, dict)]
        page += 1
        total_pages = data.get("TotalPages")
        if not items or not isinstance(total_pages, int) or page >= total_pages:
            return
        if max_pages is not None and page >= max_pages:
            if logger is not None:
                logger.warning(
                    "Bing Webmaster Tools page cap reached", method=method, max_pages=max_pages, total_pages=total_pages
                )
            return


def _link_count_batches(session: requests.Session, api_key: str, site_url: str) -> Iterator[list[dict[str, Any]]]:
    for links in _paged_items(session, api_key, "GetLinkCounts", "Links", {"siteUrl": site_url}):
        rows = _url_rows(links, site_url)
        if rows:
            yield rows


def _top_linked_pages(
    session: requests.Session, api_key: str, site_url: str, limit: int, logger: FilteringBoundLogger
) -> list[str]:
    """The `limit` pages with the most inbound links, as GetLinkCounts counts them. Ties keep Bing's order."""
    counts: dict[str, int] = {}
    for links in _paged_items(
        session,
        api_key,
        "GetLinkCounts",
        "Links",
        {"siteUrl": site_url},
        max_pages=MAX_URL_LINKS_RANKING_PAGES,
        logger=logger.bind(site_url=site_url),
    ):
        for link in links:
            url = link.get("Url")
            if isinstance(url, str) and url and url not in counts:
                counts[url] = _count(link.get("Count"))
    if len(counts) > limit:
        logger.info(
            "Bing Webmaster Tools url_links keeps only the most linked pages",
            site_url=site_url,
            linked_pages=len(counts),
            kept=limit,
        )
    return sorted(counts, key=lambda url: counts[url], reverse=True)[:limit]


def _url_link_rows(
    details: list[dict[str, Any]], page: str, site_url: str, seen: set[tuple[str, str]]
) -> list[dict[str, Any]]:
    rows = []
    for detail in details:
        url = detail.get("Url")
        if not isinstance(url, str) or not url:
            continue
        # `anchor_text` is part of the primary key, so a missing one becomes "" rather than null.
        anchor_text = detail.get("AnchorText")
        anchor_text = anchor_text if isinstance(anchor_text, str) else ""
        # The same referring link can show up on more than one page of results.
        if (url, anchor_text) in seen:
            continue
        seen.add((url, anchor_text))
        rows.append({"page": page, "url": url, "anchor_text": anchor_text, "site_url": site_url})
    return rows


def _url_link_batches(
    session: requests.Session, api_key: str, site_url: str, logger: FilteringBoundLogger
) -> Iterator[list[dict[str, Any]]]:
    """Fan out GetUrlLinks over the site's top linked pages, as listed by GetLinkCounts."""
    for page in _top_linked_pages(session, api_key, site_url, MAX_URL_LINKS_PAGES, logger):
        seen: set[tuple[str, str]] = set()
        # Like `page` on GetPageQueryStats, the JSON endpoint documents `link` as a quoted JSON string literal.
        params = {"siteUrl": site_url, "link": json.dumps(page)}
        result_pages_read = 0
        try:
            for details in _paged_items(
                session,
                api_key,
                "GetUrlLinks",
                "Details",
                params,
                max_pages=MAX_URL_LINKS_RESULT_PAGES,
                logger=logger.bind(site_url=site_url, page=page),
            ):
                result_pages_read += 1
                rows = _url_link_rows(details, page, site_url, seen)
                if rows:
                    yield rows
        except BingWebmasterToolsError as exc:
            # Only an explicit InvalidUrl fault on the first result page marks the page as one Bing
            # won't serve. Anything else fails the sync: this table is a full refresh, so a skipped
            # page would drop its links from the warehouse.
            if result_pages_read > 0 or not str(exc).endswith("InvalidUrl"):
                raise
            logger.warning("Bing Webmaster Tools rejected a page", site_url=site_url, page=page, reason=str(exc))


def get_rows(
    api_key: str,
    endpoint: str,
    site_urls_raw: str | None,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    config = ENDPOINT_CONFIGS[endpoint]
    # One session reused across every call so urllib3 keeps the connection alive. `redact_values`
    # masks the API key wherever the tracked transport logs or samples the request URL.
    session = make_tracked_session(redact_values=(api_key,))
    sites = _request(session, api_key, "GetUserSites")

    if not config.per_site:
        rows = [_site_row(site) for site in sites if site.get("Url")]
        if rows:
            yield rows
        return

    for site_url in select_site_urls(sites, parse_site_urls(site_urls_raw)):
        if config.method == "GetPageQueryStats":
            yield from _page_query_stats_batches(session, api_key, site_url, logger)
            continue
        if config.method == "GetLinkCounts":
            yield from _link_count_batches(session, api_key, site_url)
            continue
        if config.method == "GetUrlLinks":
            yield from _url_link_batches(session, api_key, site_url, logger)
            continue

        items = _request(session, api_key, config.method, {"siteUrl": site_url})
        if config.incremental_fields:
            rows = _stats_rows(items, site_url, endpoint, logger)
        else:
            rows = _url_rows(items, site_url)
        if rows:
            yield rows


def validate_credentials(api_key: str, site_urls_raw: str | None) -> tuple[bool, str | None]:
    """Probe GetUserSites: one cheap call that authenticates the key and returns the site list,
    which also lets the optional site filter be checked against what the account can actually see."""
    session = make_tracked_session(redact_values=(api_key,))
    try:
        sites = _request(session, api_key, "GetUserSites", timeout=VALIDATION_TIMEOUT_SECONDS, retry_non_json=False)
    except BingWebmasterToolsError as exc:
        message = str(exc)
        if "InvalidApiKey" in message or "UserNotFound" in message:
            return False, (
                "Bing Webmaster Tools rejected the API key. Generate a new key under Settings > "
                "API access in Bing Webmaster Tools and try again."
            )
        return False, f"Could not validate the Bing Webmaster Tools connection: {message}"
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in (400, 401, 403):
            return False, (
                "Bing Webmaster Tools rejected the API key. Generate a new key under Settings > "
                "API access in Bing Webmaster Tools and try again."
            )
        return False, "The Bing Webmaster Tools API returned an error. Try again in a few minutes."
    except requests.RequestException:
        return False, "Could not reach the Bing Webmaster Tools API. Please try again."

    try:
        selected = select_site_urls(sites, parse_site_urls(site_urls_raw))
    except ValueError as exc:
        return False, str(exc)

    if not selected:
        return False, (
            "The connected account has no verified sites in Bing Webmaster Tools. Verify a site first, then reconnect."
        )
    return True, None


def bing_webmaster_tools_source(
    api_key: str,
    endpoint: str,
    site_urls_raw: str | None,
    logger: FilteringBoundLogger,
) -> SourceResponse:
    config = ENDPOINT_CONFIGS[endpoint]

    if not config.incremental_fields:
        return SourceResponse(
            name=endpoint,
            items=lambda: get_rows(api_key=api_key, endpoint=endpoint, site_urls_raw=site_urls_raw, logger=logger),
            primary_keys=list(config.primary_keys),
            # A snapshot of the current account state, with no timestamp to order or partition on.
            sort_mode=None,
        )

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(api_key=api_key, endpoint=endpoint, site_urls_raw=site_urls_raw, logger=logger),
        primary_keys=list(config.primary_keys),
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["date"],
        # Bing documents no ordering for these responses, and the multi-site fan-out interleaves
        # date ranges across batches anyway, so no per-batch watermark checkpointing is claimed.
        # The source never consumes the watermark: every sync refetches the full retained window
        # and relies on merge dedupe.
        sort_mode=None,
    )
