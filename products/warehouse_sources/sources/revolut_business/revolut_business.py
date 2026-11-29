from datetime import datetime, timedelta
from functools import partial
from typing import Any, Optional
from urllib.parse import quote

from requests import HTTPError, Request, Response

from products.warehouse_sources.sources.revolut_business.settings import (
    BASE_URLS,
    ENDPOINTS,
    READ_SCOPES,
    RevolutBusinessEndpoint,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    BearerTokenAuth,
    ClientConfig,
    Endpoint,
    EndpointResource,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    format_datetime,
    frozen,
    parse_datetime_value,
    rename_parent_fields,
    resolve_incremental_start,
    rest_api_resource,
    rest_api_resources,
    schema_for_resource,
)

AUTH_ERROR = (
    "Revolut Business rejected the API key. Check that the key is valid, matches the selected environment "
    "and has request signing turned off."
)
PERMISSION_ERROR = "Your Revolut Business API key cannot read this table. Add the table's read permission to the key in the API Console."
SCOPE_ERROR = (
    "Your Revolut Business API key cannot read this table. Add the `{scope}` permission to the key in the API Console."
)
SANDBOX_EXPENSES_ERROR = (
    "Revolut Business only provides expenses in the Production environment. "
    "Turn off the expenses table, or connect a Production API key."
)
STUCK_PAGE_ERROR = "Revolut Business returned a full page of rows with the same timestamp"
MISSING_TIMESTAMP_ERROR = "Revolut Business returned a row without a valid timestamp"
PAGING_ERROR = (
    "Revolut Business returned data that this table cannot page through. "
    "Turn off this table and contact support if the problem continues."
)
BOUND_STEP = timedelta(milliseconds=1)


@frozen
class RevolutBusinessResumeConfig:
    paginator_state: dict[str, Any]


class TimestampBoundPaginator(BasePaginator):
    """Pages a newest-first list by an exclusive upper bound on a timestamp field.

    The documented next bound is the timestamp of the last row, but the bound is exclusive, so other
    rows with that timestamp would be skipped. The paginator sends the next whole millisecond after
    the last timestamp instead, and drops the rows of the previous page that the new bound reads again.
    The examples carry microseconds, but the docs do not say how precisely the API reads the bound,
    so the bound is a whole millisecond: it means the same at millisecond and microsecond precision.
    """

    def __init__(self, bound_param: str, timestamp_field: str, limit: int) -> None:
        super().__init__()
        self.bound_param = bound_param
        self.timestamp_field = timestamp_field
        self.limit = limit
        self._bound: datetime | None = None
        self._seen_ids: set[str] = set()

    def init_request(self, request: Request) -> None:
        self.update_request(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        rows = data if data is not None else []
        page = list(rows)
        # The client yields this same list after update_state, so filtering in place drops the repeats.
        rows[:] = [row for row in page if str(row.get("id")) not in self._seen_ids]
        if len(page) < self.limit:
            self._has_next_page = False
            return
        stamps = [(self._timestamp(row), str(row.get("id"))) for row in page]
        oldest = min(stamp for stamp, _ in stamps)
        bound = oldest.replace(microsecond=oldest.microsecond // 1000 * 1000) + BOUND_STEP
        if self._bound is not None and bound >= self._bound:
            raise ValueError(
                f"{STUCK_PAGE_ERROR} (`{self.timestamp_field}`), so the import cannot move to the next page. "
                "Turn off this table and contact support."
            )
        self._bound = bound
        self._seen_ids = {row_id for stamp, row_id in stamps if stamp < bound}
        self._has_next_page = True

    def update_request(self, request: Request) -> None:
        if self._bound is not None:
            if request.params is None:
                request.params = {}
            request.params[self.bound_param] = format_datetime(self._bound, "iso_z_millis")

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        if self._has_next_page and self._bound is not None:
            return {"bound": format_datetime(self._bound, "iso_z_millis"), "seen_ids": sorted(self._seen_ids)}
        return None

    def set_resume_state(self, state: dict[str, Any]) -> None:
        bound = parse_datetime_value(state.get("bound"))
        if bound is not None:
            self._bound = bound
            self._seen_ids = set(state.get("seen_ids") or [])
            self._has_next_page = True

    def _timestamp(self, row: dict[str, Any]) -> datetime:
        value = parse_datetime_value(row.get(self.timestamp_field))
        if value is None:
            raise ValueError(
                f"{MISSING_TIMESTAMP_ERROR} (`{self.timestamp_field}`). Turn off this table and contact support."
            )
        return value


def client_config(api_key: str, environment: str) -> ClientConfig:
    if environment not in BASE_URLS:
        raise ValueError("Select Production or Sandbox for the Revolut Business environment.")
    return {
        "base_url": BASE_URLS[environment],
        "auth": {"type": "bearer", "token": api_key},
        "headers": {"Accept": "application/json"},
        "allowed_hosts": [],
        "allow_redirects": False,
        "request_timeout": 30,
    }


def _page_size_params(endpoint: RevolutBusinessEndpoint) -> dict[str, Any]:
    if endpoint.page_size_param is None or endpoint.page_size is None:
        return {}
    return {endpoint.page_size_param: endpoint.page_size}


def incremental_params(
    endpoint: RevolutBusinessEndpoint,
    should_use_incremental_field: bool,
    incremental_field: str | None,
    db_incremental_field_last_value: Any,
) -> dict[str, Any]:
    if not should_use_incremental_field or db_incremental_field_last_value is None:
        return {}
    field_name = incremental_field or next(iter(endpoint.incremental_filter_params), None)
    param = endpoint.incremental_filter_params.get(field_name or "")
    if param is None:
        raise ValueError(f"Revolut Business cannot filter this table by `{field_name}`.")
    # The pipeline has already moved the watermark back by the schema's lookback.
    start = resolve_incremental_start(True, db_incremental_field_last_value, default=timedelta(0))
    return {param: format_datetime(start, "iso_z_millis")}


def _drop_fields(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key not in fields}


def get_resource(name: str, extra_params: dict[str, Any] | None = None, merge: bool = False) -> EndpointResource:
    endpoint = schema_for_resource(ENDPOINTS, name)
    params = {**(endpoint.endpoint.get("params") or {}), **_page_size_params(endpoint), **(extra_params or {})}
    request: Endpoint = {**endpoint.endpoint, "params": params}
    if endpoint.bound_param and endpoint.bound_field and endpoint.page_size:
        request["paginator"] = TimestampBoundPaginator(endpoint.bound_param, endpoint.bound_field, endpoint.page_size)
    resource: EndpointResource = {
        "name": name,
        "table_name": name,
        "table_format": "delta",
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if merge else "replace",
        "endpoint": request,
    }
    if endpoint.parent and endpoint.parent_id_column:
        resource["include_from_parent"] = ["id"]
        resource["data_map"] = rename_parent_fields(endpoint.parent, {"id": endpoint.parent_id_column})
    elif endpoint.dropped_fields:
        resource["data_map"] = partial(_drop_fields, fields=endpoint.dropped_fields)
    return resource


def revolut_business_source(
    api_key: str,
    environment: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[RevolutBusinessResumeConfig],
    should_use_incremental_field: bool = False,
    incremental_field: str | None = None,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    endpoint_config = schema_for_resource(ENDPOINTS, endpoint)
    merge = should_use_incremental_field and bool(endpoint_config.incremental_fields)
    filters = incremental_params(endpoint_config, merge, incremental_field, db_incremental_field_last_value)
    resources: list[str | EndpointResource] = [get_resource(endpoint, filters, merge)]
    if endpoint_config.parent:
        resources.insert(0, get_resource(endpoint_config.parent))
    config: RESTAPIConfig = {
        "client": client_config(api_key, environment),
        "resources": resources,
    }

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state is not None:
            resumable_source_manager.save_state(RevolutBusinessResumeConfig(paginator_state=state))

    initial_state = resume.paginator_state if resume else None
    if endpoint_config.parent:
        resource = rest_api_resources(
            config, team_id, job_id, None, resume_hook=save_checkpoint, initial_paginator_state=initial_state
        )[-1]
    else:
        resource = rest_api_resource(
            config, team_id, job_id, None, resume_hook=save_checkpoint, initial_paginator_state=initial_state
        )

    partition_key = endpoint_config.partition_key
    # The lists are newest-first, but the pipeline stages the watermark and promotes it only when the
    # run completes, so an unordered read stays correct and needs no earliest-value backfill.
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=endpoint_config.primary_keys,
        column_hints=resource.column_hints,
        partition_mode="datetime" if partition_key else None,
        partition_keys=[partition_key] if partition_key else None,
        partition_format="month" if partition_key else None,
        sort_mode=None,
    )


def _probe(client: RESTClient, endpoint: RevolutBusinessEndpoint, parent_id: str | None = None) -> list[Any]:
    path = endpoint.endpoint.get("path")
    if path is None:
        raise ValueError("Revolut Business endpoint is missing a path.")
    params: dict[str, Any] = {}
    path_values: dict[str, str] = {}
    for key, value in (endpoint.endpoint.get("params") or {}).items():
        if isinstance(value, dict) and value.get("type") == "resolve":
            path_values[key] = parent_id or ""
        else:
            params[key] = value
    if endpoint.page_size_param:
        params[endpoint.page_size_param] = 1
    return next(
        client.paginate(
            path=path.format(**path_values),
            params=params or None,
            paginator=SinglePagePaginator(),
            data_selector=endpoint.endpoint.get("data_selector"),
            data_selector_required=True,
        )
    )


def validate_credentials(api_key: str, environment: str, schema_name: str | None = None) -> tuple[bool, str | None]:
    if not api_key or any(not 33 <= ord(char) <= 126 for char in api_key):
        return False, "Enter a Revolut Business API key without spaces or unsupported characters."
    selected_endpoint = schema_for_resource(ENDPOINTS, schema_name or "accounts")
    if selected_endpoint.production_only and environment == "sandbox":
        return False, SANDBOX_EXPENSES_ERROR
    endpoint = ENDPOINTS[selected_endpoint.parent] if selected_endpoint.parent else selected_endpoint
    config = client_config(api_key, environment)
    client = RESTClient(
        base_url=config["base_url"],
        auth=BearerTokenAuth(api_key),
        headers=config["headers"],
        allowed_hosts=[],
        allow_redirects=False,
        request_timeout=15,
    )
    try:
        page = _probe(client, endpoint)
        if selected_endpoint.parent and page:
            _probe(client, selected_endpoint, quote(str(page[0]["id"]), safe=""))
    except HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status == 401:
            return False, AUTH_ERROR
        if status == 403:
            if schema_name is None:
                return True, None
            scope = READ_SCOPES.get(schema_name)
            return False, SCOPE_ERROR.format(scope=scope) if scope else PERMISSION_ERROR
        raise
    return True, None
