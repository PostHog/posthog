from dataclasses import field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, frozen

PaginationStyle = Literal["cursor", "single_page"]

# task.list, artifact.list, device.list and usage.list take `limit` from 1 to 100.
PAGE_SIZE = 100
# project.listFiles takes `limit` from 1 to 200.
PROJECT_FILES_PAGE_SIZE = 200


@frozen
class ManusEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    pagination: PaginationStyle = "single_page"
    page_size: int = PAGE_SIZE
    params: dict[str, Any] = field(default_factory=dict)
    # Manus sends every timestamp as Unix seconds. Only creation times never change.
    partition_key: Optional[str] = None
    # No Manus list filters on a timestamp on the server, so every table is a full refresh.
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # False when Manus leaves out `data` for an empty list.
    data_required: bool = True
    fanout: Optional[DependentEndpointConfig] = None

    @property
    def default_incremental_field(self) -> Optional[str]:
        return self.incremental_fields[0]["field"] if self.incremental_fields else None


MANUS_ENDPOINTS: dict[str, ManusEndpointConfig] = {
    config.name: config
    for config in [
        ManusEndpointConfig(
            name="tasks",
            path="/task.list",
            primary_keys=["id"],
            pagination="cursor",
            # Oldest first by creation time, so a task made during the walk lands on a later page.
            params={"order": "asc"},
            partition_key="created_at",
        ),
        ManusEndpointConfig(
            name="projects",
            path="/project.list",
            primary_keys=["id"],
            partition_key="created_at",
        ),
        ManusEndpointConfig(
            name="project_files",
            # The resolve param binds into the path, so the project id goes in the path's query string.
            path="/project.listFiles?project_id={project_id}",
            # File ids are not documented as unique across projects.
            primary_keys=["project_id", "id"],
            pagination="cursor",
            page_size=PROJECT_FILES_PAGE_SIZE,
            data_required=False,
            fanout=DependentEndpointConfig(
                parent_name="projects",
                resolve_param="project_id",
                resolve_field="id",
                include_from_parent=["id"],
                parent_field_renames={"id": "project_id"},
            ),
        ),
        ManusEndpointConfig(
            name="agents",
            path="/agent.list",
            primary_keys=["id"],
        ),
        ManusEndpointConfig(
            name="skills",
            path="/skill.list",
            primary_keys=["id"],
            partition_key="created_at",
        ),
        ManusEndpointConfig(
            name="artifacts",
            path="/artifact.list",
            primary_keys=["id"],
            pagination="cursor",
        ),
        ManusEndpointConfig(
            name="connectors",
            path="/connector.list",
            primary_keys=["id"],
        ),
        ManusEndpointConfig(
            name="devices",
            path="/device.list",
            primary_keys=["device_id"],
            pagination="cursor",
        ),
        ManusEndpointConfig(
            name="webhooks",
            path="/webhook.list",
            primary_keys=["id"],
            partition_key="created_at",
        ),
        ManusEndpointConfig(
            name="usage_records",
            path="/usage.list",
            # One row is one task and change type. `created_at` is the time of the latest change, and
            # it tells apart grants that have no task.
            primary_keys=["task_id", "type", "created_at"],
            pagination="cursor",
        ),
    ]
}

ENDPOINTS = tuple(MANUS_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in MANUS_ENDPOINTS.items()
}
