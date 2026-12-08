from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any, Optional

from products.warehouse_sources.sources.hyros.settings import (
    HYROS_ENDPOINTS,
    LEAD_ID_BATCH_SIZE,
    PAGE_SIZE,
    HyrosEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    APIKeyAuth,
    ClientConfig,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SourceResponse,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

BASE_URL = "https://api.hyros.com/v1"


@frozen
class HyrosResumeConfig:
    cursor: str


def _format_hyros_date(value: Any) -> Optional[str]:
    """Format an incremental cursor as the ISO 8601, offset-aware date Hyros' `fromDate` /
    `updatedFromDate` filters expect. `None` passes through so the pipeline drops the param
    from the request instead of sending a literal "None"."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.isoformat(timespec="seconds")
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC).isoformat(timespec="seconds")
    return str(value)


def _lift_ad_source_keys(item: dict[str, Any]) -> dict[str, Any]:
    ad_source = item.get("adSource") or {}
    return {**item, "platform": ad_source.get("platform"), "adSourceId": ad_source.get("adSourceId")}


def _lift_journey_lead_id(item: dict[str, Any]) -> dict[str, Any]:
    return {**item, "leadId": (item.get("lead") or {}).get("id")}


def _quoted_list(values: list[str]) -> str:
    # Hyros reads array query parameters as quoted, comma-separated values: `"id1","id2"`.
    return ",".join(f'"{value}"' for value in values)


def _resource_for(endpoint: str, should_use_incremental_field: bool) -> EndpointResource:
    config = HYROS_ENDPOINTS[endpoint]
    is_incremental = should_use_incremental_field and config.incremental_query_param is not None

    params: dict[str, Any] = {**config.params, "pageSize": PAGE_SIZE}
    if config.incremental_query_param is not None:
        params[config.incremental_query_param] = (
            {
                "type": "incremental",
                "cursor_path": config.incremental_field_name,
                "initial_value": None,
                "convert": _format_hyros_date,
            }
            if should_use_incremental_field
            else None
        )

    resource: EndpointResource = {
        "name": endpoint,
        "table_name": endpoint.lower(),
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if is_incremental else "replace",
        "endpoint": {
            "data_selector": "result",
            "path": config.path,
            "params": params,
        },
        "table_format": "delta",
    }
    if endpoint == "Ads":
        resource["data_map"] = _lift_ad_source_keys
    return resource


def _paginator() -> JSONResponseCursorPaginator:
    # Every list endpoint shares the same `{result, nextPageId, request_id}` envelope.
    return JSONResponseCursorPaginator(cursor_path="nextPageId", cursor_param="pageId")


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": BASE_URL,
        "auth": {"type": "api_key", "api_key": api_key, "name": "API-Key", "location": "header"},
        # A validated host could 3xx to an attacker-controlled host without stripping the
        # `API-Key` header; refuse to follow redirects (SSRF/credential-leak guard).
        "allow_redirects": False,
        "paginator": _paginator(),
    }


def _lead_batch_pages(
    api_key: str,
    config: HyrosEndpointConfig,
    lead_ids_param: str,
    resumable_source_manager: ResumableSourceManager[HyrosResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Walk `Leads` one page of `LEAD_ID_BATCH_SIZE` leads at a time, and request the endpoint for the
    ids of each page. The resume cursor is the `Leads` cursor, so a page of leads maps to one batch."""
    client = RESTClient(
        base_url=BASE_URL,
        auth=APIKeyAuth(api_key=api_key, name="API-Key", location="header"),
        paginator=_paginator(),
        # Same credential-leak guard as `_client_config`.
        allow_redirects=False,
    )

    initial_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None:
            initial_state = {"cursor": resume_config.cursor}

    next_leads_state: dict[str, Optional[dict[str, Any]]] = {}

    def capture_next_leads_state(state: Optional[dict[str, Any]], _has_next_page: bool) -> None:
        next_leads_state["state"] = state

    for leads in client.paginate(
        path=HYROS_ENDPOINTS["Leads"].path,
        params={"pageSize": LEAD_ID_BATCH_SIZE},
        data_selector="result",
        initial_paginator_state=initial_state,
        page_state_hook=capture_next_leads_state,
    ):
        lead_ids = [str(lead["id"]) for lead in leads if lead.get("id")]
        rows: list[dict[str, Any]] = []
        if lead_ids:
            for page in client.paginate(
                path=config.path,
                params={**config.params, lead_ids_param: _quoted_list(lead_ids)},
                data_selector="result",
            ):
                rows.extend(page)
                # The staged cursor still points at this page of leads, so a resume asks for these
                # rows again rather than skipping them.
                resumable_source_manager.safe_point()

        state = next_leads_state.get("state")
        if state and state.get("cursor"):
            resumable_source_manager.save_state(HyrosResumeConfig(cursor=str(state["cursor"])))
        if rows:
            if config.name == "LeadJourneys":
                rows = [_lift_journey_lead_id(row) for row in rows]
            yield rows
        else:
            resumable_source_manager.safe_point()


def hyros_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[HyrosResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    config = HYROS_ENDPOINTS[endpoint]

    lead_ids_param = config.lead_ids_param
    if lead_ids_param is not None:
        return SourceResponse(
            name=endpoint,
            items=lambda: _lead_batch_pages(api_key, config, lead_ids_param, resumable_source_manager),
            primary_keys=config.primary_keys,
            sort_mode=config.sort_mode,
        )

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resource_defaults": {},
        "resources": [_resource_for(endpoint, should_use_incremental_field)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None:
            initial_paginator_state = {"cursor": resume_config.cursor}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's a next page to resume to; the Redis TTL handles cleanup on
        # completion.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(HyrosResumeConfig(cursor=str(state["cursor"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    has_partition = config.partition_key is not None
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1 if has_partition else None,
        partition_size=1 if has_partition else None,
        partition_mode="datetime" if has_partition else None,
        partition_format="month" if has_partition else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode=config.sort_mode,
        column_hints=resource.column_hints,
    )


def validate_credentials(api_key: str) -> tuple[bool, int | None]:
    """Probe Hyros' `/user-info` endpoint to confirm the API key is genuine."""
    url = f"{BASE_URL}/api/v1.0/user-info"
    return validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        url,
        headers={"API-Key": api_key},
        # API-Key rides a custom header requests won't strip on a cross-origin redirect.
        allow_redirects=False,
    )
