from typing import Any
from urllib.parse import urlsplit

from products.warehouse_sources.sources.growthbook._config import GrowthBookSourceConfig
from products.warehouse_sources.sources.growthbook.settings import DEFAULT_BASE_URL, ENDPOINTS, PAGE_SIZE
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    Endpoint,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceInputs,
    SourceResponse,
    _is_host_safe,
    frozen,
    rest_api_resource,
    rest_api_resources,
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


def fanout_resource(config: GrowthBookSourceConfig, inputs: SourceInputs, parent: str, api_version: str) -> Resource:
    endpoint = schema_for_resource(ENDPOINTS, inputs.schema_name)
    # Each fan-out child holds one row per parent, keyed by the parent id.
    (parent_id_column,) = endpoint.primary_keys
    resources = rest_api_resources(
        {
            "client": client_config(config, inputs.team_id),
            "resources": [
                {"name": parent, "endpoint": endpoint_config(parent, api_version)},
                {
                    "name": inputs.schema_name,
                    "write_disposition": "replace",
                    "include_from_parent": ["id"],
                    "endpoint": {
                        "path": endpoint.path,
                        "data_selector": endpoint.data_selector,
                        "params": {"id": {"type": "resolve", "resource": parent, "field": "id"}},
                        "paginator": "single_page",
                        # A parent deleted between the list request and its child request has no results.
                        "response_actions": [{"status_code": 404, "action": "ignore"}],
                    },
                },
            ],
        },
        inputs.team_id,
        inputs.job_id,
        None,
    )
    child = next(resource for resource in resources if resource.name == inputs.schema_name)

    def add_parent_id(row: dict[str, Any]) -> dict[str, Any]:
        return {parent_id_column: row.pop(f"_{parent}_id"), **row}

    return child.add_map(add_parent_id)


def probe_credentials(config: GrowthBookSourceConfig, team_id: int, schema_name: str, api_version: str) -> None:
    schema_name = schema_for_resource(ENDPOINTS, schema_name).parent or schema_name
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
    if endpoint.parent is not None:
        fanout = fanout_resource(config, inputs, endpoint.parent, api_version)
        return SourceResponse(
            name=inputs.schema_name,
            items=lambda: fanout,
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
    initial_state: dict[str, Any] | None = None
    if endpoint.paginated and resumable_source_manager.can_resume():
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
        resume_hook=save_checkpoint if endpoint.paginated else None,
        initial_paginator_state=initial_state,
    )
    return SourceResponse(
        name=inputs.schema_name,
        items=lambda: resource,
        primary_keys=primary_keys,
        partition_keys=[endpoint.partition_key] if endpoint.partition_key else None,
        partition_mode="datetime" if endpoint.partition_key else None,
        partition_format="month" if endpoint.partition_key else None,
        partition_size=1 if endpoint.partition_key else None,
        sort_mode=None,
        supports_resume=endpoint.paginated,
    )
