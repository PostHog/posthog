"""Fetchers for HubSpot's tables that are not CRM objects: pipelines, pipeline stages, property
definitions, owners, conversation threads, teams, marketing campaigns, marketing events, audit logs
and blog posts.

These are not CRM objects — they have no `properties` envelope and no `/search` endpoint — so they
reuse `helpers.fetch_data` for auth refresh, retries and paging. Most have no server-side timestamp
filter and are always a full refresh. The fetchers in `INCREMENTAL_METADATA_FETCHERS` take a lower
bound that the list endpoint filters on.

Rows are flattened to a fixed column set (`HubspotMetadataEndpointConfig.columns`): missing fields
are backfilled with None so an optional field a portal never sets can't shift the table's schema
between syncs, and nested values are JSON-encoded so a heterogeneous `metadata` blob can't produce
a different PyArrow struct per batch.
"""

import json
from collections.abc import Iterator
from typing import Any

import requests
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.hubspot.helpers import fetch_data
from products.warehouse_sources.sources.hubspot.scopes import HubspotForbiddenError
from products.warehouse_sources.sources.hubspot.settings import (
    CAMPAIGN_PROPERTIES,
    HUBSPOT_ENDPOINTS,
    HUBSPOT_METADATA_ENDPOINTS,
    PIPELINE_OBJECT_TYPES,
    apply_crm_api_version,
    audit_logs_path,
    blog_posts_path,
    conversation_threads_path,
    marketing_campaigns_path,
    marketing_events_path,
    teams_path,
)

# A portal that hasn't enabled an object answers 404 for that object type only. An object the
# grant cannot read answers 403, which `HubspotForbiddenError` carries instead.
_SKIPPABLE_STATUSES = (404,)


def _normalize_row(row: dict[str, Any], columns: list[str]) -> dict[str, Any]:
    normalized = {k: json.dumps(v) if isinstance(v, dict | list) else v for k, v in row.items()}
    for column in columns:
        normalized.setdefault(column, None)
    return normalized


def _iter_pages(
    path: str,
    api_key: str,
    refresh_token: str,
    source_id: str | None,
    logger: FilteringBoundLogger,
    *,
    skip_forbidden: bool = False,
    params: dict[str, Any] | None = None,
    follow_after_cursor: bool = False,
    unwrap_properties: bool = True,
) -> Iterator[list[dict[str, Any]]]:
    try:
        yield from fetch_data(
            path,
            api_key,
            refresh_token,
            params=params,
            source_id=source_id,
            follow_after_cursor=follow_after_cursor,
            unwrap_properties=unwrap_properties,
        )
    except HubspotForbiddenError:
        # A fan-out reads one path per object type, so an object the portal cannot read must not
        # fail the whole table. A single-endpoint table keeps the 403: nothing is left to sync,
        # and the customer must know to reconnect.
        if not skip_forbidden:
            raise
        logger.warning(f"Hubspot: skipping {path} (status=403); the portal cannot read it")
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status in _SKIPPABLE_STATUSES:
            logger.warning(f"Hubspot: skipping {path} (status={status}); the portal cannot read it")
            return
        raise


def get_pipelines_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["pipelines"].columns
    for object_type in PIPELINE_OBJECT_TYPES:
        path = apply_crm_api_version(f"/crm/v3/pipelines/{object_type}", api_version)
        for page in _iter_pages(path, api_key, refresh_token, source_id, logger, skip_forbidden=True):
            # `stages` is dropped here — it is the pipeline_stages table.
            yield [
                _normalize_row({**{k: v for k, v in p.items() if k != "stages"}, "object_type": object_type}, columns)
                for p in page
            ]


def get_pipeline_stages_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["pipeline_stages"].columns
    for object_type in PIPELINE_OBJECT_TYPES:
        path = apply_crm_api_version(f"/crm/v3/pipelines/{object_type}", api_version)
        for page in _iter_pages(path, api_key, refresh_token, source_id, logger, skip_forbidden=True):
            rows = [
                _normalize_row({**stage, "object_type": object_type, "pipeline_id": pipeline.get("id")}, columns)
                for pipeline in page
                for stage in pipeline.get("stages") or []
            ]
            if rows:
                yield rows


def get_properties_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["properties"].columns
    for object_type in HUBSPOT_ENDPOINTS:
        path = apply_crm_api_version(f"/crm/v3/properties/{object_type}", api_version)
        for page in _iter_pages(path, api_key, refresh_token, source_id, logger, skip_forbidden=True):
            yield [_normalize_row({**p, "object_type": object_type}, columns) for p in page]


def get_owners_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["owners"].columns
    path = apply_crm_api_version("/crm/v3/owners", api_version)
    for page in _iter_pages(path, api_key, refresh_token, source_id, logger):
        yield [_normalize_row(owner, columns) for owner in page]


def get_conversation_threads_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["conversation_threads"].columns
    for page in _iter_pages(
        conversation_threads_path(api_version),
        api_key,
        refresh_token,
        source_id,
        logger,
        # Without it HubSpot leaves out `threadAssociations`; it does not filter the threads.
        params={"limit": 100, "association": "TICKET"},
        follow_after_cursor=True,
    ):
        yield [_normalize_row(thread, columns) for thread in page]


def get_teams_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["teams"].columns
    # The teams list has no paging: one response holds every team.
    for page in _iter_pages(teams_path(api_version), api_key, refresh_token, source_id, logger):
        yield [_normalize_row(team, columns) for team in page]


def get_marketing_campaigns_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["marketing_campaigns"].columns
    for page in _iter_pages(
        marketing_campaigns_path(api_version),
        api_key,
        refresh_token,
        source_id,
        logger,
        params={"limit": 100, "properties": ",".join(CAMPAIGN_PROPERTIES)},
        # HubSpot documents a relative `paging.next.link`, so page on the `after` cursor.
        follow_after_cursor=True,
        unwrap_properties=False,
    ):
        yield [
            _normalize_row(
                {**(campaign.get("properties") or {}), **{k: v for k, v in campaign.items() if k != "properties"}},
                columns,
            )
            for campaign in page
        ]


def get_marketing_events_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["marketing_events"].columns
    for page in _iter_pages(
        marketing_events_path(api_version),
        api_key,
        refresh_token,
        source_id,
        logger,
        params={"limit": 100},
        follow_after_cursor=True,
        unwrap_properties=False,
    ):
        yield [_normalize_row(event, columns) for event in page]


def get_audit_logs_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
    incremental_start: str | None = None,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["audit_logs"].columns
    params: dict[str, Any] = {"limit": 100}
    if incremental_start is not None:
        params["occurredAfter"] = incremental_start
    for page in _iter_pages(
        audit_logs_path(api_version),
        api_key,
        refresh_token,
        source_id,
        logger,
        params=params,
        follow_after_cursor=True,
        unwrap_properties=False,
    ):
        rows = []
        for entry in page:
            acting_user = entry.get("actingUser") or {}
            row = {k: v for k, v in entry.items() if k != "actingUser"}
            row["actingUserId"] = acting_user.get("userId")
            row["actingUserEmail"] = acting_user.get("userEmail")
            rows.append(_normalize_row(row, columns))
        yield rows


def get_blog_posts_rows(
    api_key: str,
    refresh_token: str,
    logger: FilteringBoundLogger,
    source_id: str | None,
    api_version: str,
    incremental_start: str | None = None,
) -> Iterator[list[dict[str, Any]]]:
    columns = HUBSPOT_METADATA_ENDPOINTS["blog_posts"].columns
    params: dict[str, Any] = {"limit": 100}
    if incremental_start is not None:
        params["updatedAfter"] = incremental_start
    for page in _iter_pages(
        blog_posts_path(api_version),
        api_key,
        refresh_token,
        source_id,
        logger,
        params=params,
        follow_after_cursor=True,
        unwrap_properties=False,
    ):
        # Projected, not only backfilled: a post also carries its access password.
        yield [_normalize_row({column: post.get(column) for column in columns}, columns) for post in page]


METADATA_FETCHERS = {
    "pipelines": get_pipelines_rows,
    "pipeline_stages": get_pipeline_stages_rows,
    "properties": get_properties_rows,
    "owners": get_owners_rows,
    "conversation_threads": get_conversation_threads_rows,
    "teams": get_teams_rows,
    "marketing_campaigns": get_marketing_campaigns_rows,
    "marketing_events": get_marketing_events_rows,
}

# Each takes `incremental_start`, an ISO 8601 lower bound, or None for a full read.
INCREMENTAL_METADATA_FETCHERS = {
    "audit_logs": get_audit_logs_rows,
    "blog_posts": get_blog_posts_rows,
}
