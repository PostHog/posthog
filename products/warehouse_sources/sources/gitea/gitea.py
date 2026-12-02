import re
import dataclasses
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse

import pyarrow as pa
import requests
from asgiref.sync import async_to_sync
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3.exceptions import ReadTimeoutError

from products.warehouse_sources.sources.gitea.settings import GITEA_ENDPOINTS, PAGE_SIZE, GiteaEndpointConfig
from products.warehouse_sources.sources.sdk import (
    ExternalWebhookInfo,
    ResumableSourceManager,
    SourceResponse,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSourceManager,
    WebhookSyncResult,
    frozen,
    make_tracked_session,
    retry_with_deadline,
)

GITEA_API_PATH = "/api/v1"
REQUEST_TIMEOUT_SECONDS = 60
# Gitea instances have no rate limiting by default, but admins can enable it and
# self-hosted boxes are often small — back off on 429/5xx.
MAX_RETRY_ATTEMPTS = 5
# When this many fan-out children 404 and none has answered, the instance lacks the endpoint.
MIN_CHILDREN_NOT_FOUND_FOR_MISSING_ENDPOINT = 5

# Managing repo webhooks needs admin rights on the repository; a read-scoped token gets
# 403 (or 404 when the instance hides the resource entirely).
_WEBHOOK_PERMISSION_HINT = "admin access to the repository (or a token with the `write:repository` scope)"


class GiteaRetryableError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class GiteaResumeConfig:
    next_url: str
    # For a fan-out, the index of the next parent row on the `next_url` page.
    parent_index: int = 0


def normalize_host(host: str) -> str:
    """Normalize the instance URL and reject anything that isn't HTTPS.

    The access token travels in a header to a user-supplied host, so plaintext
    http:// is rejected to keep it off the wire in the clear. Bare hosts default
    to https.
    """
    host = host.strip()
    if not host:
        raise ValueError("Gitea instance URL is required")
    if "://" not in host:
        host = f"https://{host}"
    host = host.rstrip("/")
    # Reject characters that make urlparse (which the SSRF host check trusts) and the HTTP
    # client disagree on the target host. `https://169.254.169.254\@example.com` parses as
    # host example.com here while requests connects to 169.254.169.254 — a backslash or an
    # encoded authority delimiter is the wedge, so refuse them outright.
    lowered = host.lower()
    if "\\" in host or "%5c" in lowered or "%40" in lowered:
        raise ValueError(f"Invalid Gitea instance URL: {host}")
    try:
        parsed = urlparse(host)
        port = parsed.port
    except ValueError:
        raise ValueError(f"Invalid Gitea instance URL: {host}")
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Invalid Gitea instance URL (must be https): {host}")
    # Credentials in the authority (user:pass@host) would ship the token to `host` while the
    # safety check could be aimed elsewhere; require the authority to be exactly host[:port].
    host_part = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    expected_netloc = host_part + (f":{port}" if port else "")
    if parsed.netloc.lower() != expected_netloc.lower():
        raise ValueError(f"Invalid Gitea instance URL: {host}")
    return host


def hostname_of(host: str) -> str:
    return urlparse(normalize_host(host)).hostname or ""


def _api_url(base_url: str, path: str) -> str:
    return f"{normalize_host(base_url)}{GITEA_API_PATH}{path}"


def _get_session(access_token: str) -> requests.Session:
    # No-redirect session is an SSRF boundary: a user-supplied base_url must not be able
    # to bounce API calls (and the token header) to an internal host via a 3xx.
    return make_tracked_session(
        redact_values=(access_token,),
        headers={"Authorization": f"token {access_token}", "Accept": "application/json"},
        allow_redirects=False,
    )


def _pinned_url(base_url: str, url: str) -> str:
    """Pin a pagination URL to the validated Gitea origin.

    next_url comes from the response's Link header (and is persisted in resume state), so a
    tampered response must not be able to redirect the token-bearing request to another host,
    port, or a plaintext http:// URL. Anything off the configured https origin is rejected.
    """
    base, target = urlparse(normalize_host(base_url)), urlparse(url)
    if target.scheme != "https" or target.netloc.lower() != base.netloc.lower():
        raise ValueError(f"Gitea pagination URL {url!r} is not on the configured instance {base_url!r}")
    return url


def _parse_next_url(link_header: str) -> str | None:
    """Return the URL with rel="next" from Gitea's Link header, if any."""
    if not link_header:
        return None
    for part in link_header.split(","):
        part = part.strip()
        match = re.match(r'<([^>]+)>;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


def _parse_total_count(response: requests.Response, data: Any) -> int | None:
    total: Any = data.get("total_count") if isinstance(data, dict) else response.headers.get("X-Total-Count")
    try:
        return int(total)
    except (TypeError, ValueError):
        return None


def _with_page(url: str, page: int) -> str:
    parsed = urlparse(url)
    params = [(key, value) for key, value in parse_qsl(parsed.query) if key != "page"]
    params.append(("page", str(page)))
    return parsed._replace(query=urlencode(params)).geturl()


def _next_page_url(
    config: GiteaEndpointConfig,
    url: str,
    response: requests.Response,
    data: Any,
    page_length: int,
    largest_page_length: int,
) -> str | None:
    if config.pagination == "link_header":
        return _parse_next_url(response.headers.get("Link", ""))
    if config.pagination == "unpaged":
        return None

    page = int(dict(parse_qsl(urlparse(url).query)).get("page") or 1)
    total = _parse_total_count(response, data)
    if total is None:
        return None if page_length == 0 else _with_page(url, page + 1)
    # Visible rows are a conservative proxy for the server's possibly-clamped page size.
    # Falling back to one also bounds a walk whose backing rows are all filtered out.
    effective_page_length = max(largest_page_length, 1)
    if (page - 1) * effective_page_length + page_length >= total:
        return None
    return _with_page(url, page + 1)


@frozen
class _Page:
    rows: list[dict[str, Any]]
    next_url: str | None


def _format_timestamp(value: Any) -> str:
    """Format an incremental cursor as the RFC 3339 Z form Gitea's `since` expects."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%dT00:00:00Z")
    return str(value)


def _build_initial_url(
    config: GiteaEndpointConfig,
    base_url: str,
    repository: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    index: int | None = None,
) -> str:
    params: dict[str, Any] = {**config.extra_params}
    if config.pagination != "unpaged":
        params["limit"] = PAGE_SIZE
    # `since` is inclusive, so the boundary row is re-fetched and deduped by primary key
    # on merge — safer than missing a row updated in the same second as the watermark.
    if config.supports_since and should_use_incremental_field and db_incremental_field_last_value is not None:
        params["since"] = _format_timestamp(db_incremental_field_last_value)
    path = config.path.format(repository=repository, index=index)
    url = _api_url(base_url, path)
    return f"{url}?{urlencode(params)}" if params else url


def validate_credentials(base_url: str, access_token: str, repository: str) -> tuple[bool, str | None]:
    """Confirm the token can read the configured repository."""
    url = _api_url(base_url, f"/repos/{repository}")
    try:
        response = _get_session(access_token).get(url, timeout=10)
    except requests.exceptions.RequestException as e:
        return False, str(e)

    if response.status_code == 200:
        return True, None
    if response.status_code == 401:
        return False, "Invalid Gitea access token"
    if response.status_code == 404:
        return False, f"Repository '{repository}' not found or not accessible with this token"
    if 300 <= response.status_code < 400:
        return False, "The Gitea instance URL redirected the request; enter the instance's canonical https URL"

    try:
        message = response.json().get("message", response.text)
    except Exception:
        message = response.text
    return False, message


def _flatten_commit(item: dict[str, Any]) -> dict[str, Any]:
    """Lift the nested git author/committer info to top-level columns for easy querying."""
    commit_data = item.get("commit")
    if isinstance(commit_data, dict):
        item["message"] = commit_data.get("message")
        author = commit_data.get("author")
        if isinstance(author, dict):
            item["author_name"] = author.get("name")
            item["author_email"] = author.get("email")
        committer = commit_data.get("committer")
        if isinstance(committer, dict):
            item["committer_name"] = committer.get("name")
            item["committer_email"] = committer.get("email")

    # Top-level author/committer are Gitea user objects (null when the git identity
    # doesn't map to an instance account).
    user = item.get("author")
    if isinstance(user, dict):
        item["author_id"] = user.get("id")
        item["author_login"] = user.get("login")
    user = item.get("committer")
    if isinstance(user, dict):
        item["committer_id"] = user.get("id")
        item["committer_login"] = user.get("login")

    return item


def _add_comment_issue_number(item: dict[str, Any]) -> dict[str, Any]:
    """Derive the issue or pull request number from the comment's URL, as the list carries no
    other reference to it. Pull request comments leave issue_url empty."""
    url = item.get("issue_url") or item.get("pull_request_url")
    tail = url.rstrip("/").rsplit("/", 1)[-1] if isinstance(url, str) else ""
    item["issue_number"] = int(tail) if tail.isdigit() else None
    return item


def _replace_issue_with_number(item: dict[str, Any]) -> dict[str, Any]:
    """Keep only the number of the nested issue. The issues table already holds the full
    issue, and repeating its body on every time entry bloats the rows."""
    issue = item.pop("issue", None)
    item["issue_number"] = issue.get("number") if isinstance(issue, dict) else None
    return item


def _add_reaction_user(item: dict[str, Any]) -> dict[str, Any]:
    user = item.get("user")
    item["user_id"] = user.get("id") if isinstance(user, dict) else None
    item["user_login"] = user.get("login") if isinstance(user, dict) else None
    return item


def _get_item_mapper(endpoint: str) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    if endpoint == "commits":
        return _flatten_commit
    if endpoint == "issue_comments":
        return _add_comment_issue_number
    if endpoint == "tracked_times":
        return _replace_issue_with_number
    if endpoint == "issue_reactions":
        return _add_reaction_user
    return None


@retry_with_deadline(
    retry=retry_if_exception_type(
        (
            GiteaRetryableError,
            requests.ReadTimeout,
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        )
    ),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential_jitter(initial=2, max=60),
    reraise=True,
)
def _fetch_page(
    session: requests.Session, url: str, logger: FilteringBoundLogger, no_retry_statuses: tuple[int, ...] = ()
) -> requests.Response:
    # The adapter still retries `no_retry_statuses` a few times with a short backoff. Only this
    # slower retry loop skips them.
    response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)

    if (response.status_code == 429 or response.status_code >= 500) and response.status_code not in no_retry_statuses:
        raise GiteaRetryableError(f"Gitea API error (retryable): status={response.status_code}, url={url}")

    # The session never follows redirects (SSRF boundary); a 3xx means the instance is
    # pointing us elsewhere, so treat it as a hard upstream error.
    if 300 <= response.status_code < 400:
        raise ValueError(f"Gitea API returned an unexpected redirect: status={response.status_code}, url={url}")

    if not response.ok:
        log = logger.debug if response.status_code in no_retry_statuses else logger.error
        log(f"Gitea API error: status={response.status_code}, body={response.text[:500]}, url={url}")
        response.raise_for_status()

    return response


def _iter_pages(
    session: requests.Session,
    url: str,
    config: GiteaEndpointConfig,
    base_url: str,
    logger: FilteringBoundLogger,
) -> Iterator[_Page]:
    """Yield each page and its successor URL, starting from ``url``."""
    largest_page_length = 0
    while True:
        response = _fetch_page(session, url, logger, config.skipped_statuses)
        data = response.json()
        items = data.get(config.data_selector) if config.data_selector and isinstance(data, dict) else data
        if not isinstance(items, list):
            return

        largest_page_length = max(largest_page_length, len(items))
        next_url = _next_page_url(config, url, response, data, len(items), largest_page_length)
        if next_url is not None:
            next_url = _pinned_url(base_url, next_url)

        yield _Page(rows=[item for item in items if isinstance(item, dict)], next_url=next_url)

        if not next_url:
            return
        url = next_url


def _is_read_timeout(error: requests.ConnectionError) -> bool:
    # After the adapter's retries, a read timeout arrives wrapped in a MaxRetryError.
    reason = getattr(error.args[0], "reason", None) if error.args else None
    return isinstance(error, requests.ReadTimeout) or isinstance(reason, ReadTimeoutError)


@frozen
class _ChildRows:
    rows: list[dict[str, Any]]
    not_found: bool = False


def _get_child_rows(
    session: requests.Session,
    base_url: str,
    child_url: str,
    config: GiteaEndpointConfig,
    number: int,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GiteaResumeConfig],
) -> _ChildRows:
    """Read every child page of one parent row into one list, so the caller can stage the
    cursor past this parent before it yields the rows."""
    assert config.parent_number_column is not None
    item_mapper = _get_item_mapper(config.name)
    rows: list[dict[str, Any]] = []
    pages_read = 0
    try:
        for child_page in _iter_pages(session, child_url, config, base_url, logger):
            pages_read += 1
            page_rows = [item_mapper(row) for row in child_page.rows] if item_mapper else child_page.rows
            for row in page_rows:
                row[config.parent_number_column] = number
            rows.extend(page_rows)
            if child_page.next_url and config.max_child_pages and pages_read >= config.max_child_pages:
                logger.warning(
                    "Gitea: page cap reached, keeping the first pages",
                    endpoint=config.name,
                    parent=config.parent,
                    parent_number=number,
                    max_child_pages=config.max_child_pages,
                )
                break
            if not rows:
                # Nothing of this parent is held, and the staged cursor starts at this parent.
                resumable_source_manager.safe_point()
    except requests.ConnectionError as e:
        # Gitea computes a whole diff for each files page, and a huge one can outlast every
        # retry. Skip that parent, as for a skipped status, so it cannot block the table.
        if not config.skipped_statuses or pages_read or not _is_read_timeout(e):
            raise
        logger.warning(f"Gitea: {config.parent} #{number} timed out, skipping {config.name}")
        return _ChildRows(rows=[])
    except requests.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else None
        # The parent was deleted after the parent page was listed.
        if status_code == 404:
            logger.debug(f"Gitea: {config.parent} #{number} not found, skipping {config.name}")
            return _ChildRows(rows=[], not_found=True)
        if status_code not in config.skipped_statuses:
            raise
        if pages_read:
            # Gitea computes the same diff for every page, so a failure after the first page is
            # not the permanent failure that the skip is for.
            raise GiteaRetryableError(
                f"Gitea returned {status_code} on page {pages_read + 1} of {config.name} for {config.parent} #{number}"
            ) from e
        # A longer outage also fails the next parent page request, which still retries and
        # then fails the run.
        logger.warning(f"Gitea: {config.parent} #{number} returned {status_code}, skipping {config.name}")
    return _ChildRows(rows=rows)


def _get_fan_out_rows(
    session: requests.Session,
    base_url: str,
    repository: str,
    config: GiteaEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GiteaResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    assert config.parent is not None and config.parent_number_column is not None
    parent_config = GITEA_ENDPOINTS[config.parent]

    # Resume state holds a parent page and the index of the next parent on it: every child of
    # the parents before it is written.
    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None:
        parent_url = _pinned_url(base_url, resume_config.next_url)
        skip_parents = resume_config.parent_index
        logger.debug(f"Gitea: resuming {config.name} fan-out from parent URL: {parent_url}")
    else:
        parent_url = _build_initial_url(
            parent_config, base_url, repository, should_use_incremental_field, db_incremental_field_last_value
        )
        skip_parents = 0

    parents_seen = 0
    parents_not_found = 0
    # An offset-paged parent list shifts when a parent is added during the walk, so a page
    # can repeat the last parent of the page before it.
    fanned_out: set[int] = set()
    page_url = parent_url
    for parent_page in _iter_pages(session, parent_url, parent_config, base_url, logger):
        for index, parent in enumerate(parent_page.rows):
            number = parent.get("number")
            if index < skip_parents or not isinstance(number, int) or number in fanned_out:
                continue
            fanned_out.add(number)
            parents_seen += 1
            child_url = _build_initial_url(
                config, base_url, repository, should_use_incremental_field, db_incremental_field_last_value, number
            )
            child = _get_child_rows(session, base_url, child_url, config, number, logger, resumable_source_manager)
            if child.not_found:
                parents_not_found += 1
                if (
                    config.not_found_error
                    and parents_not_found == parents_seen
                    and parents_not_found >= MIN_CHILDREN_NOT_FOUND_FOR_MISSING_ENDPOINT
                ):
                    raise ValueError(config.not_found_error)

            resumable_source_manager.save_state(GiteaResumeConfig(next_url=page_url, parent_index=index + 1))
            if child.rows:
                yield child.rows
            else:
                resumable_source_manager.safe_point()

        # The next parent stages the next page. A resume between pages re-reads this page and
        # skips every parent on it.
        skip_parents = 0
        if parent_page.next_url:
            page_url = parent_page.next_url
        resumable_source_manager.safe_point()

    # Every child 404s when the instance predates the endpoint.
    if config.not_found_error and parents_seen and parents_not_found == parents_seen:
        raise ValueError(config.not_found_error)


def get_rows(
    base_url: str,
    access_token: str,
    repository: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GiteaResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    config = GITEA_ENDPOINTS[endpoint]
    session = _get_session(access_token)

    if config.parent is not None:
        yield from _get_fan_out_rows(
            session,
            base_url,
            repository,
            config,
            logger,
            resumable_source_manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        )
        return

    item_mapper = _get_item_mapper(endpoint)

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None:
        url: str = _pinned_url(base_url, resume_config.next_url)
        logger.debug(f"Gitea: resuming from URL: {url}")
    else:
        url = _build_initial_url(
            config, base_url, repository, should_use_incremental_field, db_incremental_field_last_value
        )

    seen_ids: set[Any] = set()
    try:
        for page in _iter_pages(session, url, config, base_url, logger):
            rows = [item_mapper(item) for item in page.rows] if item_mapper else page.rows
            if config.dedupe_across_pages:
                unseen = [row for row in rows if row.get("id") not in seen_ids]
                if len(unseen) < len(rows):
                    # The total is fixed, so a repeated entry means another one moved past
                    # this page boundary and this run may miss it.
                    logger.warning(
                        "Gitea: page repeated entries of an unordered list, so the run may miss some",
                        endpoint=config.name,
                        repeated=len(rows) - len(unseen),
                    )
                rows = unseen
                seen_ids.update(row.get("id") for row in rows)
            if page.next_url:
                resumable_source_manager.save_state(GiteaResumeConfig(next_url=page.next_url))
            if rows:
                yield rows
            else:
                # A page can hold only repeated entries.
                resumable_source_manager.safe_point()
    except requests.HTTPError as e:
        if config.not_found_error and e.response is not None and e.response.status_code in config.not_found_statuses:
            raise ValueError(config.not_found_error) from e
        raise


def _make_webhook_dedupe_transformer(primary_key: str, version_keys: list[str]) -> Callable[[pa.Table], pa.Table]:
    """Collapse a webhook batch to one row per ``primary_key`` — the one ranking newest by
    ``version_keys`` (newest first, NULLs last). Gitea emits one issue/PR as separate
    opened -> edited -> closed events sharing an id, and the delta merge doesn't dedupe
    within a source batch, so without this it keeps whichever event landed last in batch
    order and can freeze rows at a stale state."""

    def transform(table: pa.Table) -> pa.Table:
        present_version_keys = [key for key in version_keys if key in table.column_names]
        if table.num_rows == 0 or primary_key not in table.column_names or not present_version_keys:
            return table

        ids = table.column(primary_key).to_pylist()
        version_columns = [table.column(key).to_pylist() for key in present_version_keys]

        def rank(row_index: int) -> tuple[tuple[int, Any], ...]:
            # A present value beats NULL (NULLS LAST); among present values a larger one is
            # newer (ISO-8601 timestamps compare correctly as strings). The leading flag keeps
            # NULLs from ever being order-compared against a real value.
            return tuple(
                (1, column[row_index]) if column[row_index] is not None else (0, "") for column in version_columns
            )

        best_index_by_id: dict[Any, int] = {}
        for index, object_id in enumerate(ids):
            if object_id is None:
                continue
            best = best_index_by_id.get(object_id)
            # On a tie (>=, not >) the later-arriving row wins: timestamps are second-coarse,
            # and rows arrive in delivery order, so the later index is the newer event.
            if best is None or rank(index) >= rank(best):
                best_index_by_id[object_id] = index

        # Preserve input order among the survivors. Explicit int64 so an empty result doesn't
        # infer a null-typed index array.
        return table.take(pa.array(sorted(best_index_by_id.values()), type=pa.int64()))

    return transform


def gitea_source(
    base_url: str,
    access_token: str,
    repository: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[GiteaResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    webhook_source_manager: Optional[WebhookSourceManager] = None,
) -> SourceResponse:
    endpoint_config = GITEA_ENDPOINTS[endpoint]

    # Steady-state webhook ingestion replaces the poll once the initial backfill is
    # complete and the schema is in webhook sync mode; otherwise the poll path runs.
    webhook_enabled = (
        async_to_sync(webhook_source_manager.webhook_enabled)() if webhook_source_manager is not None else False
    )

    def items() -> Iterator[Any] | AsyncIterator[Any]:
        if webhook_enabled:
            assert webhook_source_manager is not None
            # The Hog template lands the nested issue/pull_request object as the row, which
            # matches the polled REST shape (Gitea serializes one struct per resource for
            # both). Collapse each drain batch to the latest event per id.
            transformer = (
                _make_webhook_dedupe_transformer(endpoint_config.primary_keys[0], endpoint_config.version_keys)
                if endpoint_config.version_keys
                else None
            )
            return webhook_source_manager.get_items(table_transformer=transformer)

        return get_rows(
            base_url=base_url,
            access_token=access_token,
            repository=repository,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        )

    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=list(endpoint_config.primary_keys),
        # Incremental endpoints (issues, commits) arrive newest-first while filtering
        # server-side on `since`, so the watermark persists at end of run (desc). See
        # settings.py for the per-endpoint verification notes.
        sort_mode=endpoint_config.sort_mode,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if endpoint_config.partition_key else None,
        partition_format="week" if endpoint_config.partition_key else None,
        partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
    )


def _is_repo_hook_permission_error(response: requests.Response) -> bool:
    """A token without repo admin rights can't manage webhooks — Gitea returns 403 (or 404
    when the resource is hidden from the token). Treat both as the permission case so
    callers fall back to manual setup instead of retrying."""
    return response.status_code in (403, 404)


def create_repo_webhook(
    base_url: str, access_token: str, repository: str, webhook_url: str, events: list[str], secret: str
) -> WebhookCreationResult:
    """Create a repo webhook via POST /repos/{repository}/hooks.

    Returns a failed (not raised) result when the token lacks admin rights so the caller
    can surface a manual-setup caption instead of hard-failing.
    """
    payload = {
        "type": "gitea",
        "active": True,
        "branch_filter": "*",
        "events": events,
        "config": {
            "url": webhook_url,
            "content_type": "json",
            "secret": secret,
        },
    }

    try:
        response = _get_session(access_token).post(
            _api_url(base_url, f"/repos/{repository}/hooks"), json=payload, timeout=30
        )
    except requests.exceptions.RequestException as e:
        return WebhookCreationResult(success=False, error=f"Failed to create webhook automatically: {e}")

    if response.status_code in (200, 201):
        # Gitea never echoes the secret back, so return the one we generated as
        # extra_inputs — the framework persists it onto the hog function's signing_secret
        # input, which the template uses to verify X-Gitea-Signature.
        return WebhookCreationResult(success=True, extra_inputs={"signing_secret": secret})

    if _is_repo_hook_permission_error(response):
        return WebhookCreationResult(
            success=False,
            error=(
                f"Your Gitea token lacks {_WEBHOOK_PERMISSION_HINT} needed to create a repository webhook. "
                "Add it and reconnect, or set up the webhook manually following the steps below."
            ),
        )

    return WebhookCreationResult(
        success=False, error=f"Failed to create webhook automatically: {response.status_code} {response.text}"
    )


def _list_repo_hooks(
    base_url: str, access_token: str, repository: str
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """List repo webhooks via GET /repos/{repository}/hooks. Returns (hooks, error); error is
    ``"permission"`` when the token lacks admin rights so callers can fall back to manual setup."""
    try:
        response = _get_session(access_token).get(
            _api_url(base_url, f"/repos/{repository}/hooks?limit={PAGE_SIZE}"), timeout=30
        )
    except requests.exceptions.RequestException as e:
        return None, str(e)

    if _is_repo_hook_permission_error(response):
        return None, "permission"
    if not response.ok:
        return None, f"{response.status_code} {response.text}"

    hooks = response.json()
    return (hooks if isinstance(hooks, list) else []), None


def _match_hook_by_url(hooks: list[dict[str, Any]], webhook_url: str) -> dict[str, Any] | None:
    for hook in hooks:
        # `config` can be present-but-null on some hook shapes; `or {}` guards the null case.
        if (hook.get("config") or {}).get("url") == webhook_url:
            return hook
    return None


def delete_repo_webhook(base_url: str, access_token: str, repository: str, webhook_url: str) -> WebhookDeletionResult:
    """Find the repo webhook matching webhook_url and DELETE /repos/{repository}/hooks/{id}."""
    hooks, error = _list_repo_hooks(base_url, access_token, repository)
    if error == "permission":
        return WebhookDeletionResult(
            success=False,
            error=f"Your Gitea token lacks {_WEBHOOK_PERMISSION_HINT}. Please delete the webhook manually.",
        )
    if error is not None:
        return WebhookDeletionResult(success=False, error=f"Failed to delete webhook: {error}")

    hook = _match_hook_by_url(hooks or [], webhook_url)
    if hook is None:
        # Nothing to delete — the end state we wanted.
        return WebhookDeletionResult(success=True)

    try:
        response = _get_session(access_token).delete(
            _api_url(base_url, f"/repos/{repository}/hooks/{hook['id']}"), timeout=30
        )
    except requests.exceptions.RequestException as e:
        return WebhookDeletionResult(success=False, error=f"Failed to delete webhook: {e}")

    # 404 here means the hook vanished between the list and the DELETE — also the end
    # state we wanted, so don't map it to the permission case.
    if response.status_code in (200, 204, 404):
        return WebhookDeletionResult(success=True)
    if response.status_code == 403:
        return WebhookDeletionResult(
            success=False,
            error=f"Your Gitea token lacks {_WEBHOOK_PERMISSION_HINT}. Please delete the webhook manually.",
        )
    return WebhookDeletionResult(
        success=False, error=f"Failed to delete webhook: {response.status_code} {response.text}"
    )


def update_repo_webhook_events(
    base_url: str, access_token: str, repository: str, webhook_url: str, events: list[str]
) -> WebhookSyncResult:
    """Add ``events`` to the repo webhook matching ``webhook_url``, writing only on drift.

    Additive on purpose: the PATCH sends the union of current and desired events, so
    events the user subscribed themselves are never dropped. Permission errors return a
    failed (not raised) result so schema-enable can proceed with a warning."""
    if not events:
        return WebhookSyncResult(success=True)

    hooks, error = _list_repo_hooks(base_url, access_token, repository)
    if error == "permission":
        return WebhookSyncResult(
            success=False,
            error=(
                f"Your Gitea token lacks {_WEBHOOK_PERMISSION_HINT} needed to update the repository webhook. "
                f"Add it and reconnect, or add these events to the webhook manually: {', '.join(events)}."
            ),
        )
    if error is not None:
        return WebhookSyncResult(success=False, error=f"Failed to update webhook events: {error}")

    hook = _match_hook_by_url(hooks or [], webhook_url)
    if hook is None:
        # No matching webhook, so nothing to reconcile (creation is handled elsewhere).
        return WebhookSyncResult(success=True)

    current = set(hook.get("events") or [])
    if all(event in current for event in events):
        return WebhookSyncResult(success=True)

    merged = sorted(current | set(events))
    try:
        response = _get_session(access_token).patch(
            _api_url(base_url, f"/repos/{repository}/hooks/{hook['id']}"), json={"events": merged}, timeout=30
        )
    except requests.exceptions.RequestException as e:
        return WebhookSyncResult(success=False, error=f"Failed to update webhook events: {e}")

    if response.ok:
        return WebhookSyncResult(success=True)
    return WebhookSyncResult(
        success=False, error=f"Failed to update webhook events: {response.status_code} {response.text}"
    )


def get_repo_webhook_info(base_url: str, access_token: str, repository: str, webhook_url: str) -> ExternalWebhookInfo:
    """List repo webhooks and match config.url == webhook_url."""
    hooks, error = _list_repo_hooks(base_url, access_token, repository)
    if error == "permission":
        return ExternalWebhookInfo(
            exists=False,
            error=f"Your Gitea token lacks {_WEBHOOK_PERMISSION_HINT} needed to read repository webhooks.",
        )
    if error is not None:
        return ExternalWebhookInfo(exists=False, error=f"Failed to check webhook status: {error}")

    hook = _match_hook_by_url(hooks or [], webhook_url)
    if hook is None:
        return ExternalWebhookInfo(exists=False)
    return ExternalWebhookInfo(
        exists=True,
        url=webhook_url,
        enabled_events=hook.get("events"),
        status="active" if hook.get("active") else "disabled",
        created_at=hook.get("created_at"),
    )
