from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from products.warehouse_sources.sources.growthbook._config import GrowthBookSourceConfig
from products.warehouse_sources.sources.growthbook.settings import DEFAULT_BASE_URL, ENDPOINTS, PAGE_SIZE
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    DependentEndpointConfig,
    Endpoint,
    FanoutEndpointLike,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceInputs,
    SourceResponse,
    _is_host_safe,
    build_dependent_resource,
    frozen,
    rest_api_resource,
    schema_for_resource,
)

INVALID_URL = "Enter a GrowthBook API base URL using HTTPS, without credentials, query parameters, or a fragment."
UNSAFE_HOST = "The GrowthBook API host is not allowed. Use a publicly reachable host."


@frozen
class GrowthBookResumeConfig:
    next_offset: int


def client_config(config: GrowthBookSourceConfig, team_id: int) -> ClientConfig:
    base_url = ((config.base_url or "").strip() or DEFAULT_BASE_URL).rstrip("/")
    try:
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
            or "\\" in base_url
            or "%" in parsed.netloc
            or any(character.isspace() for character in base_url)
        ):
            raise ValueError(INVALID_URL)
    except ValueError:
        raise ValueError(INVALID_URL) from None
    valid, _ = _is_host_safe(parsed.hostname, team_id)
    if not valid:
        raise ValueError(UNSAFE_HOST)
    return {
        "base_url": base_url,
        "auth": {"type": "bearer", "token": config.api_key},
        "headers": {"Accept": "application/json"},
        "allowed_hosts": [],
        "allow_redirects": False,
        "request_timeout": 30,
    }


def endpoint_config(name: str, api_version: str, *, probe: bool = False) -> Endpoint:
    endpoint = schema_for_resource(ENDPOINTS, name)
    return {
        "path": endpoint.path.format(api_version=api_version),
        "data_selector": endpoint.data_selector,
        "data_selector_required": True,
        "params": {**endpoint.params, "limit": 1 if probe else PAGE_SIZE, "offset": 0} if endpoint.paginated else {},
        "paginator": {"type": "cursor", "cursor_path": "nextOffset", "cursor_param": "offset"}
        if endpoint.paginated and not probe
        else "single_page",
    }


def fanout_resource(
    config: GrowthBookSourceConfig, inputs: SourceInputs, fanout: DependentEndpointConfig, api_version: str
) -> Resource:
    endpoint = schema_for_resource(ENDPOINTS, inputs.schema_name)
    parent = schema_for_resource(ENDPOINTS, fanout.parent_name)
    return cast(
        Resource,
        build_dependent_resource(
            endpoint_configs=cast(Mapping[str, FanoutEndpointLike], ENDPOINTS),
            child_endpoint=inputs.schema_name,
            fanout=fanout,
            client_config=client_config(config, inputs.team_id),
            path_format_values={"api_version": api_version},
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            db_incremental_field_last_value=None,
            parent_endpoint_extra={
                "data_selector": parent.data_selector,
                "data_selector_required": True,
                "paginator": "single_page",
            },
            child_endpoint_extra={"data_selector": endpoint.data_selector, "paginator": "single_page"},
            page_size_param=None,
        ),
    )


def probe_credentials(config: GrowthBookSourceConfig, team_id: int, schema_name: str, api_version: str) -> None:
    fanout = schema_for_resource(ENDPOINTS, schema_name).fanout
    schema_name = fanout.parent_name if fanout else schema_name
    client = client_config(config, team_id)
    client["max_retries"] = 1
    resource = rest_api_resource(
        {
            "client": client,
            "resources": [{"name": schema_name, "endpoint": endpoint_config(schema_name, api_version, probe=True)}],
        },
        team_id,
        "growthbook-credential-validation",
        None,
    )
    list(resource)


def growthbook_source(
    config: GrowthBookSourceConfig,
    inputs: SourceInputs,
    resumable_source_manager: ResumableSourceManager[GrowthBookResumeConfig],
    api_version: str,
) -> SourceResponse:
    endpoint = schema_for_resource(ENDPOINTS, inputs.schema_name)
    primary_keys = list(endpoint.primary_keys)
    if endpoint.fanout is not None:
        child = fanout_resource(config, inputs, endpoint.fanout, api_version)
        return SourceResponse(
            name=inputs.schema_name,
            items=lambda: child,
            primary_keys=primary_keys,
            sort_mode=None,
            supports_resume=False,
        )
    rest_config: RESTAPIConfig = {
        "client": client_config(config, inputs.team_id),
        "resources": [
            {
                "name": inputs.schema_name,
                "endpoint": endpoint_config(inputs.schema_name, api_version),
                "write_disposition": "replace",
            }
        ],
    }
    resumable = endpoint.paginated and not endpoint.newest_first
    initial_state: dict[str, Any] | None = None
    if resumable and resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_state = {"cursor": resume.next_offset}

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state is not None:
            resumable_source_manager.save_state(GrowthBookResumeConfig(next_offset=int(state["cursor"])))

    resource = rest_api_resource(
        rest_config,
        inputs.team_id,
        inputs.job_id,
        None,
        resume_hook=save_checkpoint if resumable else None,
        initial_paginator_state=initial_state,
    )
    if endpoint.newest_first:
        # A row created mid-run pushes the row at a page boundary onto the next page as well.
        seen: set[str] = set()

        def first_sighting(row: dict[str, Any]) -> bool:
            if row["id"] in seen:
                return False
            seen.add(row["id"])
            return True

        resource.add_filter(first_sighting)
    return SourceResponse(
        name=inputs.schema_name,
        items=lambda: resource,
        primary_keys=primary_keys,
        partition_keys=[endpoint.partition_key] if endpoint.partition_key else None,
        partition_mode="datetime" if endpoint.partition_key else None,
        partition_format="month" if endpoint.partition_key else None,
        partition_size=1 if endpoint.partition_key else None,
        sort_mode=None,
        supports_resume=resumable,
    )
