from products.warehouse_sources.sources.sdk import IncrementalField, frozen

# Gainsight NXT runs one deployment per tenant, reached either on a Gainsight subdomain
# (acme.gainsightcloud.com) or on a customer-mapped custom domain. There is no fixed host table, so
# the domain is a form field — which makes it attacker-influencable input. Every request path in
# gainsight_cs.py revalidates it against the SSRF host policy before connecting.
QUERY_PATH = "/v1/data/objects/query/{object_name}"
DESCRIBE_PATH = "/v1/meta/services/objects/{object_name}/describe"
PICKLIST_PATH = "/v2/cockpit/admin/picklist/lite"
TASK_LIST_PATH = "/v2/cockpit/task/list/{cta_gsid}"
GOAL_FETCH_PATH = "/v1/csgoal/external/fetch"

# The Read API returns at most 5000 records per call and pages with limit/offset carried in the
# POST body rather than the query string.
MAX_PAGE_SIZE = 5000

# The Fetch Task List API pages with pn/ps query params and returns at most 1000 tasks per call.
TASK_PAGE_SIZE = 1000

# The Fetch Goals API pages with pageSize/pageNumber in the POST body. Its docs state no maximum
# page size, so the size their own samples use is kept: a larger size the API silently capped would
# end the walk after one short page.
GOAL_PAGE_SIZE = 100

# The Fetch Goals API rejects the whole call when the select names a field it doesn't know, so only
# fields that its docs select or return are named.
GOAL_SELECT = (
    "Gsid",
    "Name",
    "Description",
    "DueDate",
    "CompanyId",
    "RelationshipId",
    "OpportunityId",
    "StatusId",
    "GoalTypeId",
)

# CTA_TYPE is documented to return its dependent picklists as well, so a value can arrive twice and
# rows are deduped on category and gsid.
PICKLIST_CATEGORIES = ("CTA_TYPE", "CTA_STATUS", "CTA_PRIORITY", "CTA_REASON")
# Relationship picklists need a relationship type id per request, so only the company and global
# configuration is synced.
PICKLIST_ENTITY_TYPE = "COMPANY"

# Gainsight's universal record identifier, present on every standard object.
GSID = "Gsid"

# Query responses render these describe data types as epoch milliseconds.
DATE_DATA_TYPES = frozenset({"DATE", "DATETIME"})

# Object names are interpolated into the request path, so anything a user supplies has to match the
# shape Gainsight itself allows: alphanumerics and underscores (custom objects end in `__gc`).
OBJECT_NAME_PATTERN = r"^[A-Za-z0-9_]+$"


@frozen
class GainsightCsObjectConfig:
    name: str
    # The object's API name, as shown on the Gainsight Data Management page.
    object_name: str
    primary_keys: list[str]
    # Incremental sync is advertised only where a server-side timestamp filter is confirmed against
    # a live tenant. The Read API documents a `where` clause with GTE operators on date fields, but
    # whether it honours or silently drops that filter — and whether `orderBy` is respected
    # alongside limit/offset — is unverified, so every object ships full refresh. Merging on Gsid
    # keeps re-syncs correct either way; enabling incremental here without checking would risk
    # skipping rows, which is the failure mode that doesn't announce itself.
    supports_incremental: bool = False
    supports_append: bool = False
    incremental_fields: tuple[IncrementalField, ...] = ()


# Standard objects, keyed by the schema name PostHog shows in the picker. Every object name here is
# taken from Gainsight's own API documentation rather than inferred from the product UI, because a
# wrong name is a 404 at sync time. Tenants routinely add custom objects on top of these — the
# `custom_objects` form field lets a user sync those without a code change.
GAINSIGHT_CS_OBJECTS: dict[str, GainsightCsObjectConfig] = {
    "company": GainsightCsObjectConfig(
        name="company",
        object_name="company",
        primary_keys=[GSID],
    ),
    "company_person": GainsightCsObjectConfig(
        name="company_person",
        object_name="company_person",
        primary_keys=[GSID],
    ),
    "relationship": GainsightCsObjectConfig(
        name="relationship",
        object_name="relationship",
        primary_keys=[GSID],
    ),
    "relationship_person": GainsightCsObjectConfig(
        name="relationship_person",
        object_name="relationship_person",
        primary_keys=[GSID],
    ),
    "gsuser": GainsightCsObjectConfig(
        name="gsuser",
        object_name="gsuser",
        primary_keys=[GSID],
    ),
    "activity_timeline": GainsightCsObjectConfig(
        name="activity_timeline",
        object_name="activity_timeline",
        primary_keys=[GSID],
    ),
    "call_to_action": GainsightCsObjectConfig(
        name="call_to_action",
        object_name="call_to_action",
        primary_keys=[GSID],
    ),
    "cta_group": GainsightCsObjectConfig(
        name="cta_group",
        object_name="cta_group",
        primary_keys=[GSID],
    ),
    "email_logs": GainsightCsObjectConfig(
        name="email_logs",
        object_name="email_logs",
        primary_keys=[GSID],
    ),
}

CTA_CONFIGURATION = "cta_configuration"
CTA_TASK = "cta_task"
# The CTA reference the task rows carry. The Fetch Task List API returns only the CTA name, so the
# source adds the CTA Gsid it requested under Gainsight's own field name.
TASK_CTA_ID = "CtaId"
CTA_OBJECT_NAME = "call_to_action"
CUSTOMER_GOAL = "customer_goal"

# Cockpit and Customer Goals tables read through dedicated routes instead of the Read API, so they
# carry no object name and can't be described. Success Plans need no route of their own: they are
# the cta_group object.
DEDICATED_ROUTE_PRIMARY_KEYS: dict[str, list[str]] = {
    CTA_CONFIGURATION: ["picklistCategory", "gsid"],
    CTA_TASK: [TASK_CTA_ID, GSID],
    CUSTOMER_GOAL: [GSID],
}

ENDPOINTS = (*GAINSIGHT_CS_OBJECTS.keys(), *DEDICATED_ROUTE_PRIMARY_KEYS.keys())

# Customer Goals is a separately licensed module, and discovery only probes the company object, so
# the table starts unselected rather than failing for tenants without it.
SHOULD_SYNC_DEFAULT: dict[str, bool] = {CUSTOMER_GOAL: False}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    **{name: list(config.incremental_fields) for name, config in GAINSIGHT_CS_OBJECTS.items()},
    **{name: [] for name in DEDICATED_ROUTE_PRIMARY_KEYS},
}
