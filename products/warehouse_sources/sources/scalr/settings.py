from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

JSONAPI_MEDIA_TYPE = "application/vnd.api+json"


@frozen
class ScalrEndpoint:
    path: str
    sort: str | None = None
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: str | None = "created_at"
    account_filter: bool = True
    include: str | None = None
    included_type: str | None = None
    # A table whose IDs fill the `{parent_id}` placeholder in the path, one request series per parent row.
    parent: str | None = None
    # A fan-out run sends one Accept header to the parent list and to this route.
    accept: str = JSONAPI_MEDIA_TYPE
    # Sample capture keeps raw responses, so turn it off for routes whose responses hold secrets.
    capture: bool = True


ENDPOINTS = {
    "environments": ScalrEndpoint(path="environments", sort="created-at"),
    "workspaces": ScalrEndpoint(path="workspaces", sort="updated-at"),
    # A creation filter would miss later run status changes, so runs require full refresh.
    "runs": ScalrEndpoint(path="runs"),
    "users": ScalrEndpoint(path="users", sort="created-at", account_filter=False),
    # Plans have only a by-ID route, so read them as included resources of the run list.
    "plans": ScalrEndpoint(path="runs", include="plan", included_type="plans", partition_key=None),
    # Cost estimates and policy checks also have no list route, so they come from the run list too.
    "cost_estimates": ScalrEndpoint(
        path="runs", include="cost-estimate", included_type="cost-estimates", partition_key=None
    ),
    "policy_checks": ScalrEndpoint(
        path="runs", include="policy-checks", included_type="policy-checks", partition_key=None
    ),
    # Tags have no creation time and can only be sorted by name.
    "tags": ScalrEndpoint(path="tags", sort="name", account_filter=False, partition_key=None),
    # The route requires a workspace filter, so it fans out over workspaces.
    "state_versions": ScalrEndpoint(
        path="state-versions?filter[workspace]={parent_id}",
        sort="created-at",
        account_filter=False,
        parent="workspaces",
        # A sampled response would keep the state file that flatten_state_version removes.
        capture=False,
    ),
    "account_users": ScalrEndpoint(path="account-users", sort="created-at", partition_key=None),
    # The report is scoped to the token's account and documents no account filter or creation time.
    "resource_usages": ScalrEndpoint(path="reports/resources", sort="name", account_filter=False, partition_key=None),
    # Drift reports exist only per environment, and their rows are plain objects keyed by workspace.
    "drifted_workspaces": ScalrEndpoint(
        path="reports/environments/{parent_id}/drifted-workspaces?format=json",
        sort="workspace-name",
        primary_keys=("workspace_id",),
        partition_key=None,
        account_filter=False,
        parent="environments",
        # The drift report documents only application/json, and its environments parent is JSON:API.
        accept=f"{JSONAPI_MEDIA_TYPE}, application/json",
    ),
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "workspaces": [
        {
            "field": "updated_at",
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field_type": IncrementalFieldType.DateTime,
        }
    ]
}

AUTH_ERROR = "Scalr rejected the API token. Check that the token is valid and has read access to this account."
ACCESS_ERROR = "Scalr denied access. Check the account ID and the token permissions for the selected data."
NON_RETRYABLE_ERRORS = {
    "401 Client Error": AUTH_ERROR,
    "403 Client Error": ACCESS_ERROR,
    "404 Client Error": ACCESS_ERROR,
}
