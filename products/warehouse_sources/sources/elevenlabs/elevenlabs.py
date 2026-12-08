import dataclasses
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional, cast

from requests import Request, Response

from products.warehouse_sources.sources.elevenlabs.settings import (
    ELEVENLABS_ENDPOINTS,
    USAGE_DATA_FLOOR,
    USAGE_INCREMENTAL_LOOKBACK,
    ElevenLabsEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    ClientConfig,
    FanoutEndpointLike,
    PageNumberPaginator,
    Resource,
    ResponseAction,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    parse_datetime_or_epoch,
    resolve_incremental_start,
    rest_api_resource,
    to_epoch,
)

ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"
REDACTED = "[REDACTED]"


@dataclasses.dataclass(frozen=False)
class ElevenLabsResumeConfig:
    # Next-page cursor for whichever endpoint this job syncs. Only one endpoint runs per job, so a
    # single opaque cursor slot is enough; each endpoint sends it under its own cursor param.
    cursor: str | None = None


def _get_headers(api_key: str) -> dict[str, str]:
    return {
        "xi-api-key": api_key,
        "Accept": "application/json",
    }


def _to_unix_seconds(value: Any) -> int:
    """Coerce an incremental watermark to Unix seconds for the API's `*_after_unix` filters.

    The incremental field is declared as an integer (Unix seconds), so the pipeline normally hands
    back an int; datetime/date are handled defensively in case a stored value was coerced upstream.
    """
    if isinstance(value, datetime):
        # A naive datetime's timestamp() would assume the server's local timezone, so pin it to UTC
        # to keep incremental boundaries identical across environments.
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return int(value.timestamp())
    if isinstance(value, date):
        return int(datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp())
    return int(value)


def _redact_header_values(headers: Any) -> Any:
    if not isinstance(headers, dict):
        return headers
    # Non-string values are secret, env var, or dynamic variable references, not the secret itself.
    return {name: REDACTED if isinstance(value, str) else value for name, value in headers.items()}


def _redact_tool_secrets(row: dict[str, Any]) -> dict[str, Any]:
    tool_config = row.get("tool_config")
    api_schema = tool_config.get("api_schema") if isinstance(tool_config, dict) else None
    if isinstance(api_schema, dict) and "request_headers" in api_schema:
        api_schema["request_headers"] = _redact_header_values(api_schema["request_headers"])
    details = row.get("tool_call_details")
    if isinstance(details, dict) and "headers" in details:
        details["headers"] = _redact_header_values(details["headers"])
    return row


def _redact_phone_number_secrets(row: dict[str, Any]) -> dict[str, Any]:
    # `provider_config` is the deprecated alias of `outbound_trunk`, so both carry the same SIP headers.
    for key in ("outbound_trunk", "provider_config"):
        trunk = row.get(key)
        if isinstance(trunk, dict) and "headers" in trunk:
            trunk["headers"] = _redact_header_values(trunk["headers"])
    return row


# Webhook tools can carry literal credentials in their configured request headers, executions echo the
# headers that were sent, and SIP trunks can send custom auth headers on each call. Warehouse readers
# must not be able to read them back.
SECRET_REDACTORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "tools": _redact_tool_secrets,
    "tool_executions": _redact_tool_secrets,
    "phone_numbers": _redact_phone_number_secrets,
}


def _build_params(
    config: ElevenLabsEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: str | None,
) -> dict[str, Any]:
    """Build the constant per-request query params (page size, sort, server-side incremental filter).

    The cursor is added per page by the paginator. The incremental filter is applied on every page (the
    API keeps the time-window filter alongside the cursor), so pagination terminates at `has_more`
    rather than re-walking full history each incremental run.
    """
    params: dict[str, Any] = {} if config.page_size is None else {config.page_size_param: config.page_size}
    params.update(config.extra_params)

    if (
        should_use_incremental_field
        and config.incremental_param
        and db_incremental_field_last_value is not None
        # `incremental_field` is the user's chosen cursor column; each endpoint exposes exactly one, so
        # only apply the server filter when it matches (or the caller didn't pin one).
        and (incremental_field is None or incremental_field == config.incremental_field)
    ):
        params[config.incremental_param] = _to_unix_seconds(db_incremental_field_last_value)

    return params


class ElevenLabsCursorPaginator(BasePaginator):
    """Cursor pagination where the request param and response cursor key differ per endpoint.

    Termination requires BOTH a truthy ``has_more`` flag AND a next cursor: some endpoints echo a
    stale cursor (the last item id on the final page) alongside ``has_more=False``, so keying off the
    cursor alone would issue one needless extra request.
    """

    def __init__(self, cursor_param: str, cursor_response_key: str) -> None:
        super().__init__()
        self.cursor_param = cursor_param
        self.cursor_response_key = cursor_response_key
        self._cursor_value: Optional[str] = None

    def _apply_cursor(self, request: Request) -> None:
        if self._cursor_value is not None:
            if request.params is None:
                request.params = {}
            request.params[self.cursor_param] = self._cursor_value

    def init_request(self, request: Request) -> None:
        # Apply a seeded resume cursor to the first request.
        self._apply_cursor(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            body = response.json()
        except Exception:
            body = None
        next_cursor = body.get(self.cursor_response_key) if isinstance(body, dict) else None
        has_more = bool(body.get("has_more")) if isinstance(body, dict) else False
        if has_more and next_cursor:
            self._cursor_value = next_cursor
            self._has_next_page = True
        else:
            self._has_next_page = False

    def update_request(self, request: Request) -> None:
        self._apply_cursor(request)

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        return {"cursor": self._cursor_value} if self._has_next_page and self._cursor_value is not None else None

    def set_resume_state(self, state: dict[str, Any]) -> None:
        cursor = state.get("cursor")
        if cursor is not None:
            self._cursor_value = cursor
            self._has_next_page = True


class ElevenLabsWindowPaginator(BasePaginator):
    """Walks [start_ms, end_ms) in consecutive windows sent as the JSON body's `start_time`/`end_time`.

    `end_time` stops 1 ms short of the window end, so a bucket that starts on a window boundary is
    read only by the window it opens.
    """

    def __init__(self, start_ms: int, end_ms: int, window_ms: int) -> None:
        super().__init__()
        self._start_ms = start_ms
        self._end_ms = end_ms
        self._window_ms = window_ms
        self._has_next_page = start_ms < end_ms

    def _apply_window(self, request: Request) -> None:
        window_end = min(self._start_ms + self._window_ms, self._end_ms)
        request.json = {**(request.json or {}), "start_time": self._start_ms, "end_time": window_end - 1}

    def init_request(self, request: Request) -> None:
        self._apply_window(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        self._start_ms = min(self._start_ms + self._window_ms, self._end_ms)
        self._has_next_page = self._start_ms < self._end_ms

    def update_request(self, request: Request) -> None:
        self._apply_window(request)

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        return {"cursor": str(self._start_ms)} if self._has_next_page else None

    def set_resume_state(self, state: dict[str, Any]) -> None:
        cursor = state.get("cursor")
        if cursor is not None:
            self._start_ms = int(cursor)
            self._has_next_page = self._start_ms < self._end_ms


def _window_paginator(
    config: ElevenLabsEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> ElevenLabsWindowPaginator:
    assert config.window_days is not None
    current = datetime.now(UTC)
    start = resolve_incremental_start(
        should_use_incremental_field,
        db_incremental_field_last_value,
        default=USAGE_DATA_FLOOR,
        lookback=USAGE_INCREMENTAL_LOOKBACK,
        floor=USAGE_DATA_FLOOR,
        now=current,
    )
    day_start = datetime(start.year, start.month, start.day, tzinfo=UTC)
    # One past now, so the last window's `end_time` is now itself.
    return ElevenLabsWindowPaginator(
        start_ms=to_epoch(day_start, "ms"),
        end_ms=to_epoch(current, "ms") + 1,
        window_ms=int(timedelta(days=config.window_days).total_seconds() * 1000),
    )


def _tabular_rows_mapper(group_by: list[str]) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """Turn a `{columns, column_types, rows}` analytics table into one dict per row.

    The bucket column is found by its `DateTime` type (its name is not documented) and copied into
    `date`. Missing group values become "" so they can stay in the primary key.
    """

    def to_rows(body: dict[str, Any]) -> list[dict[str, Any]]:
        columns = body.get("columns") or []
        table_rows = body.get("rows") or []
        if not table_rows:
            return []
        time_index = next(
            (i for i, column_type in enumerate(body.get("column_types") or []) if column_type == "DateTime"), None
        )
        if time_index is None:
            raise ValueError(f"ElevenLabs usage response has no DateTime column (columns: {columns})")
        rows = []
        for cells in table_rows:
            row = dict(zip(columns, cells))
            bucket = parse_datetime_or_epoch(cells[time_index])
            if bucket is None:
                raise ValueError(f"Cannot read the ElevenLabs usage bucket {cells[time_index]!r} as a datetime")
            row["date"] = bucket.date().isoformat()
            for key in group_by:
                if row.get(key) is None:
                    row[key] = ""
            rows.append(row)
        return rows

    return to_rows


def _paginator(config: ElevenLabsEndpointConfig) -> BasePaginator:
    if config.page_number_param is not None:
        return PageNumberPaginator(base_page=1, page_param=config.page_number_param)
    if config.cursor_param is None or config.cursor_response_key is None:
        return SinglePagePaginator()
    return ElevenLabsCursorPaginator(config.cursor_param, config.cursor_response_key)


def _client_config(api_key: str, paginator: BasePaginator) -> ClientConfig:
    return {
        "base_url": ELEVENLABS_BASE_URL,
        # Only the non-secret Accept header is set here; the key is injected via `auth` so it's
        # redacted from logs and captured HTTP samples.
        "headers": {"Accept": "application/json"},
        "auth": {"type": "api_key", "api_key": api_key, "name": "xi-api-key", "location": "header"},
        "paginator": paginator,
        # Redact the key and refuse redirects: requests preserves the custom `xi-api-key` header
        # across a cross-origin 3xx, so following one could replay the key to another origin.
        "session": make_tracked_session(redact_values=(api_key,), allow_redirects=False),
    }


_INVALID_API_KEY_MESSAGE = (
    "Your ElevenLabs API key is invalid or has been revoked. Create a new key in your "
    "ElevenLabs account settings, then try again."
)

_PAYMENT_REQUIRED_MESSAGE = (
    "Your ElevenLabs account is out of credits, or this data needs a plan upgrade. Check your "
    "ElevenLabs billing and plan, then try again."
)


MISSING_PERMISSION_SYNC_MESSAGE = (
    "Your ElevenLabs API key is missing the read permissions needed to sync this data. Grant the "
    "required read scopes in your ElevenLabs account settings, then reconnect."
)

# ElevenLabs answers a valid key that lacks a scope with a 401, not only a 403. Without this action
# that 401 falls through to `raise_for_status` and reads as an invalid key.
_MISSING_PERMISSION_ACTIONS: list[ResponseAction] = [
    {
        "status_code": 401,
        "json_field": "detail.status",
        "json_values": ["missing_permissions"],
        "action": "raise",
        "message": MISSING_PERMISSION_SYNC_MESSAGE,
    }
]


def _is_missing_permission(response: Response) -> bool:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return False
    return isinstance(detail, dict) and detail.get("status") == "missing_permissions"


def _probe(api_key: str, config: Optional[ElevenLabsEndpointConfig]) -> Response:
    # A fan-out child's path needs a parent id, and the parent listing needs the same permission.
    if config is not None and config.fanout is not None:
        config = ELEVENLABS_ENDPOINTS[config.fanout.parent_name]
    # Don't follow redirects: requests preserves the custom `xi-api-key` header across a cross-origin
    # 3xx, so a redirect off the fixed API host could replay the key to another origin.
    session = make_tracked_session(redact_values=(api_key,), allow_redirects=False)
    if config is not None and config.method == "post":
        now_ms = to_epoch(datetime.now(UTC), "ms")
        return session.post(
            f"{ELEVENLABS_BASE_URL}{config.path}",
            json={**config.json_body, "start_time": now_ms - 86_400_000, "end_time": now_ms},
            headers=_get_headers(api_key),
            timeout=10.0,
            allow_redirects=False,
        )
    probe_path = config.path if config else "/v1/user"
    # Bake the probe's page_size into the URL: the probe issues a bare GET with no params.
    url = f"{ELEVENLABS_BASE_URL}{probe_path}{f'?{config.page_size_param}=1' if config and config.page_size else ''}"
    return session.get(url, headers=_get_headers(api_key), timeout=10.0, allow_redirects=False)


def get_endpoint_permissions(api_key: str, endpoints: list[str]) -> dict[str, str | None]:
    """Flag the tables whose extra permission the key lacks. Only a real denial counts."""
    result: dict[str, str | None] = dict.fromkeys(endpoints)
    for name in endpoints:
        config = ELEVENLABS_ENDPOINTS.get(name)
        if config is None or config.required_permission is None:
            continue
        try:
            response = _probe(api_key, config)
        except Exception:  # noqa: BLE001 — a network failure is not a denial
            continue
        if response.status_code == 403 or (response.status_code == 401 and _is_missing_permission(response)):
            result[name] = (
                f"Your ElevenLabs API key needs the `{config.required_permission}` permission to sync this table."
            )
    return result


def validate_credentials(api_key: str, schema_name: Optional[str] = None) -> tuple[bool, str | None]:
    """Probe the API key. 200 => valid. 401 => invalid key. 403 => valid key missing a scope.

    ElevenLabs also answers a valid key that lacks a scope with a 401 whose body carries
    `detail.status == "missing_permissions"`, so that 401 is a missing scope too, not an invalid key.

    At source-create (`schema_name=None`) a missing scope is accepted: users may grant only the scopes
    for the endpoints they want, so a missing scope must not block connecting. When probing a specific
    schema it is a genuine per-table scope error and is surfaced. Sync-time 403s and missing-permission
    401s are handled separately by `get_non_retryable_errors`.

    Any other status (429, 5xx, or an unexpected code) means the key was never actually verified, so
    validation fails rather than saving an unverified key as valid — the user can retry a transient blip.
    """
    config = ELEVENLABS_ENDPOINTS.get(schema_name) if schema_name else None
    try:
        response = _probe(api_key, config)
    except Exception:  # noqa: BLE001 — a credential probe must never raise; any failure means "not validated"
        return False, "Could not reach the ElevenLabs API. Please try again."

    status = response.status_code
    if status == 200:
        return True, None
    if status == 403 or (status == 401 and _is_missing_permission(response)):
        if schema_name is None:
            return True, None
        return False, (
            f"Your ElevenLabs API key is missing the permission required to sync `{schema_name}`. "
            "Grant it on the key in your ElevenLabs account settings, then try again."
        )
    if status == 401:
        return False, _INVALID_API_KEY_MESSAGE
    if status == 402:
        # Payment required is a billing/plan problem, not a bad key — retrying or rotating the key
        # can't fix it. Sync-time 402s are handled separately by `get_non_retryable_errors`.
        return False, _PAYMENT_REQUIRED_MESSAGE
    # A 4xx other than the 401/402/403 above (a 400 is what users actually hit) is a deterministic
    # client error: the key was rejected and retrying sends the same request, so treat it as an
    # invalid key rather than a transient "try again". 429 is a rate limit and stays retryable below.
    if 400 <= status < 500 and status != 429:
        return False, _INVALID_API_KEY_MESSAGE
    # A 429/5xx/unexpected status leaves the key unverified. Don't accept it — surface it so the user
    # can retry, rather than saving a source that only fails on its first sync.
    return False, f"Could not verify the ElevenLabs API key (status {status}). Please try again."


def elevenlabs_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[ElevenLabsResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    config = ELEVENLABS_ENDPOINTS[endpoint]

    params = _build_params(config, should_use_incremental_field, db_incremental_field_last_value, incremental_field)

    partition_kwargs: dict[str, Any] = {}
    if config.partition_key is not None:
        partition_kwargs = {
            "partition_count": 1,
            "partition_size": 1,
            "partition_mode": "datetime",
            "partition_format": "month",
            "partition_keys": [config.partition_key],
        }

    if config.fanout is not None:
        parent_config = ELEVENLABS_ENDPOINTS[config.fanout.parent_name]
        resource = cast(
            Resource,
            build_dependent_resource(
                # Both fan-out configs set page_size; only unpaginated endpoints leave it None.
                endpoint_configs=cast(Mapping[str, FanoutEndpointLike], ELEVENLABS_ENDPOINTS),
                child_endpoint=endpoint,
                fanout=config.fanout,
                client_config=_client_config(api_key, _paginator(config)),
                path_format_values={},
                team_id=team_id,
                job_id=job_id,
                db_incremental_field_last_value=db_incremental_field_last_value,
                should_use_incremental_field=should_use_incremental_field,
                incremental_field=incremental_field,
                # The server-side time filter is already in `params`, converted to Unix seconds.
                incremental_config_factory=lambda _field: None,
                parent_endpoint_extra={
                    "paginator": _paginator(parent_config),
                    "data_selector": parent_config.items_key,
                    "response_actions": _MISSING_PERMISSION_ACTIONS,
                },
                child_endpoint_extra={
                    "paginator": _paginator(config),
                    "data_selector": config.items_key,
                    "response_actions": _MISSING_PERMISSION_ACTIONS,
                },
                child_params_extra=params,
                page_size_param=config.page_size_param,
            ),
        )
        if endpoint in SECRET_REDACTORS:
            resource.add_map(SECRET_REDACTORS[endpoint])
        return SourceResponse(
            name=endpoint,
            items=lambda: resource,
            primary_keys=config.primary_keys,
            sort_mode=config.sort_mode,  # type: ignore[arg-type]
            **partition_kwargs,
        )

    paginator = (
        _window_paginator(config, should_use_incremental_field, db_incremental_field_last_value)
        if config.window_days is not None
        else _paginator(config)
    )
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key, paginator),
        "resources": [
            {
                "name": endpoint,
                "endpoint": {
                    "path": config.path,
                    "method": config.method,
                    "params": params,
                    **({"json": dict(config.json_body)} if config.method == "post" else {}),
                    # Top-level array key; a 200 body missing it is a legit zero-row page (the old
                    # code yielded nothing rather than raising), so the selector is not required.
                    "data_selector": config.items_key,
                    "response_actions": _MISSING_PERMISSION_ACTIONS,
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.cursor:
            initial_paginator_state = {"cursor": resume.cursor}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields the
        # last page (merge dedupes) rather than skipping it.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(ElevenLabsResumeConfig(cursor=str(state["cursor"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    if endpoint in SECRET_REDACTORS:
        resource.add_map(SECRET_REDACTORS[endpoint])
    if config.window_days is not None:
        resource.add_map(_tabular_rows_mapper(config.json_body.get("group_by") or []))

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        sort_mode=config.sort_mode,  # type: ignore[arg-type]
        **partition_kwargs,
    )
