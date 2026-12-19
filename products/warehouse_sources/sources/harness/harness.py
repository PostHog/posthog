from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from requests.exceptions import HTTPError

from products.warehouse_sources.sources.harness.settings import (
    AUTH_ERROR,
    ENDPOINTS,
    LICENSE_USAGE_ERROR,
    LICENSE_USAGE_MODULE,
    PERMISSION_ERROR,
    REGION_ERROR,
    REGIONS,
)
from products.warehouse_sources.sources.sdk import (
    APIKeyAuth,
    Endpoint,
    EndpointResource,
    RESTAPIConfig,
    RESTClient,
    SinglePagePaginator,
    SourceResponse,
    frozen,
    make_parent_key_name,
    rest_api_resource,
    rest_api_resources,
    schema_for_resource,
    to_epoch,
)

if TYPE_CHECKING:
    from products.warehouse_sources.sources.harness._config import HarnessSourceConfig
    from products.warehouse_sources.sources.sdk import ResumableSourceManager


@frozen
class HarnessResumeConfig:
    page: int | None = None
    # Fan-out tables resume by parent, see `common.rest_source.__init__._make_paginate_dependent_resource`.
    completed: list[str] | None = None
    current: str | None = None
    child_state: dict[str, Any] | None = None
    # The parent page that a resumed fan-out starts its parent listing from.
    parent: dict[str, Any] | None = None


def base_url(config: "HarnessSourceConfig") -> str:
    if config.region not in REGIONS:
        raise ValueError(REGION_ERROR)
    return REGIONS[config.region]


def endpoint_config(config: "HarnessSourceConfig", name: str, size: int = 100) -> Endpoint:
    endpoint = schema_for_resource(ENDPOINTS, name)
    params: dict[str, Any] = {}
    if endpoint.scope == "v1":
        params["org"] = config.organization_id
        params["project"] = config.project_id
    else:
        params["accountIdentifier"] = config.account_id
    if endpoint.scope == "project":
        params["orgIdentifier"] = config.organization_id
        params["projectIdentifier"] = config.project_id
    if endpoint.paginated:
        params[endpoint.size_param] = size
    path = endpoint.path
    if endpoint.parent is not None:
        parent = endpoint.parent
        params["parent_identifier"] = {"type": "resolve", "resource": parent.name, "field": parent.field}
        query = [f"{parent.param}={{parent_identifier}}"] if parent.param is not None else []
        for param, field in parent.extra:
            params[f"parent_{field}"] = {"type": "resolve", "resource": parent.name, "field": field}
            query.append(f"{param}={{parent_{field}}}")
        if query:
            path = f"{path}?{'&'.join(query)}"
    request: Endpoint = {
        "path": path,
        "method": endpoint.method,
        "params": params,
        "paginator": (
            {"type": "page_number", "page_param": endpoint.page_param, "total_path": "data.totalPages"}
            if endpoint.paginated
            else {"type": "single_page"}
        ),
        "data_selector": endpoint.data_selector,
        "data_selector_required": endpoint.paginated,
    }
    if endpoint.filter_type is not None:
        request["json"] = {"filterType": endpoint.filter_type}
    if endpoint.parent is not None and not endpoint.paginated:
        # An execution can expire between the executions page and its child request.
        request["response_actions"] = [{"status_code": 404, "action": "ignore"}]
    return request


def make_client(config: "HarnessSourceConfig") -> RESTClient:
    return RESTClient(
        base_url=base_url(config),
        auth=APIKeyAuth(api_key=config.api_key, name="x-api-key"),
        paginator=SinglePagePaginator(),
        allowed_hosts=[],
        allow_redirects=False,
        request_timeout=60,
    )


def license_usage_params(license_type: str, timestamp: int) -> dict[str, Any]:
    return {"CDLicenseType": license_type, "timestamp": timestamp}


def now_ms() -> int:
    # Harness reports the usage as of `timestamp`, in milliseconds since the Unix epoch.
    return to_epoch(datetime.now(UTC), "ms")


def validate_credentials(config: "HarnessSourceConfig", schema_name: str | None = None) -> tuple[bool, str | None]:
    try:
        client = make_client(config)
    except ValueError as error:
        return False, str(error)

    probe_name = schema_name or "pipelines"
    parent = schema_for_resource(ENDPOINTS, probe_name).parent
    # Harness governs a fan-out table with its parent's permission, and its list needs a parent id.
    if parent is not None:
        probe_name = parent.name
    endpoint = endpoint_config(config, probe_name, size=1)
    probe = schema_for_resource(ENDPOINTS, probe_name)
    params = {**(endpoint["params"] or {})}
    if probe.paginated:
        params[probe.page_param] = 0
    if probe.license_types:
        params.update(license_usage_params(probe.license_types[0], now_ms()))
    try:
        page = next(
            client.paginate(
                path=endpoint["path"] or "",
                method=endpoint["method"] or "GET",
                params=params,
                json=endpoint.get("json"),
                data_selector=probe.data_selector,
                data_selector_required=True,
            ),
            None,
        )
    except HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status == 401:
            return False, AUTH_ERROR
        if status == 403:
            return (True, None) if schema_name is None else (False, PERMISSION_ERROR)
        if status in (400, 404):
            return False, "Check your Harness account, organization, project, and region."
        raise
    if probe.license_types and not page:
        return False, LICENSE_USAGE_ERROR
    return True, None


def row_normalizer(name: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    endpoint = schema_for_resource(ENDPOINTS, name)

    def normalize_row(row: dict[str, Any]) -> dict[str, Any]:
        if endpoint.wrapper is not None:
            details = row.get(endpoint.wrapper)
            if not isinstance(details, dict):
                raise ValueError(f"Harness returned a {name} row without an identifier.")
            row = {**details, **{key: value for key, value in row.items() if key != endpoint.wrapper}}
        if endpoint.parent is not None:
            row[endpoint.parent.column] = row.pop(make_parent_key_name(endpoint.parent.name, endpoint.parent.field))
        if not all(row.get(key) for key in endpoint.primary_keys):
            raise ValueError(f"Harness returned a {name} row without an identifier.")
        return row

    return normalize_row


def license_usage_rows(config: "HarnessSourceConfig", name: str) -> Iterator[list[dict[str, Any]]]:
    endpoint = schema_for_resource(ENDPOINTS, name)
    request = endpoint_config(config, name)
    normalize_row = row_normalizer(name)
    client = make_client(config)
    timestamp = now_ms()
    for license_type in endpoint.license_types:
        rows = [
            row
            for page in client.paginate(
                path=endpoint.path,
                params={**(request["params"] or {}), **license_usage_params(license_type, timestamp)},
                data_selector=endpoint.data_selector,
                data_selector_required=True,
            )
            for row in page
        ]
        # A full refresh with a missing license type would delete that type's row from the last sync.
        if len(rows) != 1:
            raise ValueError(f"Harness returned {len(rows)} license usage objects for {license_type}, expected 1.")
        yield [normalize_row({"module": LICENSE_USAGE_MODULE, **rows[0], "cdLicenseType": license_type})]


def harness_source(
    config: "HarnessSourceConfig",
    name: str,
    team_id: int,
    job_id: str,
    manager: "ResumableSourceManager[HarnessResumeConfig]",
) -> SourceResponse:
    endpoint = schema_for_resource(ENDPOINTS, name)
    if endpoint.license_types:
        # Two requests that each return one object, so a failed run starts again with nothing to resume.
        return SourceResponse(
            name=name,
            items=lambda: license_usage_rows(config, name),
            primary_keys=list(endpoint.primary_keys),
            sort_mode=None,
            on_complete=manager.clear_state,
        )
    resource_config: EndpointResource = {
        "name": name,
        "endpoint": endpoint_config(config, name),
        "write_disposition": "replace",
    }
    resources: list[str | EndpointResource] = [resource_config]
    if endpoint.parent is not None:
        resource_config["include_from_parent"] = [endpoint.parent.field]
        resource_config["resume_parent_pagination"] = True
        resources.insert(
            0,
            {
                "name": endpoint.parent.name,
                "endpoint": endpoint_config(config, endpoint.parent.name),
                "write_disposition": "replace",
                "data_map": row_normalizer(endpoint.parent.name),
            },
        )
    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": base_url(config),
            "auth": {"type": "api_key", "name": "x-api-key", "api_key": config.api_key, "location": "header"},
            "allowed_hosts": [],
            "allow_redirects": False,
            "request_timeout": 60,
            **({"headers": {"Harness-Account": config.account_id}} if endpoint.scope == "v1" else {}),
        },
        "resources": resources,
    }
    state = manager.load_state() if manager.can_resume() else None

    if endpoint.parent is None:

        def save_checkpoint(paginator_state: dict[str, Any] | None) -> None:
            if paginator_state is not None:
                manager.save_state(HarnessResumeConfig(page=int(paginator_state["page"])))

        resource = rest_api_resource(
            rest_config,
            team_id,
            job_id,
            None,
            resume_hook=save_checkpoint,
            initial_paginator_state={"page": state.page} if state is not None and state.page is not None else None,
        )
    else:

        def save_fanout_checkpoint(fanout_state: dict[str, Any] | None) -> None:
            if fanout_state is not None:
                manager.save_state(
                    HarnessResumeConfig(
                        completed=fanout_state.get("completed"),
                        current=fanout_state.get("current"),
                        child_state=fanout_state.get("child_state"),
                        parent=fanout_state.get("parent"),
                    )
                )

        initial_state = (
            {
                "completed": state.completed or [],
                "current": state.current,
                "child_state": state.child_state,
                "parent": state.parent,
            }
            if state is not None and (state.completed or state.current or state.parent)
            else None
        )
        resource = next(
            item
            for item in rest_api_resources(
                rest_config,
                team_id,
                job_id,
                None,
                resume_hook=save_fanout_checkpoint,
                initial_paginator_state=initial_state,
            )
            if getattr(item, "name", None) == name
        )

    resource.add_map(row_normalizer(name))
    if endpoint.require_field is not None:
        field = endpoint.require_field
        resource.add_filter(lambda row: bool(row.get(field)))
    return SourceResponse(
        name=name,
        items=lambda: resource,
        primary_keys=list(endpoint.primary_keys),
        sort_mode=None,
        on_complete=manager.clear_state,
    )
