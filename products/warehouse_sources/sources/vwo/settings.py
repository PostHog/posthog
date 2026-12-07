from dataclasses import field, replace

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, frozen

API_ORIGIN = "https://app.wingify.com/api"
PAGE_SIZE = 25
FEATURE_FLAG_RULES = "feature_flag_rules"


@frozen
class VWOEndpoint:
    name: str
    path: str
    primary_keys: tuple[str, ...] = ("id",)
    paginated: bool = False
    singleton: bool = False
    partition_field: str | None = None
    fanout: DependentEndpointConfig | None = None
    page_size: int = PAGE_SIZE
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    default_incremental_field: str | None = None


CAMPAIGN_FANOUT = DependentEndpointConfig(
    parent_name="campaigns",
    resolve_param="campaign_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "campaign_id"},
    child_response_actions=[{"status_code": 404, "action": "ignore"}],
)

# VWO answers 400 for a campaign type that has no sections (e.g. a standard A/B test);
# 404 for a campaign deleted after the parent listing.
CAMPAIGN_SECTIONS_FANOUT = replace(
    CAMPAIGN_FANOUT,
    child_response_actions=[
        {"status_code": 400, "action": "ignore"},
        {"status_code": 404, "action": "ignore"},
    ],
)

# VWO documents no timestamp filter. Offset ordering and envelopes need verification with a live account.
ENDPOINTS: dict[str, VWOEndpoint] = {
    "accounts": VWOEndpoint(name="accounts", path="accounts/{account_id}", singleton=True, partition_field="createdOn"),
    "campaigns": VWOEndpoint(
        name="campaigns", path="accounts/{account_id}/campaigns", paginated=True, partition_field="createdOn"
    ),
    "campaign_sections": VWOEndpoint(
        name="campaign_sections",
        path="accounts/{account_id}/campaigns/{campaign_id}/sections",
        primary_keys=("campaign_id", "id"),
        fanout=CAMPAIGN_SECTIONS_FANOUT,
    ),
    "custom_widgets": VWOEndpoint(name="custom_widgets", path="accounts/{account_id}/changesets"),
    "feature_flags": VWOEndpoint(name="feature_flags", path="accounts/{account_id}/features", paginated=True),
    # Rules belong to one flag in one environment, so the source lists every environment of every
    # project and asks for the rules of each flag in each of them.
    FEATURE_FLAG_RULES: VWOEndpoint(
        name=FEATURE_FLAG_RULES,
        path="accounts/{account_id}/environments/{environment_id}/features/{feature_id}/rules",
        primary_keys=("environment_id", "feature_id", "id"),
        paginated=True,
    ),
    "goals": VWOEndpoint(
        name="goals",
        path="accounts/{account_id}/campaigns/{campaign_id}/goals",
        primary_keys=("campaign_id", "id"),
        fanout=CAMPAIGN_FANOUT,
    ),
    "metric_reports": VWOEndpoint(
        name="metric_reports",
        path="accounts/{account_id}/insights-metrics",
        paginated=True,
        partition_field="createdOn",
    ),
    "projects": VWOEndpoint(name="projects", path="accounts/{account_id}/projects"),
    "variations": VWOEndpoint(
        name="variations",
        path="accounts/{account_id}/campaigns/{campaign_id}/variations",
        primary_keys=("campaign_id", "sectionId", "id"),
        fanout=CAMPAIGN_FANOUT,
    ),
    "websites": VWOEndpoint(name="websites", path="accounts/{account_id}/websites", partition_field="createdAt"),
}
INCREMENTAL_FIELDS = {name: endpoint.incremental_fields for name, endpoint in ENDPOINTS.items()}
