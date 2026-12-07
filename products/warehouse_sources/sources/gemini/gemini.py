from collections.abc import Iterable
from typing import Any, Optional, cast

from products.warehouse_sources.sources.gemini.settings import GEMINI_ENDPOINTS, GeminiEndpointConfig
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    Endpoint,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_dependent_resource,
    frozen,
    lift_nested,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

GEMINI_HOST = "https://generativelanguage.googleapis.com"
API_KEY_HEADER = "x-goog-api-key"
REQUEST_TIMEOUT_SECONDS = 60.0

# Inline batch requests and responses hold whole prompts and generations, up to 20 MB a batch.
# The file-based form keeps only the file name.
_INLINE_BATCH_PAYLOADS = {"inputConfig": "requests", "output": "inlinedResponses"}


@frozen
class GeminiResumeConfig:
    # The paginator snapshot, `{"cursor": <pageToken>}`. The manager keeps one slot per table.
    paginator_state: dict[str, Any]


def base_url(api_version: str) -> str:
    return f"{GEMINI_HOST}/{api_version}/"


def _client_config(api_key: str, api_version: str) -> ClientConfig:
    return {
        "base_url": base_url(api_version),
        "auth": {"type": "api_key", "name": API_KEY_HEADER, "api_key": api_key, "location": "header"},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def _endpoint_extra(config: GeminiEndpointConfig) -> Endpoint:
    return {
        # Google leaves out an empty list, so `{}` is a valid answer with no rows.
        "data_selector": config.data_selector,
        "paginator": JSONResponseCursorPaginator(cursor_path="nextPageToken", cursor_param="pageToken"),
    }


def batch_row(operation: dict[str, Any]) -> dict[str, Any]:
    """Turn a batches.list operation into one batch row.

    The batch fields are in `metadata`, with its `@type` URL. `response` repeats the batch's
    `output`, so it is dropped.
    """
    row = {key: value for key, value in operation.items() if key != "response"}
    batch_type: Optional[str] = None
    metadata = row.get("metadata")
    if isinstance(metadata, dict):
        metadata = dict(metadata)
        type_url = metadata.pop("@type", None)
        if isinstance(type_url, str):
            # `type.googleapis.com/google.ai.generativelanguage.v1main.GenerateContentBatch`
            batch_type = type_url.rsplit(".", 1)[-1]
        row = lift_nested({**row, "metadata": metadata}, "metadata")
    row["batch_type"] = batch_type
    for key, inline_key in _INLINE_BATCH_PAYLOADS.items():
        nested = row.get(key)
        if isinstance(nested, dict) and inline_key in nested:
            row[key] = {name: value for name, value in nested.items() if name != inline_key}
    return row


def _source_response(config: GeminiEndpointConfig, items: Any) -> SourceResponse:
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


def _fanout_source(
    api_key: str, config: GeminiEndpointConfig, api_version: str, team_id: int, job_id: str
) -> SourceResponse:
    assert config.fanout is not None
    parent_config = GEMINI_ENDPOINTS[config.fanout.parent_name]
    # The fan-out keeps no resume state, so a retried run reads every store again from the start.
    dependent_resource = cast(
        Iterable[Any],
        build_dependent_resource(
            endpoint_configs=GEMINI_ENDPOINTS,
            child_endpoint=config.name,
            fanout=config.fanout,
            client_config=_client_config(api_key, api_version),
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            page_size_param="pageSize",
            parent_endpoint_extra=_endpoint_extra(parent_config),
            child_endpoint_extra=_endpoint_extra(config),
        ),
    )
    return _source_response(config, lambda: dependent_resource)


def gemini_source(
    api_key: str,
    endpoint: str,
    api_version: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[GeminiResumeConfig],
) -> SourceResponse:
    config = GEMINI_ENDPOINTS[endpoint]
    api_version = config.api_version_override or api_version
    if config.fanout is not None:
        return _fanout_source(api_key, config, api_version, team_id, job_id)

    resource_config: EndpointResource = {
        "name": config.name,
        "table_name": config.name,
        "primary_key": config.primary_keys,
        "write_disposition": "replace",
        "endpoint": {
            "path": config.path,
            "params": {**config.params, "pageSize": config.page_size},
            **_endpoint_extra(config),
        },
        "table_format": "delta",
    }
    if config.name == "batches":
        resource_config["data_map"] = batch_row

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key, api_version),
        "resources": [resource_config],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.paginator_state:
            initial_paginator_state = resume.paginator_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state:
            resumable_source_manager.save_state(GeminiResumeConfig(paginator_state=state))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    return _source_response(config, lambda: resource)


def validate_credentials(api_key: str, api_version: str) -> tuple[bool, str | None]:
    # Listing one model is free and needs no data in the project.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{base_url(api_version)}models?pageSize=1",
        headers={API_KEY_HEADER: api_key, "Accept": "application/json"},
        # The key is in a custom header, which `requests` keeps on a cross-origin redirect.
        allow_redirects=False,
    )

    if status == 200:
        return True, None
    if status in (400, 401, 403):
        # Google answers 400 API_KEY_INVALID for an unknown key and 403 for a key that can't
        # call the Gemini API.
        return (
            False,
            "Google didn't accept this API key. Check that it is a Gemini API key from Google AI Studio "
            "and that the key's API restrictions allow the Generative Language API.",
        )
    if status is None:
        return False, "Couldn't reach the Gemini API. Try again in a few minutes."
    return False, f"The Gemini API returned an unexpected status code ({status}). Try again in a few minutes."
