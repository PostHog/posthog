from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional

from requests import Request, Response

from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    coerce_date,
    format_datetime,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)
from products.warehouse_sources.sources.shapelessai.settings import (
    MAX_METRICS_DAYS,
    METRICS_LOOKBACK_DAYS,
    POSTS_WINDOW_DAYS,
    POSTS_WINDOW_ORIGIN,
    SHAPELESSAI_ENDPOINTS,
    ShapelessAIEndpointConfig,
)

SHAPELESSAI_HOST = "https://shapelessai.com"
REQUEST_TIMEOUT_SECONDS = 60.0


@frozen
class ShapelessAIResumeConfig:
    # The paginator snapshot: `{"cursor": ...}` for jobs, `{"window_start": ...}` for posts. The
    # manager keeps one slot per table, so the shapes never mix.
    paginator_state: dict[str, Any]


class PostWindowPaginator(BasePaginator):
    """Walk `GET /api/posts` in `from`/`to` spans, oldest first.

    The posts list has no cursor. With `from` and `to` it returns every non-canceled post in the
    span, so consecutive spans read the whole calendar. The last span ends one window after now,
    which covers posts scheduled for the future.
    """

    def __init__(self, now: datetime) -> None:
        super().__init__()
        self._window_start = POSTS_WINDOW_ORIGIN
        self._walk_end = now + timedelta(days=POSTS_WINDOW_DAYS)

    def _window_end(self) -> datetime:
        return min(self._window_start + timedelta(days=POSTS_WINDOW_DAYS), self._walk_end)

    def _apply(self, request: Request) -> None:
        params = request.params if request.params is not None else {}
        request.params = params
        params["from"] = format_datetime(self._window_start, "iso_z_millis")
        # The span stops 1 ms before the next one starts, so a post on a boundary comes back once
        # even when ShapelessAI includes both ends.
        params["to"] = format_datetime(self._window_end() - timedelta(milliseconds=1), "iso_z_millis")

    def init_request(self, request: Request) -> None:
        self._apply(request)

    def update_request(self, request: Request) -> None:
        self._apply(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        end = self._window_end()
        if end >= self._walk_end:
            self._has_next_page = False
            return
        self._window_start = end
        self._has_next_page = True

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        if not self._has_next_page:
            return None
        return {"window_start": format_datetime(self._window_start, "iso_z_millis")}

    def set_resume_state(self, state: dict[str, Any]) -> None:
        window_start = state.get("window_start")
        if window_start is None:
            return
        self._window_start = datetime.fromisoformat(window_start.replace("Z", "+00:00")).astimezone(UTC)
        self._has_next_page = True


def build_paginator(config: ShapelessAIEndpointConfig, now: datetime) -> BasePaginator:
    if config.pagination == "cursor":
        # The cursor is the last row's sort key, sent back verbatim as `before`. A null
        # `nextCursor` is the last page.
        return JSONResponseCursorPaginator(cursor_path="nextCursor", cursor_param="before")
    if config.pagination == "post_windows":
        return PostWindowPaginator(now=now)
    return SinglePagePaginator()


def metrics_days(
    should_use_incremental_field: bool, db_incremental_field_last_value: Optional[Any], today: date
) -> int:
    """How many days, today included, `GET /api/metrics/daily` must return."""
    if not should_use_incremental_field or db_incremental_field_last_value is None:
        return MAX_METRICS_DAYS
    last_date = coerce_date(db_incremental_field_last_value)
    if last_date is None:
        raise ValueError(f"Cannot read the incremental cursor {db_incremental_field_last_value!r} as a date")
    start = last_date - timedelta(days=METRICS_LOOKBACK_DAYS)
    return max(1, min(MAX_METRICS_DAYS, (today - start).days + 1))


def get_resource(
    endpoint: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
    now: datetime,
) -> EndpointResource:
    config = SHAPELESSAI_ENDPOINTS[endpoint]
    use_incremental = should_use_incremental_field and bool(config.incremental_fields)

    params: dict[str, Any] = dict(config.params)
    if config.metrics_window:
        params["days"] = metrics_days(use_incremental, db_incremental_field_last_value, now.date())

    return {
        "name": config.name,
        "table_name": config.name,
        "primary_key": config.primary_keys,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if use_incremental else "replace",
        "endpoint": {
            "path": config.path,
            "params": params,
            "data_selector": config.data_selector,
            # Every ShapelessAI list wraps its rows in a named key. A body without it means the
            # shape changed, and an empty table would hide that.
            "data_selector_required": True,
            "paginator": build_paginator(config, now),
        },
        "table_format": "delta",
    }


def shapelessai_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[ShapelessAIResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = SHAPELESSAI_ENDPOINTS[endpoint]
    now = datetime.now(UTC)

    client_config: ClientConfig = {
        "base_url": SHAPELESSAI_HOST,
        "auth": {"type": "bearer", "token": api_key},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }
    rest_config: RESTAPIConfig = {
        "client": client_config,
        "resources": [get_resource(endpoint, should_use_incremental_field, db_incremental_field_last_value, now)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.paginator_state:
            initial_paginator_state = resume.paginator_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state:
            resumable_source_manager.save_state(ShapelessAIResumeConfig(paginator_state=state))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value if should_use_incremental_field else None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    partitioned = config.partition_key is not None
    return SourceResponse(
        name=config.name,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1 if partitioned else None,
        partition_size=1 if partitioned else None,
        partition_mode="datetime" if partitioned else None,
        partition_format="month" if partitioned else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    # `/api/me` reads only the account itself, with the `read` scope that every table needs.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{SHAPELESSAI_HOST}/api/me",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )

    if status == 200:
        return True, None
    if status == 401:
        return (
            False,
            "ShapelessAI didn't accept this API key. Create a new key under Settings, API keys in ShapelessAI.",
        )
    if status == 403:
        return False, "This ShapelessAI API key has no `read` scope. Create a key with the `read` scope."
    if status is None:
        return False, "Couldn't reach the ShapelessAI API. Try again in a few minutes."
    return False, f"The ShapelessAI API returned an unexpected status code ({status}). Try again in a few minutes."
