from dataclasses import dataclass, field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    ResponseAction,
    SortMode,
)

# Capsule caps perPage at 100; always request the max to minimize round-trips.
PAGE_SIZE = 100

# A parent deleted between the parent listing and the child fetch 404s. Skip it rather than fail the fan-out.
_SKIP_MISSING_PARENT: list[ResponseAction] = [{"status_code": 404, "action": "ignore"}]


@dataclass(frozen=True)
class CapsuleCRMEndpointConfig:
    name: str
    path: str
    # Wrapper key the list response nests its array under (e.g. {"parties": [...]}).
    data_key: str
    incremental_fields: list[IncrementalField]
    # True only when Capsule exposes the server-side `?since=<ISO8601>` change filter for this
    # list endpoint (parties, opportunities, kases). Every other endpoint is full refresh.
    supports_since: bool = False
    # Stable creation timestamp used for datetime partitioning. None for small metadata
    # endpoints with no creation timestamp / not worth partitioning.
    partition_key: Optional[str] = None
    # Comma-separated `embed` values folded into each request to pull related data in one round-trip.
    embed: Optional[str] = None
    # Extra query params folded into every request for this endpoint.
    extra_params: dict[str, Any] = field(default_factory=dict)
    # Order rows arrive in. Capsule documents no ordering for most list endpoints; `entries` is the
    # one that explicitly returns newest first.
    sort_mode: SortMode = "asc"
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    should_sync_default: bool = True
    # Set for endpoints that are fetched once per row of a parent endpoint.
    fanout: Optional[DependentEndpointConfig] = None
    page_size: int = PAGE_SIZE

    @property
    def default_incremental_field(self) -> Optional[str]:
        return None


def _updated_at_incremental_fields() -> list[IncrementalField]:
    # `?since` filters by change date, so `updatedAt` is the only meaningful cursor.
    return [
        {
            "label": "updatedAt",
            "type": IncrementalFieldType.DateTime,
            "field": "updatedAt",
            "field_type": IncrementalFieldType.DateTime,
        },
    ]


CAPSULE_CRM_ENDPOINTS: dict[str, CapsuleCRMEndpointConfig] = {
    "parties": CapsuleCRMEndpointConfig(
        name="parties",
        path="/parties",
        data_key="parties",
        supports_since=True,
        partition_key="createdAt",
        embed="tags,fields,organisation",
        incremental_fields=_updated_at_incremental_fields(),
    ),
    "opportunities": CapsuleCRMEndpointConfig(
        name="opportunities",
        path="/opportunities",
        data_key="opportunities",
        supports_since=True,
        partition_key="createdAt",
        embed="tags,fields",
        incremental_fields=_updated_at_incremental_fields(),
    ),
    "kases": CapsuleCRMEndpointConfig(
        name="kases",
        path="/kases",
        data_key="kases",
        supports_since=True,
        partition_key="createdAt",
        embed="tags,fields",
        incremental_fields=_updated_at_incremental_fields(),
    ),
    "tasks": CapsuleCRMEndpointConfig(
        name="tasks",
        path="/tasks",
        data_key="tasks",
        partition_key="createdAt",
        incremental_fields=[],
    ),
    "users": CapsuleCRMEndpointConfig(
        name="users",
        path="/users",
        data_key="users",
        incremental_fields=[],
    ),
    "milestones": CapsuleCRMEndpointConfig(
        name="milestones",
        path="/milestones",
        data_key="milestones",
        incremental_fields=[],
    ),
    "pipelines": CapsuleCRMEndpointConfig(
        name="pipelines",
        path="/pipelines",
        data_key="pipelines",
        incremental_fields=[],
    ),
    "categories": CapsuleCRMEndpointConfig(
        name="categories",
        path="/categories",
        data_key="categories",
        incremental_fields=[],
    ),
    "lost_reasons": CapsuleCRMEndpointConfig(
        name="lost_reasons",
        path="/lostreasons",
        data_key="lostReasons",
        incremental_fields=[],
    ),
    "entries": CapsuleCRMEndpointConfig(
        name="entries",
        path="/entries",
        data_key="entries",
        partition_key="createdAt",
        # `listEntriesByDate` omits the associations and the creator/type lookups unless they are
        # embedded, and without them a row cannot be joined back to the record it belongs to.
        embed="party,kase,opportunity,creator,activityType",
        # Documented as "descending order starting with the most recent entry date first".
        sort_mode="desc",
        incremental_fields=[],
    ),
    "boards": CapsuleCRMEndpointConfig(
        name="boards",
        path="/boards",
        data_key="boards",
        # `status` defaults to `active`, which would drop archived boards that historic projects
        # still point at.
        extra_params={"status": "all"},
        incremental_fields=[],
    ),
    "stages": CapsuleCRMEndpointConfig(
        name="stages",
        path="/stages",
        data_key="stages",
        # Same reasoning as boards: a stage on an archived board still needs to resolve.
        extra_params={"status": "all", "includeOnDeletedBoard": "true"},
        incremental_fields=[],
    ),
    "party_tags": CapsuleCRMEndpointConfig(
        name="party_tags",
        path="/parties/tags",
        data_key="tags",
        incremental_fields=[],
    ),
    "opportunity_tags": CapsuleCRMEndpointConfig(
        name="opportunity_tags",
        path="/opportunities/tags",
        data_key="tags",
        incremental_fields=[],
    ),
    "kase_tags": CapsuleCRMEndpointConfig(
        name="kase_tags",
        path="/kases/tags",
        data_key="tags",
        incremental_fields=[],
    ),
    "party_field_definitions": CapsuleCRMEndpointConfig(
        name="party_field_definitions",
        path="/parties/fields/definitions",
        data_key="definitions",
        incremental_fields=[],
    ),
    "opportunity_field_definitions": CapsuleCRMEndpointConfig(
        name="opportunity_field_definitions",
        path="/opportunities/fields/definitions",
        data_key="definitions",
        incremental_fields=[],
    ),
    "kase_field_definitions": CapsuleCRMEndpointConfig(
        name="kase_field_definitions",
        path="/kases/fields/definitions",
        data_key="definitions",
        incremental_fields=[],
    ),
    "teams": CapsuleCRMEndpointConfig(
        name="teams",
        path="/teams",
        data_key="teams",
        # Team rows carry no members by default; the memberships are what tie a user to a team.
        embed="memberships",
        incremental_fields=[],
    ),
    "goals": CapsuleCRMEndpointConfig(
        name="goals",
        path="/goals",
        data_key="goals",
        incremental_fields=[],
    ),
    "track_definitions": CapsuleCRMEndpointConfig(
        name="track_definitions",
        path="/trackdefinitions",
        data_key="trackDefinitions",
        incremental_fields=[],
    ),
    "goal_periods": CapsuleCRMEndpointConfig(
        name="goal_periods",
        path="/goals/{goal_id}/periods",
        data_key="goalPeriods",
        # Period ids are only documented per goal, so the goal id is part of the key.
        primary_keys=["goal_id", "id"],
        incremental_fields=[],
        fanout=DependentEndpointConfig(
            parent_name="goals",
            resolve_param="goal_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "goal_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
    "opportunity_additional_parties": CapsuleCRMEndpointConfig(
        name="opportunity_additional_parties",
        path="/opportunities/{opportunity_id}/parties",
        data_key="parties",
        partition_key="createdAt",
        # One party can be an additional contact on many opportunities.
        primary_keys=["opportunity_id", "id"],
        incremental_fields=[],
        # One request per opportunity, so an account opts in rather than paying for it by default.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="opportunities",
            resolve_param="opportunity_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "opportunity_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
    "kase_additional_parties": CapsuleCRMEndpointConfig(
        name="kase_additional_parties",
        path="/kases/{kase_id}/parties",
        data_key="parties",
        partition_key="createdAt",
        primary_keys=["kase_id", "id"],
        incremental_fields=[],
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="kases",
            resolve_param="kase_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "kase_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
}

ENDPOINTS = tuple(CAPSULE_CRM_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in CAPSULE_CRM_ENDPOINTS.items()
}

SHOULD_SYNC_DEFAULT: dict[str, bool] = {
    name: config.should_sync_default for name, config in CAPSULE_CRM_ENDPOINTS.items()
}
