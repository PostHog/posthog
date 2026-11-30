from collections.abc import Callable, Iterable, Iterator
from typing import Any, Optional
from urllib.parse import quote

from requests import Session

from products.warehouse_sources.sources.quo.settings import (
    DATED_ENDPOINTS_BY_VERSION,
    DATED_PAGE_SIZE,
    QUO_2026_03_30_ENDPOINTS,
    QUO_API_VERSION_2026_03_30,
    QUO_API_VERSION_HEADER,
    QUO_API_VERSION_V1,
    QUO_BASE_URL,
    QUO_ENDPOINTS,
    QuoDatedEndpointConfig,
    QuoEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    default_request_timeout,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    resolve_incremental_start,
    rest_api_resource,
    schema_for_resource,
    validate_via_probe,
)


class QuoAccessError(Exception):
    pass


@frozen
class QuoResumeConfig:
    page_token: str
    # The dated version the cursor was issued under. None is the v1 wire, which pages with incompatible cursors.
    api_version: str | None = None
    # Dated fan-out only: the parent (contact or call) whose rows were last yielded, and its next
    # child page. A None cursor means that parent is done. The names predate the call tables and
    # stay, because stored state with other names would not resume.
    contact_id: str | None = None
    notes_cursor: str | None = None


def _to_iso(value: Any) -> Optional[str]:
    """Coerce an incremental watermark to the ISO 8601 string Quo's `createdAfter`-style filters take."""
    parsed = parse_datetime_value(value)
    return parsed.isoformat() if parsed is not None else None


def _auth_headers(api_key: str) -> dict[str, str]:
    # Quo takes the raw API key in the Authorization header, with no Bearer prefix.
    return {"Accept": "application/json", "Authorization": api_key}


def _dated_endpoints(api_version: str) -> Optional[dict[str, QuoDatedEndpointConfig]]:
    """Return the dated endpoint map for a version, or None for v1. Unknown versions raise rather than send no header."""
    if api_version == QUO_API_VERSION_V1:
        return None
    try:
        return DATED_ENDPOINTS_BY_VERSION[api_version]
    except KeyError:
        raise ValueError(f"Unsupported Quo API version: {api_version}")


def validate_credentials(api_key: str, api_version: str) -> bool:
    """Confirm the API key is valid. Listing phone numbers is a cheap authenticated probe with no required params."""
    dated_endpoints = _dated_endpoints(api_version)
    headers = _auth_headers(api_key)
    if dated_endpoints is None:
        url = f"{QUO_BASE_URL}/v1/phone-numbers"
    else:
        url = f"{QUO_BASE_URL}{dated_endpoints['phone_numbers'].path}"
        headers[QUO_API_VERSION_HEADER] = api_version
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        url,
        headers=headers,
    )
    return ok


def _build_params(
    config: QuoEndpointConfig, cursor_field: Optional[str], watermark_iso: Optional[str]
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if config.page_size is not None:
        params["maxResults"] = config.page_size
    if watermark_iso is not None and cursor_field is not None:
        server_filter = config.incremental_params.get(cursor_field)
        if server_filter is not None:
            params[server_filter] = watermark_iso
    return params


def _build_dated_params(
    config: QuoDatedEndpointConfig, cursor_field: Optional[str], watermark_iso: Optional[str]
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": config.page_size}
    if config.include is not None:
        params["include"] = config.include
    if watermark_iso is not None and cursor_field is not None:
        server_filter = config.incremental_params.get(cursor_field)
        if server_filter is not None:
            params[server_filter] = watermark_iso
    return params


def _paginate(session: Session, path: str, params: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    """Yield pages of `data` rows, following the `nextPageToken` cursor until it runs out."""
    page_token: Optional[str] = None
    while True:
        page_params = dict(params)
        if page_token is not None:
            page_params["pageToken"] = page_token
        response = session.get(f"{QUO_BASE_URL}{path}", params=page_params)
        response.raise_for_status()
        body = response.json()
        rows = body.get("data") or []
        if rows:
            yield rows
        page_token = body.get("nextPageToken")
        if not page_token:
            return


def _fan_out_rows(api_key: str, config: QuoEndpointConfig, params: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
    """Fan calls/messages out over the conversations list.

    Quo requires `phoneNumberId` and `participants` on every calls/messages request, and the
    conversations list is the only endpoint that enumerates both. Each (phone number,
    participants) pair is queried once; a call or message belongs to exactly one such pair, so
    rows stay unique within a batch.
    """
    session = make_tracked_session(headers=_auth_headers(api_key), redact_values=(api_key,))
    conversations = QUO_ENDPOINTS["conversations"]
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for conversation_page in _paginate(session, conversations.path, {"maxResults": conversations.page_size}):
        for conversation in conversation_page:
            phone_number_id = conversation.get("phoneNumberId")
            participants = conversation.get("participants") or []
            if not phone_number_id or not participants:
                continue
            if not config.supports_group_conversations and len(participants) > 1:
                # /v1/calls serves one-to-one conversations only, so a group conversation's
                # calls cannot be listed. Skipping it beats a guaranteed 400 per group.
                continue
            pair = (phone_number_id, tuple(sorted(participants)))
            if pair in seen:
                continue
            seen.add(pair)
            # Repeated `participants` keys without brackets is the encoding Quo documents;
            # requests produces that for a list value.
            yield from _paginate(
                session, config.path, {**params, "phoneNumberId": phone_number_id, "participants": participants}
            )


def _dated_parent_params(config: QuoEndpointConfig, watermark_iso: Optional[str]) -> dict[str, Any]:
    """Params for the dated parent list. An incremental run bounds the parents, not the per-parent lists."""
    params: dict[str, Any] = {"limit": DATED_PAGE_SIZE}
    if config.embedded_section is not None:
        params["include"] = config.embedded_section
    if watermark_iso is not None:
        for server_filter in config.incremental_params.values():
            params[server_filter] = watermark_iso
    return params


def _parent_columns(config: QuoEndpointConfig, parent: dict[str, Any]) -> dict[str, Any]:
    assert config.parent_id_column is not None
    return {
        config.parent_id_column: parent["id"],
        **{column: parent.get(parent_field) for parent_field, column in config.parent_fields.items()},
    }


def _dated_fan_out_rows(
    api_key: str,
    config: QuoEndpointConfig,
    parent_params: dict[str, Any],
    resumable_source_manager: ResumableSourceManager[QuoResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Fan a per-parent list out over its dated parent list (contacts or calls).

    Each staged cursor points just past the child page it is staged with. Full refresh appends a
    resumed run's rows without a merge, so a resumed run must not read a written row again.
    """
    assert config.dated_parent is not None and config.parent_id_column is not None
    session = make_tracked_session(
        headers={**_auth_headers(api_key), QUO_API_VERSION_HEADER: QUO_API_VERSION_2026_03_30},
        redact_values=(api_key,),
    )
    parent = QUO_2026_03_30_ENDPOINTS[config.dated_parent]
    placeholder = "{" + config.parent_id_column + "}"

    parent_cursor: Optional[str] = None
    resume: Optional[QuoResumeConfig] = None
    if resumable_source_manager.can_resume():
        saved = resumable_source_manager.load_state()
        if saved is not None and saved.api_version == QUO_API_VERSION_2026_03_30:
            resume = saved
            parent_cursor = saved.page_token or None

    while True:
        params = dict(parent_params)
        if parent_cursor is not None:
            params["after"] = parent_cursor
        response = session.get(f"{QUO_BASE_URL}{parent.path}", params=params, timeout=default_request_timeout())
        response.raise_for_status()
        body = response.json()
        resumable_source_manager.safe_point()

        parents = [row for row in body.get("data") or [] if row.get("id")]
        parent_ids = [row["id"] for row in parents]
        start = 0
        child_cursor: Optional[str] = None
        # A resume parent missing from the page was deleted, so the page is read from its start.
        if resume is not None and resume.contact_id in parent_ids:
            start = parent_ids.index(resume.contact_id)
            child_cursor = resume.notes_cursor
            if child_cursor is None:
                start += 1
        resume = None

        for parent_row in parents[start:]:
            parent_id = parent_row["id"]
            columns = _parent_columns(config, parent_row)
            path = config.path.replace(placeholder, quote(parent_id, safe=""))
            while True:
                child_params: dict[str, Any] = {"limit": config.page_size}
                if child_cursor is not None:
                    child_params["after"] = child_cursor
                child_response = session.get(
                    f"{QUO_BASE_URL}{path}", params=child_params, timeout=default_request_timeout()
                )
                # A parent deleted after its page was read answers 404; its rows are gone too.
                if child_response.status_code == 404:
                    resumable_source_manager.safe_point()
                    break
                if child_response.status_code == 403 and config.forbidden_message is not None:
                    raise QuoAccessError(config.forbidden_message)
                child_response.raise_for_status()
                child_body = child_response.json()
                rows = child_body.get("data") or []
                child_cursor = child_body.get("nextCursor") or None
                if rows:
                    resumable_source_manager.save_state(
                        QuoResumeConfig(
                            page_token=parent_cursor or "",
                            api_version=QUO_API_VERSION_2026_03_30,
                            contact_id=parent_id,
                            notes_cursor=child_cursor,
                        )
                    )
                    yield [{**row, **columns} for row in rows]
                else:
                    resumable_source_manager.safe_point()
                if child_cursor is None:
                    break
            child_cursor = None

        parent_cursor = body.get("nextCursor")
        if not parent_cursor:
            return


def _rest_source(
    api_key: str,
    name: str,
    path: str,
    dated_version: Optional[str],
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[QuoResumeConfig],
    params: dict[str, Any],
    db_incremental_field_last_value: Optional[Any],
):
    headers = {"Accept": "application/json"}
    if dated_version is not None:
        headers[QUO_API_VERSION_HEADER] = dated_version
        paginator = JSONResponseCursorPaginator(cursor_path="nextCursor", cursor_param="after")
    else:
        # Also used for the endpoints documented as unpaginated: with no nextPageToken in the
        # body it stops after one page, and it follows the cursor if Quo ever adds one.
        paginator = JSONResponseCursorPaginator(cursor_path="nextPageToken", cursor_param="pageToken")

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": QUO_BASE_URL,
            "headers": headers,
            # The framework auth redacts the key from logs. Quo's Authorization header carries
            # the raw key, which is exactly what api_key auth with the default name sends.
            "auth": {"type": "api_key", "api_key": api_key, "name": "Authorization", "location": "header"},
            "paginator": paginator,
        },
        "resources": [
            {
                "name": name,
                "endpoint": {
                    "path": path,
                    "data_selector": "data",
                    "params": params,
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.api_version == dated_version:
            initial_paginator_state = {"cursor": resume.page_token}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only while a next page remains; the state is saved after the page it covers
        # is yielded, so a crash re-yields that page and merge dedupes it.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(
                QuoResumeConfig(page_token=str(state["cursor"]), api_version=dated_version)
            )

    return rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )


def _embedded_rows(
    api_key: str,
    config: QuoEndpointConfig,
    parent_params: dict[str, Any],
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[QuoResumeConfig],
    db_incremental_field_last_value: Optional[Any],
):
    """Read rows embedded in the dated parent list, such as the voicemail left on a call."""
    assert config.dated_parent is not None and config.embedded_section is not None
    section = config.embedded_section
    resource = _rest_source(
        api_key,
        config.name,
        QUO_2026_03_30_ENDPOINTS[config.dated_parent].path,
        QUO_API_VERSION_2026_03_30,
        team_id,
        job_id,
        resumable_source_manager,
        parent_params,
        db_incremental_field_last_value,
    )
    # Quo leaves the section out of a parent that has none, for example a call with no voicemail.
    resource.add_filter(lambda parent: bool(parent.get("id")) and isinstance(parent.get(section), dict))
    return resource.add_map(lambda parent: {**parent[section], **_parent_columns(config, parent)})


def _source_response(endpoint: str, config: QuoEndpointConfig, items: Callable[[], Iterable[Any]]) -> SourceResponse:
    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=list(config.primary_keys),
        # Quo lists return newest-first and the fan-out restarts per conversation, so rows never
        # arrive globally ascending. "desc" defers the watermark commit to the end of a
        # successful sync instead of checkpointing it mid-run.
        sort_mode="desc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def quo_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[QuoResumeConfig],
    api_version: str,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
) -> SourceResponse:
    config = schema_for_resource(QUO_ENDPOINTS, endpoint)
    dated_endpoints = _dated_endpoints(api_version)
    dated_config = dated_endpoints.get(endpoint) if dated_endpoints is not None else None

    last_value = db_incremental_field_last_value if should_use_incremental_field else None
    cursor_field = incremental_field or (config.incremental_fields[0]["field"] if config.incremental_fields else None)

    if config.dated_parent is not None:
        parent_watermark = last_value
        if last_value is not None and config.incremental_lookback is not None:
            parent_watermark = resolve_incremental_start(
                True, last_value, default=config.incremental_lookback, lookback=config.incremental_lookback
            )
        parent_params = _dated_parent_params(config, _to_iso(parent_watermark))
        if config.embedded_section is not None:
            return _source_response(
                endpoint,
                config,
                lambda: _embedded_rows(
                    api_key, config, parent_params, team_id, job_id, resumable_source_manager, last_value
                ),
            )
        return _source_response(
            endpoint, config, lambda: _dated_fan_out_rows(api_key, config, parent_params, resumable_source_manager)
        )

    if dated_config is not None:
        resource = _rest_source(
            api_key,
            config.name,
            dated_config.path,
            api_version,
            team_id,
            job_id,
            resumable_source_manager,
            _build_dated_params(dated_config, cursor_field, _to_iso(last_value)),
            last_value,
        )
        return _source_response(endpoint, config, lambda: resource)

    params = _build_params(config, cursor_field, _to_iso(last_value))

    if config.fan_out_over_conversations:
        return _source_response(endpoint, config, lambda: _fan_out_rows(api_key, config, params))

    resource = _rest_source(
        api_key,
        config.name,
        config.path,
        None,
        team_id,
        job_id,
        resumable_source_manager,
        params,
        last_value,
    )
    return _source_response(endpoint, config, lambda: resource)
