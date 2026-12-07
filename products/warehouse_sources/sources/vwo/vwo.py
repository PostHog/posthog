from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import structlog
from jsonpath_ng import DatumInContext, JSONPath
from requests import HTTPError, RequestException

from products.warehouse_sources.sources.sdk import (
    APIKeyAuth,
    ClientConfig,
    Endpoint,
    OffsetPaginator,
    Resource,
    RESTAPIConfig,
    RESTClient,
    RESTClientRetryableError,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    create_response_hooks,
    frozen,
    rest_api_resource,
    schema_for_resource,
)
from products.warehouse_sources.sources.vwo.settings import API_ORIGIN, ENDPOINTS, FEATURE_FLAG_RULES, VWOEndpoint

logger = structlog.get_logger(__name__)

# A flag that is not set up in an environment, or that was deleted after the flag listing, has no rules there.
RULE_REQUEST_HOOKS = create_response_hooks(
    [{"status_code": 400, "action": "ignore"}, {"status_code": 404, "action": "ignore"}]
)


@frozen
class VWOResumeConfig:
    paginator_state: dict[str, Any]


def vwo_error_detail(body: Any) -> str:
    # VWO can report a failure as a 200 with an `_errors` list, so its message must reach the error classifier.
    errors = body.get("_errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return ""
    messages = [
        f"{error['code']}: {error['message']}" if error.get("code") is not None else str(error["message"])
        for error in errors
        if isinstance(error, dict) and error.get("message")
    ]
    return f" ({'; '.join(messages)[:200]})" if messages else ""


class VWOCollectionSelector(JSONPath):
    # The campaign example is malformed. Accept flat and partialCollection envelopes without selecting nested goals.
    def __init__(self, skip_missing_envelope: bool = False) -> None:
        # Per-campaign child responses can come back with neither `_data` nor `_errors`. One such campaign
        # must not fail the whole fan-out, so it reads as an empty page. Responses with `_errors` still fail.
        self.skip_missing_envelope = skip_missing_envelope

    def find(self, data: Any) -> list[DatumInContext]:
        if not isinstance(data, dict) or "_data" not in data:
            if self.skip_missing_envelope and not (isinstance(data, dict) and "_errors" in data):
                logger.warning(
                    "vwo_child_response_without_data_envelope",
                    body_type=type(data).__name__,
                    keys=sorted(data)[:10] if isinstance(data, dict) else None,
                )
                return [DatumInContext([])]
            raise ValueError(
                f"VWO returned no data envelope{vwo_error_detail(data)}. Check the token permissions and API response."
            )
        rows = data["_data"]
        if isinstance(rows, dict) and "partialCollection" in rows:
            rows = rows["partialCollection"]
        if rows is None or rows == {}:
            rows = []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("VWO returned an unsupported collection. Check the API response.")
        return [DatumInContext(rows)]


def client_config(api_token: str, api_version: str) -> ClientConfig:
    return {
        "base_url": f"{API_ORIGIN}/{api_version}/",
        "auth": {"type": "api_key", "api_key": api_token, "name": "token", "location": "header"},
        "headers": {"Accept": "application/json"},
        "request_timeout": (10, 30),
        "retry_budget_seconds": 180,
        "retry_after_max_seconds": 60,
        "allow_redirects": False,
        "allowed_hosts": [],
    }


def rest_client(api_token: str, api_version: str) -> RESTClient:
    config = client_config(api_token, api_version)
    return RESTClient(
        base_url=config["base_url"],
        auth=APIKeyAuth(api_key=api_token, name="token", location="header"),
        headers=config["headers"],
        request_timeout=config["request_timeout"],
        retry_budget_seconds=config["retry_budget_seconds"],
        retry_after_max_seconds=config["retry_after_max_seconds"],
        allow_redirects=False,
        allowed_hosts=[],
    )


def endpoint_config(endpoint: VWOEndpoint) -> Endpoint:
    return {
        "data_selector": "_data"
        if endpoint.singleton
        else VWOCollectionSelector(skip_missing_envelope=endpoint.fanout is not None),
        "data_selector_required": True,
        "paginator": {"type": "offset", "limit": endpoint.page_size, "total_path": "_data.totalCount"}
        if endpoint.paginated
        else "single_page",
    }


def normalize_row(endpoint: VWOEndpoint, row: dict[str, Any]) -> dict[str, Any]:
    if endpoint.partition_field:
        value = row.get(endpoint.partition_field)
        row["created_at"] = datetime.fromtimestamp(float(value), tz=UTC) if value is not None else None
    if endpoint.name == "projects" and isinstance(row.get("environments"), list):
        # Each environment carries its SDK key, which is a credential, not data.
        row["environments"] = [
            {key: value for key, value in environment.items() if key != "token"}
            if isinstance(environment, dict)
            else environment
            for environment in row["environments"]
        ]
    if endpoint.name == "variations":
        # Some variation responses omit sectionId. Zero keeps the composite key non-null.
        row["sectionId"] = row.get("sectionId") or 0
    return row


def validate_credentials(api_token: str, account_id: str, api_version: str) -> tuple[bool, str | None]:
    client = rest_client(api_token, api_version)
    try:
        page = next(
            client.paginate(path=f"accounts/{account_id}", data_selector="_data", paginator=SinglePagePaginator())
        )
        if not page or not isinstance(page[0], dict) or "id" not in page[0]:
            return False, "VWO returned no workspace. Check the workspace ID and token permissions."
        return True, None
    except HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status == 401:
            return False, "VWO rejected the API token. Generate a new token and reconnect."
        if status == 403:
            return False, "The VWO token cannot read this workspace. Check the token permissions and workspace ID."
        if status == 404:
            return False, "VWO could not find this workspace. Check the workspace ID."
        return False, "VWO rejected the connection request. Check the workspace ID and token permissions."
    except (RequestException, RESTClientRetryableError, ValueError):
        return False, "Could not connect to VWO. Try again."


def collection_pages(
    client: RESTClient, endpoint: VWOEndpoint, path: str, child: bool = False
) -> Iterator[list[dict[str, Any]]]:
    return client.paginate(
        path=path,
        paginator=OffsetPaginator(limit=endpoint.page_size, total_path="_data.totalCount")
        if endpoint.paginated
        else SinglePagePaginator(),
        data_selector=VWOCollectionSelector(skip_missing_envelope=child),
        data_selector_required=True,
        hooks=RULE_REQUEST_HOOKS if child else None,
    )


def feature_flag_rule_pages(
    client: RESTClient, account_id: str, resumable_source_manager: ResumableSourceManager[VWOResumeConfig]
) -> Iterator[list[dict[str, Any]]]:
    projects, flags, rules = ENDPOINTS["projects"], ENDPOINTS["feature_flags"], ENDPOINTS[FEATURE_FLAG_RULES]
    environment_ids: dict[Any, None] = {}
    for page in collection_pages(client, projects, projects.path.format(account_id=account_id)):
        for project in page:
            environments = project.get("environments")
            for environment in environments if isinstance(environments, list) else []:
                if isinstance(environment, dict) and environment.get("id") is not None:
                    environment_ids[environment["id"]] = None
    if not environment_ids:
        logger.warning("vwo_feature_flag_rules_without_environments")
        return

    feature_ids: list[Any] = []
    for page in collection_pages(client, flags, flags.path.format(account_id=account_id)):
        feature_ids.extend(row["id"] for row in page if row.get("id") is not None)
        resumable_source_manager.safe_point()

    for environment_id in environment_ids:
        for feature_id in feature_ids:
            path = rules.path.format(account_id=account_id, environment_id=environment_id, feature_id=feature_id)
            for page in collection_pages(client, rules, path, child=True):
                if page:
                    yield [{**row, "environment_id": environment_id, "feature_id": feature_id} for row in page]
                resumable_source_manager.safe_point()


def vwo_source(
    api_token: str,
    account_id: str,
    endpoint: str,
    api_version: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[VWOResumeConfig],
) -> SourceResponse:
    metadata = schema_for_resource(ENDPOINTS, endpoint)
    if endpoint == FEATURE_FLAG_RULES:
        # Two levels of fan-out (environments, then flags) that the shared helper does not cover.
        # The table is small, so an interrupted run reads it again instead of resuming.
        return SourceResponse(
            name=endpoint,
            items=lambda: feature_flag_rule_pages(
                rest_client(api_token, api_version), account_id, resumable_source_manager
            ),
            primary_keys=list(metadata.primary_keys),
            sort_mode=None,
        )

    client = client_config(api_token, api_version)
    initial_state: dict[str, Any] | None = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_state = resume.paginator_state

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state is not None:
            resumable_source_manager.save_state(VWOResumeConfig(paginator_state=state))

    if metadata.fanout:
        resource = build_dependent_resource(
            endpoint_configs=ENDPOINTS,
            child_endpoint=endpoint,
            fanout=metadata.fanout,
            client_config=client,
            path_format_values={"account_id": account_id},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            parent_endpoint_extra=endpoint_config(ENDPOINTS[metadata.fanout.parent_name]),
            child_endpoint_extra=endpoint_config(metadata),
            page_size_param=None,
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_state,
        )
        assert isinstance(resource, Resource)
    else:
        config: RESTAPIConfig = {
            "client": client,
            "resources": [
                {
                    "name": endpoint,
                    "table_name": endpoint,
                    "write_disposition": "replace",
                    "table_format": "delta",
                    "endpoint": {**endpoint_config(metadata), "path": metadata.path.format(account_id=account_id)},
                }
            ],
        }
        resource = rest_api_resource(
            config, team_id, job_id, None, resume_hook=save_checkpoint, initial_paginator_state=initial_state
        )
    resource.add_map(lambda row: normalize_row(metadata, row))
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=list(metadata.primary_keys),
        partition_mode="datetime" if metadata.partition_field else None,
        partition_keys=["created_at"] if metadata.partition_field else None,
        partition_format="month" if metadata.partition_field else None,
        sort_mode=None,
    )
