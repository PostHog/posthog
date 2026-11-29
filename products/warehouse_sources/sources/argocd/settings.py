from products.warehouse_sources.sources.sdk import IncrementalField, frozen


@frozen
class ArgocdEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    # Stable, immutable field to partition by (creation/deployment timestamps only).
    partition_key: str | None = None
    # Per-parent endpoint: `path` carries a placeholder for the parent (`{name}`, `{repo}`, and
    # possibly `{revision}`) and is fetched once per item of the `fan_out_parent` list.
    fan_out: bool = False
    fan_out_parent: str = "applications"


# Argo CD's list APIs return the whole collection in one Kubernetes-style List response
# (`{"items": [...]}`). There is no reliable pagination and no server-side timestamp
# filter on any of them, so every endpoint is full refresh.
ARGOCD_ENDPOINTS: dict[str, ArgocdEndpointConfig] = {
    "applications": ArgocdEndpointConfig(
        name="applications",
        path="/api/v1/applications",
        # With apps-in-any-namespace enabled, application names are only unique per namespace.
        primary_keys=["namespace", "name"],
        partition_key="created_at",
    ),
    "deployment_history": ArgocdEndpointConfig(
        name="deployment_history",
        # Flattened from each application's `status.history` — Argo CD has no standalone
        # deployment-history API.
        path="/api/v1/applications",
        # History ids increment per application, so the key needs the parent identity.
        primary_keys=["application_namespace", "application_name", "id"],
        partition_key="deployed_at",
    ),
    "projects": ArgocdEndpointConfig(
        name="projects",
        path="/api/v1/projects",
        # AppProjects are cluster-scoped in Argo CD, so the name is unique.
        primary_keys=["name"],
        partition_key="created_at",
    ),
    "repositories": ArgocdEndpointConfig(
        name="repositories",
        path="/api/v1/repositories",
        primary_keys=["repo"],
    ),
    "clusters": ArgocdEndpointConfig(
        name="clusters",
        path="/api/v1/clusters",
        primary_keys=["server"],
    ),
    "application_events": ArgocdEndpointConfig(
        name="application_events",
        path="/api/v1/applications/{name}/events",
        # Event UIDs are unique within the Argo CD control-plane cluster; the parent identity
        # keeps the key unambiguous and makes the table joinable without a lookup.
        primary_keys=["application_namespace", "application_name", "uid"],
        partition_key="created_at",
        fan_out=True,
    ),
    "revision_metadata": ArgocdEndpointConfig(
        name="revision_metadata",
        path="/api/v1/applications/{name}/revisions/{revision}/metadata",
        # One row per revision each application deployed, resolved per source for
        # multi-source applications.
        primary_keys=["application_namespace", "application_name", "revision", "source_index"],
        fan_out=True,
    ),
    "managed_resources": ArgocdEndpointConfig(
        name="managed_resources",
        path="/api/v1/applications/{name}/managed-resources",
        # Managed resources have no id of their own, so the key is the Kubernetes resource
        # identity within the application.
        primary_keys=["application_namespace", "application_name", "group", "kind", "namespace", "name"],
        fan_out=True,
    ),
    "resource_tree": ArgocdEndpointConfig(
        name="resource_tree",
        path="/api/v1/applications/{name}/resource-tree",
        primary_keys=["application_namespace", "application_name", "group", "kind", "namespace", "name"],
        fan_out=True,
    ),
    "applicationsets": ArgocdEndpointConfig(
        name="applicationsets",
        path="/api/v1/applicationsets",
        # ApplicationSets can live in any enabled namespace, like applications.
        primary_keys=["namespace", "name"],
        partition_key="created_at",
    ),
    "project_events": ArgocdEndpointConfig(
        name="project_events",
        path="/api/v1/projects/{name}/events",
        primary_keys=["project_name", "uid"],
        partition_key="created_at",
        fan_out=True,
        fan_out_parent="projects",
    ),
    "repository_refs": ArgocdEndpointConfig(
        name="repository_refs",
        path="/api/v1/repositories/{repo}/refs",
        # The refs list has no commit SHAs, only branch and tag names.
        primary_keys=["repo", "ref_type", "name"],
        fan_out=True,
        fan_out_parent="repositories",
    ),
    "chart_details": ArgocdEndpointConfig(
        name="chart_details",
        path="/api/v1/applications/{name}/revisions/{revision}/chartdetails",
        # For a Helm source the revision is the chart version, so the chart identifies the row too.
        primary_keys=["application_namespace", "application_name", "repo_url", "chart", "revision"],
        fan_out=True,
    ),
    "applicationset_events": ArgocdEndpointConfig(
        name="applicationset_events",
        path="/api/v1/applicationsets/{name}/events",
        primary_keys=["applicationset_namespace", "applicationset_name", "uid"],
        partition_key="created_at",
        fan_out=True,
        fan_out_parent="applicationsets",
    ),
    "repository_apps": ArgocdEndpointConfig(
        name="repository_apps",
        path="/api/v1/repositories/{repo}/apps",
        # The server returns a path -> type map, so a path is unique within a repository.
        primary_keys=["repo", "path"],
        fan_out=True,
        fan_out_parent="repositories",
    ),
    "application_sync_windows": ArgocdEndpointConfig(
        name="application_sync_windows",
        path="/api/v1/applications/{name}/syncwindows",
        # One row per application: its current sync permission and the windows that apply.
        primary_keys=["application_namespace", "application_name"],
        fan_out=True,
    ),
}

ENDPOINTS = tuple(ARGOCD_ENDPOINTS.keys())

# No endpoint exposes a server-side timestamp filter (the applications list has no
# updated-since/created-since param), so nothing is advertised as incremental.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {name: [] for name in ARGOCD_ENDPOINTS}
