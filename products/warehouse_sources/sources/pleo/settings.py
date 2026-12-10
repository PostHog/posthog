from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, incremental_field

BASE_URL = "https://external.pleo.io"
PAGE_SIZE = 100
# Pleo has no updated-since filter, so each incremental sync re-reads entries performed in the last
# 30 days to pick up status, review and export changes.
ACCOUNTING_ENTRIES_LOOKBACK_SECONDS = 30 * 24 * 60 * 60

# Where an endpoint takes the company ID: a query param, or a field of the JSON search body.
CompanyParam = Literal["company_id", "companyId", "body:companyId"]


@dataclass(frozen=True)
class PleoEndpoint:
    name: str
    path: str
    description: str
    method: Literal["GET", "POST"] = "GET"
    company_param: Optional[CompanyParam] = None
    params: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)
    paginated: bool = True
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    partition_key: Optional[str] = None


COMPANIES = "companies"
ACCOUNTING_ENTRIES = "accounting_entries"

PLEO_ENDPOINTS: dict[str, PleoEndpoint] = {
    endpoint.name: endpoint
    for endpoint in [
        PleoEndpoint(
            name=COMPANIES,
            path="/v1/companies",
            description="Companies (legal entities) the API key can read. Full refresh only.",
        ),
        PleoEndpoint(
            name=ACCOUNTING_ENTRIES,
            path="/v1/accounting-entries:search",
            method="POST",
            company_param="company_id",
            params={"sorting_keys": "performedAt", "sorting_order": "ASC"},
            body={"includeDeleted": True},
            incremental_fields=[incremental_field("performedAt", IncrementalFieldType.DateTime)],
            partition_key="performedAt",
            description=(
                "Expenses: card purchases, out-of-pocket expenses, reimbursements, invoices and wallet movements, "
                "with amounts, merchant, status and bookkeeping. Incremental sync re-reads the last 30 days."
            ),
        ),
        PleoEndpoint(
            name="employees",
            path="/v2/employees",
            company_param="companyId",
            params={"includeDeleted": "true"},
            description="Employees of each company. Full refresh only.",
        ),
        PleoEndpoint(
            name="teams",
            path="/v1/teams",
            company_param="companyId",
            description="Teams of each company, with their member employee IDs. Full refresh only.",
        ),
        PleoEndpoint(
            name="tags",
            path="/v0/tags:search",
            method="POST",
            company_param="company_id",
            body={"includeArchived": True},
            description="Tags that can be put on expenses. Full refresh only.",
        ),
        PleoEndpoint(
            name="tag_groups",
            path="/v0/tag-groups",
            company_param="company_id",
            params={"include_archived": "true"},
            paginated=False,
            description="Groups of tags. Full refresh only.",
        ),
        PleoEndpoint(
            name="vendors",
            path="/v1/vendors:search",
            method="POST",
            company_param="company_id",
            description="Vendors (suppliers) of each company. Full refresh only.",
        ),
        PleoEndpoint(
            name="tax_codes",
            path="/v0/tax-codes:search",
            method="POST",
            company_param="company_id",
            description="Tax codes and rates. Full refresh only.",
        ),
        PleoEndpoint(
            name="accounts",
            path="/v1/chart-of-accounts:search",
            method="POST",
            company_param="body:companyId",
            body={"excludeIfAssignedToCategory": False, "excludeIfAssignedToContraAccount": False},
            description="Bookkeeping accounts (chart of accounts). Full refresh only.",
        ),
    ]
}

ENDPOINTS = tuple(PLEO_ENDPOINTS)
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: endpoint.incremental_fields for name, endpoint in PLEO_ENDPOINTS.items()
}
DESCRIPTIONS: dict[str, str] = {name: endpoint.description for name, endpoint in PLEO_ENDPOINTS.items()}
