from collections.abc import Iterable
from typing import Any, cast

from products.warehouse_sources.sources.manus.settings import MANUS_ENDPOINTS, ManusEndpointConfig
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    Endpoint,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

MANUS_HOST = "https://api.manus.ai"
API_KEY_HEADER = "x-manus-api-key"
REQUEST_TIMEOUT_SECONDS = 60.0


@frozen
class ManusResumeConfig:
    # Never saved. Manus cursors are opaque and can expire within minutes (artifact.list documents 5
    # minutes idle), so a cursor kept for a later attempt is not safe to resume from. The source is
    # resumable only so that the pipeline can hand a run to another worker at a page boundary. That
    # run then reads from the start.
    paginator_state: dict[str, Any]


def base_url(api_version: str) -> str:
    return f"{MANUS_HOST}/{api_version}"


def _client_config(api_key: str, api_version: str) -> ClientConfig:
    return {
        "base_url": base_url(api_version),
        "auth": {"type": "api_key", "name": API_KEY_HEADER, "api_key": api_key, "location": "header"},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def build_paginator(config: ManusEndpointConfig) -> BasePaginator:
    if config.pagination == "cursor":
        # Manus sends `next_cursor` only while `has_more` is true.
        return JSONResponseCursorPaginator(cursor_path="next_cursor", cursor_param="cursor")
    return SinglePagePaginator()


def _endpoint_extra(config: ManusEndpointConfig) -> Endpoint:
    return {
        "data_selector": "data",
        # Most lists always return `data`. A body without it means the shape changed, and an empty
        # table would hide that.
        "data_selector_required": config.data_required,
        "paginator": build_paginator(config),
    }


def _params(config: ManusEndpointConfig) -> dict[str, Any]:
    params: dict[str, Any] = dict(config.params)
    if config.pagination == "cursor":
        params["limit"] = config.page_size
    return params


def get_resource(config: ManusEndpointConfig) -> EndpointResource:
    return {
        "name": config.name,
        "table_name": config.name,
        "primary_key": config.primary_keys,
        "write_disposition": "replace",
        "endpoint": {"path": config.path, "params": _params(config), **_endpoint_extra(config)},
        "table_format": "delta",
    }


def _source_response(config: ManusEndpointConfig, items: Any) -> SourceResponse:
    partitioned = config.partition_key is not None
    return SourceResponse(
        name=config.name,
        items=items,
        primary_keys=config.primary_keys,
        partition_count=1 if partitioned else None,
        partition_size=1 if partitioned else None,
        partition_mode="datetime" if partitioned else None,
        partition_format="month" if partitioned else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def _fanout_resource(
    api_key: str, api_version: str, config: ManusEndpointConfig, team_id: int, job_id: str
) -> Iterable[Any]:
    assert config.fanout is not None
    parent_config = MANUS_ENDPOINTS[config.fanout.parent_name]
    return cast(
        Iterable[Any],
        build_dependent_resource(
            endpoint_configs=MANUS_ENDPOINTS,
            child_endpoint=config.name,
            fanout=config.fanout,
            client_config=_client_config(api_key, api_version),
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            # project.list takes no `limit`, so the child gets its page size from its own params.
            page_size_param=None,
            child_params_extra=_params(config),
            parent_endpoint_extra=_endpoint_extra(parent_config),
            child_endpoint_extra=_endpoint_extra(config),
        ),
    )


def manus_source(api_key: str, endpoint: str, team_id: int, job_id: str, api_version: str) -> SourceResponse:
    config = MANUS_ENDPOINTS[endpoint]
    if config.fanout is not None:
        dependent_resource = _fanout_resource(api_key, api_version, config, team_id, job_id)
        return _source_response(config, lambda: dependent_resource)

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key, api_version),
        "resources": [get_resource(config)],
    }
    resource = rest_api_resource(rest_config, team_id, job_id, None)
    return _source_response(config, lambda: resource)


def validate_credentials(api_key: str, api_version: str) -> tuple[bool, str | None]:
    # user.me accepts any valid key and reads no account data.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{base_url(api_version)}/user.me",
        headers={API_KEY_HEADER: api_key, "Accept": "application/json"},
        # The key rides in a custom header, which requests does not strip on a redirect.
        allow_redirects=False,
    )

    if status == 200:
        return True, None
    if status == 401:
        return False, "Manus didn't accept this API key. Create a new key in the Developers settings of Manus."
    if status is None:
        return False, "Couldn't reach the Manus API. Try again in a few minutes."
    return False, f"The Manus API returned an unexpected status code ({status}). Try again in a few minutes."
