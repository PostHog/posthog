from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Optional, cast

from requests import Response

from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    Endpoint,
    EndpointResource,
    IncrementalConfig,
    JSONResponseCursorPaginator,
    PageNumberPaginator,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_dependent_resource,
    coerce_datetime_to_utc,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)
from products.warehouse_sources.sources.sleekplan.settings import (
    SLEEKPLAN_BASE_URL,
    SLEEKPLAN_ENDPOINTS,
    SURVEY_LOOKBACK_DAYS,
    SURVEY_START_PARAM,
    V1_FIRST_PAGE,
    SleekplanEndpointConfig,
)

REQUEST_TIMEOUT_SECONDS = 30
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=False)
class SleekplanResumeConfig:
    # Next page to fetch, for the top-level endpoints.
    page: Optional[int] = None
    # Fan-out checkpoint for Comments and Votes:
    # {"completed": [child_path, ...], "current": child_path | None, "child_state": {"page": N} | None}.
    fanout_state: Optional[dict] = None


class SleekplanPaginator(PageNumberPaginator):
    """Page-number paginator that stops on the `has_more` flag.

    The list endpoints wrap their rows in `{"data": {"items": ..., "has_more": bool, "page": int}}`,
    so `has_more: false` ends the walk without paying for the extra empty page. The survey endpoints
    return a bare array under `data` with no flag, and fall back to the base class's stop-on-empty.
    """

    def __init__(self, base_page: int = V1_FIRST_PAGE) -> None:
        super().__init__(base_page=base_page, page_param="page")

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        if not self._has_next_page:
            return

        try:
            body = response.json()
        except ValueError:
            return

        if not isinstance(body, dict):
            return
        envelope = body.get("data")
        if isinstance(envelope, dict) and envelope.get("has_more") is False:
            self._has_next_page = False


class SleekplanActivityPaginator(JSONResponseCursorPaginator):
    """`before` cursor pagination for work item activity.

    The route returns entries newest first, and the next page holds the entries older than the
    oldest `activity_id` on this one: the id of the last row. `has_more: false` ends the walk.
    """

    def __init__(self) -> None:
        super().__init__(cursor_path="data.items", cursor_param="before", raise_on_repeated_cursor=True)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            body = response.json()
        except ValueError:
            body = None

        envelope = body.get("data") if isinstance(body, dict) else None
        items = envelope.get("items") if isinstance(envelope, dict) else None
        last = items[-1] if isinstance(items, list) and items else None
        cursor = last.get("activity_id") if isinstance(last, dict) else None
        if cursor is None or cast(dict[str, Any], envelope).get("has_more") is False:
            self._has_next_page = False
            return

        next_cursor = str(cursor)
        if next_cursor == self._previous_cursor_value:
            raise ValueError("Cursor pagination is not advancing (repeated cursor)")
        self._previous_cursor_value = next_cursor
        self._cursor_value = next_cursor
        self._has_next_page = True


def _flatten_vote_user(row: dict[str, Any]) -> dict[str, Any]:
    """Lift the voter's id to the row root so `Votes` has a usable primary key.

    A vote has no id of its own and nests the voter under `user`, which the (post id, user id)
    primary key cannot address.
    """
    user = row.get("user")
    row["user_id"] = user.get("user_id") if isinstance(user, dict) else None
    return row


# Per-row reshaping the `data_selector` can't express, keyed by endpoint. Only the fan-out
# endpoints need one today.
DATA_MAPS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {"Votes": _flatten_vote_user}

# Fan-out children that do not page by page number.
CHILD_PAGINATORS: dict[str, Callable[[], BasePaginator]] = {"WorkItemActivities": SleekplanActivityPaginator}


def _format_survey_date(value: Any) -> str:
    """Format an incremental cursor value as the `YYYY-MM-DD` date `date_start` takes, less the
    replacement-window lookback (see SURVEY_LOOKBACK_DAYS)."""
    normalized = coerce_datetime_to_utc(value)
    if normalized is None:
        return str(value)
    capped = min(normalized, datetime.now(UTC))
    return max(capped - timedelta(days=SURVEY_LOOKBACK_DAYS), EPOCH).strftime("%Y-%m-%d")


def _incremental_window(field_name: str) -> IncrementalConfig:
    return {
        "cursor_path": field_name,
        "start_param": SURVEY_START_PARAM,
        "initial_value": "1970-01-01",
        "convert": _format_survey_date,
    }


def _resolve_incremental_field(config: SleekplanEndpointConfig, incremental_field: str | None) -> str:
    """The user's chosen cursor, as long as the endpoint advertises it."""
    advertised = {field["field"] for field in config.incremental_fields}
    if incremental_field in advertised:
        return cast(str, incremental_field)
    return config.default_incremental_field or next(iter(advertised))


def _client_config(api_key: str, base_url: str = SLEEKPLAN_BASE_URL) -> ClientConfig:
    return {
        "base_url": base_url,
        # Framework auth rather than a hand-built header, so the key is redacted from logs and
        # captured samples.
        "auth": {"type": "bearer", "token": api_key},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
        # `capture=False`: Sleekplan is a feedback board, so responses carry arbitrary
        # user-authored content -- post/comment bodies, voter emails, survey free-text -- that
        # the generic name-based scrubber can't anonymize. Same reasoning as Frill and
        # Featurebase, the other feedback-board sources. Requests are still metered and logged.
        "session": make_tracked_session(redact_values=(api_key,), capture=False),
    }


def _endpoint_params(config: SleekplanEndpointConfig) -> dict[str, Any]:
    return {"per_page": config.page_size, **config.params}


def _resource(
    config: SleekplanEndpointConfig,
    should_use_incremental_field: bool,
    incremental_field: str | None,
) -> EndpointResource:
    endpoint_config: Endpoint = {
        "path": config.path,
        "params": _endpoint_params(config),
        "data_selector": config.data_selector,
        "paginator": SleekplanPaginator(config.first_page),
    }
    if config.response_actions:
        endpoint_config["response_actions"] = config.response_actions

    use_merge = should_use_incremental_field and bool(config.incremental_fields)
    if use_merge:
        endpoint_config["incremental"] = _incremental_window(_resolve_incremental_field(config, incremental_field))

    return {
        "name": config.name,
        "table_name": config.name,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if use_merge else "replace",
        "endpoint": endpoint_config,
        "table_format": "delta",
    }


def _make_source_response(config: SleekplanEndpointConfig, items_fn: Callable[[], Iterable[Any]]) -> SourceResponse:
    return SourceResponse(
        name=config.name,
        items=items_fn,
        primary_keys=config.primary_key,
        sort_mode=config.sort_mode,
        partition_count=1 if config.partition_key else None,
        partition_size=1 if config.partition_key else None,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def validate_credentials(api_key: str, schema_name: Optional[str] = None) -> tuple[bool, str | None]:
    """Probe the cheapest authenticated list call.

    A Sleekplan API key inherits its owner's dashboard permissions, so a 403 means the key is real
    but its owner cannot read that resource. That is only fatal for the schema being checked -- at
    source-create time the key itself is still valid.
    """
    is_valid, status_code = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,), capture=False),
        f"{SLEEKPLAN_BASE_URL}/users?per_page=1",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if is_valid:
        return True, None

    if status_code == 401:
        return False, "Invalid Sleekplan API key."
    if status_code == 403:
        if schema_name is None:
            return True, None
        return False, f"This Sleekplan API key does not have permission to read {schema_name}."
    if status_code is None:
        return False, "Could not reach the Sleekplan API."
    return False, f"Sleekplan API returned an unexpected status ({status_code})."


def sleekplan_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[SleekplanResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    config = SLEEKPLAN_ENDPOINTS[endpoint]
    client_config = _client_config(api_key, config.base_url)

    if config.fanout is not None:
        return _fan_out_source(config, client_config, team_id, job_id, resumable_source_manager)

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None and resume_config.page is not None:
            initial_paginator_state = {"page": resume_config.page}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # The hook fires after a page is yielded, so a crash re-fetches the checkpointed page
        # (merge dedupes it) rather than skipping rows. Redis TTL cleans up on completion.
        if state and state.get("page") is not None:
            resumable_source_manager.save_state(SleekplanResumeConfig(page=int(state["page"])))

    rest_config: RESTAPIConfig = {
        "client": client_config,
        "resource_defaults": {},
        "resources": [_resource(config, should_use_incremental_field, incremental_field)],
    }
    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    return _make_source_response(config, lambda: resource)


def _child_paginator(config: SleekplanEndpointConfig) -> BasePaginator:
    paginator_factory = CHILD_PAGINATORS.get(config.name)
    return paginator_factory() if paginator_factory is not None else SleekplanPaginator(config.first_page)


def _fan_out_source(
    config: SleekplanEndpointConfig,
    client_config: ClientConfig,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[SleekplanResumeConfig],
) -> SourceResponse:
    assert config.fanout is not None
    parent_config = SLEEKPLAN_ENDPOINTS[config.fanout.parent_name]
    parent_endpoint_extra: Endpoint = {
        "paginator": SleekplanPaginator(parent_config.first_page),
        "data_selector": parent_config.data_selector,
    }
    if parent_config.response_actions:
        parent_endpoint_extra["response_actions"] = parent_config.response_actions

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None and resume_config.fanout_state is not None:
            initial_paginator_state = resume_config.fanout_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state is not None:
            resumable_source_manager.save_state(SleekplanResumeConfig(fanout_state=state))

    resource = cast(
        Resource,
        build_dependent_resource(
            endpoint_configs=SLEEKPLAN_ENDPOINTS,
            child_endpoint=config.name,
            fanout=config.fanout,
            client_config=client_config,
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            page_size_param=config.fanout_page_size_param,
            parent_endpoint_extra=parent_endpoint_extra,
            child_endpoint_extra={
                "paginator": _child_paginator(config),
                "data_selector": config.data_selector,
            },
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_paginator_state,
        ),
    )
    data_map = DATA_MAPS.get(config.name)
    if data_map is not None:
        resource = resource.add_map(data_map)

    items = cast(Iterable[Any], resource)
    return _make_source_response(config, lambda: items)


__all__ = ["SleekplanResumeConfig", "sleekplan_source", "validate_credentials"]
