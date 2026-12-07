from dataclasses import field
from datetime import date, datetime, timedelta
from typing import Any, Optional

from products.warehouse_sources.sources.easybill.settings import (
    EASYBILL_BASE_URL,
    EASYBILL_ENDPOINTS,
    PAGE_LIMIT,
    EasybillEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    Endpoint,
    EndpointResource,
    PageNumberPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_dependent_resource,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)


@frozen
class EasybillResumeConfig:
    page: Optional[int] = None
    # Child tables: the state `build_dependent_resource` checkpoints over the parent listing.
    fanout_state: Optional[dict[str, Any]] = None


@frozen
class _FanoutEndpoint:
    name: str
    path: str
    page_size: int = PAGE_LIMIT
    incremental_fields: list[Any] = field(default_factory=list)
    default_incremental_field: Optional[str] = None


def _coerce_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def date_range_since(value: Any) -> Optional[str]:
    """easybill's date filters take a single day or an inclusive "from,to" range - there's no
    open-ended "since" operator. Overlap the start by a day because the filter is day-granular,
    so a row edited earlier the same day as the last watermark could otherwise be missed."""
    start = _coerce_date(value)
    if start is None:
        return None
    return f"{(start - timedelta(days=1)).isoformat()},{date.today().isoformat()}"


def _list_endpoint_extra() -> Endpoint:
    return {
        "data_selector": "items",
        # `pages` in the response envelope is the max page count, so pagination stops exactly at
        # the last page instead of paying one extra empty-page request per sync.
        "paginator": PageNumberPaginator(base_page=1, page_param="page", total_path="pages"),
    }


def _client_config(api_key: str) -> ClientConfig:
    return {"base_url": EASYBILL_BASE_URL, "auth": {"type": "bearer", "token": api_key}}


def _build_endpoint_resource(config: EasybillEndpointConfig, should_use_incremental_field: bool) -> EndpointResource:
    endpoint: Endpoint = {"path": config.path, "params": {"limit": PAGE_LIMIT}, **_list_endpoint_extra()}
    if config.incremental_param and should_use_incremental_field:
        endpoint["incremental"] = {
            "start_param": config.incremental_param,
            "cursor_path": config.incremental_param,
            "convert": date_range_since,
        }

    resource: EndpointResource = {
        "name": config.name,
        "table_name": config.table_name,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"}
        if should_use_incremental_field
        else "replace",
        "endpoint": endpoint,
        "table_format": "delta",
    }
    return resource


def _list_resource(
    api_key: str,
    config: EasybillEndpointConfig,
    team_id: int,
    job_id: str,
    resume_config: Optional[EasybillResumeConfig],
    resumable_source_manager: ResumableSourceManager[EasybillResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> Any:
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resource_defaults": {},
        "resources": [_build_endpoint_resource(config, should_use_incremental_field)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resume_config is not None and resume_config.page is not None:
        initial_paginator_state = {"page": resume_config.page}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's a next page to resume to; the Redis TTL handles cleanup on
        # completion. Saved AFTER a page is yielded so a crash re-yields the last page (merge
        # dedupes on primary_keys) rather than skipping it.
        if state and state.get("page") is not None:
            resumable_source_manager.save_state(EasybillResumeConfig(page=int(state["page"])))

    last_value = db_incremental_field_last_value if should_use_incremental_field else None

    return rest_api_resource(
        rest_config,
        team_id,
        job_id,
        last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )


def _fanout_resource(
    api_key: str,
    endpoint: str,
    config: EasybillEndpointConfig,
    team_id: int,
    job_id: str,
    resume_config: Optional[EasybillResumeConfig],
    resumable_source_manager: ResumableSourceManager[EasybillResumeConfig],
) -> Any:
    assert config.fanout is not None
    parent = EASYBILL_ENDPOINTS[config.fanout.parent_name]
    endpoint_configs = {
        parent.name: _FanoutEndpoint(name=parent.name, path=parent.path),
        endpoint: _FanoutEndpoint(name=endpoint, path=config.path),
    }

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state:
            resumable_source_manager.save_state(EasybillResumeConfig(fanout_state=state))

    return build_dependent_resource(
        endpoint_configs=endpoint_configs,
        child_endpoint=endpoint,
        fanout=config.fanout,
        client_config=_client_config(api_key),
        path_format_values={},
        team_id=team_id,
        job_id=job_id,
        db_incremental_field_last_value=None,
        parent_endpoint_extra=_list_endpoint_extra(),
        child_endpoint_extra=_list_endpoint_extra(),
        resume_hook=save_checkpoint,
        initial_paginator_state=resume_config.fanout_state if resume_config is not None else None,
        resume_parent_pagination=True,
    )


def easybill_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[EasybillResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = EASYBILL_ENDPOINTS[endpoint]

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    if config.fanout is not None:
        resource = _fanout_resource(api_key, endpoint, config, team_id, job_id, resume_config, resumable_source_manager)
    else:
        resource = _list_resource(
            api_key,
            config,
            team_id,
            job_id,
            resume_config,
            resumable_source_manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        )

    return SourceResponse(
        name=resource.name,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        sort_mode="asc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        column_hints=resource.column_hints,
    )


def validate_credentials(api_key: str) -> bool:
    # A cheap, always-available probe: one page of customers. 200 means the key is genuine.
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{EASYBILL_BASE_URL}/customers?limit=1",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    return ok
