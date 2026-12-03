from collections.abc import Callable
from dataclasses import field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen


@frozen
class NorthflankEndpointConfig:
    name: str
    # Path relative to the API base. Fan-out children use a `{project_id}` placeholder.
    path: str
    # Key inside the response `data` object that holds the row array (e.g. `data.projects`).
    data_key: str
    # Whether the endpoint is queried once per project (fan-out) rather than once globally.
    fan_out_over_projects: bool = False
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Stable creation-time field for datetime partitioning. Objects without one ship unpartitioned.
    partition_key: Optional[str] = None
    # Endpoint to fan out over (e.g. a job's runs, or the nodes of an account-level cluster). The
    # path then also carries a `{parent_id}` placeholder, filled from each parent row's `id`.
    parent: Optional[str] = None
    # Column the parent id is injected under on child rows.
    parent_id_key: Optional[str] = None
    # Skips parents the child endpoint does not apply to.
    include_parent: Optional[Callable[[dict[str, Any]], bool]] = None
    # Values for a `{stage}` placeholder in the path. Each parent is queried once per stage.
    stages: tuple[str, ...] = ()
    # Treat a 404 on a child list as "this parent has none" instead of failing the sync.
    not_found_is_empty: bool = False
    paginated: bool = True
    page_size_param: str = "per_page"
    params: dict[str, Any] = field(default_factory=dict)
    # Query param that takes the incremental watermark as a Unix timestamp. Full refresh sends 0.
    incremental_param: Optional[str] = None


def _service_has_builds(service: dict[str, Any]) -> bool:
    # Deployment services run an image built elsewhere, so they have no builds of their own.
    return service.get("serviceType") != "deployment"


def _service_runs_containers(service: dict[str, Any]) -> bool:
    # Build services only build images, so they run no containers.
    return service.get("serviceType") != "build"


# Every pipeline has these three stages, and each stage can have its own release flow.
PIPELINE_STAGES = ("development", "staging", "production")

# Only the billing usage endpoint documents a server-side timestamp filter (`startTime`); every other
# stream is full refresh. Most resources are project-scoped, so the fan-out streams first list
# projects then query the child endpoint once per project. Cluster nodes fan out over the
# account-level cluster list instead.
NORTHFLANK_ENDPOINTS: dict[str, NorthflankEndpointConfig] = {
    "projects": NorthflankEndpointConfig(
        name="projects",
        path="/v1/projects",
        data_key="projects",
    ),
    "services": NorthflankEndpointConfig(
        name="services",
        path="/v1/projects/{project_id}/services",
        data_key="services",
        fan_out_over_projects=True,
        # Service `id` is unique within a project, not across projects, so key on the pair.
        primary_keys=["projectId", "id"],
    ),
    "jobs": NorthflankEndpointConfig(
        name="jobs",
        path="/v1/projects/{project_id}/jobs",
        data_key="jobs",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
    ),
    "addons": NorthflankEndpointConfig(
        name="addons",
        path="/v1/projects/{project_id}/addons",
        data_key="addons",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
    ),
    "volumes": NorthflankEndpointConfig(
        name="volumes",
        path="/v1/projects/{project_id}/volumes",
        data_key="volumes",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
        partition_key="createdAt",
    ),
    "pipelines": NorthflankEndpointConfig(
        name="pipelines",
        path="/v1/projects/{project_id}/pipelines",
        data_key="pipelines",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
    ),
    "service_builds": NorthflankEndpointConfig(
        name="service_builds",
        path="/v1/projects/{project_id}/services/{parent_id}/build",
        data_key="builds",
        fan_out_over_projects=True,
        parent="services",
        parent_id_key="serviceId",
        include_parent=_service_has_builds,
        primary_keys=["projectId", "serviceId", "id"],
        partition_key="createdAt",
    ),
    "job_runs": NorthflankEndpointConfig(
        name="job_runs",
        path="/v1/projects/{project_id}/jobs/{parent_id}/runs",
        data_key="runs",
        fan_out_over_projects=True,
        parent="jobs",
        parent_id_key="jobId",
        primary_keys=["projectId", "jobId", "id"],
        partition_key="startedAt",
    ),
    "job_builds": NorthflankEndpointConfig(
        name="job_builds",
        path="/v1/projects/{project_id}/jobs/{parent_id}/build",
        data_key="builds",
        fan_out_over_projects=True,
        parent="jobs",
        parent_id_key="jobId",
        primary_keys=["projectId", "jobId", "id"],
        partition_key="createdAt",
        # The job list does not say which jobs run an external image and so have no builds.
        not_found_is_empty=True,
    ),
    "workflow_runs": NorthflankEndpointConfig(
        name="workflow_runs",
        path="/v1/projects/{project_id}/workflows/{parent_id}/runs",
        data_key="runs",
        fan_out_over_projects=True,
        parent="workflows",
        parent_id_key="workflowId",
        primary_keys=["projectId", "workflowId", "id"],
        partition_key="createdAt",
    ),
    "release_flow_runs": NorthflankEndpointConfig(
        name="release_flow_runs",
        path="/v1/projects/{project_id}/pipelines/{parent_id}/release-flows/{stage}/runs",
        data_key="runs",
        fan_out_over_projects=True,
        parent="pipelines",
        parent_id_key="pipelineId",
        stages=PIPELINE_STAGES,
        # A stage without a release flow has no runs to list.
        not_found_is_empty=True,
        primary_keys=["projectId", "pipelineId", "stage", "id"],
        partition_key="createdAt",
    ),
    "service_containers": NorthflankEndpointConfig(
        name="service_containers",
        path="/v1/projects/{project_id}/services/{parent_id}/containers",
        data_key="containers",
        fan_out_over_projects=True,
        parent="services",
        parent_id_key="serviceId",
        include_parent=_service_runs_containers,
        # Preview environments create and delete services, so a listed service can be gone by now.
        not_found_is_empty=True,
        # Containers carry no id. The name is the Kubernetes pod name, unique within the project.
        primary_keys=["projectId", "serviceId", "name"],
    ),
    "preview_environments": NorthflankEndpointConfig(
        name="preview_environments",
        path="/v1/projects/{project_id}/preview-blueprints/{parent_id}/previews",
        data_key="previewEnvironments",
        fan_out_over_projects=True,
        parent="preview_blueprints",
        parent_id_key="previewBlueprintId",
        # A blueprint deleted after the blueprint list was read has no previews to list.
        not_found_is_empty=True,
        primary_keys=["projectId", "previewBlueprintId", "id"],
        partition_key="createdAt",
    ),
    "pipeline_preview_environments": NorthflankEndpointConfig(
        name="pipeline_preview_environments",
        path="/v1/projects/{project_id}/pipelines/{parent_id}/preview-envs/previews",
        data_key="previewEnvironments",
        fan_out_over_projects=True,
        parent="pipelines",
        parent_id_key="pipelineId",
        primary_keys=["projectId", "pipelineId", "id"],
        partition_key="createdAt",
        # A pipeline without a preview template has no preview environments to list.
        not_found_is_empty=True,
    ),
    "tags": NorthflankEndpointConfig(
        name="tags",
        path="/v1/tags",
        data_key="tags",
        partition_key="createdAt",
    ),
    "clusters": NorthflankEndpointConfig(
        name="clusters",
        path="/v1/cloud-providers/clusters",
        data_key="clusters",
        partition_key="createdAt",
    ),
    "cluster_nodes": NorthflankEndpointConfig(
        name="cluster_nodes",
        path="/v1/cloud-providers/clusters/{parent_id}/nodes",
        data_key="nodes",
        parent="clusters",
        parent_id_key="clusterId",
        primary_keys=["clusterId", "nodeId"],
        partition_key="createdAt",
    ),
    "plans": NorthflankEndpointConfig(
        name="plans",
        path="/v1/plans",
        data_key="plans",
        # A small static catalog that documents no pagination params.
        paginated=False,
    ),
    "usage": NorthflankEndpointConfig(
        name="usage",
        path="/v1/billing/usage",
        data_key="usage",
        # The default hourly granularity returns one entry per billing hour.
        primary_keys=["timestamp"],
        page_size_param="perPage",
        # Accounts still on the legacy billing contract otherwise get a different row shape.
        params={"removeLegacyFields": "true"},
        incremental_param="startTime",
    ),
}

ENDPOINTS = tuple(NORTHFLANK_ENDPOINTS.keys())

# Fan-out parents, including ones that are not synced as tables themselves.
FAN_OUT_PARENTS: dict[str, NorthflankEndpointConfig] = {
    **NORTHFLANK_ENDPOINTS,
    "workflows": NorthflankEndpointConfig(
        name="workflows",
        path="/v1/projects/{project_id}/workflows",
        # The API returns workflows under `data.pipelines`.
        data_key="pipelines",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
    ),
    "preview_blueprints": NorthflankEndpointConfig(
        name="preview_blueprints",
        path="/v1/projects/{project_id}/preview-blueprints",
        # The API returns preview blueprints under `data.workflows`.
        data_key="workflows",
        fan_out_over_projects=True,
        primary_keys=["projectId", "id"],
    ),
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "usage": [
        {
            "label": "timestamp",
            "type": IncrementalFieldType.DateTime,
            "field": "timestamp",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
}
