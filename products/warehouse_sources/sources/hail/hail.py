import base64
from typing import Any, Optional

from products.warehouse_sources.sources.hail.settings import (
    EVENTS,
    EVENTS_PAGE_SIZE,
    EVENTS_PARTITION_KEY,
    EVENTS_PATH,
    EVENTS_PRIMARY_KEYS,
    EXCLUDED_EVENT_FIELDS,
    HAIL_API_BASE_URL,
)
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    frozen,
    make_tracked_session,
    parse_datetime_or_epoch,
    rest_api_resource,
    validate_via_probe,
)

REQUEST_TIMEOUT_SECONDS = 60.0
# The lowest UUID. Every event id is above it, so a cursor at (start, NIL_UUID) also returns the
# events at exactly `start`.
NIL_UUID = "00000000-0000-0000-0000-000000000000"


@frozen
class HailResumeConfig:
    cursor: str


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": HAIL_API_BASE_URL,
        "auth": {"type": "bearer", "token": api_key},
        "headers": {"Accept": "application/json"},
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
        # Hail sends the full event, payload included, so a captured sample would hold message
        # content and contact details.
        "capture": False,
    }


def incremental_start_cursor(last_value: Any) -> str:
    """The `cursor` that starts the event stream at `last_value`.

    Hail documents the cursor as opaque, but its API is open source: a cursor is the unpadded
    url-safe base64 of `<occurred_at isoformat>|<event uuid>`, and the stream returns the events
    strictly after that `(occurred_at, id)` pair, oldest first. Hail has no other time filter.
    """
    start = parse_datetime_or_epoch(last_value)
    if start is None:
        raise ValueError(f"Cannot read the incremental cursor {last_value!r} as a datetime")
    raw = f"{start.isoformat()}|{NIL_UUID}".encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def shape_event(event: dict[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in event.items() if key not in EXCLUDED_EVENT_FIELDS}
    resource_uuid = row.get(f"{row.get('source')}_id")
    # The same `<source>:<uuid>` form that the `id` filter of GET /v1/events takes.
    row["resource_id"] = f"{row['source']}:{resource_uuid}" if resource_uuid else None
    return row


def hail_events_source(
    api_key: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[HailResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> SourceResponse:
    incremental = should_use_incremental_field and db_incremental_field_last_value is not None

    initial_paginator_state: Optional[dict[str, Any]] = None
    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume_config is not None:
        initial_paginator_state = {"cursor": resume_config.cursor}
    elif incremental:
        initial_paginator_state = {"cursor": incremental_start_cursor(db_incremental_field_last_value)}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state and state.get("cursor"):
            resumable_source_manager.save_state(HailResumeConfig(cursor=str(state["cursor"])))

    config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resources": [
            {
                "name": EVENTS,
                "table_name": EVENTS,
                "primary_key": EVENTS_PRIMARY_KEYS,
                "write_disposition": {"disposition": "merge", "strategy": "upsert"}
                if should_use_incremental_field
                else "replace",
                "endpoint": {
                    "path": EVENTS_PATH,
                    "params": {"limit": EVENTS_PAGE_SIZE},
                    "data_selector": "items",
                    "data_selector_required": True,
                    "paginator": JSONResponseCursorPaginator(cursor_path="next_cursor", cursor_param="cursor"),
                },
                "data_map": shape_event,
                "table_format": "delta",
            }
        ],
    }

    resource = rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=EVENTS,
        items=lambda: resource,
        primary_keys=EVENTS_PRIMARY_KEYS,
        # GET /v1/events orders by (occurred_at, id) ascending on every page.
        sort_mode="asc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=[EVENTS_PARTITION_KEY],
    )


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    # whoami accepts any valid key and reads no events.
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{HAIL_API_BASE_URL}/v1/whoami",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )

    if status == 200:
        return True, None
    if status == 401:
        return False, "Hail didn't accept this API key. Create a new key in the Hail console."
    if status is None:
        return False, "Couldn't reach the Hail API. Try again in a few minutes."
    return False, f"The Hail API returned an unexpected status code ({status}). Try again in a few minutes."
