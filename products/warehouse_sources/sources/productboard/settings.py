from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    SortMode,
)


@dataclass(frozen=True)
class ProductboardEndpointConfig:
    name: str
    path: str
    # Set for endpoints served by the generic `/entities` resource; the value is the
    # `type[]` query param Productboard expects (e.g. "feature", "component").
    entity_type: Optional[str] = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Stable, immutable datetime field used for partitioning. Never use `updatedAt`.
    partition_key: Optional[str] = None
    sort_mode: Optional[SortMode] = "asc"
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Maps an incremental field name to the server-side filter query param that
    # actually filters on it (only the notes endpoint exposes such filters).
    incremental_param_map: dict[str, str] = field(default_factory=dict)
    default_incremental_field: Optional[str] = None
    # `date` for filters that take a calendar date (YYYY-MM-DD) rather than a date-time.
    incremental_param_format: Literal["datetime", "date"] = "datetime"
    fanout: Optional[DependentEndpointConfig] = None
    # Productboard sets the page size server-side; the fan-out helper only reads this when it is
    # given a page-size param, which this source never passes.
    page_size: int = 0
    # Relationship rows carry their other end as a nested `target` object to lift into columns.
    flatten_target: bool = False

    @property
    def supports_incremental(self) -> bool:
        return bool(self.incremental_param_map)


_DATETIME = IncrementalFieldType.DateTime
_DATE = IncrementalFieldType.Date


def _datetime_field(name: str) -> IncrementalField:
    return {"label": name, "type": _DATETIME, "field": name, "field_type": _DATETIME}


# Notes are the only Productboard resource exposing server-side timestamp filters
# (`createdFrom` / `updatedFrom`). The list is sorted by creation date newest-first
# and there is no sort parameter, so we read it descending.
_NOTES = ProductboardEndpointConfig(
    name="notes",
    path="/notes",
    partition_key="createdAt",
    sort_mode="desc",
    incremental_fields=[_datetime_field("createdAt"), _datetime_field("updatedAt")],
    incremental_param_map={"createdAt": "createdFrom", "updatedAt": "updatedFrom"},
    default_incremental_field="updatedAt",
)


def _entity_endpoint(name: str, entity_type: str) -> ProductboardEndpointConfig:
    # Entity responses carry top-level `id`, `createdAt` and `updatedAt`, but the
    # `/entities` list endpoint exposes no timestamp filter, so these are full-refresh
    # only. `createdAt` is immutable, so it's a safe partition key.
    return ProductboardEndpointConfig(
        name=name,
        path="/entities",
        entity_type=entity_type,
        partition_key="createdAt",
    )


# Relationship rows have no id of their own: a relationship is unique per source, type and target.
# A parent deleted between the parent listing and its child fetch 404s, which is not an error here.
def _relationship_endpoint(
    name: str, path: str, parent_name: str, parent_columns: dict[str, str]
) -> ProductboardEndpointConfig:
    return ProductboardEndpointConfig(
        name=name,
        path=path,
        primary_keys=[parent_columns["id"], "type", "target_id"],
        flatten_target=True,
        fanout=DependentEndpointConfig(
            parent_name=parent_name,
            resolve_param="id",
            resolve_field="id",
            include_from_parent=list(parent_columns.keys()),
            parent_field_renames=parent_columns,
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    )


PRODUCTBOARD_ENDPOINTS: dict[str, ProductboardEndpointConfig] = {
    "features": _entity_endpoint("features", "feature"),
    "subfeatures": _entity_endpoint("subfeatures", "subfeature"),
    "components": _entity_endpoint("components", "component"),
    "products": _entity_endpoint("products", "product"),
    "initiatives": _entity_endpoint("initiatives", "initiative"),
    "objectives": _entity_endpoint("objectives", "objective"),
    "key_results": _entity_endpoint("key_results", "keyResult"),
    "releases": _entity_endpoint("releases", "release"),
    "release_groups": _entity_endpoint("release_groups", "releaseGroup"),
    "companies": _entity_endpoint("companies", "company"),
    "users": _entity_endpoint("users", "user"),
    "notes": _NOTES,
    # Members carry no documented top-level timestamp, so no partitioning.
    "members": ProductboardEndpointConfig(name="members", path="/members"),
    "teams": ProductboardEndpointConfig(name="teams", path="/teams", partition_key="createdAt"),
    # One row per entity type, defining its fields (custom fields, statuses and their options) and
    # allowed relationships. Keyed by type, since the configurations carry no id.
    "entity_configurations": ProductboardEndpointConfig(
        name="entity_configurations", path="/entities/configurations", primary_keys=["type"]
    ),
    "entity_relationships": _relationship_endpoint(
        "entity_relationships",
        "/entities/{id}/relationships",
        parent_name="entities",
        parent_columns={"id": "entity_id", "type": "entity_type"},
    ),
    "note_relationships": _relationship_endpoint(
        "note_relationships",
        "/notes/{id}/relationships",
        parent_name="notes",
        parent_columns={"id": "note_id"},
    ),
    # A member can belong to several teams, so a membership is unique per team and member.
    "team_members": ProductboardEndpointConfig(
        name="team_members",
        path="/teams/{id}/members",
        primary_keys=["team_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="teams",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "team_id"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    # One row per member per day. `dateFrom` filters on the day, but the order of the rows is not
    # documented, so the sort mode stays unset.
    "member_activities": ProductboardEndpointConfig(
        name="member_activities",
        path="/analytics/member-activities",
        primary_keys=["memberId", "date"],
        partition_key="date",
        sort_mode=None,
        incremental_fields=[{"label": "date", "type": _DATE, "field": "date", "field_type": _DATE}],
        incremental_param_map={"date": "dateFrom"},
        default_incremental_field="date",
        incremental_param_format="date",
    ),
}

# Fan-out parents that are not tables themselves. `entities` lists every entity type in one walk.
FANOUT_PARENT_ENDPOINTS: dict[str, ProductboardEndpointConfig] = {
    "entities": ProductboardEndpointConfig(name="entities", path="/entities"),
}

ENDPOINTS = tuple(PRODUCTBOARD_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in PRODUCTBOARD_ENDPOINTS.items()
}
