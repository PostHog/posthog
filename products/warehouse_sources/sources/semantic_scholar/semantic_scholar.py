from typing import Any

from requests import Response
from requests.exceptions import HTTPError, RequestException
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.sdk import (
    APIKeyAuth,
    ClientConfig,
    EndpointResource,
    PaginatorConfig,
    RESTClient,
    RESTClientRetryableError,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceInputs,
    SourceResponse,
    frozen,
    make_tracked_session,
    rest_api_resources,
)
from products.warehouse_sources.sources.semantic_scholar._config import SemanticScholarSourceConfig
from products.warehouse_sources.sources.semantic_scholar.settings import (
    API_ROOT,
    AUTH_ERROR,
    CHILD_FIELDS,
    CHILD_PATHS,
    ENDPOINTS,
    LIMIT_ERROR,
    MAX_PAPERS,
    MAX_PATENT_RESULTS,
    PAPER_FIELDS,
    PATENT_FIELDS,
    PATENT_PAGE_SIZE,
    PRIMARY_KEYS,
    QUERY_ERROR,
    RELATED_PAPER_FIELDS,
)


@frozen
class SemanticScholarResumeConfig:
    paginator_state: dict[str, Any]


def check_bulk_limit(response: Response, *args: object, **kwargs: object) -> None:
    if response.status_code == 200 and response.url and "/paper/search/bulk" in response.url:
        if int(response.json().get("total", 0)) > MAX_PAPERS:
            raise ValueError(LIMIT_ERROR)


def validate_credentials(config: SemanticScholarSourceConfig, api_version: str) -> tuple[bool, str | None]:
    if not config.api_key.strip() or not config.api_key.isascii() or any(c.isspace() for c in config.api_key):
        return False, "Enter an API key without spaces or unsupported characters."
    if not config.query.strip():
        return False, "Enter a search query for the papers you want to sync."
    try:
        client = RESTClient(
            base_url=f"{API_ROOT}/{api_version}",
            auth=APIKeyAuth(api_key=config.api_key, name="x-api-key"),
            session=make_tracked_session(retry=Retry(total=0), redact_values=(config.api_key,)),
            max_retry_attempts=1,
            request_timeout=30,
            allow_redirects=False,
            allowed_hosts=[],
        )
        try:
            next(
                client.paginate(
                    path="paper/search/bulk",
                    params={"query": config.query, "fields": "paperId"},
                    paginator=SinglePagePaginator(),
                    data_selector="data",
                    data_selector_required=True,
                )
            )
        finally:
            client.session.close()
    except HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status in (401, 403):
            return False, AUTH_ERROR
        if status == 400:
            return False, QUERY_ERROR
        return False, "Semantic Scholar could not validate the connection. Try again later."
    except (RequestException, RESTClientRetryableError):
        return False, "Semantic Scholar is unavailable or has limited requests. Try again later."
    return True, None


def semantic_scholar_source(
    config: SemanticScholarSourceConfig,
    inputs: SourceInputs,
    manager: ResumableSourceManager[SemanticScholarResumeConfig],
    api_version: str,
) -> SourceResponse:
    if inputs.schema_name not in ENDPOINTS:
        raise ValueError(f"Unknown Semantic Scholar table: {inputs.schema_name}")
    session = make_tracked_session(retry=Retry(total=0), redact_values=(config.api_key,))
    session.hooks["response"].append(check_bulk_limit)
    client: ClientConfig = {
        "base_url": f"{API_ROOT}/{api_version}",
        "auth": {"type": "api_key", "name": "x-api-key", "api_key": config.api_key, "location": "header"},
        "session": session,
        "request_timeout": 60,
        "allowed_hosts": [],
        "allow_redirects": False,
    }
    papers: EndpointResource = {
        "name": "papers",
        "endpoint": {
            "path": "paper/search/bulk",
            "params": {
                "query": config.query,
                "fields": PAPER_FIELDS if inputs.schema_name == "papers" else "paperId",
                "sort": "paperId:asc",
            },
            "data_selector": "data",
            "data_selector_required": True,
            "paginator": {
                "type": "cursor",
                "cursor_path": "token",
                "cursor_param": "token",
                "raise_on_repeated_cursor": True,
            },
        },
    }
    patent_paginator: PaginatorConfig = {
        "type": "offset",
        "limit": PATENT_PAGE_SIZE,
        "maximum_offset": MAX_PATENT_RESULTS,
    }
    child_paginator: PaginatorConfig = {
        "type": "cursor",
        "cursor_path": "next",
        "cursor_param": "offset",
        "raise_on_repeated_cursor": True,
    }
    resources: list[str | EndpointResource]
    if inputs.schema_name == "patents":
        resources = [
            {
                "name": "patents",
                "endpoint": {
                    "path": "patent/search",
                    "params": {"query": config.query, "fields": PATENT_FIELDS},
                    "data_selector": "data",
                    "data_selector_required": True,
                    "paginator": patent_paginator,
                },
            }
        ]
    elif inputs.schema_name == "papers":
        resources = [papers]
    else:
        is_patent_child = inputs.schema_name == "patent_citations"
        child_params: dict[str, Any] = {
            "paper_id": {"type": "resolve", "resource": "papers", "field": "paperId"},
            "fields": CHILD_FIELDS[inputs.schema_name],
        }
        if not is_patent_child:
            child_params["limit"] = 1000
        resources = [
            papers,
            {
                "name": inputs.schema_name,
                "include_from_parent": ["paperId"],
                "endpoint": {
                    "path": CHILD_PATHS[inputs.schema_name],
                    "params": child_params,
                    "data_selector": "data",
                    "data_selector_required": True,
                    "paginator": patent_paginator if is_patent_child else child_paginator,
                },
            },
        ]
    resume = manager.load_state() if manager.can_resume() else None

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state is not None:
            manager.save_state(SemanticScholarResumeConfig(paginator_state=state))

    built = rest_api_resources(
        {"client": client, "resource_defaults": {"write_disposition": "replace"}, "resources": resources},
        inputs.team_id,
        inputs.job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=resume.paginator_state if resume else None,
    )
    resource = next(resource for resource in built if resource.name == inputs.schema_name)
    if inputs.schema_name in ("paper_authors", "patent_citations"):

        def normalize_parent(row: dict[str, Any]) -> dict[str, Any]:
            row["paper_id"] = row.pop("_papers_paperId")
            return row

        if inputs.schema_name == "paper_authors":
            resource.add_filter(lambda row: bool(row.get("authorId")))
        resource.add_map(normalize_parent)
    elif inputs.schema_name in RELATED_PAPER_FIELDS:
        related_field = RELATED_PAPER_FIELDS[inputs.schema_name]

        def normalize_edge(row: dict[str, Any]) -> dict[str, Any]:
            row["paper_id"] = row.pop("_papers_paperId")
            row["related_paper_id"] = row[related_field]["paperId"]
            return row

        resource.add_filter(lambda row: bool((row.get(related_field) or {}).get("paperId")))
        resource.add_map(normalize_edge)
    return SourceResponse(
        name=inputs.schema_name,
        items=lambda: resource,
        primary_keys=PRIMARY_KEYS[inputs.schema_name],
        sort_mode=None,
        on_complete=session.close,
    )
