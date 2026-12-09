import hashlib
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any, Optional

from requests import Request, Response

from products.warehouse_sources.sources.sdk import (
    BearerTokenAuth,
    Endpoint,
    EndpointResource,
    OffsetPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    make_tracked_session,
    reach_safe_point,
    rest_api_resource,
    validate_via_probe,
)
from products.warehouse_sources.sources.tremendous.settings import TREMENDOUS_ENDPOINTS, TremendousEndpointConfig

# Sandbox and production are separate hosts with separate API keys.
TREMENDOUS_BASE_URLS: dict[str, str] = {
    "production": "https://www.tremendous.com/api/v2",
    "sandbox": "https://testflight.tremendous.com/api/v2",
}
# Cheap authenticated probe used to confirm an API key is genuine. The key is organization-wide, so
# one probe validates access to every list endpoint.
DEFAULT_PROBE_PATH = "/organizations"
# Only /orders and /balance_transactions expose a server-side timestamp filter; it is inclusive
# (`created_at[gte]`), so the watermark row itself is re-fetched — merge dedupes it on the primary key.
INCREMENTAL_START_PARAM = "created_at[gte]"


@dataclasses.dataclass(frozen=False)
class TremendousResumeConfig:
    # Number of rows already yielded for the current offset/limit page chain. Tremendous paginates
    # by creation date DESC, so rows created mid-sync shift the window and can re-appear on a later
    # page — merge dedupes them on `id`; rows are never skipped.
    offset: int = 0


class TremendousOffsetOnlyPaginator(OffsetPaginator):
    """Pagination for endpoints that accept `offset` but no `limit` (e.g. /topups).

    The server picks the page size and does not document it, so the offset advances by the rows
    actually received instead of a fixed limit. A short page therefore never ends the walk early;
    `total_count` or an empty page does.
    """

    def __init__(self, offset: int = 0) -> None:
        super().__init__(limit=0, offset=offset, total_path=None)

    def init_request(self, request: Request) -> None:
        # The base update_request sends only the offset, never the limit.
        self.update_request(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        if not data:
            self._has_next_page = False
            return

        self.offset += len(data)
        try:
            total = response.json().get("total_count")
        except (ValueError, AttributeError):
            total = None
        self._has_next_page = not (isinstance(total, int) and self.offset >= total)


def base_url_for_environment(environment: str) -> str:
    return TREMENDOUS_BASE_URLS.get(environment, TREMENDOUS_BASE_URLS["production"])


# Identity fields for the synthesized /balance_transactions primary key. Only fields that never
# change after the row is written: `balance` is excluded because the docs allow it to be backfilled
# late (null first, populated later), and the nested order payload is excluded because
# `order.payment.refund` appears once an order or reward is canceled — keying on either would
# re-key the row on a later fetch and duplicate it. `order.id` (hashed separately below) is the
# stable discriminator for order-driven rows.
_BALANCE_TRANSACTION_ID_FIELDS = ("created_at", "amount", "currency_code", "action", "description")


def _hash_part(value: Any) -> str:
    if value is None:
        return "\x00"
    if isinstance(value, int | float) and not isinstance(value, bool):
        # JSON numbers can arrive as int or float depending on the serializer (100 vs 100.0);
        # normalize so a representation change cannot re-key existing rows.
        return str(float(value))
    return str(value)


def _balance_transaction_row_id(row: dict[str, Any]) -> dict[str, Any]:
    """Synthesize a stable id for a /balance_transactions row — the API returns none.

    Deterministic across fetches, so the inclusive `created_at[gte]` re-fetch of the watermark row
    merges onto the existing row instead of duplicating it. Rows identical across every hashed
    field collapse into one; the API offers nothing to tell such rows apart.
    """
    order = row.get("order") or {}
    parts = [*(row.get(field) for field in _BALANCE_TRANSACTION_ID_FIELDS), order.get("id")]
    joined = "|".join(_hash_part(part) for part in parts)
    row["id"] = hashlib.sha256(joined.encode()).hexdigest()
    return row


def _fraud_review_reward_id(row: dict[str, Any]) -> dict[str, Any]:
    """Lift the reward id of a /fraud_reviews row to `reward_id`, the table's primary key.

    Fraud reviews have no id of their own; the API addresses each one by its reward's id.
    """
    reward = row.get("reward")
    row["reward_id"] = reward.get("id") if isinstance(reward, dict) else None
    return row


# Per-endpoint row normalization applied after the data_selector, before the pipeline sees rows.
ROW_MAPS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "balance_transactions": _balance_transaction_row_id,
    "fraud_reviews": _fraud_review_reward_id,
}


def _to_iso_datetime(value: Any) -> Optional[str]:
    """Coerce an incremental cursor value to the ISO 8601 string `created_at[gte]` expects."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return dt.isoformat()
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC).isoformat()
    if isinstance(value, str) and value:
        return value
    return None


def _fanout_pages(
    client: RESTClient, config: TremendousEndpointConfig, parent: TremendousEndpointConfig
) -> Iterator[list[dict[str, Any]]]:
    # The child binds its parent through a query param, which the declarative fan-out cannot
    # express. No resume state is staged, so a safe point after each parent loses no rows.
    assert config.fanout_param is not None
    for parent_page in client.paginate(
        path=parent.path,
        paginator=OffsetPaginator(limit=parent.page_size, total_path=None),
        data_selector=parent.data_key,
        data_selector_required=True,
    ):
        for parent_row in parent_page:
            parent_id = parent_row.get("id")
            if not parent_id:
                continue
            for page in client.paginate(
                path=config.path,
                params={config.fanout_param: parent_id},
                paginator=OffsetPaginator(limit=config.page_size, total_path=None),
                data_selector=config.data_key,
                data_selector_required=True,
            ):
                if page:
                    yield page
            reach_safe_point()
        reach_safe_point()


def _fanout_source(api_key: str, environment: str, endpoint: str, config: TremendousEndpointConfig) -> SourceResponse:
    assert config.fanout_parent is not None
    client = RESTClient(
        base_url=base_url_for_environment(environment),
        headers={"Accept": "application/json"},
        auth=BearerTokenAuth(api_key),
        allow_redirects=False,
    )
    parent = TREMENDOUS_ENDPOINTS[config.fanout_parent]
    return SourceResponse(
        name=endpoint,
        items=lambda: _fanout_pages(client, config, parent),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        # Rows arrive one parent at a time, so they are not one ordered series.
        sort_mode=None,
    )


def tremendous_source(
    api_key: str,
    environment: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[TremendousResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    config = TREMENDOUS_ENDPOINTS[endpoint]
    if config.fanout_parent is not None:
        return _fanout_source(api_key, environment, endpoint, config)

    endpoint_config: Endpoint = {
        "path": config.path,
        # List responses wrap records under the plural resource name, e.g. {"orders": [...]}.
        "data_selector": config.data_key,
        # A 200 body that isn't the expected {data_key: [...]} shape is treated as transient and
        # retried — mirrors the hand-rolled implementation's retryable unexpected-payload guard.
        "data_selector_malformed_retryable": True,
    }

    if config.offset_only:
        endpoint_config["paginator"] = TremendousOffsetOnlyPaginator()
    elif config.paginated:
        # Termination is a short/empty page (OffsetPaginator default); resume by row offset.
        endpoint_config["paginator"] = OffsetPaginator(limit=config.page_size, total_path=None)
    else:
        # Members, campaigns, products, funding sources, roles, fields, and organizations return the
        # whole collection at once.
        endpoint_config["paginator"] = SinglePagePaginator()

    incremental_value: Any = None
    if should_use_incremental_field and config.incremental_fields:
        # Server-side `created_at[gte]` filter applied on every page, so pagination stays bounded to
        # the window. Empty/None watermark drops the param (rest_client omits None-valued params).
        endpoint_config["incremental"] = {
            "start_param": INCREMENTAL_START_PARAM,
            "cursor_path": "created_at",
            "convert": _to_iso_datetime,
        }
        incremental_value = db_incremental_field_last_value

    endpoint_resource: EndpointResource = {"name": endpoint, "endpoint": endpoint_config}
    row_map = ROW_MAPS.get(endpoint)
    if row_map is not None:
        endpoint_resource["data_map"] = row_map

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": base_url_for_environment(environment),
            "headers": {"Accept": "application/json"},
            # Framework auth so the Bearer key is redacted from logs and error messages.
            "auth": {"type": "bearer", "token": api_key},
            # Pin redirects off so the Bearer key never replays to a host Tremendous redirects us to.
            "allow_redirects": False,
        },
        "resource_defaults": {},
        "resources": [endpoint_resource],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if config.paginated and resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"offset": resume.offset}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Save AFTER a page is yielded so a crash re-fetches from the next page; merge dedupes any
        # re-pulled rows on the primary key. A short/empty page reports no next page → nothing saved.
        if state and state.get("offset") is not None:
            resumable_source_manager.save_state(TremendousResumeConfig(offset=int(state["offset"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        incremental_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        # Tremendous lists are ordered by creation date DESC and expose no sort param, so the
        # incremental watermark is finalized at the end of a completed sync.
        sort_mode="desc",
        column_hints=resource.column_hints,
    )


def validate_credentials(api_key: str, environment: str) -> tuple[bool, str | None]:
    """Probe a single endpoint to validate the API key.

    The key is organization-wide, so one probe validates access to every list endpoint. 401/403 map
    to a bad-key message; any other non-200 surfaces the status; a transport failure is "not
    validated".
    """
    ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,), allow_redirects=False),
        f"{base_url_for_environment(environment)}{DEFAULT_PROBE_PATH}",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )
    if ok:
        return True, None
    if status in (401, 403):
        return False, "Invalid Tremendous API key (check that it matches the selected environment)"
    if status is not None:
        return False, f"Tremendous returned HTTP {status}"
    return False, "Could not validate Tremendous API key"
