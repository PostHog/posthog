import re
import json
import time
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

import orjson
import pyarrow as pa
import requests
from asgiref.sync import async_to_sync
from structlog.types import FilteringBoundLogger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.chatwoot.settings import (
    CHATWOOT_ENDPOINTS,
    DEFAULT_HOST,
    MESSAGE_TYPE_TO_INT,
    MESSAGES_PAGE_SIZE,
    ChatwootEndpointConfig,
    all_webhook_events,
)
from products.warehouse_sources.sources.sdk import (
    ExternalWebhookInfo,
    ResumableSourceManager,
    SourceResponse,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSourceManager,
    WebhookSyncResult,
    _is_host_safe,
    frozen,
    make_tracked_session,
    parse_datetime_value,
)
from products.warehouse_sources.sources.sdk.internals import table_from_py_list

REQUEST_TIMEOUT_SECONDS = 60
MAX_RETRIES = 5
# Safety valves against a misbehaving (customer-controlled) server that keeps returning rows:
# page-number list endpoints and the per-conversation message walk are otherwise unbounded.
MAX_LIST_PAGES = 100_000
MAX_MESSAGE_PAGES_PER_CONVERSATION = 10_000
# The message walk fans out over every conversation, so the per-conversation cap alone still lets a
# hostile server multiply requests without bound (conversations × pages). This aggregate ceiling
# bounds the total message pages one sync fetches regardless of how many conversations it enumerates.
MAX_MESSAGE_PAGES_PER_SYNC = 1_000_000
# Fan-outs issue at least one request per team / inbox / label, so the parent list bounds the request count.
MAX_MEMBER_FANOUT_PARENTS = 100_000

# The host is customer-controlled (self-hosted Chatwoot), so a malicious or misconfigured server
# could stream an unbounded body and exhaust a shared worker (requests buffers the whole body into
# memory by default, and the read timeout only guards idle gaps, not a steady large transfer).
MAX_RESPONSE_BYTES = 256 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 256 * 1024
# requests' timeout only bounds each individual socket read, so a host that dribbles the body
# slowly could hold the connection open far longer than any read timeout while staying under
# MAX_RESPONSE_BYTES. This caps total transfer time per page.
MAX_DOWNLOAD_SECONDS = 300

HOST_NOT_ALLOWED_ERROR = "Chatwoot host is not allowed"
HTTP_NOT_ALLOWED_ERROR = "Chatwoot host must use HTTPS"
RESPONSE_TOO_LARGE_ERROR = "Chatwoot response body was too large"
RESPONSE_TOO_SLOW_ERROR = "Chatwoot response download was too slow"
INVALID_ACCOUNT_ID_ERROR = "Chatwoot account ID must be a number"
INVALID_ACCOUNT_ID_FORM_ERROR = (
    "Your Chatwoot account ID must be a number. Copy the number after /accounts/ in your Chatwoot URL, then try again."
)
REPORTING_EVENTS_UNAVAILABLE_ERROR = "Chatwoot reporting events are not available on this instance"
AUDIT_LOGS_UNAVAILABLE_ERROR = "Chatwoot audit logs are not available on this instance"
RETRYABLE_API_ERROR = "Chatwoot API error (retryable)"

# Authority chars that let `urlparse` and the HTTP client disagree on where the host ends. A userinfo
# separator or a (raw or percent-encoded) backslash in `https://169.254.169.254\@attacker.example`
# makes `urlparse` report `attacker.example` while requests/urllib3 may connect to the internal IP —
# an SSRF bypass of the host check. No legitimate Chatwoot host carries these, so reject them outright.
_UNSAFE_URL_CHARS = re.compile(r"[\\@]|%5c|%40", re.IGNORECASE)


class ChatwootRetryableError(Exception):
    pass


class ChatwootHostNotAllowedError(Exception):
    pass


class ChatwootResponseTooLargeError(Exception):
    pass


class ChatwootResponseTooSlowError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class ChatwootResumeConfig:
    # Next page to fetch for page-number endpoints. Stored as a bare page number (not a URL) so
    # stale state can never replay against a different host after the source's host is edited.
    page: int | None = None
    # Messages fan-out bookmark: the conversation (display id) currently being walked, and the
    # last message id already yielded within it (the next request sends `after=<message_id>`).
    conversation_id: int | None = None
    after: int | None = None
    # Fan-out bookmark: the team / inbox / label currently being walked. contact_labels pairs it
    # with `page` within that label.
    parent_id: int | None = None
    # reporting_events and audit_logs: the window end the interrupted attempt paginated against. Page
    # numbers only line up against the same window, so a resumed attempt must reuse it rather
    # than recompute "now".
    until: int | None = None


@frozen
class SinceUntilWindow:
    """The since/until bounds, in unix seconds, of one reporting_events or audit_logs page walk."""

    since: int
    until: int


def normalize_host(host: str | None) -> str:
    """Turn whatever the user typed into a bare Chatwoot base URL.

    Accepts ``chatwoot.example.com``, ``https://chatwoot.example.com/``, or a URL with a
    trailing ``/api/v1`` and returns ``https://chatwoot.example.com``. Defaults to https when no
    scheme is given, and to Chatwoot Cloud when empty.
    """
    host = (host or "").strip()
    if not host:
        return DEFAULT_HOST
    if not re.match(r"^https?://", host, flags=re.IGNORECASE):
        host = f"https://{host}"
    host = host.rstrip("/")
    host = re.sub(r"/api(/v[12])?$", "", host, flags=re.IGNORECASE)
    return host.rstrip("/")


def _host_only(host: str | None) -> str:
    return (urlparse(normalize_host(host)).hostname or "").lower()


def _has_unsafe_url_chars(host: str | None) -> bool:
    raw = (host or "").strip()
    return bool(raw) and _UNSAFE_URL_CHARS.search(raw) is not None


def _is_https(host: str | None) -> bool:
    # The access token rides in the api_access_token header, so refuse plaintext HTTP to keep an
    # on-path attacker from capturing it.
    return urlparse(normalize_host(host)).scheme == "https"


def _normalize_account_id(account_id: str | int | None) -> str:
    """Chatwoot account ids are numeric; anything else would be path injection into the URL."""
    account_id_str = str(account_id or "").strip()
    if not account_id_str.isdigit():
        raise ValueError(INVALID_ACCOUNT_ID_ERROR)
    return account_id_str


def _account_base_url(host: str | None, account_id: str | int | None) -> str:
    return f"{normalize_host(host)}/api/v1/accounts/{_normalize_account_id(account_id)}"


def _headers(api_access_token: str) -> dict[str, str]:
    return {"api_access_token": api_access_token, "Accept": "application/json"}


def _ensure_host_allowed(host: str | None, team_id: int) -> None:
    """Run-time host checks — not just at source-create — in case the host was edited or now
    resolves to an internal address (SSRF / DNS rebinding). Only enforced on cloud."""
    if _has_unsafe_url_chars(host):
        raise ChatwootHostNotAllowedError(HOST_NOT_ALLOWED_ERROR)

    if not _is_https(host):
        raise ChatwootHostNotAllowedError(HTTP_NOT_ALLOWED_ERROR)

    host_ok, host_err = _is_host_safe(_host_only(host), team_id)
    if not host_ok:
        raise ChatwootHostNotAllowedError(
            f"{HOST_NOT_ALLOWED_ERROR}: {host_err}" if host_err else HOST_NOT_ALLOWED_ERROR
        )


def _make_session(api_access_token: str) -> requests.Session:
    # allow_redirects=False: a customer-controlled host could 3xx at an internal address (SSRF).
    return make_tracked_session(
        headers=_headers(api_access_token), redact_values=(api_access_token,), allow_redirects=False
    )


def _read_capped_body(response: requests.Response) -> bytes:
    """Stream the body into memory, aborting past MAX_RESPONSE_BYTES or MAX_DOWNLOAD_SECONDS.

    Both are non-retryable: re-fetching the same page yields the same oversized/slow body.
    """
    chunks: list[bytes] = []
    total = 0
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    try:
        for chunk in response.iter_content(chunk_size=RESPONSE_CHUNK_BYTES):
            if time.monotonic() > deadline:
                raise ChatwootResponseTooSlowError(
                    f"{RESPONSE_TOO_SLOW_ERROR}: exceeded {MAX_DOWNLOAD_SECONDS}s download budget"
                )
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise ChatwootResponseTooLargeError(f"{RESPONSE_TOO_LARGE_ERROR}: exceeded {MAX_RESPONSE_BYTES} bytes")
            chunks.append(chunk)
    finally:
        response.close()
    return b"".join(chunks)


@retry(
    retry=retry_if_exception_type(
        (
            ChatwootRetryableError,
            requests.ReadTimeout,
            requests.ConnectionError,
            # A connection reset mid-body-stream (in _read_capped_body's iter_content) surfaces from
            # requests as ChunkedEncodingError, a sibling of ConnectionError rather than a subclass.
            requests.exceptions.ChunkedEncodingError,
        )
    ),
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential_jitter(initial=1, max=30),
    reraise=True,
)
def _fetch_json(session: requests.Session, url: str, logger: FilteringBoundLogger) -> Any:
    # stream=True so the body isn't buffered until we cap it — see _read_capped_body.
    response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False, stream=True)

    # Chatwoot rate-limits at 3000 req/min per IP (rack-attack default) and returns a plain 429.
    if response.status_code == 429 or response.status_code >= 500:
        response.close()
        raise ChatwootRetryableError(f"{RETRYABLE_API_ERROR}: status={response.status_code}, url={url}")

    if response.is_redirect or response.is_permanent_redirect:
        response.close()
        raise ChatwootHostNotAllowedError(
            f"{HOST_NOT_ALLOWED_ERROR}: Chatwoot returned an unexpected redirect "
            f"(status={response.status_code}); refusing to follow it"
        )

    body = _read_capped_body(response)

    if not response.ok:
        logger.error(
            f"Chatwoot API error: status={response.status_code}, body={body.decode(errors='replace')[:500]}, url={url}"
        )
        response.raise_for_status()

    try:
        return json.loads(body or b"null")
    except ValueError:
        raise ChatwootRetryableError(f"Chatwoot returned a non-JSON payload for {url}")


def _extract_items(data: Any, data_path: tuple[str, ...], url: str) -> list[dict[str, Any]]:
    for key in data_path:
        if not isinstance(data, dict):
            raise ChatwootRetryableError(f"Chatwoot returned an unexpected payload shape for {url}")
        data = data.get(key)
    if data is None:
        return []
    if not isinstance(data, list):
        raise ChatwootRetryableError(f"Chatwoot returned an unexpected payload shape for {url}")
    return data


def _build_url(base_url: str, path: str, params: dict[str, Any]) -> str:
    url = f"{base_url}{path}"
    if not params:
        return url
    return f"{url}?{urlencode(params)}"


def validate_credentials(
    host: str | None, account_id: str | int | None, api_access_token: str, team_id: int
) -> tuple[bool, str | None]:
    """Probe the agents list — the cheapest account-scoped read any user token can perform."""
    if not api_access_token:
        return False, "Missing Chatwoot API access token"

    if _has_unsafe_url_chars(host):
        return False, HOST_NOT_ALLOWED_ERROR

    try:
        base_url = _account_base_url(host, account_id)
    except ValueError:
        return False, INVALID_ACCOUNT_ID_FORM_ERROR

    if not _is_https(host):
        return False, HTTP_NOT_ALLOWED_ERROR
    host_ok, host_err = _is_host_safe(_host_only(host), team_id)
    if not host_ok:
        return False, host_err or HOST_NOT_ALLOWED_ERROR

    session = _make_session(api_access_token)
    try:
        # stream=True so a customer-controlled host can't force us to buffer an unbounded probe
        # body: we only inspect the status line here.
        response = session.get(f"{base_url}/agents", timeout=15, allow_redirects=False, stream=True)
    except requests.exceptions.SSLError:
        return False, (
            "Couldn't establish a secure connection to Chatwoot because its TLS certificate failed verification. "
            "Install a publicly trusted certificate on your instance, then try again."
        )
    except requests.exceptions.Timeout:
        return (
            False,
            "Your Chatwoot instance took too long to respond. Check that the server is reachable, then try again.",
        )
    except requests.exceptions.ConnectionError:
        return False, "Couldn't connect to Chatwoot. Check the instance URL is correct and the server is reachable."
    except Exception:
        return False, "Couldn't reach Chatwoot. Check the instance URL and that the server is online, then try again."

    try:
        if response.is_redirect or response.is_permanent_redirect:
            return False, (
                "The Chatwoot instance URL returned an unexpected redirect. Enter just your instance URL "
                "(for example https://app.chatwoot.com or https://chatwoot.example.com) and make sure it "
                "points directly at Chatwoot rather than a login or proxy page."
            )
        if response.status_code == 401:
            return False, (
                "Chatwoot rejected the credentials. Check the API access token is correct and that the "
                "token's user is a member of the configured account."
            )
        if response.status_code == 404:
            return False, "Chatwoot account not found. Check the account ID and instance URL."
        if response.status_code == 403:
            return False, (
                "Your Chatwoot access token doesn't have permission to read this account. "
                "Use an administrator's access token, then try again."
            )
        if not response.ok:
            return False, (
                "Chatwoot couldn't complete the connection check. "
                "Check the instance URL points at a healthy Chatwoot server, then try again."
            )
        return True, None
    finally:
        response.close()


def _iter_conversation_ids(session: requests.Session, base_url: str, logger: FilteringBoundLogger) -> Iterator[int]:
    """Page through the conversations list (ascending creation order) yielding display ids."""
    page = 1
    while page <= MAX_LIST_PAGES:
        url = _build_url(base_url, "/conversations", {"status": "all", "sort_by": "created_at_asc", "page": page})
        items = _extract_items(_fetch_json(session, url, logger), ("data", "payload"), url)
        if not items:
            return
        for item in items:
            conversation_id = item.get("id")
            if conversation_id is not None:
                yield conversation_id
        page += 1
    logger.warning(f"Chatwoot: conversations enumeration hit the {MAX_LIST_PAGES}-page cap; stopping")


def _get_message_rows(
    session: requests.Session,
    base_url: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Fan out over every conversation, walking each one's messages with the id-based `after` cursor.

    `after=0` returns the oldest 100 messages ascending; we advance `after` to the max id seen.
    Pages are ordered by created_at but filtered by id — within a conversation the two orders
    coincide (both are insertion order), which Chatwoot's own clients rely on too.
    """
    conversation_ids = list(_iter_conversation_ids(session, base_url, logger))

    # Resolve the saved conversation bookmark to the slice still to process. If the bookmarked
    # conversation no longer exists, start over from the first one — merge dedupes re-pulled rows
    # on the primary key.
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    remaining = conversation_ids
    resume_after: int | None = None
    if resume is not None and resume.conversation_id is not None and resume.conversation_id in conversation_ids:
        remaining = conversation_ids[conversation_ids.index(resume.conversation_id) :]
        resume_after = resume.after
        logger.debug(f"Chatwoot: resuming messages from conversation_id={resume.conversation_id}, after={resume_after}")

    pages_this_sync = 0
    for index, conversation_id in enumerate(remaining):
        after = resume_after if resume_after is not None else 0
        resume_after = None  # only the resumed-into conversation uses the saved cursor

        try:
            pages = 0
            while pages < MAX_MESSAGE_PAGES_PER_CONVERSATION:
                if pages_this_sync >= MAX_MESSAGE_PAGES_PER_SYNC:
                    logger.warning(
                        f"Chatwoot: messages hit the {MAX_MESSAGE_PAGES_PER_SYNC}-page aggregate cap; "
                        "rows beyond it were skipped"
                    )
                    return
                pages += 1
                pages_this_sync += 1
                url = _build_url(base_url, f"/conversations/{conversation_id}/messages", {"after": after})
                items = _extract_items(_fetch_json(session, url, logger), ("payload",), url)
                if not items:
                    break

                yield items

                page_max_id = max(item["id"] for item in items if item.get("id") is not None)
                if page_max_id <= after:
                    break  # server did not advance the cursor; bail rather than loop forever
                after = page_max_id
                # Save AFTER yielding so a crash re-yields the last page rather than skipping it —
                # merge dedupes on the primary key.
                resumable_source_manager.save_state(ChatwootResumeConfig(conversation_id=conversation_id, after=after))

                if len(items) < MESSAGES_PAGE_SIZE:
                    break
            else:
                logger.warning(
                    f"Chatwoot: conversation {conversation_id} hit the "
                    f"{MAX_MESSAGE_PAGES_PER_CONVERSATION}-page message cap; rows beyond it were skipped"
                )
        except requests.HTTPError as exc:
            # A conversation deleted between enumeration and this fetch 404s. Skip it rather than
            # failing the whole sync. Any other HTTP error is re-raised.
            if exc.response is not None and exc.response.status_code == 404:
                logger.warning(f"Chatwoot: conversation {conversation_id} not found while fetching messages, skipping")
            else:
                raise

        # Advance the bookmark to the next conversation so a crash between conversations resumes
        # correctly.
        if index + 1 < len(remaining):
            resumable_source_manager.save_state(ChatwootResumeConfig(conversation_id=remaining[index + 1], after=0))


def _iter_parent_ids(
    session: requests.Session, base_url: str, parent_endpoint: str, logger: FilteringBoundLogger
) -> list[int]:
    """Ids of the rows a member fan-out iterates, read from the parent endpoint."""
    parent = CHATWOOT_ENDPOINTS[parent_endpoint]
    if parent.kind != "single":
        raise ValueError(f"Chatwoot member fan-out parent '{parent_endpoint}' must be an unpaginated endpoint")

    url = _build_url(base_url, parent.path, dict(parent.params))
    items = _extract_items(_fetch_json(session, url, logger), parent.data_path, url)
    ids = [item["id"] for item in items if item.get("id") is not None]
    if len(ids) > MAX_MEMBER_FANOUT_PARENTS:
        logger.warning(
            f"Chatwoot: {parent_endpoint} returned more than the {MAX_MEMBER_FANOUT_PARENTS}-parent "
            "fan-out cap; rows beyond it were skipped"
        )
        return ids[:MAX_MEMBER_FANOUT_PARENTS]
    return ids


def _get_member_rows(
    session: requests.Session,
    base_url: str,
    config: ChatwootEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """One unpaginated request per team / inbox, stamping the parent id onto each agent row.

    The rows Chatwoot returns are agent records, so `id` repeats across parents and only
    (parent id, agent id) identifies a membership.
    """
    if config.parent is None or config.parent_id_field is None:
        raise ValueError(f"Chatwoot endpoint '{config.name}' is a member fan-out without a parent")

    parent_ids = _iter_parent_ids(session, base_url, config.parent, logger)

    # If the bookmarked parent is gone, start over from the first one — merge dedupes re-pulled
    # rows on the primary key.
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    remaining = parent_ids
    if resume is not None and resume.parent_id is not None and resume.parent_id in parent_ids:
        remaining = parent_ids[parent_ids.index(resume.parent_id) :]
        logger.debug(f"Chatwoot: resuming {config.name} from {config.parent_id_field}={resume.parent_id}")

    for index, parent_id in enumerate(remaining):
        url = _build_url(base_url, config.path.format(parent_id=parent_id), dict(config.params))
        try:
            items = _extract_items(_fetch_json(session, url, logger), config.data_path, url)
        except requests.HTTPError as exc:
            # A team or inbox deleted between enumeration and this fetch 404s. Skip it rather than
            # failing the whole sync. Any other HTTP error is re-raised.
            if exc.response is not None and exc.response.status_code == 404:
                logger.warning(f"Chatwoot: {config.parent} {parent_id} not found while fetching members, skipping")
                items = []
            else:
                raise

        rows = [{**item, config.parent_id_field: parent_id} for item in items if item.get("id") is not None]
        if rows:
            yield rows

        # Advance the bookmark to the next parent so a crash between parents resumes correctly.
        if index + 1 < len(remaining):
            resumable_source_manager.save_state(ChatwootResumeConfig(parent_id=remaining[index + 1]))


def _since_until_window(db_incremental_field_last_value: Any) -> SinceUntilWindow:
    """The unix-second bounds for one reporting_events or audit_logs walk.

    `until` is pinned at the start of the walk because page numbers only stay stable against a
    fixed row set: reporting_events is ordered newest-first, so without a fixed upper bound an
    event created mid-walk shifts every later page down and the rows at each boundary are never
    fetched. reporting_events ignores the filter unless both bounds are present, so a full
    refresh sends epoch 0 rather than omitting `since`. The watermark is an ISO string for
    reporting_events and a unix int for audit_logs.
    """
    if isinstance(db_incremental_field_last_value, int) and not isinstance(db_incremental_field_last_value, bool):
        since = max(0, db_incremental_field_last_value)
    else:
        watermark = parse_datetime_value(db_incremental_field_last_value)
        since = max(0, int(watermark.timestamp())) if watermark is not None else 0
    return SinceUntilWindow(since=since, until=int(datetime.now(UTC).timestamp()))


def _get_reporting_event_rows(
    session: requests.Session,
    base_url: str,
    config: ChatwootEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    window = _since_until_window(db_incremental_field_last_value)

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    page = 1
    if resume is not None and resume.page is not None:
        page = resume.page
        if resume.until is not None:
            window = dataclasses.replace(window, until=resume.until)
        logger.debug(f"Chatwoot: resuming reporting_events from page {page} of the window ending {window.until}")

    while page <= MAX_LIST_PAGES:
        url = _build_url(base_url, config.path, {"since": window.since, "until": window.until, "page": page})
        try:
            data = _fetch_json(session, url, logger)
        except requests.HTTPError as exc:
            # The route only exists on enterprise builds, so a community-edition instance has no
            # endpoint to answer here at all. Say that instead of letting the generic 404 message
            # send the user off to re-check an account id that is fine.
            if exc.response is not None and exc.response.status_code == 404:
                raise Exception(f"{REPORTING_EVENTS_UNAVAILABLE_ERROR}: GET {config.path} returned 404") from exc
            raise

        items = _extract_items(data, config.data_path, url)
        if not items:
            return
        yield items

        total_pages = data.get("meta", {}).get("total_pages") if isinstance(data, dict) else None
        page += 1
        # Save AFTER yielding so a crash re-yields the last page rather than skipping it.
        resumable_source_manager.save_state(ChatwootResumeConfig(page=page, until=window.until))
        if isinstance(total_pages, int) and page > total_pages:
            return
    logger.warning(f"Chatwoot: reporting_events hit the {MAX_LIST_PAGES}-page cap; rows beyond it were skipped")


def _get_audit_log_rows(
    session: requests.Session,
    base_url: str,
    config: ChatwootEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    window = _since_until_window(db_incremental_field_last_value)

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    page = 1
    if resume is not None and resume.page is not None:
        page = resume.page
        if resume.until is not None:
            window = dataclasses.replace(window, until=resume.until)
        logger.debug(f"Chatwoot: resuming audit_logs from page {page} of the window ending {window.until}")

    while page <= MAX_LIST_PAGES:
        params = {**config.params, "since": window.since, "until": window.until, "page": page}
        url = _build_url(base_url, config.path, params)
        try:
            data = _fetch_json(session, url, logger)
        except requests.HTTPError as exc:
            # The route only exists on enterprise builds, so a 404 means the instance has no audit
            # logs, not that the account id is wrong.
            if exc.response is not None and exc.response.status_code == 404:
                raise Exception(f"{AUDIT_LOGS_UNAVAILABLE_ERROR}: GET {config.path} returned 404") from exc
            raise

        items = _extract_items(data, config.data_path, url)
        if not items:
            return

        page += 1
        resumable_source_manager.save_state(ChatwootResumeConfig(page=page, until=window.until))
        yield items

        total_entries = data.get("total_entries") if isinstance(data, dict) else None
        per_page = data.get("per_page") if isinstance(data, dict) else None
        if isinstance(total_entries, int) and isinstance(per_page, int) and per_page > 0:
            if (page - 1) * per_page >= total_entries:
                return
    logger.warning(f"Chatwoot: audit_logs hit the {MAX_LIST_PAGES}-page cap; rows beyond it were skipped")


def _list_labels(session: requests.Session, base_url: str, logger: FilteringBoundLogger) -> list[tuple[int, str]]:
    """(id, title) of every label in the account, the parents of the contact_labels walk."""
    labels = CHATWOOT_ENDPOINTS["labels"]
    url = _build_url(base_url, labels.path, dict(labels.params))
    items = _extract_items(_fetch_json(session, url, logger), labels.data_path, url)
    result = [
        (item["id"], item["title"])
        for item in items
        if item.get("id") is not None and isinstance(item.get("title"), str) and item["title"]
    ]
    if len(result) > MAX_MEMBER_FANOUT_PARENTS:
        logger.warning(
            f"Chatwoot: labels returned more than the {MAX_MEMBER_FANOUT_PARENTS}-parent fan-out cap; "
            "rows beyond it were skipped"
        )
        return result[:MAX_MEMBER_FANOUT_PARENTS]
    return result


def _get_contact_label_rows(
    session: requests.Session,
    base_url: str,
    config: ChatwootEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Page the contacts list once per label, filtered to that label, emitting one row per pair.

    The `labels[]` filter on the contacts list costs one request per 15 tagged contacts, where the
    per-contact /contacts/{id}/labels endpoint would cost one request per contact.
    """
    labels = _list_labels(session, base_url, logger)
    label_ids = [label_id for label_id, _ in labels]

    # If the bookmarked label is gone, start over from the first one — merge dedupes re-pulled
    # rows on the primary key.
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    remaining = labels
    resume_page: int | None = None
    if resume is not None and resume.parent_id is not None and resume.parent_id in label_ids:
        remaining = labels[label_ids.index(resume.parent_id) :]
        resume_page = resume.page
        logger.debug(f"Chatwoot: resuming contact_labels from label_id={resume.parent_id}, page={resume_page}")

    for index, (label_id, title) in enumerate(remaining):
        page = resume_page or 1
        resume_page = None  # only the resumed-into label uses the saved page

        if index > 0:
            # Every row of the previous label is yielded, so this label is a safe place to resume
            # from. A run of labels with no contacts would otherwise make many requests with no yield.
            resumable_source_manager.save_state(ChatwootResumeConfig(parent_id=label_id, page=1))
            resumable_source_manager.safe_point()

        while page <= MAX_LIST_PAGES:
            url = _build_url(base_url, config.path, {**config.params, "labels[]": title, "page": page})
            items = _extract_items(_fetch_json(session, url, logger), config.data_path, url)
            if not items:
                break
            rows = [
                {"label_id": label_id, "label": title, "contact_id": item["id"]}
                for item in items
                if item.get("id") is not None
            ]
            page += 1
            resumable_source_manager.save_state(ChatwootResumeConfig(parent_id=label_id, page=page))
            if rows:
                yield rows
        else:
            logger.warning(
                f"Chatwoot: label {label_id} hit the {MAX_LIST_PAGES}-page contact cap; rows beyond it were skipped"
            )


def get_rows(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    endpoint: str,
    team_id: int,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    config = CHATWOOT_ENDPOINTS[endpoint]
    _ensure_host_allowed(host, team_id)
    base_url = _account_base_url(host, account_id)
    # One session reused across every page so urllib3 keeps the connection alive instead of
    # re-handshaking per request.
    session = _make_session(api_access_token)

    if config.kind == "single":
        url = _build_url(base_url, config.path, dict(config.params))
        items = _extract_items(_fetch_json(session, url, logger), config.data_path, url)
        if config.excluded_fields:
            items = [{k: v for k, v in item.items() if k not in config.excluded_fields} for item in items]
        if items:
            yield items
        return

    if config.kind == "messages":
        yield from _get_message_rows(session, base_url, logger, resumable_source_manager)
        return

    if config.kind == "member_fanout":
        yield from _get_member_rows(session, base_url, config, logger, resumable_source_manager)
        return

    if config.kind == "reporting_events":
        yield from _get_reporting_event_rows(
            session, base_url, config, logger, resumable_source_manager, db_incremental_field_last_value
        )
        return

    if config.kind == "audit_logs":
        yield from _get_audit_log_rows(
            session, base_url, config, logger, resumable_source_manager, db_incremental_field_last_value
        )
        return

    if config.kind == "contact_labels":
        yield from _get_contact_label_rows(session, base_url, config, logger, resumable_source_manager)
        return

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    page = resume.page if resume is not None and resume.page is not None else 1
    if resume is not None:
        logger.debug(f"Chatwoot: resuming {endpoint} from page {page}")

    while page <= MAX_LIST_PAGES:
        url = _build_url(base_url, config.path, {**config.params, "page": page})
        items = _extract_items(_fetch_json(session, url, logger), config.data_path, url)
        # Page sizes are fixed server-side but env-configurable on self-hosted installs, so the
        # only reliable end-of-collection signal is an empty page.
        if not items:
            return
        yield items
        page += 1
        # Save AFTER yielding so a crash re-yields the last page rather than skipping it.
        resumable_source_manager.save_state(ChatwootResumeConfig(page=page))
    logger.warning(f"Chatwoot: {endpoint} hit the {MAX_LIST_PAGES}-page cap; rows beyond it were skipped")


def _iso_to_epoch(value: Any) -> Any:
    """Webhook message payloads carry created_at as an ISO string; the REST API returns unix ints.
    Normalize so webhook rows merge into the same column type."""
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).timestamp())
        except ValueError:
            return value
    return value


def _maybe_json_loads(value: Any) -> Any:
    """Nested webhook payload fields round-trip through parquet as JSON strings."""
    if isinstance(value, str):
        try:
            return orjson.loads(value)
        except orjson.JSONDecodeError:
            return value
    return value


def _normalize_webhook_row(endpoint: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """Reshape a webhook event body into the shape the pull path yields for `endpoint`.

    Webhook payloads put the object's attributes at the top level merged with an `event` key,
    plus `account`/`inbox` context objects the REST rows don't carry.
    """
    row = dict(row)
    row.pop("event", None)
    row.pop("account", None)
    row.pop("changed_attributes", None)

    if endpoint == "messages":
        row.pop("inbox", None)
        conversation = _maybe_json_loads(row.pop("conversation", None))
        if isinstance(conversation, dict) and row.get("conversation_id") is None:
            row["conversation_id"] = conversation.get("id")
        row["created_at"] = _iso_to_epoch(row.get("created_at"))
        message_type = row.get("message_type")
        if isinstance(message_type, str):
            row["message_type"] = MESSAGE_TYPE_TO_INT.get(message_type, message_type)

    if endpoint == "conversations":
        # REST serializes first_reply_created_at with `.to_i` (0 before the first reply). The
        # webhook presenter sends the raw time (an ISO string, or null), which does not fit the
        # int64 column that the first REST sync created.
        row["first_reply_created_at"] = _iso_to_epoch(row.get("first_reply_created_at")) or 0

    if row.get("id") is None:
        return None
    return row


def make_webhook_table_transformer(endpoint: str) -> Callable[[pa.Table], pa.Table]:
    def transform(table: pa.Table) -> pa.Table:
        # Deduplicate by object id, keeping the last event in arrival order (the manager reads S3
        # files oldest-first). Multiple events (e.g. conversation_created then conversation_updated)
        # can reference the same object, and delta merge doesn't dedupe within a source batch.
        best_by_id: dict[Any, dict[str, Any]] = {}
        for raw_row in table.to_pylist():
            row = _normalize_webhook_row(endpoint, raw_row)
            if row is not None:
                best_by_id[row["id"]] = row
        return table_from_py_list(list(best_by_id.values()))

    return transform


def _list_webhooks(session: requests.Session, base_url: str, logger: FilteringBoundLogger) -> list[dict[str, Any]]:
    url = f"{base_url}/webhooks"
    data = _fetch_json(session, url, logger)
    if not isinstance(data, dict):
        return []
    payload = data.get("payload")
    if not isinstance(payload, dict):
        return []
    webhooks = payload.get("webhooks")
    return webhooks if isinstance(webhooks, list) else []


def _find_webhook_by_url(
    session: requests.Session, base_url: str, webhook_url: str, logger: FilteringBoundLogger
) -> dict[str, Any] | None:
    return next((wh for wh in _list_webhooks(session, base_url, logger) if wh.get("url") == webhook_url), None)


def _read_json_response(response: requests.Response, url: str, logger: FilteringBoundLogger) -> tuple[int, Any]:
    """Status + parsed JSON body for webhook-management calls, with the same redirect refusal and
    capped body read as _fetch_json — the host is customer-controlled on these paths too, so the
    body must never be buffered unbounded."""
    if response.is_redirect or response.is_permanent_redirect:
        response.close()
        raise ChatwootHostNotAllowedError(
            f"{HOST_NOT_ALLOWED_ERROR}: Chatwoot returned an unexpected redirect "
            f"(status={response.status_code}); refusing to follow it"
        )
    status = response.status_code
    body = _read_capped_body(response)
    if status >= 400:
        logger.error(f"Chatwoot API error: status={status}, body={body.decode(errors='replace')[:500]}, url={url}")
    try:
        return status, json.loads(body or b"null")
    except ValueError:
        return status, None


def _parse_webhook_response(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        payload = data.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("webhook"), dict):
            return payload["webhook"]
    return {}


_WEBHOOK_PERMISSION_ERROR = (
    "Your Chatwoot API access token isn't allowed to manage webhooks — only administrator tokens "
    "can. Use an administrator's access token, or create the webhook manually."
)


def _webhook_creation_result_from_webhook(webhook: dict[str, Any]) -> WebhookCreationResult:
    secret = webhook.get("secret")
    if secret:
        return WebhookCreationResult(success=True, extra_inputs={"signing_secret": secret})
    # Older self-hosted Chatwoot versions have no per-webhook secret and deliver unsigned
    # payloads; the user can either fill the secret in later or enable the bypass toggle.
    return WebhookCreationResult(success=True, pending_inputs=["signing_secret"])


def create_webhook(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    webhook_url: str,
    team_id: int,
    logger: FilteringBoundLogger,
) -> WebhookCreationResult:
    try:
        _ensure_host_allowed(host, team_id)
        base_url = _account_base_url(host, account_id)
        session = _make_session(api_access_token)

        body = {"webhook": {"url": webhook_url, "subscriptions": all_webhook_events()}}
        create_url = f"{base_url}/webhooks"
        response = session.post(
            create_url, json=body, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False, stream=True
        )
        status, data = _read_json_response(response, create_url, logger)

        if status in (401, 403):
            return WebhookCreationResult(success=False, error=_WEBHOOK_PERMISSION_ERROR)

        # Webhook URLs are unique per account, so re-registering after a partial setup 422s.
        # Reconcile the existing webhook instead of failing.
        if status == 422:
            existing = _find_webhook_by_url(session, base_url, webhook_url, logger)
            if existing is not None and existing.get("id") is not None:
                update_url = f"{base_url}/webhooks/{existing['id']}"
                update_response = session.patch(
                    update_url, json=body, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False, stream=True
                )
                update_status, update_data = _read_json_response(update_response, update_url, logger)
                if update_status in (401, 403):
                    return WebhookCreationResult(success=False, error=_WEBHOOK_PERMISSION_ERROR)
                if update_status >= 400:
                    raise Exception(f"Chatwoot webhook update failed with HTTP {update_status}")
                return _webhook_creation_result_from_webhook(_parse_webhook_response(update_data) or existing)

        if status >= 400:
            raise Exception(f"Chatwoot webhook creation failed with HTTP {status}")
        return _webhook_creation_result_from_webhook(_parse_webhook_response(data))
    except Exception as e:
        logger.exception(f"Chatwoot: failed to create webhook: {e}")
        return WebhookCreationResult(success=False, error=f"Failed to create Chatwoot webhook automatically: {e}")


def update_webhook_events(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    webhook_url: str,
    desired_events: list[str],
    team_id: int,
    logger: FilteringBoundLogger,
) -> WebhookSyncResult:
    try:
        _ensure_host_allowed(host, team_id)
        base_url = _account_base_url(host, account_id)
        session = _make_session(api_access_token)

        existing = _find_webhook_by_url(session, base_url, webhook_url, logger)
        if existing is None or existing.get("id") is None:
            return WebhookSyncResult(success=False, error="No Chatwoot webhook found for this source's webhook URL.")

        if sorted(existing.get("subscriptions") or []) == sorted(desired_events):
            return WebhookSyncResult(success=True)

        update_url = f"{base_url}/webhooks/{existing['id']}"
        response = session.patch(
            update_url,
            json={"webhook": {"url": webhook_url, "subscriptions": desired_events}},
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
        )
        status, _ = _read_json_response(response, update_url, logger)
        if status in (401, 403):
            return WebhookSyncResult(success=False, error=_WEBHOOK_PERMISSION_ERROR)
        if status >= 400:
            raise Exception(f"Chatwoot webhook update failed with HTTP {status}")
        return WebhookSyncResult(success=True)
    except Exception as e:
        logger.exception(f"Chatwoot: failed to sync webhook events: {e}")
        return WebhookSyncResult(success=False, error=f"Failed to update Chatwoot webhook events: {e}")


def get_external_webhook_info(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    webhook_url: str,
    team_id: int,
    logger: FilteringBoundLogger,
) -> ExternalWebhookInfo:
    try:
        _ensure_host_allowed(host, team_id)
        base_url = _account_base_url(host, account_id)
        session = _make_session(api_access_token)

        existing = _find_webhook_by_url(session, base_url, webhook_url, logger)
        if existing is None:
            return ExternalWebhookInfo(exists=False)
        return ExternalWebhookInfo(
            exists=True,
            url=existing.get("url"),
            enabled_events=existing.get("subscriptions"),
            status="enabled",
        )
    except Exception as e:
        return ExternalWebhookInfo(exists=False, error=f"Failed to check Chatwoot webhook: {e}")


def delete_webhook(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    webhook_url: str,
    team_id: int,
    logger: FilteringBoundLogger,
) -> WebhookDeletionResult:
    try:
        _ensure_host_allowed(host, team_id)
        base_url = _account_base_url(host, account_id)
        session = _make_session(api_access_token)

        existing = _find_webhook_by_url(session, base_url, webhook_url, logger)
        if existing is None or existing.get("id") is None:
            # Nothing to delete — the desired end state already holds.
            return WebhookDeletionResult(success=True)

        delete_url = f"{base_url}/webhooks/{existing['id']}"
        response = session.delete(delete_url, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False, stream=True)
        status, _ = _read_json_response(response, delete_url, logger)
        if status in (401, 403):
            return WebhookDeletionResult(success=False, error=_WEBHOOK_PERMISSION_ERROR)
        if status >= 400:
            raise Exception(f"Chatwoot webhook deletion failed with HTTP {status}")
        return WebhookDeletionResult(success=True)
    except Exception as e:
        logger.exception(f"Chatwoot: failed to delete webhook: {e}")
        return WebhookDeletionResult(success=False, error=f"Failed to delete Chatwoot webhook: {e}")


def chatwoot_source(
    host: str | None,
    account_id: str | int | None,
    api_access_token: str,
    endpoint: str,
    team_id: int,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ChatwootResumeConfig],
    webhook_source_manager: Optional[WebhookSourceManager] = None,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    config: ChatwootEndpointConfig = CHATWOOT_ENDPOINTS[endpoint]

    webhook_enabled = (
        async_to_sync(webhook_source_manager.webhook_enabled)()
        if webhook_source_manager is not None and config.supports_webhooks
        else False
    )

    def items():
        if webhook_enabled and webhook_source_manager is not None:
            return webhook_source_manager.get_items(table_transformer=make_webhook_table_transformer(endpoint))

        return get_rows(
            host=host,
            account_id=account_id,
            api_access_token=api_access_token,
            endpoint=endpoint,
            team_id=team_id,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            db_incremental_field_last_value=db_incremental_field_last_value,
        )

    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=config.primary_keys,
        sort_mode=config.sort_mode,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
