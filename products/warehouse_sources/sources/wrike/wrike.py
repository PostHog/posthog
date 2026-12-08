import json
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit

import structlog

from products.warehouse_sources.sources.sdk import (
    BearerTokenAuth,
    ClientConfig,
    DependentEndpointConfig,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    parse_datetime_or_epoch,
    rest_api_resource,
    validate_via_probe,
)
from products.warehouse_sources.sources.wrike.settings import WRIKE_ENDPOINTS, WrikeEndpointConfig

logger = structlog.get_logger(__name__)

# Wrike serves each account from a region-specific host (www.wrike.com, app-us2.wrike.com,
# app-eu.wrike.com, ...). The user supplies their host; we only ever send the token to a
# *.wrike.com host to avoid being retargeted at an attacker-controlled or internal address.
WRIKE_HOST_SUFFIX = "wrike.com"
API_PATH = "/api/v4"
# Wrike caps paginated list pages at 1000 items.
PAGE_SIZE = 1000
# Paginated endpoints carry a `nextPageToken` in the body; the same token is sent back as a query param.
NEXT_PAGE_TOKEN = "nextPageToken"
# (connect, read) seconds, so a stalled Wrike response can't hold an import worker indefinitely.
REQUEST_TIMEOUT = (10, 60)

# `GET /comments` only accepts a createdDate range of 7 days or less, returns at most 1000 comments
# and has no next page. The comments walk reads the account in windows and splits a full window.
COMMENTS_WINDOW = timedelta(days=7)
COMMENTS_LIMIT = 1000
# Used when the account record has no registration date. Wrike launched in 2006.
COMMENTS_EARLIEST_START = datetime(2006, 1, 1, tzinfo=UTC)
WRIKE_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
ONE_SECOND = timedelta(seconds=1)


@dataclasses.dataclass(frozen=False)
class WrikeResumeConfig:
    next_page_token: str


def _normalize_host(host: str) -> str:
    """Extract the bare hostname the credential would actually be sent to.

    The user-supplied value is parsed as a URL and reduced to its hostname, so a value
    carrying a path, query, port, or credentials (e.g. `evil.com?.wrike.com` or
    `internal.service/x.wrike.com`) can't smuggle a non-Wrike netloc past `is_host_valid`'s
    suffix check — `requests` would otherwise connect to `evil.com`/`internal.service`.
    Both validation and URL construction go through this, so the validated host and the
    connection target are always the same value."""
    candidate = host.strip().lower()
    if "://" not in candidate:
        candidate = f"//{candidate}"
    return urlsplit(candidate).hostname or ""


def is_host_valid(host: str) -> bool:
    """Only allow Wrike-owned hosts as the credential target (anti-SSRF)."""
    if not host:
        return False
    hostname = _normalize_host(host)
    return hostname == WRIKE_HOST_SUFFIX or hostname.endswith(f".{WRIKE_HOST_SUFFIX}")


def _base_url(host: str) -> str:
    return f"https://{_normalize_host(host)}{API_PATH}"


def _build_url(host: str, path: str, params: dict[str, Any]) -> str:
    clean_params = {key: value for key, value in params.items() if value is not None}
    base = f"{_base_url(host)}{path}"
    if not clean_params:
        return base
    return f"{base}?{urlencode(clean_params)}"


def validate_credentials(access_token: str, host: str) -> tuple[bool, str | None]:
    """Confirm the access token is genuine. `/contacts?me=true` is a cheap authenticated probe
    that returns the current user."""
    if not is_host_valid(host):
        return False, "Host must be a Wrike domain (e.g. www.wrike.com or app-us2.wrike.com)"

    url = _build_url(host, "/contacts", {"me": "true"})
    ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(access_token,)),
        url,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    if ok:
        return True, None
    if status == 401:
        return False, "Invalid Wrike access token"
    if status == 403:
        return False, "Wrike access token is missing the required permissions"

    return False, f"Wrike API error: status={status}"


def _client_config(access_token: str, host: str) -> ClientConfig:
    return {
        "base_url": _base_url(host),
        "headers": {"Accept": "application/json"},
        "auth": {"type": "bearer", "token": access_token},
        # Pin every request (base and paginated) to the validated Wrike host so a tampered
        # response can't retarget the credential off-host.
        "allowed_hosts": [],
        "request_timeout": REQUEST_TIMEOUT,
    }


def _fanout_source(
    access_token: str,
    host: str,
    config: WrikeEndpointConfig,
    fanout: DependentEndpointConfig,
    team_id: int,
    job_id: str,
) -> SourceResponse:
    # The parent listing and every child response are single, unpaginated `data` arrays.
    resource = build_dependent_resource(
        endpoint_configs=WRIKE_ENDPOINTS,
        child_endpoint=config.name,
        fanout=fanout,
        client_config=_client_config(access_token, host),
        path_format_values={},
        team_id=team_id,
        job_id=job_id,
        db_incremental_field_last_value=None,
        parent_endpoint_extra={"data_selector": "data", "paginator": SinglePagePaginator()},
        child_endpoint_extra={"data_selector": "data", "paginator": SinglePagePaginator()},
        page_size_param=None,
    )
    return _make_source_response(config, resource)


def _rest_client(access_token: str, host: str) -> RESTClient:
    return RESTClient(
        base_url=_base_url(host),
        headers={"Accept": "application/json"},
        auth=BearerTokenAuth(token=access_token),
        allowed_hosts=[],
        request_timeout=REQUEST_TIMEOUT,
    )


def _get_data(client: RESTClient, path: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    pages = client.paginate(path, params=params, data_selector="data", paginator=SinglePagePaginator())
    return [row for page in pages for row in page]


def _comments_start(client: RESTClient, db_incremental_field_last_value: Optional[Any]) -> datetime:
    if db_incremental_field_last_value is not None:
        start = parse_datetime_or_epoch(db_incremental_field_last_value)
        if start is None:
            raise ValueError(f"Unreadable Wrike comments cursor: {db_incremental_field_last_value!r}")
        return start.replace(microsecond=0)

    accounts = _get_data(client, "/account")
    registered = parse_datetime_or_epoch(accounts[0].get("createdDate")) if accounts else None
    return (registered or COMMENTS_EARLIEST_START).replace(microsecond=0)


def _comment_window_params(start: datetime, end: datetime) -> dict[str, Any]:
    window = {"start": start.strftime(WRIKE_DATETIME_FORMAT), "end": end.strftime(WRIKE_DATETIME_FORMAT)}
    return {"createdDate": json.dumps(window, separators=(",", ":"))}


def _iter_comment_window(
    client: RESTClient,
    start: datetime,
    end: datetime,
    resumable_source_manager: ResumableSourceManager[WrikeResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    pending = [(start, end)]
    while pending:
        window_start, window_end = pending.pop()
        rows = _get_data(client, "/comments", _comment_window_params(window_start, window_end))
        span = int((window_end - window_start).total_seconds())
        if len(rows) >= COMMENTS_LIMIT and span > 0:
            # A full response may hide more comments, so read each half again. The earlier half is
            # pushed last, so it is read first and the rows stay in createdDate order.
            middle = window_start + timedelta(seconds=span // 2)
            pending.append((middle + ONE_SECOND, window_end))
            pending.append((window_start, middle))
            resumable_source_manager.safe_point()
            continue
        if len(rows) >= COMMENTS_LIMIT:
            logger.warning(
                "wrike_comments_window_at_limit",
                window_start=window_start.isoformat(),
                window_end=window_end.isoformat(),
                rows=len(rows),
            )
        if rows:
            yield sorted(rows, key=lambda row: row.get("createdDate") or "")
        else:
            resumable_source_manager.safe_point()


def _iter_comments(
    access_token: str,
    host: str,
    resumable_source_manager: ResumableSourceManager[WrikeResumeConfig],
    db_incremental_field_last_value: Optional[Any],
) -> Iterator[list[dict[str, Any]]]:
    client = _rest_client(access_token, host)
    now = datetime.now(UTC).replace(microsecond=0)
    window_start = _comments_start(client, db_incremental_field_last_value)
    # The windows do not overlap, so a full refresh never reads a comment twice. An incremental run
    # starts at the stored createdDate itself, and the merge on `id` drops the repeated rows.
    while window_start <= now:
        window_end = min(window_start + COMMENTS_WINDOW - ONE_SECOND, now)
        yield from _iter_comment_window(client, window_start, window_end, resumable_source_manager)
        window_start = window_end + ONE_SECOND


def _make_source_response(config: WrikeEndpointConfig, resource: Any, column_hints: Any = None) -> SourceResponse:
    return SourceResponse(
        name=config.name,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        sort_mode="asc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        column_hints=column_hints,
    )


def wrike_source(
    access_token: str,
    host: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[WrikeResumeConfig],
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = WRIKE_ENDPOINTS[endpoint]

    if not is_host_valid(host):
        raise ValueError(f"Refusing to send Wrike credentials to non-Wrike host: {host}")

    if config.fanout is not None:
        return _fanout_source(access_token, host, config, config.fanout, team_id, job_id)

    if endpoint == "comments":
        return _make_source_response(
            config,
            _iter_comments(access_token, host, resumable_source_manager, db_incremental_field_last_value),
        )

    params: dict[str, Any] = {**config.params, **({"pageSize": PAGE_SIZE} if config.paginated else {})}
    paginator = (
        JSONResponseCursorPaginator(cursor_path=NEXT_PAGE_TOKEN, cursor_param=NEXT_PAGE_TOKEN)
        if config.paginated
        else SinglePagePaginator()
    )

    rest_config: RESTAPIConfig = {
        "client": _client_config(access_token, host),
        "resource_defaults": {},
        "resources": [
            {
                "name": endpoint,
                "endpoint": {
                    "path": config.path,
                    "params": params,
                    "data_selector": "data",
                    "paginator": paginator,
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if config.paginated and resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"cursor": resume.next_page_token}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Save AFTER a page is yielded, only while a next-page token remains, so a crash re-yields
        # the last page (merge dedupes) rather than skipping it.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(WrikeResumeConfig(next_page_token=str(state["cursor"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return _make_source_response(config, resource, resource.column_hints)
