from dataclasses import dataclass, field

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    ResponseAction,
)


@dataclass(frozen=True)
class InvoicedEndpointConfig:
    path: str
    # Invoiced object IDs are unique per resource within an account (integers for documents,
    # user-assigned strings for catalog objects like items/plans/coupons), so `id` is a safe
    # primary key for every top-level list endpoint.
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Endpoints that document the server-side `updated_after` filter can sync incrementally.
    supports_updated_after: bool = True
    # Sent as `sort`; None for endpoints whose docs list no `sort` parameter.
    sort: str | None = "updated_at asc"
    # Set for endpoints that are listed once per row of a parent endpoint.
    fanout: DependentEndpointConfig | None = None
    # True when the fan-out child returns one object per parent row, not a paginated list.
    single_object: bool = False
    # When set, only parent rows with a value in this field get a child request.
    parent_required_field: str | None = None
    should_sync_default: bool = True


# A customer or invoice deleted between the parent listing and its child request 404s; skip it.
_SKIP_MISSING_PARENT: list[ResponseAction] = [{"status_code": 404, "action": "ignore"}]


# Invoiced REST API top-level list endpoints (https://developer.invoiced.com/api). Endpoints that
# document a server-side `updated_after` UNIX-timestamp filter use `updated_at` as an incremental
# cursor; the rest are full refresh only.
INVOICED_ENDPOINTS: dict[str, InvoicedEndpointConfig] = {
    "customers": InvoicedEndpointConfig(path="/customers"),
    "invoices": InvoicedEndpointConfig(path="/invoices"),
    "payments": InvoicedEndpointConfig(path="/payments"),
    "credit_notes": InvoicedEndpointConfig(path="/credit_notes"),
    "estimates": InvoicedEndpointConfig(path="/estimates"),
    "subscriptions": InvoicedEndpointConfig(path="/subscriptions"),
    "items": InvoicedEndpointConfig(path="/items"),
    "plans": InvoicedEndpointConfig(path="/plans"),
    "coupons": InvoicedEndpointConfig(path="/coupons"),
    "tax_rates": InvoicedEndpointConfig(path="/tax_rates"),
    # Documents only `sort` and `filter`.
    "tasks": InvoicedEndpointConfig(path="/tasks", supports_updated_after=False),
    # Documents no list query parameters.
    "credit_balance_adjustments": InvoicedEndpointConfig(
        path="/credit_balance_adjustments", supports_updated_after=False, sort=None
    ),
    # Events are immutable (no `updated_at`) and the list documents only a `related_to` filter.
    "events": InvoicedEndpointConfig(path="/events", supports_updated_after=False, sort=None),
    # Documents only `sort` and `filter`.
    "notes": InvoicedEndpointConfig(path="/notes", supports_updated_after=False),
    # The fan-out tables below list a child once per parent row and document no `updated_after`.
    # Contact and line item ids are only documented per customer, so the customer id is part of the key.
    "contacts": InvoicedEndpointConfig(
        path="/customers/{customer_id}/contacts",
        primary_keys=["customer_id", "id"],
        supports_updated_after=False,
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="customers",
            resolve_param="customer_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "customer_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
    # Metered usage attached to a customer and not yet invoiced (the "pending line items").
    "pending_line_items": InvoicedEndpointConfig(
        path="/customers/{customer_id}/line_items",
        primary_keys=["customer_id", "id"],
        supports_updated_after=False,
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="customers",
            resolve_param="customer_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "customer_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
    # One plan object per invoice. Most invoices have no plan, and their plan request would only 404.
    "payment_plans": InvoicedEndpointConfig(
        path="/invoices/{invoice_id}/payment_plan",
        primary_keys=["invoice_id", "id"],
        supports_updated_after=False,
        single_object=True,
        parent_required_field="payment_plan",
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="invoices",
            resolve_param="invoice_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "invoice_id"},
            child_response_actions=_SKIP_MISSING_PARENT,
        ),
    ),
}

ENDPOINTS = tuple(INVOICED_ENDPOINTS.keys())

SHOULD_SYNC_DEFAULT: dict[str, bool] = {
    endpoint: config.should_sync_default for endpoint, config in INVOICED_ENDPOINTS.items()
}

# Invoiced represents timestamps as UNIX epoch integers (`updated_at` in responses,
# `updated_after` as the matching request filter).
_UPDATED_AT_INCREMENTAL_FIELD: IncrementalField = {
    "label": "updated_at",
    "type": IncrementalFieldType.Integer,
    "field": "updated_at",
    "field_type": IncrementalFieldType.Integer,
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    endpoint: [_UPDATED_AT_INCREMENTAL_FIELD] if config.supports_updated_after else []
    for endpoint, config in INVOICED_ENDPOINTS.items()
}
