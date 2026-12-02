from dataclasses import field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, frozen

# How an endpoint's request URLs are derived:
#   "none"          -> a single top-level list endpoint (no parent fan-out)
#   "project"       -> one request per project the token can see
#   "organization"  -> one request per organization the token can see
#   "invoice"       -> one request per (organization, invoice) pair (two-level fan-out)
#   "two_level"     -> organization or project -> intermediate list -> child, driven by ``two_level`` below
FanOut = Literal["none", "project", "organization", "invoice", "two_level"]


@frozen
class TwoLevelFanOut:
    """Describes a generic top parent -> intermediate-list -> child fan-out.

    ``intermediate_path`` (carrying ``{organization_id}`` or ``{project}``) is fetched once per top
    parent; the endpoint's ``path_template`` is then fetched once per intermediate row, binding each
    placeholder in ``child_params`` from that row.
    """

    intermediate_name: str
    intermediate_path: str
    intermediate_data_key: str
    # child path placeholder -> field on the intermediate row it resolves from. The resolved value
    # is also stamped onto each child row under the field name, so composite primary keys stay
    # unique table-wide.
    child_params: dict[str, str]
    top_parent: Literal["organization", "project"] = "organization"


@frozen
class AivenEndpointConfig:
    name: str
    fan_out: FanOut
    # Relative path appended to the API base. Fan-out endpoints carry ``{project}``,
    # ``{organization_id}``, ``{invoice_number}``, ``{user_group_id}`` and/or ``{billing_group_id}``
    # placeholders filled in per parent.
    path_template: str
    # Response wrapper key: Aiven list endpoints return ``{"<data_key>": [...]}``.
    data_key: str
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Stable creation-time field used for datetime partitioning. Never an ``update_time``-style
    # field, which would rewrite partitions on every sync.
    partition_key: Optional[str] = None
    should_sync_default: bool = True
    # Only for ``fan_out="two_level"``: the intermediate list to fan out through.
    two_level: Optional[TwoLevelFanOut] = None
    # False for endpoints whose rows carry identity PII (email, real name, or an opaque nested
    # profile object) that a name-based sample scrubber can't reliably strip — keeps request/response
    # bodies out of HTTP sample capture. See ``ClientConfig.capture``.
    capture: bool = True
    # Skip a parent whose child request returns 404 instead of failing the whole table. Only for
    # ``fan_out="two_level"``.
    skip_missing_parent: bool = False


AIVEN_ENDPOINTS: dict[str, AivenEndpointConfig] = {
    # Top-level inventory.
    "projects": AivenEndpointConfig(
        name="projects",
        fan_out="none",
        path_template="/project",
        data_key="projects",
        primary_keys=["project_name"],
    ),
    "organizations": AivenEndpointConfig(
        name="organizations",
        fan_out="none",
        path_template="/organizations",
        data_key="organizations",
        primary_keys=["organization_id"],
        partition_key="create_time",
    ),
    # Fan out one request per project.
    "services": AivenEndpointConfig(
        name="services",
        fan_out="project",
        path_template="/project/{project}/service",
        data_key="services",
        # `service_name` is unique within a project but not across projects, so the injected
        # parent `project_name` is part of the key to keep it unique table-wide.
        primary_keys=["project_name", "service_name"],
        partition_key="create_time",
    ),
    "project_users": AivenEndpointConfig(
        name="project_users",
        fan_out="project",
        path_template="/project/{project}/users",
        data_key="users",
        # A user can belong to more than one project, so the injected `project_name` keeps the
        # membership row unique across projects.
        primary_keys=["project_name", "user_id"],
        partition_key="create_time",
        # Rows carry `user_email` and `real_name` directly.
        capture=False,
    ),
    "project_events": AivenEndpointConfig(
        name="project_events",
        fan_out="project",
        path_template="/project/{project}/events",
        data_key="events",
        # Event ids are unique within a project; the injected `project_name` keeps them unique
        # table-wide across projects.
        primary_keys=["project_name", "id"],
        # `time` is the immutable timestamp the event happened at — a safe partition key.
        partition_key="time",
    ),
    # Fan out one request per organization.
    "billing_groups": AivenEndpointConfig(
        name="billing_groups",
        fan_out="organization",
        path_template="/organization/{organization_id}/billing-groups",
        data_key="billing_groups",
        primary_keys=["billing_group_id"],
        partition_key="create_time",
    ),
    "invoices": AivenEndpointConfig(
        name="invoices",
        fan_out="organization",
        path_template="/organization/{organization_id}/invoices",
        data_key="invoices",
        # `invoice_number` is only unique within an organization, so the injected
        # `organization_id` keeps the row unique table-wide.
        primary_keys=["organization_id", "invoice_number"],
        partition_key="create_time",
    ),
    "organization_users": AivenEndpointConfig(
        name="organization_users",
        fan_out="organization",
        path_template="/organization/{organization_id}/user",
        data_key="users",
        # A user can belong to more than one organization, so the injected `organization_id`
        # keeps the row unique across organizations.
        primary_keys=["organization_id", "user_id"],
        partition_key="join_time",
    ),
    "user_groups": AivenEndpointConfig(
        name="user_groups",
        fan_out="organization",
        path_template="/organization/{organization_id}/user-groups",
        data_key="user_groups",
        primary_keys=["organization_id", "user_group_id"],
        partition_key="create_time",
    ),
    # Two-level fan-out: per organization, per user group. Membership rows for the user_groups table.
    "user_group_members": AivenEndpointConfig(
        name="user_group_members",
        fan_out="two_level",
        path_template="/organization/{organization_id}/user-groups/{user_group_id}/members",
        data_key="members",
        # A member row is unique per (organization, group, user); the group and org are injected
        # from the parents so the key stays unique table-wide.
        primary_keys=["organization_id", "user_group_id", "user_id"],
        two_level=TwoLevelFanOut(
            intermediate_name="user_groups",
            intermediate_path="/organization/{organization_id}/user-groups",
            intermediate_data_key="user_groups",
            child_params={"organization_id": "organization_id", "user_group_id": "user_group_id"},
        ),
        # `user_info` is an opaque nested object carrying the member's profile details.
        capture=False,
    ),
    # Two-level fan-out: per organization, per billing group. Maps projects to the billing group
    # they are billed under, which attributes invoice_lines back to projects.
    "billing_group_projects": AivenEndpointConfig(
        name="billing_group_projects",
        fan_out="two_level",
        path_template="/billing-group/{billing_group_id}/projects",
        data_key="projects",
        # The row is the (billing_group, project) mapping; the injected billing_group_id keeps it
        # unique table-wide since a project name repeats across billing groups' project lists.
        primary_keys=["billing_group_id", "project_name"],
        two_level=TwoLevelFanOut(
            intermediate_name="billing_groups",
            intermediate_path="/organization/{organization_id}/billing-groups",
            intermediate_data_key="billing_groups",
            child_params={"billing_group_id": "billing_group_id"},
        ),
    ),
    # Two-level fan-out: per organization, per invoice. Aiven markets these per-line cost rows
    # as the canonical way to export billing into a warehouse/BI tool.
    "invoice_lines": AivenEndpointConfig(
        name="invoice_lines",
        fan_out="invoice",
        path_template="/organization/{organization_id}/invoice/{invoice_number}/lines",
        data_key="lines",
        # Invoice lines carry no server-assigned id. This composite is best-effort unique and the
        # table is full-refresh (replace), so a collision cannot accumulate duplicates across syncs.
        # `organization_id` scopes the key so identical invoice numbers across organizations don't collide.
        primary_keys=["organization_id", "invoice_number", "service_id", "line_type", "begin_time", "end_time"],
        partition_key="begin_time",
    ),
    # Two-level fan-out: per organization, per billing group. Credits offset the invoices synced above.
    "billing_group_credits": AivenEndpointConfig(
        name="billing_group_credits",
        fan_out="two_level",
        path_template="/billing-group/{billing_group_id}/credits",
        data_key="credits",
        # Credits carry no id; the credit code is only documented as unique within a billing group.
        primary_keys=["billing_group_id", "code"],
        partition_key="start_time",
        two_level=TwoLevelFanOut(
            intermediate_name="billing_groups",
            intermediate_path="/organization/{organization_id}/billing-groups",
            intermediate_data_key="billing_groups",
            child_params={"billing_group_id": "billing_group_id"},
        ),
    ),
    # Two-level fan-out: per project, per service. Integration edges (metrics/log shipping, etc.).
    "service_integrations": AivenEndpointConfig(
        name="service_integrations",
        fan_out="two_level",
        path_template="/project/{project}/service/{service_name}/integration",
        data_key="service_integrations",
        # An integration is listed under each service it connects, so the queried service is part of
        # the key to keep one row per (service, integration) pair.
        primary_keys=["project_name", "service_name", "service_integration_id"],
        two_level=TwoLevelFanOut(
            intermediate_name="services",
            intermediate_path="/project/{project}/service",
            intermediate_data_key="services",
            child_params={"project": "project_name", "service_name": "service_name"},
            top_parent="project",
        ),
    ),
    # Two-level fan-out: per project, per service. One row per stored backup.
    "service_backups": AivenEndpointConfig(
        name="service_backups",
        fan_out="two_level",
        path_template="/project/{project}/service/{service_name}/backups",
        data_key="backups",
        # Backup rows carry neither the project nor the service, and `backup_name` is only unique
        # within a service, so both parents are injected into the key.
        primary_keys=["project_name", "service_name", "backup_name"],
        partition_key="backup_time",
        # A service deleted between the service listing and its backups request returns 404.
        skip_missing_parent=True,
        two_level=TwoLevelFanOut(
            intermediate_name="services",
            intermediate_path="/project/{project}/service",
            intermediate_data_key="services",
            child_params={"project": "project_name", "service_name": "service_name"},
            top_parent="project",
        ),
    ),
    # Active alerts for each project. The rows carry `service_name`, so this also covers the
    # per-service alerts endpoint without one request per service.
    "project_alerts": AivenEndpointConfig(
        name="project_alerts",
        fan_out="project",
        path_template="/project/{project}/alerts",
        data_key="alerts",
        # Alerts carry no id. This composite is best-effort unique, and the table is full refresh
        # (replace), so a collision cannot accumulate duplicates across syncs.
        primary_keys=["project_name", "service_name", "node_name", "event", "create_time"],
        partition_key="create_time",
    ),
    # Per-project plan catalogue: resolves the `service_type`/`plan` identifiers carried on services.
    # `/project/{project}/service_types` returns every type with its plans in one response, which
    # avoids one `/service-types/{service_type}/plans` request per service type.
    "service_plans": AivenEndpointConfig(
        name="service_plans",
        fan_out="project",
        path_template="/project/{project}/service_types",
        data_key="service_types.*.service_plans[*]",
        primary_keys=["project_name", "service_type", "service_plan"],
        should_sync_default=False,
    ),
    # Global Aiven cloud/region catalogue. Not account-specific, so off by default.
    "clouds": AivenEndpointConfig(
        name="clouds",
        fan_out="none",
        path_template="/clouds",
        data_key="clouds",
        primary_keys=["cloud_name"],
        should_sync_default=False,
    ),
}

ENDPOINTS = tuple(AIVEN_ENDPOINTS.keys())

# Aiven's list endpoints expose no server-side timestamp filter (no `since`/`updated_after` query
# params on any of them), so every table ships full-refresh only. Declaring incremental support
# without a real server filter would make each "incremental" run cost the same as a full refresh.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
