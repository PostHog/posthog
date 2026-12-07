import datetime
import dataclasses
from collections.abc import Callable, Iterable
from typing import Any, Optional

import requests

from products.warehouse_sources.sources.openalex.settings import OPENALEX_ENDPOINTS, OpenAlexEndpointConfig
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    rest_api_resource,
    unreachable_vendor_message,
)

OPENALEX_BASE_URL = "https://api.openalex.org"
REQUEST_TIMEOUT_SECONDS = 60

# Rows are large enough (works carry inverted abstracts and full reference lists) that the
# pipeline default of 5000 rows per chunk can materialize an oversized Arrow table.
LARGE_ROW_CHUNK_SIZE = 1000
LARGE_ROW_CHUNK_SIZE_BYTES = 100 * 1024 * 1024

# OpenAlex does not document how long a copy takes to reach the API after its `ingested_at`, so
# an incremental `locations` run re-reads the watermark day and the day before it. The merge
# dedupes the overlap. Two days, because a date-only `ingested_at:>` bound excludes the day it names.
INGESTED_AT_LOOKBACK = datetime.timedelta(days=2)


@dataclasses.dataclass(frozen=False)
class OpenAlexResumeConfig:
    cursor: Optional[str] = None
    # Fan-out endpoints store the `build_dependent_resource` checkpoint instead: which parents
    # finished and where the current one stopped.
    fanout_state: Optional[dict[str, Any]] = None


def utc_today() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


def _as_date(value: Any) -> Optional[datetime.date]:
    """Coerce an incremental watermark to a date, or None if there isn't a usable one."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text[:10])
    except ValueError:
        # Not a date we can reason about, so drop the bound rather than send OpenAlex
        # something it will 400 on. Worst case the run re-reads rows the merge dedupes.
        return None


def build_filter(
    base_filter: Optional[str],
    from_publication_date: Any = None,
    to_publication_date: Optional[datetime.date] = None,
) -> Optional[str]:
    """Combine the user's scoping filter with the incremental date bounds.

    OpenAlex ANDs comma-separated clauses inside a single `filter` param, so they all live in
    one string. `from_publication_date` is inclusive, which means each run re-reads the
    watermark day and the merge dedupes it — no gap at the boundary.

    `to_publication_date` caps the window at today. OpenAlex carries future publication dates
    (ahead-of-print and scheduled records), and the pipeline checkpoints the largest value of
    the incremental field it saw. Without the cap, a single work dated a year out pins the
    watermark a year into the future and every work published between now and then is silently
    skipped — permanently, because nothing ever lowers a watermark. Capping keeps the
    checkpoint at or below today; a future-dated work is picked up by the run that happens on
    or after its publication date instead.
    """
    clauses = []
    if base_filter and base_filter.strip():
        clauses.append(base_filter.strip())
    from_date = _as_date(from_publication_date)
    # Belt and braces: a watermark already past the cap (persisted before this cap existed, or
    # by a full refresh) would otherwise make every window empty and stay stuck forever.
    if from_date is not None and to_publication_date is not None and from_date > to_publication_date:
        from_date = to_publication_date
    if from_date is not None:
        clauses.append(f"from_publication_date:{from_date.isoformat()}")
    if to_publication_date is not None:
        clauses.append(f"to_publication_date:{to_publication_date.isoformat()}")
    return ",".join(clauses) or None


def build_ingested_at_filter(base_filter: Optional[str], from_ingested_at: Any = None) -> Optional[str]:
    """Combine the user's scoping filter with the incremental `ingested_at` bound for locations.

    The first incremental run has no watermark, so it sends no bound and also reads the older
    copies that have no `ingested_at`.
    """
    clauses = []
    if base_filter and base_filter.strip():
        clauses.append(base_filter.strip())
    from_date = _as_date(from_ingested_at)
    if from_date is not None:
        clauses.append(f"ingested_at:>{(from_date - INGESTED_AT_LOOKBACK).isoformat()}")
    return ",".join(clauses) or None


def get_resource(
    endpoint_config: OpenAlexEndpointConfig,
    entity_filter: Optional[str],
    should_use_incremental_field: bool,
) -> EndpointResource:
    params: dict[str, Any] = {
        "per_page": endpoint_config.page_size,
        # Seeds cursor pagination; the paginator replaces it with `meta.next_cursor` from
        # each response.
        "cursor": "*",
        "sort": endpoint_config.sort,
    }

    if should_use_incremental_field and endpoint_config.name == "locations":
        params["filter"] = {
            "type": "incremental",
            "cursor_path": "ingested_at",
            "initial_value": None,
            "convert": lambda last_value: build_ingested_at_filter(entity_filter, last_value),
        }
    elif should_use_incremental_field:
        # Pinned once per run rather than read per page: the filter has to stay identical for
        # the life of a cursor walk, and a long sync can cross midnight.
        cap = utc_today()
        params["filter"] = {
            "type": "incremental",
            "cursor_path": "publication_date",
            "initial_value": None,
            "convert": lambda last_value: build_filter(entity_filter, last_value, cap),
        }
    else:
        params["filter"] = build_filter(entity_filter)

    return {
        "name": endpoint_config.name,
        "table_name": endpoint_config.name,
        "write_disposition": {"disposition": "merge", "strategy": "upsert"}
        if should_use_incremental_field
        else "replace",
        "endpoint": {
            "path": endpoint_config.path,
            "data_selector": "results",
            # Every list response wraps its rows in `results`; a body without it is a shape
            # change, not an empty page.
            "data_selector_required": True,
            "params": params,
        },
        "table_format": "delta",
    }


def _with_short_id(collection: dict[str, Any]) -> dict[str, Any]:
    # The parent `id` is `https://openalex.org/collections/col_…`, and the fan-out binds the path
    # with `str.format`, which applies no escaping. The short form is accepted in every path.
    return {**collection, "short_id": str(collection["id"]).rsplit("/", 1)[-1]}


def _source_response(
    endpoint_config: OpenAlexEndpointConfig,
    items: Callable[[], Iterable[Any]],
    column_hints: Optional[dict[str, Any]] = None,
) -> SourceResponse:
    return SourceResponse(
        name=endpoint_config.name,
        items=items,
        primary_keys=list(endpoint_config.primary_keys),
        column_hints=column_hints,
        # Only `works` can be sorted on the incremental field, so it is the only endpoint whose
        # arrival order we can assert. The rest arrive in the API's undocumented cursor order.
        sort_mode="asc" if endpoint_config.sort else None,
        partition_count=1 if endpoint_config.partition_key else None,
        partition_size=1 if endpoint_config.partition_key else None,
        partition_mode="datetime" if endpoint_config.partition_key else None,
        partition_format="month" if endpoint_config.partition_key else None,
        partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
        chunk_size=LARGE_ROW_CHUNK_SIZE if endpoint_config.large_rows else None,
        chunk_size_bytes=LARGE_ROW_CHUNK_SIZE_BYTES if endpoint_config.large_rows else None,
    )


def openalex_source(
    api_key: str,
    endpoint: str,
    entity_filter: Optional[str],
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[OpenAlexResumeConfig],
    db_incremental_field_last_value: Optional[Any],
    should_use_incremental_field: bool = False,
) -> SourceResponse:
    endpoint_config = OPENALEX_ENDPOINTS[endpoint]

    client_config: ClientConfig = {
        "base_url": OPENALEX_BASE_URL,
        "auth": {
            "type": "api_key",
            "name": "api_key",
            "api_key": api_key,
            "location": "query",
        },
        "paginator": JSONResponseCursorPaginator(cursor_path="meta.next_cursor", cursor_param="cursor"),
    }

    resume_config: Optional[OpenAlexResumeConfig] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()

    if endpoint_config.fanout is not None:

        def save_fanout_checkpoint(state: Optional[dict[str, Any]]) -> None:
            if state:
                resumable_source_manager.save_state(OpenAlexResumeConfig(fanout_state=state))

        child = build_dependent_resource(
            endpoint_configs=OPENALEX_ENDPOINTS,
            child_endpoint=endpoint,
            fanout=endpoint_config.fanout,
            client_config=client_config,
            parent_endpoint_extra={"data_selector": "results", "data_selector_required": True},
            parent_data_map=_with_short_id,
            child_endpoint_extra={"data_selector": "results", "data_selector_required": True},
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            page_size_param="per_page",
            resume_hook=save_fanout_checkpoint,
            initial_paginator_state=resume_config.fanout_state if resume_config else None,
            resume_parent_pagination=True,
        )
        return _source_response(endpoint_config, lambda: child)

    config: RESTAPIConfig = {
        "client": client_config,
        "resources": [get_resource(endpoint_config, entity_filter, should_use_incremental_field)],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resume_config is not None and resume_config.cursor:
        initial_paginator_state = {"cursor": resume_config.cursor}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state and state.get("cursor"):
            resumable_source_manager.save_state(OpenAlexResumeConfig(cursor=str(state["cursor"])))

    resource = rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value if should_use_incremental_field else None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return _source_response(endpoint_config, lambda: resource, resource.column_hints)


def _probe(session: requests.Session, path: str, params: dict[str, str]) -> Optional[requests.Response]:
    # The API key travels in the query string, and a `requests` error repeats the full URL in its
    # message. Returning `None` keeps that message, and so the key, out of the caller's error report.
    try:
        return session.get(f"{OPENALEX_BASE_URL}{path}", params=params, timeout=REQUEST_TIMEOUT_SECONDS)
    except requests.RequestException:
        return None


PERSONAL_KEY_REQUIRED_MESSAGE = (
    "This table needs a personal OpenAlex API key, because organization keys can't read collections. "
    "Create a personal key at openalex.org/settings/api and reconnect."
)


def collections_access_error(api_key: str) -> Optional[str]:
    """The reason the key can't read the collections routes, or None.

    Only a 401 or 403 is a denial. A network error or a 5xx says nothing about the key, so the table
    stays selectable and the sync reports the real problem.
    """
    session = make_tracked_session(redact_values=(api_key,))
    response = _probe(session, "/collections", {"per_page": "1", "api_key": api_key})
    if response is not None and response.status_code in (401, 403):
        return PERSONAL_KEY_REQUIRED_MESSAGE
    return None


def validate_credentials(api_key: str, filters: dict[str, Optional[str]]) -> tuple[bool, Optional[str]]:
    """Probe the API key, then each configured filter expression.

    `/domains` is the cheapest list endpoint (four rows). Filters are checked against their own
    entity because OpenAlex rejects an unknown filter field with a 400 and names it, which is a
    far better setup-time error than a sync that fails on its first page.
    """
    session = make_tracked_session(redact_values=(api_key,))

    probe_params: dict[str, str] = {"per_page": "1", "api_key": api_key}

    response = _probe(session, "/domains", probe_params)
    if response is None:
        return False, unreachable_vendor_message("OpenAlex")
    if response.status_code in (401, 403):
        return False, "Invalid OpenAlex API key"
    if not response.ok:
        return False, f"OpenAlex API returned {response.status_code}"

    for endpoint, entity_filter in filters.items():
        if not entity_filter or not entity_filter.strip():
            continue
        endpoint_config = OPENALEX_ENDPOINTS[endpoint]
        filter_response = _probe(session, endpoint_config.path, {**probe_params, "filter": entity_filter.strip()})
        if filter_response is None:
            return False, unreachable_vendor_message("OpenAlex")
        if filter_response.status_code == 400:
            return False, f"The {endpoint} filter is not a valid OpenAlex filter expression"
        if filter_response.status_code == 403:
            return False, f"The {endpoint} filter needs an OpenAlex plan your API key does not have"
        if not filter_response.ok:
            return False, f"OpenAlex API returned {filter_response.status_code} for the {endpoint} filter"

    return True, None
