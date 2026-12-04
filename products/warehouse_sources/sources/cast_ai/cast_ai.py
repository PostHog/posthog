import dataclasses
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, cast
from urllib.parse import quote

from products.warehouse_sources.sources.cast_ai.settings import (
    CASTAI_BASE_URL,
    CASTAI_ENDPOINTS,
    CASTAI_FANOUT_PARENTS,
    DEFAULT_LOOKBACK_DAYS,
    CastAiEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    Endpoint,
    EndpointResource,
    IncrementalConfig,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    coerce_datetime_to_utc,
    format_datetime,
    make_tracked_session,
    resolve_incremental_start,
    rest_api_resource,
)


@dataclasses.dataclass(frozen=True)
class CastAiResumeConfig:
    # Opaque framework checkpoint (fan-out resume state for the report endpoints; the
    # "clusters" list has no pagination and is never resumed).
    paginator_state: dict[str, Any]
    # The report window of the run that saved the checkpoint. A resumed run reuses it, so the
    # rows written before the restart and after it aggregate over the same period.
    window_start: str | None = None
    window_end: str | None = None


def _format_time_value(value: Any) -> str:
    """Format an incremental watermark, or our own default lookback, as RFC 3339 UTC."""
    normalized = coerce_datetime_to_utc(value)
    if normalized is None:
        return str(value)
    return normalized.strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_date_value(value: Any) -> str:
    return format_datetime(value, "date")


def _window_formatter(window_format: Literal["datetime", "date"]) -> Callable[[Any], str]:
    return _format_date_value if window_format == "date" else _format_time_value


def _default_lookback_start(days: int = DEFAULT_LOOKBACK_DAYS) -> str:
    return _format_time_value(datetime.now(UTC) - timedelta(days=days))


def _initial_window_start(
    endpoint_config: CastAiEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> str:
    if endpoint_config.fanout is None and endpoint_config.window_params is not None:
        start = resolve_incremental_start(
            should_use_incremental_field,
            db_incremental_field_last_value,
            default=timedelta(days=endpoint_config.default_lookback_days),
            lookback=endpoint_config.incremental_lookback,
        )
        return _format_time_value(start)
    # The fan-out reports get the watermark from the framework's incremental config instead.
    return _default_lookback_start(endpoint_config.default_lookback_days)


def _now() -> str:
    return _format_time_value(datetime.now(UTC))


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": CASTAI_BASE_URL,
        "auth": {"type": "api_key", "api_key": api_key, "name": "X-API-Key", "location": "header"},
        "headers": {"Accept": "application/json"},
        # X-API-Key is a custom header requests keeps across origins, so never follow a
        # redirect that could hand the CAST AI key to another host.
        "allow_redirects": False,
    }


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    # ListClusters is the cheapest authenticated call available (no required params, and an
    # empty cluster list is still a valid 200), so it doubles as the credential probe.
    res = make_tracked_session(redact_values=(api_key,), allow_redirects=False).get(
        f"{CASTAI_BASE_URL}/v1/kubernetes/external-clusters",
        headers={"X-API-Key": api_key, "Accept": "application/json"},
        timeout=10,
    )
    if res.status_code == 200:
        return True, None
    if res.status_code in (401, 403):
        return False, "Invalid or unauthorized CAST AI API key"
    return False, f"CAST AI API returned an unexpected status: {res.status_code}"


def _cursor_paginator() -> BasePaginator:
    return JSONResponseCursorPaginator(
        cursor_path="nextCursor", cursor_param="page.cursor", raise_on_repeated_cursor=True
    )


def get_resource(
    endpoint: str,
    should_use_incremental_field: bool = False,
    params: dict[str, Any] | None = None,
) -> EndpointResource:
    config = CASTAI_ENDPOINTS[endpoint]
    if config.fanout:
        raise ValueError(f"Fan-out endpoint '{endpoint}' must use the fan-out path")

    endpoint_config: Endpoint = {
        "path": config.path,
        "data_selector": config.data_selector,
        "paginator": _cursor_paginator() if config.cursor_paginated else SinglePagePaginator(),
    }
    if params:
        endpoint_config["params"] = params

    use_merge = should_use_incremental_field and bool(config.incremental_fields)
    return {
        "name": config.name,
        "table_name": config.name,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if use_merge else "replace",
        "endpoint": endpoint_config,
        "table_format": "delta",
    }


def _report_incremental_config_factory(
    start_param: str,
    end_param: str,
    initial_value: str,
    end_value: str,
    convert: Callable[[Any], str] = _format_time_value,
) -> Any:
    def factory(field: str) -> IncrementalConfig:
        return {
            "cursor_path": field,
            "start_param": start_param,
            "end_param": end_param,
            "initial_value": initial_value,
            "end_value": end_value,
            "convert": convert,
        }

    return factory


def _explode_event_series(series: dict[str, Any]) -> list[dict[str, Any]]:
    series_fields = {key: value for key, value in series.items() if key != "items"}
    return [{**series_fields, **bucket} for bucket in series.get("items") or []]


def _explode_feature_usage(detail: dict[str, Any]) -> list[dict[str, Any]]:
    feature_fields = {key: detail.get(key) for key in ("feature", "displayName", "unit")}
    rows: list[dict[str, Any]] = []
    for entity in detail.get("entities") or []:
        entity_fields = {key: entity.get(key) for key in ("entityId", "entityName", "entityType")}
        for daily in entity.get("dailyUsages") or []:
            rows.append({**feature_fields, **entity_fields, "day": daily.get("day"), "usage": daily.get("value")})
    return rows


# The report responses nest the rows a table needs, so these split each response item into rows.
ROW_EXPLODERS: dict[str, Callable[[dict[str, Any]], list[dict[str, Any]]]] = {
    "workload_event_metrics": _explode_event_series,
    "platform_usage_details": _explode_feature_usage,
}


def _quote_feature(row: dict[str, Any]) -> dict[str, Any]:
    # The feature name is bound into the query string with str.format, which does not escape it.
    return {**row, "feature": quote(str(row["feature"]), safe="")}


PARENT_DATA_MAPS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "platform_usage_features": _quote_feature,
}


def _make_source_response(endpoint_config: CastAiEndpointConfig, items_fn: Any) -> SourceResponse:
    return SourceResponse(
        name=endpoint_config.name,
        items=items_fn,
        primary_keys=endpoint_config.primary_key
        if isinstance(endpoint_config.primary_key, list)
        else [endpoint_config.primary_key],
        sort_mode=endpoint_config.sort_mode,
        partition_mode="datetime" if endpoint_config.partition_key else None,
        partition_format="month" if endpoint_config.partition_key else None,
        partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
    )


def cast_ai_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[CastAiResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    endpoint_config = CASTAI_ENDPOINTS[endpoint]

    initial_paginator_state: Optional[dict[str, Any]] = None
    resume_config: Optional[CastAiResumeConfig] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None:
            initial_paginator_state = resume_config.paginator_state

    window_start = (resume_config.window_start if resume_config else None) or _initial_window_start(
        endpoint_config, should_use_incremental_field, db_incremental_field_last_value
    )
    window_end = (resume_config.window_end if resume_config else None) or _now()

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's somewhere to resume to; the Redis TTL handles cleanup.
        if state:
            resumable_source_manager.save_state(
                CastAiResumeConfig(paginator_state=dict(state), window_start=window_start, window_end=window_end)
            )

    if endpoint_config.fanout:
        fanout = endpoint_config.fanout
        parent_config = CASTAI_FANOUT_PARENTS.get(fanout.parent_name) or CASTAI_ENDPOINTS[fanout.parent_name]
        child_params_extra: dict[str, Any] = {}
        incremental_config_factory: Callable[[str], IncrementalConfig] | None = None
        if endpoint_config.window_params is not None:
            start_param, end_param = endpoint_config.window_params
            format_window = _window_formatter(endpoint_config.window_format)
            # These reports require a time window on every request (full refresh included) so the
            # literal defaults below are always present; when incremental sync is enabled the
            # framework's incremental config overwrites them with the real last-synced watermark.
            child_params_extra[start_param] = format_window(window_start)
            child_params_extra[end_param] = format_window(window_end)
            incremental_config_factory = _report_incremental_config_factory(
                start_param,
                end_param,
                child_params_extra[start_param],
                child_params_extra[end_param],
                convert=format_window,
            )
        if endpoint_config.step_seconds is not None:
            child_params_extra["stepSeconds"] = endpoint_config.step_seconds
        child_paginator: BasePaginator = (
            _cursor_paginator() if endpoint_config.cursor_paginated else SinglePagePaginator()
        )

        dependent_resource = cast(
            Iterable[Any],
            build_dependent_resource(
                endpoint_configs={**CASTAI_FANOUT_PARENTS, **CASTAI_ENDPOINTS},
                child_endpoint=endpoint,
                fanout=fanout,
                client_config=_client_config(api_key),
                path_format_values={},
                team_id=team_id,
                job_id=job_id,
                db_incremental_field_last_value=db_incremental_field_last_value,
                should_use_incremental_field=should_use_incremental_field,
                incremental_field=incremental_field,
                incremental_config_factory=incremental_config_factory,
                page_size_param=None,
                parent_endpoint_extra={
                    "paginator": SinglePagePaginator(),
                    "data_selector": parent_config.data_selector,
                },
                child_endpoint_extra={"paginator": child_paginator, "data_selector": endpoint_config.data_selector},
                child_params_extra=child_params_extra,
                parent_data_map=PARENT_DATA_MAPS.get(fanout.parent_name),
                resume_hook=save_checkpoint,
                initial_paginator_state=initial_paginator_state,
            ),
        )
        exploder = ROW_EXPLODERS.get(endpoint)
        if exploder is not None:
            dependent_resource = cast(Any, dependent_resource).add_map(exploder)
        return _make_source_response(endpoint_config, lambda: dependent_resource)

    params: dict[str, Any] = {}
    if endpoint_config.window_params is not None:
        start_param, end_param = endpoint_config.window_params
        format_window = _window_formatter(endpoint_config.window_format)
        params[start_param] = format_window(window_start)
        params[end_param] = format_window(window_end)

    config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resource_defaults": {"write_disposition": "replace"},
        "resources": [get_resource(endpoint, should_use_incremental_field, params)],
    }

    resource = rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    return _make_source_response(endpoint_config, lambda: resource)
