import logging
import dataclasses
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from requests import Request, Response
from requests.exceptions import RequestException

from products.warehouse_sources.sources.loop_returns.settings import (
    CURSOR_PAGE_SIZE,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_PAGE_SIZE,
    FILTER_FIELDS,
    LOOP_RETURNS_ENDPOINTS,
    MAX_BACKFILL_DAYS,
    MAX_WINDOW_DAYS,
    OFFSET_PAGE_SIZE,
    LoopReturnsEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    Endpoint,
    EndpointResource,
    OffsetPaginator,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    format_datetime,
    make_tracked_session,
    rename_parent_fields,
    rest_api_resource,
    rest_api_resources,
)

logger = logging.getLogger(__name__)

# Loop versions its API by date in the URL path (`/api/2026-10/...`). `v1` is a legacy
# convenience alias for the `2026-07` GA release, kept for backward compatibility and removed when
# `2026-07` sunsets; new integrations pin an explicit date version.
API_VERSION_V1 = "v1"
API_VERSION_2026_07 = "2026-07"
API_VERSION_2026_10 = "2026-10"

API_HOST = "https://api.loopreturns.com"
AUTH_HEADER = "X-Authorization"
PROBE_TIMEOUT_SECONDS = 30
INVALID_START_DATE_ERROR = "Start date must be a date or datetime, for example 2024-01-01"
START_DATE_TOO_OLD_ERROR = (
    f"Start date can't be more than {MAX_BACKFILL_DAYS // 365} years ago. Pick a more recent date."
)


def base_url(api_version: str) -> str:
    return f"{API_HOST}/api/{api_version}"


def parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    raise ValueError(f"Cannot parse a datetime from {value!r}")


def start_date_error(start_date: str, now: Optional[datetime] = None) -> Optional[str]:
    """Why a configured start date is unusable, or None if it's fine.

    Rejects a date we can't parse, and one reaching back further than `MAX_BACKFILL_DAYS`: the
    returns endpoint walks history one window per state pass, so an unbounded lookback would turn
    a single sync into thousands of empty-window requests.
    """
    try:
        parsed = parse_datetime(start_date)
    except ValueError:
        return INVALID_START_DATE_ERROR

    floor = (now or datetime.now(UTC)) - timedelta(days=MAX_BACKFILL_DAYS)
    if parsed < floor:
        return START_DATE_TOO_OLD_ERROR

    return None


def resolve_window_start(
    *,
    now: datetime,
    start_date: str | None = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> datetime:
    """Where a sync begins walking Loop's history.

    An incremental run resumes at the stored watermark. Everything else starts at the configured
    start date, falling back to `DEFAULT_BACKFILL_DAYS` — Loop returns only the previous 24 hours
    when neither `from` nor `to` is sent, so a fresh sync always needs an explicit start.
    """
    if should_use_incremental_field and db_incremental_field_last_value is not None:
        return parse_datetime(db_incremental_field_last_value)

    if start_date:
        return parse_datetime(start_date)

    return now - timedelta(days=DEFAULT_BACKFILL_DAYS)


def resolve_filter_field(should_use_incremental_field: bool, incremental_field: Optional[str]) -> str:
    """Which timestamp `from`/`to` apply to. Honors the cursor field the user picked."""
    if should_use_incremental_field and incremental_field in FILTER_FIELDS:
        return incremental_field
    return FILTER_FIELDS[0]


def _has_next_link(response: Response, link_key: str) -> bool:
    try:
        body = response.json()
    except ValueError:
        return False

    return isinstance(body, dict) and bool(body.get(link_key))


def next_cursor(response: Response, link_key: str = "nextPageUrl", query_key: str = "cursor") -> Optional[str]:
    """The `query_key` value of the response's next page link, or `None` on the last page.

    The cursor is re-applied to our own params rather than following `nextPageUrl` verbatim, so the
    window and state filters stay attached to every page even if Loop's link were to drop them.
    """
    try:
        body = response.json()
    except ValueError:
        return None

    if not isinstance(body, dict):
        return None

    next_page_url = body.get(link_key)
    if not next_page_url or not isinstance(next_page_url, str):
        return None

    cursors = parse_qs(urlsplit(next_page_url).query).get(query_key)
    if not cursors or not cursors[0]:
        # Undocumented shape: a next link we can't turn into a cursor. Stop this window rather than
        # refetch page one forever, and log it so a link format change is visible.
        logger.warning(f"Loop Returns {link_key} carried no {query_key}; treating the page as the last one")
        return None

    return cursors[0]


@dataclasses.dataclass(frozen=True)
class LoopReturnsResumeConfig:
    """Checkpoint for a windowed endpoint (which state pass, which window, which page), or the
    next page cursor (or page number) of a catalog endpoint, which has no `window_start`, or the
    next offset of an offset-paginated endpoint.

    Windows are re-derived from `window_start` with a fixed width, so boundaries stay identical
    across attempts. State is saved after a batch is yielded, so a crash re-yields the last batch
    (merge dedupes on the primary key) instead of skipping it.
    """

    window_start: Optional[str] = None
    state_index: int = 0
    cursor: Optional[str] = None
    offset: Optional[int] = None


class LoopReturnsPaginator(BasePaginator):
    """Walks `state` passes, then date windows within each pass, then cursor pages in a window.

    Loop caps a list request's date range and its `state` filter takes a single value, so a full
    history needs several requests along both axes. Pages are ordered oldest window first;
    within a window Loop documents no ordering, which is why the source declares `sort_mode="desc"`
    for incremental syncs and lets the watermark land only once a run completes.
    """

    def __init__(
        self,
        *,
        config: LoopReturnsEndpointConfig,
        window_start: datetime,
        window_end: datetime,
        filter_field: Optional[str] = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        super().__init__()
        self._config = config
        self._overall_start = window_start
        self._overall_end = window_end
        self._filter_field = filter_field
        self._page_size = page_size
        self._state_index = 0
        self._current_start = window_start
        self._cursor: Optional[str] = None
        self._previous_cursor: Optional[str] = None

    @property
    def current_window(self) -> tuple[datetime, datetime]:
        end = min(self._current_start + timedelta(days=MAX_WINDOW_DAYS), max(self._overall_end, self._current_start))
        return self._current_start, end

    def _apply(self, request: Request) -> None:
        params = request.params if request.params is not None else {}
        request.params = params

        if self._config.windowed:
            start, end = self.current_window
            params["from"] = format_datetime(start, "iso_z_millis")
            params["to"] = format_datetime(end, "iso_z_millis")
            if self._config.supports_filter_param and self._filter_field:
                params["filter"] = self._filter_field

        if self._config.states:
            params["state"] = self._config.states[self._state_index]

        if self._config.paginate:
            params["paginate"] = "true"
            params["pageSize"] = self._page_size
            if self._cursor is not None:
                params["cursor"] = self._cursor
            else:
                params.pop("cursor", None)
        elif self._config.page_paginate:
            if self._cursor is not None:
                params["page"] = self._cursor
            else:
                params.pop("page", None)

    def _advance_window(self) -> None:
        _, end = self.current_window
        if end < self._overall_end:
            self._current_start = end
            self._has_next_page = True
            return

        if self._state_index + 1 < len(self._config.states):
            self._state_index += 1
            self._current_start = self._overall_start
            self._has_next_page = True
            return

        self._has_next_page = False

    def init_request(self, request: Request) -> None:
        self._apply(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        if self._config.paginate or self._config.page_paginate:
            cursor = (
                next_cursor(response)
                if self._config.paginate
                else next_cursor(response, link_key="next_page_url", query_key="page")
            )
            if cursor is not None and cursor != self._previous_cursor:
                self._previous_cursor = cursor
                self._cursor = cursor
                self._has_next_page = True
                return
            if cursor is not None:
                logger.warning("Loop Returns pagination is not advancing; treating the page as the last one")

        self._cursor = None
        self._previous_cursor = None
        self._advance_window()

    def update_request(self, request: Request) -> None:
        self._apply(request)

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        return {
            "window_start": format_datetime(self._current_start, "iso_z_millis"),
            "state_index": self._state_index,
            "cursor": self._cursor,
        }

    def set_resume_state(self, state: dict[str, Any]) -> None:
        window_start = state.get("window_start")
        if window_start is None:
            return

        self._current_start = parse_datetime(window_start)
        saved_index = int(state.get("state_index") or 0)
        self._state_index = min(max(saved_index, 0), max(len(self._config.states) - 1, 0))
        cursor = state.get("cursor")
        self._cursor = str(cursor) if cursor is not None else None
        # Seed the repeat guard so a checkpoint whose cursor the API echoes back stops the window
        # instead of looping on the same page.
        self._previous_cursor = self._cursor
        self._has_next_page = True

    def __str__(self) -> str:
        return f"LoopReturnsPaginator(endpoint={self._config.name})"


class LoopCursorPaginator(BasePaginator):
    """Follows the `cursor` (or the `page` number) in the `next_page_url` of Loop's catalog endpoints.

    Like `LoopReturnsPaginator`, the value is re-applied to our own params, so `limit` and
    `sort_order` stay on every page even if Loop's link were to drop them.
    """

    def __init__(self, query_key: str = "cursor") -> None:
        super().__init__()
        self._query_key = query_key
        self._cursor: Optional[str] = None
        self._previous_cursor: Optional[str] = None

    def _apply(self, request: Request) -> None:
        params = request.params if request.params is not None else {}
        request.params = params
        if self._cursor is not None:
            params[self._query_key] = self._cursor
        else:
            params.pop(self._query_key, None)

    def init_request(self, request: Request) -> None:
        self._apply(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        cursor = next_cursor(response, link_key="next_page_url", query_key=self._query_key)
        if cursor is not None and cursor == self._previous_cursor:
            # These tables are full refresh, so ending early would publish a truncated snapshot.
            raise ValueError(f"Loop Returns pagination is not advancing (repeated cursor {cursor!r})")

        if cursor is not None:
            self._previous_cursor = cursor
            self._cursor = cursor
            self._has_next_page = True
            return

        if _has_next_link(response, "next_page_url"):
            raise ValueError(f"Loop Returns next_page_url carried no usable {self._query_key}")

        self._has_next_page = False

    def update_request(self, request: Request) -> None:
        self._apply(request)

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        if not self._has_next_page or self._cursor is None:
            return None
        return {"cursor": self._cursor}

    def set_resume_state(self, state: dict[str, Any]) -> None:
        cursor = state.get("cursor")
        if not cursor:
            return

        self._cursor = str(cursor)
        # Seed the repeat guard so a checkpoint whose cursor the API echoes back stops instead of
        # looping on the same page.
        self._previous_cursor = self._cursor
        self._has_next_page = True

    def __str__(self) -> str:
        return f"LoopCursorPaginator(query_key={self._query_key})"


def nested_ids_map(
    nested_id_columns: tuple[tuple[str, str], ...],
) -> Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]:
    """Copy the `id` of each nested object into its own column, so the ids can be a primary key.

    A row without one of those ids can't be keyed, and a null key would multi-match on every merge,
    so the row is dropped.
    """

    def _mapper(row: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        for column, nested_key in nested_id_columns:
            nested = row.get(nested_key)
            nested_id = nested.get("id") if isinstance(nested, dict) else None
            if nested_id is None:
                return []
            row[column] = nested_id
        return row

    return _mapper


def get_resource(config: LoopReturnsEndpointConfig, should_use_incremental_field: bool) -> EndpointResource:
    endpoint: Endpoint = {"path": config.path}
    if config.data_selector is not None:
        endpoint["data_selector"] = config.data_selector

    params: dict[str, Any] = {}
    if config.cursor_paginate:
        params["limit"] = CURSOR_PAGE_SIZE
        params["sort_order"] = "asc"
    if config.parent is not None:
        params["parent_id"] = {"type": "resolve", "resource": config.parent, "field": "id"}
        # A parent deleted between the parent listing and its child request has no children left.
        endpoint["response_actions"] = [{"status_code": 404, "action": "ignore"}]
    if params:
        endpoint["params"] = params

    resource: EndpointResource = {
        "name": config.name,
        "table_name": config.name,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"}
        if should_use_incremental_field
        else "replace",
        "endpoint": endpoint,
        "table_format": "delta",
    }
    if config.parent is not None:
        resource["include_from_parent"] = ["id"]
        resource["data_map"] = rename_parent_fields(config.parent, {"id": config.parent_id_column})
    elif config.nested_id_columns:
        resource["data_map"] = nested_ids_map(config.nested_id_columns)
    return resource


def probe_endpoint(api_key: str, api_version: str, endpoint: str) -> tuple[bool, str | None]:
    """One cheap request against `endpoint`, reporting whether the key can read it."""
    config = LOOP_RETURNS_ENDPOINTS[endpoint]
    # A child endpoint needs a parent id in its path, and its parent's list needs the same scope.
    probe_config = LOOP_RETURNS_ENDPOINTS[config.parent] if config.parent is not None else config

    params: dict[str, Any] = {}
    if probe_config.windowed:
        end = datetime.now(UTC)
        params["from"] = format_datetime(end - timedelta(hours=1), "iso_z_millis")
        params["to"] = format_datetime(end, "iso_z_millis")
    if probe_config.paginate:
        params["paginate"] = "true"
        params["pageSize"] = 1
    if probe_config.cursor_paginate or probe_config.offset_paginate:
        params["limit"] = 1

    session = make_tracked_session(redact_values=(api_key,))
    try:
        response = session.get(
            f"{base_url(api_version)}{probe_config.path}",
            headers={AUTH_HEADER: api_key},
            params=params,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except RequestException as e:
        return False, str(e)

    if response.ok:
        return True, None

    if response.status_code in (401, 403):
        return (
            False,
            f"Loop rejected the API key for {endpoint}. Check that the key exists and has the "
            f"{config.required_scope} scope.",
        )

    return False, f"Loop returned HTTP {response.status_code} for {endpoint}: {response.text[:200]}"


def validate_credentials(api_key: str, api_version: str, schema_name: Optional[str] = None) -> tuple[bool, str | None]:
    if schema_name is not None and schema_name in LOOP_RETURNS_ENDPOINTS:
        return probe_endpoint(api_key, api_version, schema_name)

    is_valid, error = probe_endpoint(api_key, api_version, "returns")
    if is_valid:
        return True, None

    # A key scoped for other tables only is still a working key, so don't block setup on the
    # returns probe alone. One table per scope is enough. Per-table scope gaps surface in the
    # table picker instead.
    probed_scopes = {LOOP_RETURNS_ENDPOINTS["returns"].required_scope}
    for name, config in LOOP_RETURNS_ENDPOINTS.items():
        if config.required_scope in probed_scopes:
            continue
        probed_scopes.add(config.required_scope)
        fallback_valid, _ = probe_endpoint(api_key, api_version, name)
        if fallback_valid:
            return True, None

    return False, error


def endpoint_permissions(api_key: str, api_version: str, endpoints: list[str]) -> dict[str, str | None]:
    permissions: dict[str, str | None] = {}
    for endpoint in endpoints:
        if endpoint not in LOOP_RETURNS_ENDPOINTS:
            permissions[endpoint] = None
            continue

        is_valid, error = probe_endpoint(api_key, api_version, endpoint)
        permissions[endpoint] = None if is_valid else error
    return permissions


def loop_returns_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[LoopReturnsResumeConfig],
    start_date: Optional[str] = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: Optional[str] = None,
    now: Optional[datetime] = None,
) -> SourceResponse:
    config = LOOP_RETURNS_ENDPOINTS[endpoint]
    window_end = now or datetime.now(UTC)

    paginator: BasePaginator
    if config.cursor_paginate:
        paginator = LoopCursorPaginator()
    elif config.offset_paginate:
        paginator = OffsetPaginator(limit=OFFSET_PAGE_SIZE, total_path=None)
    elif config.windowed:
        paginator = LoopReturnsPaginator(
            config=config,
            window_start=resolve_window_start(
                now=window_end,
                start_date=start_date,
                should_use_incremental_field=should_use_incremental_field,
                db_incremental_field_last_value=db_incremental_field_last_value,
            ),
            window_end=window_end,
            filter_field=resolve_filter_field(should_use_incremental_field, incremental_field),
        )
    elif config.page_paginate:
        paginator = LoopCursorPaginator(query_key="page")
    else:
        paginator = SinglePagePaginator()

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": base_url(api_version),
            "auth": {
                "type": "api_key",
                "api_key": api_key,
                "name": AUTH_HEADER,
                "location": "header",
            },
            "paginator": paginator,
        },
        "resources": [get_resource(config, should_use_incremental_field)],
    }
    if config.parent is not None:
        rest_config["resources"].insert(0, get_resource(LOOP_RETURNS_ENDPOINTS[config.parent], False))

    # A fan-out's resume state lists every finished parent, which grows with the catalog, so a
    # child endpoint restarts from its first parent instead.
    resumable = (
        config.windowed or config.cursor_paginate or config.page_paginate or config.offset_paginate
    ) and config.parent is None

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable and resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None:
            initial_paginator_state = dataclasses.asdict(resume_config)

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Called after each batch is yielded; `None` once the paginator is exhausted.
        if not state:
            return
        if not config.windowed:
            if state.get("cursor"):
                resumable_source_manager.save_state(LoopReturnsResumeConfig(cursor=str(state["cursor"])))
            elif state.get("offset") is not None:
                resumable_source_manager.save_state(LoopReturnsResumeConfig(offset=int(state["offset"])))
            return
        if not state.get("window_start"):
            return
        resumable_source_manager.save_state(
            LoopReturnsResumeConfig(
                window_start=str(state["window_start"]),
                state_index=int(state.get("state_index") or 0),
                cursor=state.get("cursor"),
            )
        )

    resource: Resource
    if config.parent is not None:
        resource = next(
            item for item in rest_api_resources(rest_config, team_id, job_id, None) if item.name == endpoint
        )
    else:
        resource = rest_api_resource(
            rest_config,
            team_id,
            job_id,
            # Window bounds are computed here, not by the framework's incremental params.
            None,
            resume_hook=save_checkpoint if resumable else None,
            initial_paginator_state=initial_paginator_state,
        )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=list(config.primary_keys),
        supports_resume=resumable,
        # Loop documents no ordering within a window, so a mid-sync watermark write could skip rows
        # the run never reached. "desc" defers that write to a successful job end
        # (finalize_desc_sort_incremental_value); the next run re-reads from the old watermark and
        # merge dedupes. Full-refresh syncs keep no watermark, so their sort mode is moot.
        sort_mode="desc" if should_use_incremental_field else "asc",
        partition_count=1 if config.partition_key else None,
        partition_size=1 if config.partition_key else None,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )
