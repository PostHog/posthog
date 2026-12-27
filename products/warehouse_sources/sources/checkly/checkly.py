from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from requests import HTTPError

from products.warehouse_sources.sources.checkly._config import ChecklySourceConfig
from products.warehouse_sources.sources.checkly.settings import (
    ALERT_HISTORY_SECONDS,
    AUTH_ERRORS,
    BASE_URL,
    ENDPOINTS,
    PAGE_SIZE,
    REPORT_HISTORY_DAYS,
    RESULT_FIELDS,
    RESULT_HISTORY_SECONDS,
    SUPPORTED_API_VERSIONS,
    USAGE_GROUP_BY,
    USAGE_INCLUDE,
    USAGE_PAGE_SIZE,
    USAGE_RUN_FIELDS,
)
from products.warehouse_sources.sources.sdk import (
    BearerTokenAuth,
    EndpointResource,
    JSONResponseCursorPaginator,
    JSONResponseCursorPaginatorConfig,
    PageNumberPaginator,
    PaginatorConfig,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceInputs,
    SourceResponse,
    coerce_date,
    format_datetime,
    frozen,
    parse_datetime_value,
    rename_parent_fields,
    resolve_incremental_start,
    rest_api_resources,
)


@frozen
class ChecklyResumeConfig:
    paginator_state: dict[str, Any]
    from_timestamp: int | None = None
    to_timestamp: int | None = None
    window_start: int | None = None


_PROBE_TABLES = {
    "check_results": "checks",
    "status_page_incidents": "status_pages",
    "status_page_incident_updates": "status_pages",
}
_CURSOR_PAGINATOR: JSONResponseCursorPaginatorConfig = {
    "type": "cursor",
    "cursor_path": "nextId",
    "cursor_param": "nextId",
}


def endpoint_path(name: str, api_version: str) -> str:
    if api_version not in SUPPORTED_API_VERSIONS:
        raise ValueError("This Checkly API version is not supported. Reconnect the source.")
    if name not in ENDPOINTS:
        raise ValueError(f"Unknown Checkly table: {name}")
    return ENDPOINTS[name].path.replace("{api_version}", api_version)


def validate_credentials(
    config: ChecklySourceConfig, schema_name: str | None, api_version: str
) -> tuple[bool, str | None]:
    if schema_name is not None and schema_name not in ENDPOINTS:
        return False, f"Unknown Checkly table: {schema_name}"
    name = schema_name or "checks"
    name = _PROBE_TABLES.get(name, name)
    client = _client(config)
    try:
        next(
            client.paginate(
                path=endpoint_path(name, api_version),
                params={"limit": 1} if ENDPOINTS[name].paginated else {},
                data_selector="$",
            )
        )
    except HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status == 403 and schema_name is None:
            return True, None
        if status is not None and status in AUTH_ERRORS:
            return False, AUTH_ERRORS[status]
        raise
    finally:
        client.session.close()
    return True, None


def _client(config: ChecklySourceConfig) -> RESTClient:
    return RESTClient(
        base_url=BASE_URL,
        headers={"X-Checkly-Account": config.account_id},
        auth=BearerTokenAuth(config.api_key),
        paginator=SinglePagePaginator(),
        allowed_hosts=[],
        allow_redirects=False,
        request_timeout=(10.0, 60.0),
    )


_SAFE_FIELDS_BY_RESOURCE = {
    "checks": frozenset({"id", "name", "checkType", "groupId", "created_at"}),
    "check_groups": frozenset({"id", "name"}),
    "alert_channels": frozenset({"id", "type", "created_at"}),
    # Private locations carry raw agent keys and proxy URLs with credentials.
    "private_locations": frozenset(
        {"id", "name", "slugName", "icon", "created_at", "updated_at", "lastSeen", "agentCount", "minAgentVersion"}
    ),
    # The raw error message can echo request URLs, headers, or script output.
    "error_groups": frozenset(
        {"id", "checkId", "errorHash", "cleanedErrorMessage", "firstSeen", "lastSeen", "archivedUntilNextEvent"}
    ),
    # The alert error can echo request URLs, headers, or script output.
    "check_alerts": frozenset(
        {"id", "name", "checkId", "alertType", "checkType", "runLocation", "responseTime", "statusCode"}
        | {"created_at", "startedAt"}
    ),
    # The alert config holds channel secrets such as webhook URLs, and the result can echo the response body.
    "alert_notifications": frozenset(
        {"id", "type", "status", "timestamp", "checkType", "checkId", "checkAlertId", "alertChannelId"}
        | {"checkResultId"}
    ),
    # The repository URL can carry a token from the local git remote.
    "test_sessions": frozenset(
        {"id", "accountId", "projectId", "name", "provider", "status", "region", "privateLocationId", "environment"}
        | {"errorGroupIds", "running", "passed", "failed", "cancelled", "invoker"}
        | {"commitId", "commitOwner", "commitMessage", "branchName"}
        | {"startedAt", "stoppedAt", "created_at", "updated_at"}
    ),
}
_TIMESTAMP_FIELDS = {
    "check_alerts": ("created_at", "startedAt"),
    "alert_notifications": ("timestamp",),
    "test_sessions": ("startedAt", "stoppedAt", "created_at", "updated_at"),
}


def _project_safe_fields(name: str, row: dict[str, Any]) -> dict[str, Any]:
    allowed = _SAFE_FIELDS_BY_RESOURCE[name]
    return {key: value for key, value in row.items() if key in allowed}


def list_resource(name: str, api_version: str, params: dict[str, Any] | None = None) -> EndpointResource:
    endpoint = ENDPOINTS[name]
    paginator: PaginatorConfig
    if endpoint.cursor_paginated:
        data_selector, paginator = "entries", _CURSOR_PAGINATOR
    elif endpoint.paginated:
        data_selector, paginator = "$", PageNumberPaginator(base_page=1)
    else:
        data_selector, paginator = "$", SinglePagePaginator()
    resource: EndpointResource = {
        "name": name,
        "endpoint": {
            "path": endpoint_path(name, api_version),
            "params": {**({"limit": PAGE_SIZE} if endpoint.paginated else {}), **(params or {})},
            "data_selector": "$[?(@.checkId)]" if name == "check_statuses" else data_selector,
            "paginator": paginator,
        },
    }
    if name in _TIMESTAMP_FIELDS:
        resource["data_map"] = lambda row: _shape_event(name, row)
    elif name in _SAFE_FIELDS_BY_RESOURCE:
        resource["data_map"] = lambda row: _project_safe_fields(name, row)
    return resource


def _shape_event(name: str, row: dict[str, Any]) -> dict[str, Any]:
    shaped = _project_safe_fields(name, row)
    for field in _TIMESTAMP_FIELDS[name]:
        if field in shaped:
            shaped[field] = parse_datetime_value(shaped[field])
    return shaped


def _iter_windowed_events(
    config: ChecklySourceConfig,
    manager: ResumableSourceManager[ChecklyResumeConfig],
    inputs: SourceInputs,
    name: str,
) -> Iterator[list[dict[str, Any]]]:
    window_seconds = ENDPOINTS[name].window_seconds
    assert window_seconds is not None
    saved = manager.load_state() if manager.can_resume() else None
    if saved is not None and saved.window_start is not None and saved.to_timestamp is not None:
        until, window_start = saved.to_timestamp, saved.window_start
        start = saved.from_timestamp
        page_state: dict[str, Any] | None = saved.paginator_state or None
    else:
        now = datetime.now(UTC)
        until = int(now.timestamp())
        start = int(
            resolve_incremental_start(
                inputs.should_use_incremental_field,
                inputs.db_incremental_field_last_value,
                default=timedelta(seconds=ALERT_HISTORY_SECONDS),
                floor=now - timedelta(seconds=ALERT_HISTORY_SECONDS),
                now=now,
            ).timestamp()
        )
        window_start, page_state = start, None

    client = _client(config)
    try:
        while window_start < until:
            window_end = min(window_start + window_seconds, until)

            def stage(
                state: dict[str, Any] | None,
                has_next_page: bool,
                window_start: int = window_start,
                window_end: int = window_end,
            ) -> None:
                if has_next_page and state is not None:
                    next_window, next_state = window_start, state
                elif window_end < until:
                    next_window, next_state = window_end, {}
                else:
                    return
                manager.save_state(
                    ChecklyResumeConfig(
                        paginator_state=next_state, from_timestamp=start, to_timestamp=until, window_start=next_window
                    )
                )

            manager.safe_point()
            for page in client.paginate(
                ENDPOINTS[name].path,
                params={"limit": PAGE_SIZE, "from": window_start, "to": window_end},
                paginator=PageNumberPaginator(base_page=1),
                data_selector="$",
                page_state_hook=stage,
                initial_paginator_state=page_state,
            ):
                rows = [_shape_event(name, row) for row in page]
                if rows:
                    yield rows
                else:
                    manager.safe_point()
            page_state = None
            window_start = window_end
    finally:
        client.session.close()


def _iter_check_reports(config: ChecklySourceConfig, inputs: SourceInputs) -> Iterator[list[dict[str, Any]]]:
    now = datetime.now(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = resolve_incremental_start(
        inputs.should_use_incremental_field,
        inputs.db_incremental_field_last_value,
        default=today - timedelta(days=REPORT_HISTORY_DAYS),
        floor=today - timedelta(days=REPORT_HISTORY_DAYS),
        now=now,
    )
    # Start on a UTC day boundary so the first bucket covers a whole day and replaces the partial one read last time.
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    if start >= now:
        return
    client = _client(config)
    try:
        for page in client.paginate(
            ENDPOINTS["check_reports"].path,
            params={"from": int(start.timestamp()), "to": int(now.timestamp()), "granularity": "day"},
            paginator=SinglePagePaginator(),
            data_selector="$",
        ):
            rows = [
                {
                    "checkId": report.get("checkId"),
                    "name": report.get("name"),
                    "checkType": report.get("checkType"),
                    "deactivated": report.get("deactivated"),
                    "tags": report.get("tags"),
                    "bucketStart": parse_datetime_value(bucket.get("from")),
                    "bucketEnd": parse_datetime_value(bucket.get("to")),
                    "successRatio": bucket.get("successRatio"),
                    "avg": bucket.get("avg"),
                    "p95": bucket.get("p95"),
                    "p99": bucket.get("p99"),
                }
                for report in page
                for bucket in report.get("aggregates") or []
            ]
            if rows:
                yield rows
    finally:
        client.session.close()


def _incremental_start_timestamp(inputs: SourceInputs) -> int | None:
    if not inputs.should_use_incremental_field or inputs.db_incremental_field_last_value is None:
        return None
    start = resolve_incremental_start(True, inputs.db_incremental_field_last_value, default=timedelta(0))
    return int(start.timestamp())


def _shape_usage_row(row: dict[str, Any], unit: str | None) -> dict[str, Any]:
    dimensions = row.get("dimensions") or {}
    runs = row.get("runs") or {}
    return {
        "periodStart": coerce_date(row.get("periodStart")),
        "periodEnd": coerce_date(row.get("periodEnd")),
        "accountId": dimensions.get("accountId"),
        "usageTermsId": dimensions.get("usageTermsId"),
        "pricingRuleKey": dimensions.get("pricingRuleKey"),
        "checkType": dimensions.get("checkType"),
        "unit": unit,
        "unitsUsed": row.get("unitsUsed"),
        "monitorDays": row.get("monitorDays"),
        **{field: runs.get(field) for field in USAGE_RUN_FIELDS},
    }


def _iter_usage_series(
    config: ChecklySourceConfig,
    manager: ResumableSourceManager[ChecklyResumeConfig],
    inputs: SourceInputs,
) -> Iterator[list[dict[str, Any]]]:
    saved = manager.load_state() if manager.can_resume() else None
    if saved is not None and saved.to_timestamp is not None:
        start, until = saved.from_timestamp, saved.to_timestamp
        page_state: dict[str, Any] | None = saved.paginator_state or None
    else:
        # Without a start date Checkly reads from the start of the current usage terms.
        start, until = _incremental_start_timestamp(inputs), int(datetime.now(UTC).timestamp())
        page_state = None

    def stage(state: dict[str, Any] | None, has_next_page: bool) -> None:
        if has_next_page and state is not None:
            manager.save_state(ChecklyResumeConfig(paginator_state=state, from_timestamp=start, to_timestamp=until))

    client = _client(config)
    try:
        for page in client.paginate(
            ENDPOINTS["usage_series"].path,
            params={
                "from": format_datetime(start, "date") if start is not None else None,
                "to": format_datetime(until, "date"),
                "interval": "day",
                "groupBy": list(USAGE_GROUP_BY),
                "include": list(USAGE_INCLUDE),
                "limit": USAGE_PAGE_SIZE,
            },
            paginator=JSONResponseCursorPaginator(cursor_path="nextId", cursor_param="nextId"),
            data_selector="$",
            page_state_hook=stage,
            initial_paginator_state=page_state,
        ):
            # Each amount is in the response's unit, so every row carries it.
            rows = [_shape_usage_row(row, body.get("unit")) for body in page for row in body.get("data") or []]
            if rows:
                yield rows
            else:
                manager.safe_point()
    finally:
        client.session.close()


def _status_page_resources(name: str, api_version: str) -> list[str | EndpointResource]:
    resources: list[str | EndpointResource] = [
        list_resource("status_pages", api_version),
        {
            "name": "status_page_incidents",
            "endpoint": {
                "path": endpoint_path("status_page_incidents", api_version),
                "params": {
                    "statusPageId": {"type": "resolve", "resource": "status_pages", "field": "id"},
                    "limit": PAGE_SIZE,
                },
                "data_selector": "entries",
                "paginator": _CURSOR_PAGINATOR,
            },
        },
    ]
    if name == "status_page_incident_updates":
        resources.append(
            {
                "name": name,
                "include_from_parent": ["id"],
                "data_map": rename_parent_fields("status_page_incidents", {"id": "incidentId"}),
                "endpoint": {
                    "path": endpoint_path(name, api_version),
                    "params": {
                        "statusPageId": {
                            "type": "resolve",
                            "resource": "status_page_incidents",
                            "field": "statusPageId",
                        },
                        "incidentId": {"type": "resolve", "resource": "status_page_incidents", "field": "id"},
                    },
                    "data_selector": "$",
                    "paginator": SinglePagePaginator(),
                },
            }
        )
    return resources


def checkly_source(
    config: ChecklySourceConfig,
    manager: ResumableSourceManager[ChecklyResumeConfig],
    inputs: SourceInputs,
    api_version: str,
) -> SourceResponse:
    name = inputs.schema_name
    path = endpoint_path(name, api_version)
    endpoint = ENDPOINTS[name]
    if endpoint.window_seconds is not None:
        return SourceResponse(
            name=name,
            items=lambda: _iter_windowed_events(config, manager, inputs, name),
            primary_keys=list(endpoint.primary_keys),
            partition_keys=["created_at"] if name == "check_alerts" else None,
            partition_mode="datetime" if name == "check_alerts" else None,
            partition_format="day" if name == "check_alerts" else None,
            on_complete=manager.clear_state,
        )
    if name == "usage_series":
        return SourceResponse(
            name=name,
            items=lambda: _iter_usage_series(config, manager, inputs),
            primary_keys=list(endpoint.primary_keys),
            partition_keys=["periodStart"],
            partition_mode="datetime",
            partition_format="month",
            on_complete=manager.clear_state,
        )
    if name == "check_reports":
        return SourceResponse(
            name=name,
            items=lambda: _iter_check_reports(config, inputs),
            primary_keys=list(endpoint.primary_keys),
            partition_keys=["bucketStart"],
            partition_mode="datetime",
            partition_format="month",
        )
    saved = manager.load_state() if manager.can_resume() else None
    from_timestamp: int | None = None
    to_timestamp: int | None = None
    if name == "check_results":
        to_timestamp = int(datetime.now(UTC).timestamp())
        from_timestamp = to_timestamp - RESULT_HISTORY_SECONDS
        if inputs.should_use_incremental_field and inputs.db_incremental_field_last_value is not None:
            watermark = parse_datetime_value(inputs.db_incremental_field_last_value)
            if watermark is None:
                raise ValueError("The Checkly result timestamp is invalid. Reset this table and try again.")
            from_timestamp = max(from_timestamp, int(watermark.timestamp()))
        if saved is not None:
            from_timestamp = saved.from_timestamp
            to_timestamp = saved.to_timestamp
        resources: list[str | EndpointResource] = [
            list_resource("checks", api_version),
            {
                "name": name,
                "include_from_parent": ["id"],
                "data_map": rename_parent_fields("checks", {"id": "checkId"}),
                "columns": {"created_at": {"data_type": "timestamp"}},
                "endpoint": {
                    "path": path,
                    "params": {
                        "checkId": {"type": "resolve", "resource": "checks", "field": "id"},
                        "limit": PAGE_SIZE,
                        "resultType": "ALL",
                        "fields": RESULT_FIELDS,
                        "from": from_timestamp,
                        "to": to_timestamp,
                    },
                    "data_selector": "entries",
                    "data_selector_required": True,
                    "data_selector_empty_ok": True,
                    "paginator": {"type": "cursor", "cursor_path": "nextId", "cursor_param": "nextId"},
                },
            },
        ]
    elif name == "test_sessions":
        from_timestamp = _incremental_start_timestamp(inputs)
        to_timestamp = int(datetime.now(UTC).timestamp())
        if saved is not None:
            from_timestamp = saved.from_timestamp
            to_timestamp = saved.to_timestamp
        time_params = {"from": from_timestamp, "to": to_timestamp}
        resources = [list_resource(name, api_version, {k: v for k, v in time_params.items() if v is not None})]
    elif name in ("status_page_incidents", "status_page_incident_updates"):
        resources = _status_page_resources(name, api_version)
    else:
        resources = [list_resource(name, api_version)]

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state is not None:
            manager.save_state(
                ChecklyResumeConfig(paginator_state=state, from_timestamp=from_timestamp, to_timestamp=to_timestamp)
            )

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": BASE_URL,
            "auth": {"type": "bearer", "token": config.api_key},
            "headers": {"X-Checkly-Account": config.account_id},
            "allowed_hosts": [],
            "allow_redirects": False,
            "request_timeout": (10.0, 60.0),
        },
        "resources": resources,
    }
    resource = rest_api_resources(
        rest_config,
        team_id=inputs.team_id,
        job_id=inputs.job_id,
        db_incremental_field_last_value=None,
        resume_hook=save_checkpoint,
        initial_paginator_state=saved.paginator_state if saved else None,
    )[-1]

    def items() -> Iterator[list[dict[str, Any]]]:
        if name == "check_results" and from_timestamp is not None and to_timestamp is not None:
            if from_timestamp >= to_timestamp:
                return
        yield from resource

    return SourceResponse(
        name=name,
        items=items,
        primary_keys=list(ENDPOINTS[name].primary_keys),
        column_hints=resource.column_hints,
        partition_keys=["created_at"] if name in ("check_results", "test_sessions") else None,
        partition_mode="datetime" if name in ("check_results", "test_sessions") else None,
        partition_format="day" if name == "check_results" else "month" if name == "test_sessions" else None,
        # Checkly does not document the order of test sessions.
        sort_mode=None if name == "test_sessions" else "desc",
        on_complete=manager.clear_state,
    )
