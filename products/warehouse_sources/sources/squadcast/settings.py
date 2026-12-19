from dataclasses import field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

# How each endpoint is iterated. Squadcast mixes several pagination styles across its API
# versions, so the transport dispatches on this instead of hardcoding per-endpoint branches:
# - "none": a single request returns the full list (no pagination params).
# - "offset": 0-based `offset`/`limit` params with a `meta.total` counter (SLOs).
# - "cursor": `pageSize`/`cursor` params with a `pageInfo.nextCursor` reference (v4 schedules).
# - "incident_export": required `start_time`/`end_time` window, chunked client-side (incidents).
# - "postmortems": required `fromDate`/`toDate`/`limit` window, single request per team.
# - "schedule_rotations": walks each team's v4 schedules and lists the rotations of every schedule.
# - "audit_logs": required `startDate`/`endDate` date window, chunked client-side, with
#   `pageNumber`/`pageSize` pages and a `metadata.totalCount` counter inside each window.
# - "incident_children": walks the incident export windows and reads one child list per incident.
# - "schedule_overrides": walks each team's v4 schedules and pages the overrides of every schedule.
PaginationStyle = Literal[
    "none",
    "offset",
    "cursor",
    "incident_export",
    "postmortems",
    "schedule_rotations",
    "audit_logs",
    "incident_children",
    "schedule_overrides",
]


@frozen
class SquadcastEndpointConfig:
    path: str  # Path under the regional API base URL, e.g. "/v3/services"
    pagination: PaginationStyle = "none"
    # Query param carrying the team id for team-scoped endpoints ("owner_id" on v3,
    # "teamID" on v4). None means the endpoint is org-level and needs no fan-out.
    team_param: Optional[str] = None
    # Keys to walk in the response body to reach the list of rows.
    envelope: tuple[str, ...] = ("data",)
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: Optional[str] = None  # Stable datetime field used to partition (never a mutable field)
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Credential-bearing row fields dropped before rows are yielded, so live keys never
    # land in warehouse tables readable by any PostHog user.
    sensitive_fields: tuple[str, ...] = ()
    # Extra incident export filters for "incident_children" endpoints, as (param, value) pairs.
    export_filters: tuple[tuple[str, str], ...] = ()
    # False for tables a new source does not sync until the user turns them on.
    sync_by_default: bool = True


_CREATED_AT_INCREMENTAL: list[IncrementalField] = [
    {
        "label": "created_at",
        "type": IncrementalFieldType.DateTime,
        "field": "created_at",
        "field_type": IncrementalFieldType.DateTime,
    },
]

_TIMESTAMP_INCREMENTAL: list[IncrementalField] = [
    {
        "label": "timestamp",
        "type": IncrementalFieldType.DateTime,
        "field": "timestamp",
        "field_type": IncrementalFieldType.DateTime,
    },
]

# Stamped onto incident child rows from the parent incident.
_INCIDENT_CREATED_AT_INCREMENTAL: list[IncrementalField] = [
    {
        "label": "incident_created_at",
        "type": IncrementalFieldType.DateTime,
        "field": "incident_created_at",
        "field_type": IncrementalFieldType.DateTime,
    },
]


SQUADCAST_ENDPOINTS: dict[str, SquadcastEndpointConfig] = {
    "incidents": SquadcastEndpointConfig(
        # The API has no plain incident list endpoint; the JSON export is the documented way to
        # pull incidents in bulk. Its required `start_time`/`end_time` filters key on creation
        # time, which gives us a genuine server-side incremental window. Status changes to
        # incidents created before the cursor are only picked up by a full refresh.
        path="/v3/incidents/export",
        pagination="incident_export",
        team_param="owner_id",
        partition_key="created_at",
        incremental_fields=_CREATED_AT_INCREMENTAL,
    ),
    "postmortems": SquadcastEndpointConfig(
        path="/v3/incidents/postmortem",
        pagination="postmortems",
        team_param="owner_id",
        partition_key="created_at",
        incremental_fields=_CREATED_AT_INCREMENTAL,
    ),
    "services": SquadcastEndpointConfig(
        path="/v3/services",
        team_param="owner_id",
        # `api_key` is the live key alert sources use to send events to the service.
        sensitive_fields=("api_key",),
    ),
    "escalation_policies": SquadcastEndpointConfig(
        # The endpoint documents optional `page_number`/`page_size` params, but their base
        # (0 vs 1) is undocumented and per-team policy counts are small, so we make a single
        # unpaginated request and warn if `meta.total_count` reports more rows than returned.
        path="/v3/escalation-policies",
        team_param="owner_id",
    ),
    "schedules": SquadcastEndpointConfig(
        path="/v4/schedules",
        pagination="cursor",
        team_param="teamID",
    ),
    "schedule_rotations": SquadcastEndpointConfig(
        path="/v4/schedules/{schedule_id}/rotations",
        pagination="schedule_rotations",
        team_param="teamID",
        # Rotation ids are only documented as unique within their schedule.
        primary_keys=("scheduleID", "id"),
    ),
    "runbooks": SquadcastEndpointConfig(
        path="/v3/runbooks",
        team_param="owner_id",
    ),
    "slos": SquadcastEndpointConfig(
        path="/v3/slo",
        pagination="offset",
        team_param="owner_id",
        envelope=("data", "slos"),
    ),
    "squads": SquadcastEndpointConfig(
        # The response carries `pageInfo`, but the endpoint documents no page size or cursor
        # params, so we make one request per team and warn if `pageInfo.hasNext` is set.
        path="/v4/squads",
        team_param="owner_id",
    ),
    "users": SquadcastEndpointConfig(
        path="/v3/users",
    ),
    "teams": SquadcastEndpointConfig(
        path="/v3/teams",
    ),
    "audit_logs": SquadcastEndpointConfig(
        # Org-level. The required `startDate` filter keys on the log's own `timestamp` at day
        # granularity, so incremental runs re-read the watermark's day and merge dedupes on `id`.
        path="/v3/audit-logs",
        pagination="audit_logs",
        partition_key="timestamp",
        incremental_fields=_TIMESTAMP_INCREMENTAL,
    ),
    # The incident child tables are off by default: each sync reads one child list per exported
    # incident. Notes and responders are added while an incident is open, after its creation, so an
    # incremental run reads again the incidents of a lookback before its stored source cursor
    # (INCIDENT_CHILD_LOOKBACK_DAYS), and merge dedupes them. A child added to an older incident
    # appears after a full refresh.
    "incident_notes": SquadcastEndpointConfig(
        # The export's `notes=present` filter keeps the fan-out to incidents with notes.
        path="/v3/incidents/{incident_id}/warroom",
        pagination="incident_children",
        team_param="owner_id",
        export_filters=(("notes", "present"),),
        primary_keys=("incident_id", "id"),
        partition_key="created_at",
        incremental_fields=_INCIDENT_CREATED_AT_INCREMENTAL,
        sync_by_default=False,
    ),
    "incident_additional_responders": SquadcastEndpointConfig(
        # A responder id is a user or squad id, so it repeats across incidents.
        path="/v3/incidents/{incident_id}/additional-responders",
        pagination="incident_children",
        team_param="owner_id",
        envelope=("data", "additional_responders"),
        primary_keys=("incident_id", "type", "id"),
        partition_key="incident_created_at",
        incremental_fields=_INCIDENT_CREATED_AT_INCREMENTAL,
        sync_by_default=False,
    ),
    "schedule_overrides": SquadcastEndpointConfig(
        # Full refresh: the required `startTime`/`endTime` filter keys on when the override
        # applies, not on when it was changed.
        path="/v4/schedules/{schedule_id}/overrides",
        pagination="schedule_overrides",
        team_param="teamID",
        # Override ids are only documented within their schedule.
        primary_keys=("scheduleID", "id"),
    ),
}

ENDPOINTS = tuple(SQUADCAST_ENDPOINTS.keys())
