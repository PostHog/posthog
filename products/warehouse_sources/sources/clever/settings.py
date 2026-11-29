from dataclasses import field
from typing import Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    frozen,
)

CLEVER_API_VERSION_V3_0 = "v3.0"
CLEVER_API_VERSION_V3_1 = "v3.1"

# Clever selects the API version by the first URL path segment.
CLEVER_BASE_URLS: dict[str, str] = {
    CLEVER_API_VERSION_V3_0: "https://api.clever.com/v3.0",
    CLEVER_API_VERSION_V3_1: "https://api.clever.com/v3.1",
}

# Clever's documented maximum page size (the default is 100 if omitted); requesting the max
# means fewer round trips for a full district roster sync.
CLEVER_PAGE_SIZE = 10000
# A fan-out checkpoint lists the finished parents of the last two parent pages, so a smaller parent
# page keeps each checkpoint small.
CLEVER_FANOUT_PARENT_PAGE_SIZE = 500

# Clever's event ids are ObjectIDs returned oldest-to-newest by /events, so the id itself
# doubles as a stable incremental cursor for that endpoint (see clever.py).
_EVENTS_INCREMENTAL_FIELD = "id"


@frozen
class CleverEndpointConfig:
    name: str
    path: str
    extra_params: dict[str, str] = field(default_factory=dict)
    incremental: bool = False
    # Stable creation timestamp to partition on. Left unset for endpoints whose object has no
    # `created`/`last_modified` field (Districts, Courses, Terms), per Clever's data model docs.
    partition_key: Optional[str] = None
    # Set for tables read once per parent row. The parent id lands in `parent_key`, which joins the
    # child's own `id` in the primary key, because one child row can belong to many parents.
    fanout: Optional[DependentEndpointConfig] = None
    parent_key: Optional[str] = None
    page_size: int = CLEVER_PAGE_SIZE
    default_incremental_field: Optional[str] = None

    @property
    def primary_keys(self) -> list[str]:
        return [self.parent_key, "id"] if self.parent_key else ["id"]

    @property
    def incremental_fields(self) -> list[IncrementalField]:
        if not self.incremental:
            return []
        return [
            {
                "label": _EVENTS_INCREMENTAL_FIELD,
                "type": IncrementalFieldType.ObjectID,
                "field": _EVENTS_INCREMENTAL_FIELD,
                "field_type": IncrementalFieldType.ObjectID,
            }
        ]


CLEVER_ENDPOINTS: dict[str, CleverEndpointConfig] = {
    "Districts": CleverEndpointConfig(name="Districts", path="/districts"),
    "Schools": CleverEndpointConfig(name="Schools", path="/schools", partition_key="created"),
    "Users": CleverEndpointConfig(name="Users", path="/users", partition_key="created"),
    "Sections": CleverEndpointConfig(name="Sections", path="/sections", partition_key="created"),
    "Courses": CleverEndpointConfig(name="Courses", path="/courses"),
    "Terms": CleverEndpointConfig(name="Terms", path="/terms"),
    # Clever has no dedicated contacts/guardians endpoint - they're users with the `contact`
    # role, listed via the documented `role` filter on /users.
    "Contacts": CleverEndpointConfig(
        name="Contacts", path="/users", extra_params={"role": "contact"}, partition_key="created"
    ),
    # Delta feed of created/updated/deleted events across every record type. Clever retains
    # only 30 days of events, so a sync gap longer than that needs a full re-sync of the
    # entity endpoints above to catch up.
    "Events": CleverEndpointConfig(name="Events", path="/events", incremental=True, partition_key="created"),
    "Resources": CleverEndpointConfig(name="Resources", path="/resources", partition_key="created"),
    # Resource objects carry their own `resource_id` (the app's id for the resource), so the parent
    # columns follow Clever's naming for related ids (`district`, `school`, `course`) to avoid a clash.
    "ResourceUsers": CleverEndpointConfig(
        name="ResourceUsers",
        path="/resources/{id}/users",
        partition_key="created",
        fanout=DependentEndpointConfig(
            parent_name="Resources",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "resource"},
            # A parent deleted after the parent page was listed answers 404. Read it as an empty child.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
        parent_key="resource",
    ),
    "CourseResources": CleverEndpointConfig(
        name="CourseResources",
        path="/courses/{id}/resources",
        partition_key="created",
        fanout=DependentEndpointConfig(
            parent_name="Courses",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "course"},
            # A parent deleted after the parent page was listed answers 404. Read it as an empty child.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
        parent_key="course",
    ),
    "SectionResources": CleverEndpointConfig(
        name="SectionResources",
        path="/sections/{id}/resources",
        partition_key="created",
        fanout=DependentEndpointConfig(
            parent_name="Sections",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "section"},
            # A parent deleted after the parent page was listed answers 404. Read it as an empty child.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
        parent_key="section",
    ),
}


def clever_base_url(api_version: str) -> str:
    try:
        return CLEVER_BASE_URLS[api_version]
    except KeyError:
        raise ValueError(f"Unsupported Clever API version: {api_version}")


ENDPOINTS = tuple(CLEVER_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in CLEVER_ENDPOINTS.items()
}
