from dataclasses import dataclass, field

from products.warehouse_sources.sources.sdk import IncrementalField


@dataclass(frozen=False)
class FlowluEndpointConfig:
    name: str
    # Path under `https://{subdomain}.flowlu.com/api/v1/module` (e.g. "/crm/account/list").
    path: str
    # Flowlu record IDs are integers unique per entity type within an account, and each endpoint
    # maps to its own warehouse table, so `id` is a safe primary key.
    primary_keys: list[str] = field(default_factory=lambda: ["id"])


# Flowlu REST API list endpoints (`/api/v1/module/<module>/<entity>/list`). All are full-refresh
# only: the list endpoints expose no documented server-side `updated_after`-style filter, so there
# is no genuine incremental cursor to advance (a client-side scan of every page would cost the
# same as a full refresh — see the implementing-warehouse-sources skill). Airbyte's Flowlu
# connector is likewise full-refresh only.
FLOWLU_ENDPOINTS: dict[str, FlowluEndpointConfig] = {
    "accounts": FlowluEndpointConfig(name="accounts", path="/crm/account/list"),
    # Flowlu's API keeps the legacy `lead` entity name for CRM opportunities.
    "leads": FlowluEndpointConfig(name="leads", path="/crm/lead/list"),
    "pipelines": FlowluEndpointConfig(name="pipelines", path="/crm/pipeline/list"),
    "pipeline_stages": FlowluEndpointConfig(name="pipeline_stages", path="/crm/pipeline_stage/list"),
    "lead_sources": FlowluEndpointConfig(name="lead_sources", path="/crm/source/list"),
    # Resolves `account_category_id` on accounts.
    "account_categories": FlowluEndpointConfig(name="account_categories", path="/crm/account_category/list"),
    # Resolves `industry_id` on accounts.
    "industries": FlowluEndpointConfig(name="industries", path="/crm/industry/list"),
    # Resolves `closing_status_id` on closed-lost opportunities.
    "loss_reasons": FlowluEndpointConfig(name="loss_reasons", path="/crm/loss_reason/list"),
    "tasks": FlowluEndpointConfig(name="tasks", path="/task/tasks/list"),
    # The task workflow status, resolving `workflow_stage_id` on tasks.
    "task_stages": FlowluEndpointConfig(name="task_stages", path="/task/stages/list"),
    "projects": FlowluEndpointConfig(name="projects", path="/st/projects/list"),
    # Flowlu has three separate stage entities; this one is the project stage (`/st/`).
    "project_stages": FlowluEndpointConfig(name="project_stages", path="/st/stages/list"),
    # Project templates; resolves `project_type_id` on projects and project stages.
    "project_types": FlowluEndpointConfig(name="project_types", path="/st/project_types/list"),
    "invoices": FlowluEndpointConfig(name="invoices", path="/fin/invoice/list"),
    "invoice_items": FlowluEndpointConfig(name="invoice_items", path="/fin/invoice_item/list"),
    "recurring_invoices": FlowluEndpointConfig(name="recurring_invoices", path="/fin/recurring_invoice/list"),
    "estimates": FlowluEndpointConfig(name="estimates", path="/fin/estimate/list"),
    "estimate_items": FlowluEndpointConfig(name="estimate_items", path="/fin/estimate_item/list"),
    "customer_payments": FlowluEndpointConfig(name="customer_payments", path="/fin/customer_payment/list"),
    "transactions": FlowluEndpointConfig(name="transactions", path="/fin/transaction/list"),
    # Resolves `category_id` on transactions.
    "transaction_categories": FlowluEndpointConfig(name="transaction_categories", path="/fin/categories/list"),
    # Resolves `org_account_id` on transactions.
    "bank_accounts": FlowluEndpointConfig(name="bank_accounts", path="/fin/bank_account/list"),
    # Resolves `business_line_id` on transactions.
    "business_lines": FlowluEndpointConfig(name="business_lines", path="/fin/business_line/list"),
    # The account's own billing entities, resolving `org_id` on invoices, estimates, and transactions.
    "billing_organizations": FlowluEndpointConfig(name="billing_organizations", path="/fin/organization/list"),
    "agile_issues": FlowluEndpointConfig(name="agile_issues", path="/agile/issues/list"),
    "agile_sprints": FlowluEndpointConfig(name="agile_sprints", path="/agile/sprints/list"),
    # The agile workflow stage, resolving `workflow_stage_id` on agile issues.
    "agile_stages": FlowluEndpointConfig(name="agile_stages", path="/agile/stages/list"),
    # Resolves `type_id` on agile issues.
    "agile_issue_types": FlowluEndpointConfig(name="agile_issue_types", path="/agile/issue_type/list"),
    "timesheets": FlowluEndpointConfig(name="timesheets", path="/timetracker/timesheets/list"),
    "timelogs": FlowluEndpointConfig(name="timelogs", path="/timetracker/timelogs/list"),
    "products": FlowluEndpointConfig(name="products", path="/products/product/list"),
    # Resolves `section_id` (the item category) on products.
    "product_categories": FlowluEndpointConfig(name="product_categories", path="/products/category/list"),
    "telephony_calls": FlowluEndpointConfig(name="telephony_calls", path="/telephony/calls/list"),
    # Article metadata only; the article body lives in `/knowledgebase/version`.
    "knowledgebase_articles": FlowluEndpointConfig(name="knowledgebase_articles", path="/knowledgebase/article/list"),
}

ENDPOINTS = tuple(FLOWLU_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
