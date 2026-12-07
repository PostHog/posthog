from dataclasses import field

from products.warehouse_sources.sources.sdk import IncrementalField, frozen


@frozen
class MembrainEndpointConfig:
    name: str
    # Path under `https://{subdomain}.membrain.com/API/v2` (the documented paths all end in `/`).
    path: str
    # Paged endpoints return a `{count, from, to, items: [...]}` envelope and accept `?From=N`;
    # the rest return a bare JSON array in one response.
    paged: bool = False
    # Whether the endpoint's reference documents `SortBy` ('CreatedDate ASC' etc). Only
    # companies, contacts, activities, orders, quotes and documents do; the other paged endpoints don't
    # document it, so we don't send it there and their page order follows the API's default.
    # Also gates cross-run offset resume in membrain.py: without an explicit stable sort,
    # `From=N` resume is not provably safe against reordering between runs.
    supports_sort_by: bool = False
    # Documented query params sent on every request (e.g. IncludeDeleted, so deletions reach the
    # warehouse instead of rows silently disappearing from the sync).
    extra_params: dict[str, str] = field(default_factory=dict)
    # Stable creation timestamp used for datetime partitioning. Never a Changed* field, which
    # would rewrite partitions on every update.
    partition_key: str | None = None
    # Membrain ids are GUIDs in a PascalCase `Id` field, unique per entity type, and each
    # endpoint maps to its own table.
    primary_keys: list[str] = field(default_factory=lambda: ["Id"])


# Membrain REST API v2 endpoints (https://www.membrain.com/developers/api-documentation).
# `opportunities` are Membrain's Sales Projects and `account_growth_items` its Account Growth
# projects; the schema names follow the API paths so they match what the reference documents.
MEMBRAIN_ENDPOINTS: dict[str, MembrainEndpointConfig] = {
    "companies": MembrainEndpointConfig(
        name="companies",
        path="/companies/",
        paged=True,
        supports_sort_by=True,
        extra_params={"IncludeDeleted": "true"},
        partition_key="CreatedDate",
    ),
    "contacts": MembrainEndpointConfig(
        name="contacts",
        path="/contacts/",
        paged=True,
        supports_sort_by=True,
        extra_params={"IncludeDeleted": "true", "IncludeRetired": "true"},
        partition_key="CreatedDate",
    ),
    "prospects": MembrainEndpointConfig(
        name="prospects",
        path="/prospects/",
        paged=True,
        partition_key="CreatedDate",
    ),
    "opportunities": MembrainEndpointConfig(
        name="opportunities",
        path="/opportunities/",
        paged=True,
        partition_key="CreatedDate",
    ),
    # Products attached to an opportunity (Sales Project), one row per line item.
    "opportunity_products": MembrainEndpointConfig(
        name="opportunity_products",
        path="/opportunityProducts/",
        paged=True,
        partition_key="CreatedDate",
    ),
    # Stakeholders and contacts connected to a prospect, sales project, account growth project,
    # ticket or flow, with their role, attitude and influence.
    "process_container_contacts": MembrainEndpointConfig(
        name="process_container_contacts",
        path="/processContainerContacts/",
        paged=True,
        partition_key="CreatedDate",
    ),
    "orders": MembrainEndpointConfig(
        name="orders",
        path="/orders/",
        paged=True,
        supports_sort_by=True,
        partition_key="CreatedDate",
    ),
    # Line items of orders, linked to their order through DocumentId.
    "order_rows": MembrainEndpointConfig(
        name="order_rows",
        path="/orderRows/",
        paged=True,
        partition_key="CreatedDate",
    ),
    # Quotes attached to companies or sales projects; the quote-side match for orders.
    "quotes": MembrainEndpointConfig(
        name="quotes",
        path="/quotes/",
        paged=True,
        supports_sort_by=True,
        partition_key="CreatedDate",
    ),
    # Line items of quotes, linked to their quote through DocumentId.
    "quote_rows": MembrainEndpointConfig(
        name="quote_rows",
        path="/quoteRows/",
        paged=True,
        partition_key="CreatedDate",
    ),
    # Document metadata (files, links, quotes and orders) attached to companies and projects. The
    # list never returns the binary file contents.
    "documents": MembrainEndpointConfig(
        name="documents",
        path="/documents/",
        paged=True,
        supports_sort_by=True,
        partition_key="CreatedDate",
    ),
    "account_growth_items": MembrainEndpointConfig(
        name="account_growth_items",
        path="/accountGrowthItems/",
        paged=True,
        partition_key="CreatedDate",
    ),
    "tickets": MembrainEndpointConfig(
        name="tickets",
        path="/tickets/",
        paged=True,
        partition_key="CreatedDate",
    ),
    # Flow records, Membrain's fifth process type next to prospects, sales projects, account
    # growth projects and tickets.
    "flows": MembrainEndpointConfig(
        name="flows",
        path="/flows/",
        paged=True,
        partition_key="CreatedDate",
    ),
    "activities": MembrainEndpointConfig(
        name="activities",
        path="/activities/",
        paged=True,
        supports_sort_by=True,
        partition_key="CreatedDate",
    ),
    "users": MembrainEndpointConfig(name="users", path="/users/"),
    "roles": MembrainEndpointConfig(name="roles", path="/roles/"),
    "sales_teams": MembrainEndpointConfig(name="sales_teams", path="/salesTeams/"),
    # `/customFields/` returns one object holding a per-entity array of field definitions
    # (companyCustomFields, contactCustomFields, ...); the transport flattens it into one row per
    # definition with an `EntityType` column, so the composite key covers a definition that
    # appears under more than one entity.
    "custom_fields": MembrainEndpointConfig(
        name="custom_fields",
        path="/customFields/",
        primary_keys=["EntityType", "Id"],
    ),
    "products": MembrainEndpointConfig(name="products", path="/products/"),
    "currencies": MembrainEndpointConfig(name="currencies", path="/currencies/"),
    "activity_types": MembrainEndpointConfig(name="activity_types", path="/activityTypes/"),
    "labels": MembrainEndpointConfig(name="labels", path="/labels/"),
    "document_types": MembrainEndpointConfig(name="document_types", path="/documentTypes/"),
    # Attitude and influence scales that process_container_contacts rows reference.
    "attitudes": MembrainEndpointConfig(name="attitudes", path="/attitudes/"),
    "influences": MembrainEndpointConfig(name="influences", path="/influences/"),
    "custom_metrics": MembrainEndpointConfig(name="custom_metrics", path="/customMetrics/"),
    # One row per custom metric and user, with the dated values in a nested `Data` array.
    "custom_metric_datas": MembrainEndpointConfig(name="custom_metric_datas", path="/customMetricDatas/"),
    # Process definitions return one row per active process with its Stages (each holding Steps)
    # and CustomFields as nested arrays.
    "sales_processes": MembrainEndpointConfig(name="sales_processes", path="/salesProcesses/"),
    "prospecting_processes": MembrainEndpointConfig(name="prospecting_processes", path="/prospectingProcesses/"),
    "ticket_processes": MembrainEndpointConfig(name="ticket_processes", path="/ticketProcesses/"),
    "account_growth_processes": MembrainEndpointConfig(
        name="account_growth_processes", path="/accountGrowthProcesses/"
    ),
    "flow_processes": MembrainEndpointConfig(name="flow_processes", path="/flowProcesses/"),
}

ENDPOINTS = tuple(MEMBRAIN_ENDPOINTS.keys())

# All endpoints are full refresh only for now. The main list endpoints do document server-side
# ChangedFromDate/ChangedToDate and CreatedFromDate/CreatedToDate range filters (both ends of a
# range must be provided together), but the reference is the only evidence available: the filters
# could not be verified against a live instance here (no credentials), and most of the paged
# endpoints (prospects, opportunities, opportunityProducts, accountGrowthItems, tickets,
# processContainerContacts, orderRows, quoteRows, flows) document no SortBy, so row order inside a window is unknown. Enabling incremental is a matter of
# populating this dict, mapping the user's cursor into the range params in `membrain.py`, and
# passing an explicit upper bound, once the filters are verified live.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
