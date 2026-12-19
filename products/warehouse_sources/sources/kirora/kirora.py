from collections.abc import Iterable
from typing import Any, Optional, cast

from products.warehouse_sources.sources.kirora.settings import KIRORA_ENDPOINTS, SCOPE_PROBE_PATHS, KiroraEndpointConfig
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    Endpoint,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    format_datetime,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

KIRORA_HOST = "https://api.kirora.io"
REQUEST_TIMEOUT_SECONDS = 60.0
PROBE_TIMEOUT_SECONDS = 10.0


@frozen
class KiroraResumeConfig:
    # The paginator snapshot, `{"cursor": ...}`. The manager keeps one slot per table.
    paginator_state: dict[str, Any]


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": KIRORA_HOST,
        "auth": {"type": "bearer", "token": api_key},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def build_paginator(config: KiroraEndpointConfig) -> BasePaginator:
    if config.pagination == "cursor":
        # Send `meta.pagination.nextCursor` back as `cursor` until it is null.
        return JSONResponseCursorPaginator(cursor_path="meta.pagination.nextCursor", cursor_param="cursor")
    return SinglePagePaginator()


def build_params(
    config: KiroraEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> dict[str, Any]:
    params: dict[str, Any] = dict(config.params)
    if config.pagination == "cursor":
        params["limit"] = config.page_size
    if (
        should_use_incremental_field
        and config.incremental_start_param is not None
        and db_incremental_field_last_value is not None
    ):
        # The pipeline has already moved the cursor back by the table's lookback.
        params[config.incremental_start_param] = format_datetime(db_incremental_field_last_value, "iso_z_millis")
    return params


def _endpoint_extra(config: KiroraEndpointConfig) -> Endpoint:
    return {
        # Every Kirora list puts its rows in `data`. A body without it means the shape changed,
        # and an empty table would hide that.
        "data_selector": "data",
        "data_selector_required": True,
        "paginator": build_paginator(config),
    }


def get_resource(
    endpoint: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> EndpointResource:
    config = KIRORA_ENDPOINTS[endpoint]
    use_incremental = should_use_incremental_field and bool(config.incremental_fields)

    return {
        "name": config.name,
        "table_name": config.name,
        "primary_key": config.primary_keys,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"} if use_incremental else "replace",
        "endpoint": {
            "path": config.path,
            "params": build_params(config, use_incremental, db_incremental_field_last_value),
            **_endpoint_extra(config),
        },
        "table_format": "delta",
    }


def _source_response(config: KiroraEndpointConfig, items: Any) -> SourceResponse:
    partitioned = config.partition_key is not None
    # Every list returns its rows newest first, which `sort_mode` cannot use, so it stays unset.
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
    api_key: str,
    config: KiroraEndpointConfig,
    team_id: int,
    job_id: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    assert config.fanout is not None
    parent_config = KIRORA_ENDPOINTS[config.fanout.parent_name]
    use_incremental = should_use_incremental_field and bool(config.incremental_fields)
    child_params = build_params(config, use_incremental, db_incremental_field_last_value)

    # The fan-out keeps no resume state, so a retried run reads every form again from the start.
    dependent_resource = cast(
        Iterable[Any],
        build_dependent_resource(
            endpoint_configs=KIRORA_ENDPOINTS,
            child_endpoint=config.name,
            fanout=config.fanout,
            client_config=_client_config(api_key),
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=db_incremental_field_last_value,
            should_use_incremental_field=use_incremental,
            # `child_params` already holds the lower bound, so the framework binds no cursor.
            incremental_config_factory=lambda _field: None,
            child_params_extra=child_params,
            parent_endpoint_extra=_endpoint_extra(parent_config),
            child_endpoint_extra=_endpoint_extra(config),
        ),
    )
    return _source_response(config, lambda: dependent_resource)


def kirora_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[KiroraResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = KIRORA_ENDPOINTS[endpoint]
    if config.fanout is not None:
        return _fanout_source(
            api_key, config, team_id, job_id, should_use_incremental_field, db_incremental_field_last_value
        )

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resources": [get_resource(endpoint, should_use_incremental_field, db_incremental_field_last_value)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.paginator_state:
            initial_paginator_state = resume.paginator_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state:
            resumable_source_manager.save_state(KiroraResumeConfig(paginator_state=state))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value if should_use_incremental_field else None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    return _source_response(config, lambda: resource)


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    # `/v1/me` accepts any valid key, whatever its scopes.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{KIRORA_HOST}/v1/me",
        headers=_auth_headers(api_key),
    )

    if status == 200:
        return True, None
    if status == 401:
        return (
            False,
            "Kirora didn't accept this API key. It may be revoked or expired. Create a new key in Kirora.",
        )
    if status is None:
        return False, "Couldn't reach the Kirora API. Try again in a few minutes."
    return False, f"The Kirora API returned an unexpected status code ({status}). Try again in a few minutes."


def missing_scopes(api_key: str, scopes: Iterable[str]) -> set[str]:
    """Return the scopes that the key lacks: a 403 on the scope's probe path.

    Only a 403 counts. A throttle, a server error or a network error is not a missing scope.
    """
    session = make_tracked_session(redact_values=(api_key,))
    missing: set[str] = set()
    for scope in scopes:
        try:
            response = session.get(
                f"{KIRORA_HOST}{SCOPE_PROBE_PATHS[scope]}",
                params={"limit": 1},
                headers=_auth_headers(api_key),
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except Exception:
            continue
        if response.status_code == 403:
            missing.add(scope)
    return missing


def endpoint_permissions(api_key: str, endpoints: list[str]) -> dict[str, str | None]:
    needed = {scope for name in endpoints if name in KIRORA_ENDPOINTS for scope in KIRORA_ENDPOINTS[name].scopes}
    missing = missing_scopes(api_key, sorted(needed))
    permissions: dict[str, str | None] = {}
    for name in endpoints:
        config = KIRORA_ENDPOINTS.get(name)
        lacking = [f"`{scope}`" for scope in config.scopes if scope in missing] if config else []
        if not lacking:
            permissions[name] = None
        elif len(lacking) == 1:
            permissions[name] = f"Your API key needs the {lacking[0]} scope."
        else:
            permissions[name] = f"Your API key needs the {' and '.join(lacking)} scopes."
    return permissions
