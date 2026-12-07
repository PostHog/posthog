import dataclasses
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import urlencode

from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    Endpoint,
    JSONResponsePaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    SyncWindow,
    build_dependent_resource,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)
from products.warehouse_sources.sources.tempo.settings import PAGE_SIZE, TEMPO_ENDPOINTS, TempoEndpointConfig

# Universal base path; Tempo also offers api.eu.tempo.io / api.us.tempo.io for geographic routing,
# but the universal host serves every region.
TEMPO_BASE_URL = "https://api.tempo.io/4"
# The plans endpoint requires a `from`/`to` window, so a full sync sends a wide fixed one. Plans
# are resource allocations that can extend into the future, hence the years of headroom.
PLANS_WINDOW_START = "2001-01-01"
PLANS_WINDOW_YEARS_AHEAD = 5
# Cheap endpoint used to confirm an API token is genuine at source-create. Tempo tokens carry
# granular scopes, so a 403 here still proves the token itself is valid.
DEFAULT_PROBE_ENDPOINT = "worklogs"


@dataclasses.dataclass(frozen=False)
class TempoResumeConfig:
    # Full URL of the next page, taken verbatim from the API's `metadata.next` (it embeds limit,
    # offset, and any filters). A crashed sync resumes from the page after the last one yielded;
    # merge dedupes the re-pulled page on the primary key. `None` means start from the first page.
    next_url: str | None = None
    # Fan-out endpoints (account_links): the state `build_dependent_resource` checkpoints.
    fanout_state: dict[str, Any] | None = None


def _client_config(api_token: str) -> ClientConfig:
    return {
        "base_url": TEMPO_BASE_URL,
        # Auth (Bearer) rides in the framework auth config so its value is redacted from logs
        # and raised error messages; only the non-secret Accept header is set here.
        "headers": {"Accept": "application/json"},
        "auth": {"type": "bearer", "token": api_token},
        # `metadata.next` is server-controlled and the session carries the Bearer token, so a
        # tampered response or poisoned resume URL could point the credentialed request off-host.
        # Pin every request (next-page + seeded resume URLs) to the Tempo API host and reject
        # redirects so the token can't be exfiltrated. allowed_hosts=[] means "base_url host only".
        "allowed_hosts": [],
        "allow_redirects": False,
    }


def _list_endpoint_extra() -> Endpoint:
    return {
        # `metadata.next` is a full next-page URL (absent on the last page and on unpaginated
        # endpoints, which terminates pagination).
        "paginator": JSONResponsePaginator(next_url_path="metadata.next"),
        "data_selector": "results",
        # A 200 whose body isn't the expected `{"results": [...], ...}` envelope (non-dict, or
        # missing/non-list `results`) is treated as a transient bad shape and retried.
        "data_selector_malformed_retryable": True,
    }


def _headers(api_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_token}", "Accept": "application/json"}


def _plans_window() -> SyncWindow[str]:
    end = date.today() + timedelta(days=365 * PLANS_WINDOW_YEARS_AHEAD)
    return SyncWindow(start=PLANS_WINDOW_START, end=end.isoformat())


def _format_updated_from(value: Any) -> str:
    # `updatedFrom` accepts "yyyy-MM-dd" or "yyyy-MM-dd'T'HH:mm:ss'Z'" (inclusive); the boundary
    # row is re-fetched and merge dedupes it on the primary key. The watermark round-trips from
    # Tempo's own `updatedAt` (always UTC), so a naive datetime is treated as UTC, not local time.
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _probe_params(config: TempoEndpointConfig) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if config.paginated:
        params["limit"] = 1
    if config.requires_date_window:
        today = date.today().isoformat()
        params["from"] = today
        params["to"] = today
    return params


def _build_initial_params(
    config: TempoEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: str | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if config.paginated:
        params["limit"] = PAGE_SIZE
    if config.requires_date_window:
        window = _plans_window()
        params["from"] = window.start
        params["to"] = window.end
    if config.order_by:
        params["orderBy"] = config.order_by

    if should_use_incremental_field:
        advertised = {f["field"] for f in config.incremental_fields}
        if not config.incremental_param or incremental_field not in advertised:
            raise ValueError(f"Tempo endpoint '{config.name}' does not support incremental field '{incremental_field}'")
        if db_incremental_field_last_value:
            params[config.incremental_param] = _format_updated_from(db_incremental_field_last_value)

    return params


def tempo_source(
    api_token: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[TempoResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    config = TEMPO_ENDPOINTS[endpoint]

    # The watermark/date-window/order/limit filters are baked into the first request's params;
    # `metadata.next` carries them forward on every subsequent page, so the paginator never
    # re-sends them.
    params = _build_initial_params(
        config, should_use_incremental_field, db_incremental_field_last_value, incremental_field
    )

    client_config = _client_config(api_token)
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    response_kwargs: dict[str, Any] = {
        "name": endpoint,
        "primary_keys": config.primary_keys,
        "partition_count": 1,
        "partition_size": 1,
        "partition_mode": "datetime" if config.partition_key else None,
        "partition_format": "month" if config.partition_key else None,
        "partition_keys": [config.partition_key] if config.partition_key else None,
    }

    if config.fanout is not None:

        def save_fanout_checkpoint(state: Optional[dict[str, Any]]) -> None:
            if state:
                resumable_source_manager.save_state(TempoResumeConfig(fanout_state=state))

        child = build_dependent_resource(
            endpoint_configs=TEMPO_ENDPOINTS,
            child_endpoint=endpoint,
            fanout=config.fanout,
            client_config=client_config,
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            parent_endpoint_extra=_list_endpoint_extra(),
            child_endpoint_extra=_list_endpoint_extra(),
            resume_hook=save_fanout_checkpoint,
            initial_paginator_state=resume.fanout_state if resume is not None else None,
            # The account listing saves its own page, so a resume starts there instead of keeping
            # every finished account in the state.
            resume_parent_pagination=True,
        )
        return SourceResponse(items=lambda: child, sort_mode=None, **response_kwargs)

    endpoint_config: Endpoint = {"path": config.path, "params": params, **_list_endpoint_extra()}
    if config.method == "POST":
        endpoint_config["method"] = "POST"
        # The search endpoints page with limit/offset in the query; an empty filter matches everything.
        endpoint_config["json"] = {}

    rest_config: RESTAPIConfig = {
        "client": client_config,
        # Per-resource settings are fully specified below, so no shared defaults are needed.
        "resource_defaults": {},
        "resources": [{"name": endpoint, "endpoint": endpoint_config}],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resume is not None and resume.next_url:
        initial_paginator_state = {"next_url": resume.next_url}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only while a next page remains; the checkpoint lands AFTER a page is yielded so a
        # crash re-yields the last page (merge dedupes on the primary key) rather than skipping it.
        if state and state.get("next_url"):
            resumable_source_manager.save_state(TempoResumeConfig(next_url=state["next_url"]))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        # The watermark is already applied via params above, so the framework's incremental
        # injection is intentionally left unused.
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(items=lambda: resource, sort_mode=config.sort_mode, **response_kwargs)


def check_access(api_token: str, endpoint: str = DEFAULT_PROBE_ENDPOINT) -> tuple[int, Optional[str]]:
    """Probe a single endpoint to check the API token.

    Returns ``(status, message)``: ``200`` reachable, ``401`` invalid token, ``403`` valid token
    missing the endpoint's view scope, ``0`` for a connection problem, other HTTP status otherwise.
    """
    config = TEMPO_ENDPOINTS[endpoint]
    probe_params = _probe_params(config)
    url = f"{TEMPO_BASE_URL}{config.probe_path or config.path}"
    if probe_params:
        url = f"{url}?{urlencode(probe_params)}"

    # allow_redirects=False so a 3xx can't silently move the credentialed request off the
    # validated host (SSRF).
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_token,), allow_redirects=False),
        url,
        headers=_headers(api_token),
        timeout=15,
    )
    if status is None:
        return 0, "Could not connect to Tempo"
    if status in (401, 403):
        return status, None
    if status != 200:
        return status, f"Tempo returned HTTP {status}"
    return 200, None


def validate_credentials(api_token: str, endpoint: str | None = None) -> tuple[bool, str | None]:
    status, message = check_access(api_token, endpoint or DEFAULT_PROBE_ENDPOINT)
    if status == 200:
        return True, None
    if status == 401:
        return False, "Invalid Tempo API token"
    if status == 403:
        # Tempo tokens carry granular scopes. At source-create (no endpoint) a 403 still proves the
        # token is genuine — the user may only have granted scopes for the tables they'll sync.
        if endpoint is None:
            return True, None
        return False, f"Your Tempo API token is missing the view scope for '{endpoint}'"
    return False, message or "Could not validate Tempo API token"
