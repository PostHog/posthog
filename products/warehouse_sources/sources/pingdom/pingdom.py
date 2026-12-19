import time
import dataclasses
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from typing import Any, Optional

from products.warehouse_sources.sources.pingdom.settings import PINGDOM_ENDPOINTS, PingdomEndpointConfig
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    DependentEndpointConfig,
    Endpoint,
    OffsetPaginator,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    format_datetime,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    rest_api_resource,
    to_epoch,
    validate_via_probe,
)

PINGDOM_BASE_URL = "https://api.pingdom.com/api/3.1"


@dataclasses.dataclass(frozen=True)
class PingdomResumeConfig:
    # Pingdom paginates with limit/offset; the static query params (limit,
    # incremental `from` filter) are deterministically rebuilt from the endpoint
    # config and job inputs on resume.
    offset: int = 0
    # Per-check tables checkpoint the shape `build_dependent_resource` emits for the current time
    # window, plus the window bounds, so a resumed run keeps the interrupted run's windows.
    fanout_state: Optional[dict[str, Any]] = None
    window_start: Optional[int] = None
    window_end: Optional[int] = None


def _to_epoch(value: Any) -> Optional[int]:
    """Coerce an incremental cursor value to UNIX epoch seconds for Pingdom's `from` filter."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, datetime | date):
        return to_epoch(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    # The transaction check reports carry RFC 3339 times, so their watermark is an ISO string.
    parsed = parse_datetime_value(value)
    return to_epoch(parsed) if parsed is not None else None


def _paginator(config: PingdomEndpointConfig) -> BasePaginator:
    if not config.paginated:
        return SinglePagePaginator()
    return OffsetPaginator(limit=config.page_size, total_path=None, maximum_offset=config.maximum_offset)


def _build_endpoint(config: PingdomEndpointConfig, should_use_incremental_field: bool) -> Endpoint:
    is_incremental = should_use_incremental_field and bool(config.incremental_fields)

    params: dict[str, Any] = {}
    if is_incremental:
        cursor = config.incremental_fields[0]["field"]
        # Pingdom's `from` filter takes UNIX epoch seconds; only /actions exposes it.
        params["from"] = {
            "type": "incremental",
            "cursor_path": cursor,
            "initial_value": None,
            "convert": _to_epoch,
        }

    return {
        "path": config.path,
        "params": params,
        # Dotted selector (e.g. "actions.alerts") resolves the nested list; a 200 body that
        # lacks the key yields zero rows and stops (no data_selector_required — Pingdom's small
        # dimension endpoints legitimately return an empty/absent list).
        "data_selector": config.data_key,
        "paginator": _paginator(config),
    }


def _format_time(epoch_seconds: int, config: PingdomEndpointConfig) -> int | str:
    return format_datetime(epoch_seconds, "iso_z") if config.time_format == "rfc3339" else epoch_seconds


@frozen
class TimeWindow:
    start: Optional[int]
    end: int


def _windows(window_start: Optional[int], window_end: int, max_window_seconds: Optional[int]) -> list[TimeWindow]:
    if window_start is None or not max_window_seconds:
        return [TimeWindow(start=window_start, end=window_end)]
    windows = []
    start = window_start
    while True:
        end = min(start + max_window_seconds, window_end)
        windows.append(TimeWindow(start=start, end=end))
        if end >= window_end:
            return windows
        start = end


def _fanout_resource(
    config: PingdomEndpointConfig,
    fanout: DependentEndpointConfig,
    client_config: ClientConfig,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[PingdomResumeConfig],
    db_incremental_field_last_value: Optional[Any],
    should_use_incremental_field: bool,
) -> Resource:
    parent_config = PINGDOM_ENDPOINTS[fanout.parent_name]

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None and resume.window_end is not None:
        window_end = resume.window_end
        window_start = resume.window_start
    else:
        window_end = int(time.time())
        window_start = window_end - config.lookback_seconds if config.lookback_seconds else None
        is_incremental = should_use_incremental_field and bool(config.incremental_fields)
        watermark = _to_epoch(db_incremental_field_last_value) if is_incremental else None
        if watermark is not None:
            # A catch-up after a long pause walks every window from the watermark, so no rows are skipped.
            window_start = min(watermark, window_end)

    def build_window(window: TimeWindow, fanout_state: Optional[dict[str, Any]]) -> Iterable[Any]:
        def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
            if state:
                resumable_source_manager.save_state(
                    PingdomResumeConfig(fanout_state=state, window_start=window.start, window_end=window_end)
                )

        child_params: dict[str, Any] = {**config.params, "to": _format_time(window.end, config)}
        if window.start is not None:
            child_params["from"] = _format_time(window.start, config)

        return build_dependent_resource(
            endpoint_configs=PINGDOM_ENDPOINTS,
            child_endpoint=config.name,
            fanout=fanout,
            client_config=client_config,
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            parent_endpoint_extra={"data_selector": parent_config.data_key, "paginator": _paginator(parent_config)},
            child_endpoint_extra={"data_selector": config.data_key, "paginator": _paginator(config)},
            child_params_extra=child_params,
            page_size_param=None,
            resume_hook=save_checkpoint,
            initial_paginator_state=fanout_state,
        )

    windows = _windows(window_start, window_end, config.max_window_seconds)
    first = build_window(windows[0], resume.fanout_state if resume else None)

    def walk_windows() -> Iterator[Any]:
        # Each window's resource hands its pages on unchanged and holds no rows.
        yield from first
        for window in windows[1:]:
            yield from build_window(window, None)

    return Resource(walk_windows, name=config.name, hints=getattr(first, "_hints", {}))


def pingdom_source(
    api_token: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[PingdomResumeConfig],
    db_incremental_field_last_value: Optional[Any] = None,
    should_use_incremental_field: bool = False,
) -> SourceResponse:
    config = PINGDOM_ENDPOINTS[endpoint]

    client_config: ClientConfig = {
        "base_url": PINGDOM_BASE_URL,
        # Bearer auth via the framework so the token is redacted from logs and error messages.
        "auth": {"type": "bearer", "token": api_token},
    }

    resource: Iterable[Any]
    if config.fanout is not None:
        resource = _fanout_resource(
            config,
            config.fanout,
            client_config,
            team_id,
            job_id,
            resumable_source_manager,
            db_incremental_field_last_value,
            should_use_incremental_field,
        )
    else:
        rest_config: RESTAPIConfig = {
            "client": client_config,
            "resource_defaults": {},
            "resources": [
                {
                    "name": endpoint,
                    "endpoint": _build_endpoint(config, should_use_incremental_field),
                }
            ],
        }

        initial_paginator_state: Optional[dict[str, Any]] = None
        if resumable_source_manager.can_resume():
            resume = resumable_source_manager.load_state()
            if resume is not None:
                initial_paginator_state = {"offset": resume.offset}

        def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
            # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields
            # the last page (merge dedupes on primary key) rather than skipping it.
            if state and state.get("offset") is not None:
                resumable_source_manager.save_state(PingdomResumeConfig(offset=int(state["offset"])))

        resource = rest_api_resource(
            rest_config,
            team_id,
            job_id,
            db_incremental_field_last_value,
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_paginator_state,
        )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        # Per-check rows arrive one check at a time, so they are not one ordered series.
        sort_mode=None if config.fanout else "asc",
    )


def validate_credentials(api_token: str) -> bool:
    """Confirm the API token is valid with a cheap one-check listing probe."""
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_token,)),
        f"{PINGDOM_BASE_URL}/checks?limit=1",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    return ok
