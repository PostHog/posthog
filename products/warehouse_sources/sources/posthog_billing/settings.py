from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, incremental_field

REGION_HOSTS: dict[str, str] = {
    "us": "https://us.posthog.com",
    "eu": "https://eu.posthog.com",
}

EndpointKind = Literal["timeseries", "invoices", "forecast", "projects"]

# Billing restates recent days when late usage reports arrive, so each incremental run reads the
# last week again and the merge replaces those rows.
TIMESERIES_LOOKBACK = timedelta(days=7)


@dataclass(frozen=True)
class PosthogBillingEndpointConfig:
    name: str
    kind: EndpointKind
    path: str
    primary_keys: list[str]
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    partition_key: str | None = None
    # Full billing access only: members never read these, whatever the organization allows them.
    needs_full_access: bool = False
    value_column: str = ""


POSTHOG_BILLING_ENDPOINTS: dict[str, PosthogBillingEndpointConfig] = {
    "spend_daily": PosthogBillingEndpointConfig(
        name="spend_daily",
        kind="timeseries",
        path="spend/timeseries/",
        primary_keys=["date", "usage_type", "project_id"],
        incremental_fields=[incremental_field("date", IncrementalFieldType.Date)],
        partition_key="date",
        value_column="amount_usd",
    ),
    "usage_daily": PosthogBillingEndpointConfig(
        name="usage_daily",
        kind="timeseries",
        path="usage/timeseries/",
        primary_keys=["date", "usage_type", "project_id"],
        incremental_fields=[incremental_field("date", IncrementalFieldType.Date)],
        partition_key="date",
        value_column="usage",
    ),
    "invoices": PosthogBillingEndpointConfig(
        name="invoices",
        kind="invoices",
        path="invoices/",
        primary_keys=["id"],
        needs_full_access=True,
    ),
    "forecast": PosthogBillingEndpointConfig(
        name="forecast",
        kind="forecast",
        path="forecast/",
        primary_keys=["kind", "key"],
        needs_full_access=True,
    ),
    "projects": PosthogBillingEndpointConfig(
        name="projects",
        kind="projects",
        path="projects/",
        primary_keys=["id"],
    ),
}

ENDPOINTS = tuple(POSTHOG_BILLING_ENDPOINTS)

INVOICE_FIELDS = (
    "id",
    "number",
    "status",
    "currency",
    "subtotal",
    "total",
    "amount_due",
    "amount_paid",
    "period_start",
    "period_end",
    "created",
    "due_date",
)

FORECAST_ITEM_FIELDS = (
    "kind",
    "key",
    "usage_key",
    "projected_usage",
    "projected_amount_usd",
    "projected_amount_usd_with_limit",
    "tier_forecast",
)

TIER_FORECAST_FIELDS = ("up_to", "projected_usage", "projected_amount_usd")

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in POSTHOG_BILLING_ENDPOINTS.items()
}

INCREMENTAL_LOOKBACK_SECONDS: dict[str, int] = {
    name: int(TIMESERIES_LOOKBACK.total_seconds())
    for name, config in POSTHOG_BILLING_ENDPOINTS.items()
    if config.kind == "timeseries"
}
