from dataclasses import field

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, frozen

DEFAULT_BASE_URL = "https://api.growthbook.io/api"
PAGE_SIZE = 100


@frozen
class GrowthBookEndpoint:
    path: str
    data_selector: str
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: str | None = "dateCreated"
    paginated: bool = True
    params: dict[str, str] = field(default_factory=dict)
    fanout: DependentEndpointConfig | None = None
    # A newest-first list shifts its offsets whenever a row is created, so a saved offset repeats rows.
    newest_first: bool = False


# GrowthBook only exposes v2 for features; the other entities retain their v1 routes.
ENDPOINTS: dict[str, GrowthBookEndpoint] = {
    "features": GrowthBookEndpoint(
        path="{api_version}/features", data_selector="features", params={"archived": "true"}
    ),
    "experiments": GrowthBookEndpoint(path="v1/experiments", data_selector="experiments"),
    "metrics": GrowthBookEndpoint(path="v1/metrics", data_selector="metrics", params={"includeArchived": "true"}),
    "fact_tables": GrowthBookEndpoint(path="v1/fact-tables", data_selector="factTables"),
    "fact_metrics": GrowthBookEndpoint(path="v1/fact-metrics", data_selector="factMetrics"),
    "segments": GrowthBookEndpoint(path="v1/segments", data_selector="segments"),
    "dimensions": GrowthBookEndpoint(path="v1/dimensions", data_selector="dimensions"),
    "projects": GrowthBookEndpoint(path="v1/projects", data_selector="projects"),
    "environments": GrowthBookEndpoint(
        path="v1/environments", data_selector="environments", partition_key=None, paginated=False
    ),
    "saved_groups": GrowthBookEndpoint(path="v1/saved-groups", data_selector="savedGroups"),
    "data_sources": GrowthBookEndpoint(path="v1/data-sources", data_selector="dataSources"),
    "members": GrowthBookEndpoint(path="v1/members", data_selector="members", partition_key=None),
    "teams": GrowthBookEndpoint(path="v1/teams", data_selector="teams", paginated=False),
    "namespaces": GrowthBookEndpoint(path="v1/namespaces", data_selector="namespaces", partition_key=None),
    "holdouts": GrowthBookEndpoint(path="v1/holdouts", data_selector="holdouts", paginated=False),
    # One row per experiment holding its latest non-dimension snapshot; pages can be empty while hasMore is true.
    "experiment_results": GrowthBookEndpoint(
        path="v1/experiments/results", data_selector="experimentResults", partition_key=None
    ),
    "feature_revisions": GrowthBookEndpoint(
        path="{api_version}/feature-revisions",
        data_selector="revisions",
        partition_key="date",
        params={"archived": "true"},
        newest_first=True,
    ),
    "saved_group_revisions": GrowthBookEndpoint(
        path="v1/saved-groups-revisions", data_selector="revisions", newest_first=True
    ),
    "reports": GrowthBookEndpoint(path="v1/reports", data_selector="reports"),
    "contextual_bandits": GrowthBookEndpoint(
        path="v1/contextual-bandits", data_selector="contextualBandits", paginated=False
    ),
    # One row per contextual bandit with its latest stats engine output; the response carries no bandit id.
    "contextual_bandit_results": GrowthBookEndpoint(
        path="v1/contextual-bandits/{id}/results",
        data_selector="$",
        primary_keys=("contextualBanditId",),
        partition_key=None,
        paginated=False,
        fanout=DependentEndpointConfig(
            parent_name="contextual_bandits",
            resolve_param="id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "contextualBanditId"},
            # A bandit deleted between the list request and its results request has no results.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
}

# Timestamp fields in responses do not imply server-side timestamp filtering.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
