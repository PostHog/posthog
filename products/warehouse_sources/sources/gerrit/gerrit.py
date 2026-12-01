import re
import json
import socket
import threading
import dataclasses
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any, Optional
from urllib.parse import quote, urlencode, urlparse

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.gerrit.settings import (
    CHANGES_BASE_QUERY,
    GERRIT_ENDPOINTS,
    GerritEndpointConfig,
    GerritFanoutConfig,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    _is_host_safe,
    make_tracked_session,
    retry_with_deadline,
)

REQUEST_TIMEOUT_SECONDS = 60
MAX_RETRIES = 5

# Hard ceilings on how much of a response body we'll pull into memory and how long we'll spend
# pulling it. The host is customer-supplied, so a hostile server could otherwise stream an
# unbounded or slow-drip body and OOM / tie up a shared worker — the socket read timeout only
# bounds idle gaps, not total bytes or total wall-clock. A single page of the largest endpoint
# (100 fully-expanded changes) sits comfortably under the byte cap.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_DOWNLOAD_SECONDS = 120
DOWNLOAD_CHUNK_BYTES = 64 * 1024

# Bounds the child pages read per parent, so a host that always returns a full page cannot loop
# forever. 200 pages of 500 tags is far above any real project.
MAX_CHILD_PAGES = 200

# Anti-XSSI magic prefix Gerrit prepends to every JSON response body.
XSSI_PREFIX = ")]}'"

HOST_NOT_ALLOWED_ERROR = "Gerrit host is not allowed"

# Loopback hosts where plaintext HTTP carries no network-exposure risk (local dev / self-hosted on
# the same box). Every other host is forced to HTTPS so credentials never traverse a network in
# cleartext.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class GerritRetryableError(Exception):
    pass


class GerritHostNotAllowedError(Exception):
    pass


class GerritResponseTooLargeError(Exception):
    pass


@dataclasses.dataclass(frozen=False)
class GerritResumeConfig:
    # Number of rows already fetched for the endpoint — Gerrit paginates with an `S` skip offset.
    offset: int = 0


def normalize_host(host: str) -> str:
    """Turn whatever the user typed into a Gerrit base URL (scheme + host + optional context path).

    Unlike most SaaS sources, a self-hosted Gerrit can live under a context path (e.g.
    ``https://example.com/r``), so any path the user supplied is preserved — only trailing slashes
    and a trailing ``/a`` (the authenticated-API prefix we add ourselves) are stripped. Defaults to
    https when no scheme is given, and forces a plaintext ``http://`` host to ``https://`` so
    credentials are never sent over the network in cleartext — except for loopback hosts.
    """
    host = host.strip()
    if not re.match(r"^https?://", host, flags=re.IGNORECASE):
        host = f"https://{host}"
    parsed = urlparse(host)
    scheme = parsed.scheme.lower()
    if scheme == "http" and (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        scheme = "https"
    path = parsed.path.rstrip("/")
    if path.endswith("/a"):
        path = path[: -len("/a")]
    return f"{scheme}://{parsed.netloc}{path}"


def _hostname(host: str) -> str:
    return (urlparse(normalize_host(host)).hostname or "").lower()


def parse_gerrit_response(text: str) -> Any:
    """Parse a Gerrit JSON response body, stripping the ``)]}'`` anti-XSSI prefix."""
    stripped = text.lstrip()
    if stripped.startswith(XSSI_PREFIX):
        stripped = stripped[len(XSSI_PREFIX) :]
    return json.loads(stripped)


def _underlying_socket(response: requests.Response) -> Optional[socket.socket]:
    """Best-effort reach for the raw socket behind a streamed response.

    Used only to release a drain thread stuck in a body read once the download deadline fires.
    The attribute chain into urllib3/``http.client`` is private, so this stays defensive and
    returns ``None`` if the layout differs — the caller still returns at the deadline either way.
    """
    for path in (("_fp", "fp", "raw", "_sock"), ("_connection", "sock")):
        obj: Any = getattr(response, "raw", None)
        for attr in path:
            obj = getattr(obj, attr, None)
            if obj is None:
                break
        if isinstance(obj, socket.socket):
            return obj
    return None


def _read_capped_text(response: requests.Response) -> str:
    """Drain a streamed response body under a byte cap and a hard wall-clock deadline, then decode.

    The request is issued with ``stream=True`` so nothing is buffered until this read. Two limits
    protect a shared worker from a hostile customer-supplied host:

    * ``MAX_RESPONSE_BYTES`` caps how much we buffer into memory, checked as chunks arrive.
    * ``MAX_DOWNLOAD_SECONDS`` caps total wall-clock. This is *not* enforceable via the socket read
      timeout alone: that timeout resets on every ``recv``, so a host dripping one byte just under
      it keeps a single ``iter_content`` read (which blocks until a full chunk is read) parked
      indefinitely. Nor can ``Response.close()`` from a timer reliably cancel that parked read. So
      the body is drained on a worker thread and this caller waits on it for at most the deadline;
      once it elapses the caller returns immediately — a sync worker is never held past the
      deadline regardless of platform — and shuts the socket down to release the drain thread
      (``shutdown`` unblocks a parked ``recv`` on POSIX where ``close`` does not).
    """
    result: dict[str, Any] = {}
    done = threading.Event()

    def _drain() -> None:
        try:
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise GerritResponseTooLargeError("Gerrit returned an oversized response body")
                chunks.append(chunk)
            result["text"] = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
        except Exception as exc:
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_drain, name="gerrit-body-drain", daemon=True)
    thread.start()

    if not done.wait(MAX_DOWNLOAD_SECONDS):
        drain_socket = _underlying_socket(response)
        if drain_socket is not None:
            try:
                drain_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        response.close()
        raise GerritResponseTooLargeError("Gerrit response body took too long to download")

    if "error" in result:
        raise result["error"]
    return result["text"]


def _api_base(base_url: str, authenticated: bool) -> str:
    # Authenticated requests go through the `/a/` path prefix; anonymous ones hit the same
    # endpoints without it (public instances allow anonymous reads).
    return f"{base_url}/a" if authenticated else base_url


def format_after_value(value: Any) -> str:
    """Format an incremental cursor for Gerrit's ``after:"YYYY-MM-DD HH:MM:SS"`` query operator.

    Gerrit timestamps are UTC; the stored watermark comes back as a (usually naive, UTC) datetime
    parsed from the change's ``updated`` field.
    """
    if isinstance(value, datetime):
        utc_value = value.astimezone(UTC) if value.tzinfo is not None else value
        return utc_value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d 00:00:00")
    return str(value)


def build_changes_query(db_incremental_field_last_value: Optional[Any]) -> str:
    if db_incremental_field_last_value is None:
        return CHANGES_BASE_QUERY
    return f'({CHANGES_BASE_QUERY}) after:"{format_after_value(db_incremental_field_last_value)}"'


def _rows_from_response(config: GerritEndpointConfig, data: Any) -> tuple[list[dict[str, Any]], bool]:
    """Normalize a page into row dicts and read Gerrit's more-results flag off the last entry."""
    if config.response_kind == "map":
        rows = []
        for key, value in (data or {}).items():
            if not isinstance(value, dict):
                continue
            row = dict(value)
            # Map responses key entries by resource name and may omit it from the entry itself.
            row.setdefault("name", key)
            rows.append(row)
    else:
        rows = [dict(item) for item in (data or []) if isinstance(item, dict)]

    has_more = any(row.pop(config.more_flag, False) for row in rows)
    return rows, has_more


def _parent_columns(config: GerritEndpointConfig, parent: dict[str, Any]) -> dict[str, Any]:
    return {column: parent.get(parent_field) for parent_field, column in config.include_from_parent.items()}


def _fanout_path(fanout: GerritFanoutConfig, parent: dict[str, Any]) -> Optional[str]:
    key = parent.get(fanout.key_field)
    if key is None:
        return None
    return fanout.path.replace("{key}", quote(str(key), safe="") if fanout.quote_key else str(key))


def _fanout_rows_from_response(
    config: GerritEndpointConfig, fanout: GerritFanoutConfig, parent: dict[str, Any], data: Any
) -> list[dict[str, Any]]:
    if fanout.response_kind == "map_of_lists":
        rows = []
        for key, items in (data or {}).items():
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict):
                    rows.append({fanout.map_key_column: key, **item})
    else:
        rows = [dict(item) for item in (data or []) if isinstance(item, dict)]

    parent_columns = _parent_columns(config, parent)
    return [{**row, **parent_columns} for row in rows]


def _current_revision_file_rows(config: GerritEndpointConfig, change: dict[str, Any]) -> list[dict[str, Any]]:
    revision = change.get("current_revision")
    revision_info = (change.get("revisions") or {}).get(revision) or {}
    parent_columns = _parent_columns(config, change)
    return [
        {
            **file_info,
            "path": path,
            "revision": revision,
            "_revision_number": revision_info.get("_number"),
            **parent_columns,
        }
        for path, file_info in (revision_info.get("files") or {}).items()
        if isinstance(file_info, dict)
    ]


# A reviewer is listed under one state per change; older servers can also list an account under
# REMOVED next to its current state, so the current state wins.
REVIEWER_STATE_PRIORITY = ("REVIEWER", "CC", "REMOVED")


def _reviewer_rows(config: GerritEndpointConfig, change: dict[str, Any]) -> list[dict[str, Any]]:
    reviewers = change.get("reviewers") or {}
    states = [state for state in REVIEWER_STATE_PRIORITY if state in reviewers]
    states += [state for state in reviewers if state not in REVIEWER_STATE_PRIORITY]
    parent_columns = _parent_columns(config, change)
    rows: dict[str, dict[str, Any]] = {}
    for state in states:
        for account in reviewers.get(state) or []:
            if not isinstance(account, dict):
                continue
            # Reviewers added by email without a Gerrit account carry only `email`.
            account_id = account.get("_account_id")
            reviewer_id = str(account_id) if account_id is not None else account.get("email")
            if not reviewer_id or reviewer_id in rows:
                continue
            rows[reviewer_id] = {**account, "reviewer_id": reviewer_id, "state": state, **parent_columns}
    return list(rows.values())


def _connection_error_message(error: Exception) -> str:
    """Translate a low-level requests connection failure into a short, actionable message
    without echoing the raw error, which embeds the customer's host/IP."""
    text = str(error).lower()
    if isinstance(error, requests.exceptions.SSLError):
        return (
            "Couldn't establish a secure (HTTPS) connection to your Gerrit instance. "
            "Check that the instance URL is correct and its TLS certificate is valid."
        )
    if isinstance(error, requests.exceptions.Timeout):
        return (
            "Connecting to your Gerrit instance timed out. "
            "Check that the instance URL is correct and reachable from the public internet."
        )
    if isinstance(error, requests.exceptions.ConnectionError) and (
        "name or service not known" in text or "nodename nor servname" in text or "failed to resolve" in text
    ):
        return (
            "Couldn't resolve the Gerrit host. "
            "Check that the instance URL is spelled correctly and reachable from the public internet."
        )
    return (
        "Couldn't connect to your Gerrit instance. "
        "Check that the instance URL is correct and reachable from the public internet."
    )


def _make_session(username: Optional[str], http_password: Optional[str]) -> requests.Session:
    redact_values = tuple(v for v in (http_password,) if v)
    session = make_tracked_session(allow_redirects=False, redact_values=redact_values)
    if username and http_password:
        session.auth = (username, http_password)
    return session


def validate_credentials(
    host: str,
    username: Optional[str],
    http_password: Optional[str],
    team_id: Optional[int] = None,
    schema_name: Optional[str] = None,
) -> tuple[bool, str | None]:
    """Probe the instance: with credentials, ``/a/accounts/self`` confirms the HTTP password is
    genuine; without, ``/config/server/version`` confirms the instance allows anonymous reads.
    With ``schema_name`` set, probe that endpoint instead — group listing in particular needs an
    authenticated account."""
    try:
        base_url = normalize_host(host)
    except Exception:
        return False, "Invalid Gerrit instance URL"

    hostname = _hostname(host)
    if not hostname or not re.match(r"^[A-Za-z0-9.\-]+$", hostname):
        return False, "Invalid Gerrit instance URL"

    if team_id is not None:
        host_ok, host_err = _is_host_safe(hostname, team_id)
        if not host_ok:
            return False, host_err or HOST_NOT_ALLOWED_ERROR

    authenticated = bool(username and http_password)
    if (username and not http_password) or (http_password and not username):
        return False, "Enter both a username and an HTTP password, or leave both blank for anonymous access"

    session = _make_session(username, http_password)
    api_base = _api_base(base_url, authenticated)

    if schema_name is not None and schema_name in GERRIT_ENDPOINTS:
        config = GERRIT_ENDPOINTS[schema_name]
        params: dict[str, str | list[str]] = {**config.params, "n": "1"}
        if config.path == "/changes/":
            params["q"] = CHANGES_BASE_QUERY
        probe_url = f"{api_base}{config.path}?{urlencode(params, doseq=True)}"
    elif authenticated:
        probe_url = f"{api_base}/accounts/self"
    else:
        probe_url = f"{api_base}/config/server/version"

    # stream=True so the body isn't buffered until we drain it under a cap (see _read_capped_text).
    try:
        with session.get(probe_url, timeout=10, allow_redirects=False, stream=True) as response:
            if response.is_redirect or response.is_permanent_redirect:
                return False, HOST_NOT_ALLOWED_ERROR
            if response.status_code == 200:
                try:
                    parse_gerrit_response(_read_capped_text(response))
                except GerritResponseTooLargeError:
                    return False, (
                        "Gerrit returned an unexpectedly large response. "
                        "Check that the instance URL points to your Gerrit instance."
                    )
                except (json.JSONDecodeError, ValueError):
                    return False, (
                        "Gerrit didn't return a valid API response. "
                        "Check that the instance URL points to your Gerrit instance."
                    )
                return True, None
            if response.status_code == 401:
                return False, "Invalid Gerrit username or HTTP password"
            if response.status_code == 403:
                # Valid token but missing permission for this probe — let source creation through;
                # per-schema probes still report it so users can deselect the table.
                if schema_name is None:
                    return True, None
                return False, "Your Gerrit account lacks permission to read this resource"

            return (
                False,
                f"Gerrit returned an unexpected response (HTTP {response.status_code}). "
                "Check that the instance URL points to your Gerrit instance.",
            )
    except requests.exceptions.RequestException as e:
        return False, _connection_error_message(e)


def _derive_batches(
    config: GerritEndpointConfig,
    rows: list[dict[str, Any]],
    api_base: str,
    fetch: Callable[[str, frozenset[int]], Optional[str]],
    logger: FilteringBoundLogger,
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """Turn a page of listing rows into the endpoint's rows: the rows themselves, the files of
    each change's current revision, the reviewers of each change, or the child rows fetched per
    parent. Each batch comes with the number of listing rows of the page already finished."""
    if config.expand == "current_files":
        yield 0, [file_row for change in rows for file_row in _current_revision_file_rows(config, change)]
        return
    if config.expand == "reviewers":
        yield 0, [reviewer_row for change in rows for reviewer_row in _reviewer_rows(config, change)]
        return

    fanout = config.fanout
    if fanout is None:
        yield 0, rows
        return

    # One batch per parent (or per child page) so fan-out children are never held in memory at once.
    for parents_done, parent in enumerate(rows):
        path = _fanout_path(fanout, parent)
        if path is None:
            continue
        start = 0
        for _ in range(MAX_CHILD_PAGES):
            page_params = {"n": str(fanout.page_size), **({"S": str(start)} if start else {})}
            url = f"{api_base}{path}?{urlencode(page_params)}" if fanout.page_size else f"{api_base}{path}"
            body = fetch(url, fanout.ignore_statuses)
            if body is None:
                # An ignored status still yields an empty batch, so the caller reaches a safe point.
                yield parents_done, []
                break
            data = parse_gerrit_response(body)
            yield parents_done, _fanout_rows_from_response(config, fanout, parent, data)
            # A short page ends the list; a long one means the server ignored `n` and sent everything.
            if not fanout.page_size or not isinstance(data, list) or len(data) != fanout.page_size:
                break
            start += len(data)
        else:
            logger.warning(f"Gerrit: stopped paging {path} after {MAX_CHILD_PAGES} pages")


def get_rows(
    host: str,
    username: Optional[str],
    http_password: Optional[str],
    endpoint: str,
    team_id: int,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GerritResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> Iterator[list[dict[str, Any]]]:
    config = GERRIT_ENDPOINTS[endpoint]
    base_url = normalize_host(host)

    # Re-check at run time (not just source-create) in case the host was edited or now resolves
    # to an internal address (SSRF / DNS rebinding). Only enforced on cloud.
    host_ok, host_err = _is_host_safe(_hostname(host), team_id)
    if not host_ok:
        raise GerritHostNotAllowedError(host_err or HOST_NOT_ALLOWED_ERROR)

    authenticated = bool(username and http_password)
    session = _make_session(username, http_password)
    api_base = _api_base(base_url, authenticated)

    params: dict[str, str | list[str]] = dict(config.params)
    if config.path == "/changes/":
        params["q"] = build_changes_query(db_incremental_field_last_value if should_use_incremental_field else None)

    skipped_statuses: Counter[int] = Counter()
    offset = 0
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None and resume.offset:
        offset = resume.offset
        logger.debug(f"Gerrit: resuming {endpoint} from offset {offset}")

    @retry_with_deadline(
        retry=retry_if_exception_type((GerritRetryableError, requests.ReadTimeout, requests.ConnectionError)),
        stop=stop_after_attempt(MAX_RETRIES),
        wait=wait_exponential_jitter(initial=1, max=30),
        reraise=True,
    )
    def fetch(page_url: str, ignore_statuses: frozenset[int] = frozenset()) -> Optional[str]:
        # Don't follow redirects: a customer-controlled host could 3xx to an internal address,
        # bypassing the host check above (SSRF). stream=True so the body isn't buffered until we
        # drain it under a cap (see _read_capped_text).
        with session.get(page_url, timeout=REQUEST_TIMEOUT_SECONDS, allow_redirects=False, stream=True) as response:
            # Gerrit rate limits surface as 429 with an instance-configured window; back off and retry.
            if response.status_code == 429 or response.status_code >= 500:
                raise GerritRetryableError(
                    f"Gerrit API error (retryable): status={response.status_code}, url={page_url}"
                )
            if response.is_redirect or response.is_permanent_redirect:
                raise GerritHostNotAllowedError(
                    f"Gerrit API returned an unexpected redirect (status={response.status_code}); refusing to follow it"
                )
            if response.status_code in ignore_statuses:
                skipped_statuses[response.status_code] += 1
                return None
            if not response.ok:
                logger.error(
                    f"Gerrit API error: status={response.status_code}, body={_read_capped_text(response)}, url={page_url}"
                )
                response.raise_for_status()

            return _read_capped_text(response)

    while True:
        page_params: dict[str, str | list[str]] = {**params, "n": str(config.page_size)}
        if offset:
            page_params["S"] = str(offset)
        url = f"{api_base}{config.path}?{urlencode(page_params, doseq=True)}"

        body = fetch(url)
        if body is None:
            break
        rows, has_more = _rows_from_response(config, parse_gerrit_response(body))

        if not rows:
            break

        page_start = offset
        offset += len(rows)
        staged = page_start
        for parents_done, batch in _derive_batches(config, rows, api_base, fetch, logger):
            # Stage the finished parents of a fan-out page before the next parent's rows, so a
            # hand-off mid-page re-reads one parent rather than the whole page.
            if page_start + parents_done > staged:
                staged = page_start + parents_done
                resumable_source_manager.save_state(GerritResumeConfig(offset=staged))
            if batch:
                yield batch
            else:
                # The staged offset covers only listing rows whose rows are all yielded, so
                # resuming from it loses nothing after a request that returned no rows.
                resumable_source_manager.safe_point()

        if not has_more:
            break

        # Save AFTER yielding every batch of the page so a crash re-yields the last page rather than skipping it —
        # merge dedupes on the primary key.
        resumable_source_manager.save_state(GerritResumeConfig(offset=offset))

    # Skipped parents otherwise look like a clean sync with fewer rows, e.g. every project when the
    # account cannot read refs/meta/config.
    for status, count in sorted(skipped_statuses.items()):
        logger.info(f"Gerrit: {endpoint} skipped {count} parent resources that answered HTTP {status}")


def gerrit_source(
    host: str,
    username: Optional[str],
    http_password: Optional[str],
    endpoint: str,
    team_id: int,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GerritResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = GERRIT_ENDPOINTS[endpoint]

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            host=host,
            username=username,
            http_password=http_password,
            endpoint=endpoint,
            team_id=team_id,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=config.primary_keys,
        # /changes/ returns newest-first on `updated` with no ascending option, so the pipeline
        # must persist the incremental watermark only at successful job end.
        sort_mode=config.sort_mode,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
