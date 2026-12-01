from typing import Any, Optional

from products.warehouse_sources.sources.safebase.settings import (
    ACCOUNTS_MAX_PAGES,
    AUTH_ERROR,
    SAFEBASE_BASE_URL,
    SAFEBASE_ENDPOINTS,
    SafeBaseEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    PageNumberPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

REQUEST_TIMEOUT_SECONDS = 60


@frozen
class SafeBaseResumeConfig:
    page: int


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    # SafeBase answers 403 both for an unknown key and for a key without `accounts:view`.
    # Every table needs that scope, so a 403 means the source cannot sync anything.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{SAFEBASE_BASE_URL}{SAFEBASE_ENDPOINTS['accounts'].path}?pageSize=1",
        headers={"x-sb-api-key": api_key, "Accept": "application/json"},
        allow_redirects=False,
    )

    if status == 200:
        return True, None
    if status in (401, 403):
        return False, AUTH_ERROR
    if status is None:
        return False, "Couldn't reach the SafeBase API. Try again in a few minutes."

    return False, f"The SafeBase API returned an unexpected status code ({status}). Try again in a few minutes."


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": SAFEBASE_BASE_URL,
        "headers": {"Accept": "application/json"},
        "auth": {"type": "api_key", "name": "x-sb-api-key", "api_key": api_key, "location": "header"},
        "allow_redirects": False,
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def _paginator(config: SafeBaseEndpointConfig) -> BasePaginator:
    if not config.paginated:
        return SinglePagePaginator()
    return PageNumberPaginator(
        base_page=1,
        page_param="pageNumber",
        total_path="pagination.totalPages",
        maximum_page=ACCOUNTS_MAX_PAGES,
    )


def safebase_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[SafeBaseResumeConfig],
) -> SourceResponse:
    config = SAFEBASE_ENDPOINTS[endpoint]

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resource_defaults": {"write_disposition": "replace"},
        "resources": [
            {
                "name": endpoint,
                "endpoint": {
                    "path": config.path,
                    "params": config.params,
                    "data_selector": "result",
                    "data_selector_required": True,
                    "paginator": _paginator(config),
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if config.paginated and resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"page": resume.page}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state and state.get("page") is not None:
            resumable_source_manager.save_state(SafeBaseResumeConfig(page=int(state["page"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint if config.paginated else None,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        sort_mode=None,
    )
