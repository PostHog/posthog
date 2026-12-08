from dataclasses import field
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field

PAYPAL_HOSTS: dict[str, str] = {
    "live": "https://api-m.paypal.com",
    "sandbox": "https://api-m.sandbox.paypal.com",
}

# How each endpoint walks its result set:
#   date_window  -> Transaction Search: slice the range into windows, then page within each window
#   page_number  -> `page` / `page_size`, with `total_pages` in the body
#   page_token   -> opaque `next_page_token` on the `rel="next"` HATEOAS link
#   single       -> one request
PaginationMode = Literal["date_window", "page_number", "page_token", "single"]

# Transaction Search rejects a range wider than 31 days and a query that matches more than 10,000
# records (RESULTSET_TOO_LARGE). A week keeps a busy account under the record cap.
TRANSACTION_WINDOW_DAYS = 7
# Transaction Search serves three years of history.
TRANSACTION_HISTORY_DAYS = 3 * 365
# The disputes list rejects an `update_time_after` older than 180 days. One day of margin keeps a
# clamped value inside PayPal's moving cutoff.
DISPUTE_HISTORY_DAYS = 179
# Transaction Search has no update-time filter, and a transaction can change status after it is
# created (a pending eCheck clears, a payment is reversed). Each incremental run re-reads this
# window, and the merge on transaction_id refreshes the restated rows. It also covers the delay of
# up to three hours before a new transaction becomes searchable.
TRANSACTIONS_INCREMENTAL_LOOKBACK_SECONDS = 30 * 24 * 60 * 60


@frozen
class PayPalEndpointConfig:
    path: str
    # Response key that holds the rows.
    data_selector: str
    primary_key: list[str]
    pagination: PaginationMode
    page_size: int = 100
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    partition_key: str | None = None
    # The REST app feature that the endpoint needs. A new REST app has none of them turned on.
    required_feature: str | None = None


PAYPAL_ENDPOINTS: dict[str, PayPalEndpointConfig] = {
    "transactions": PayPalEndpointConfig(
        path="/v1/reporting/transactions",
        data_selector="transaction_details",
        # Lifted out of `transaction_info`; the row has no top-level id.
        primary_key=["transaction_id"],
        pagination="date_window",
        # The documented maximum.
        page_size=500,
        incremental_fields=[incremental_field("transaction_initiation_date")],
        partition_key="transaction_initiation_date",
        required_feature="Transaction search",
    ),
    "balances": PayPalEndpointConfig(
        path="/v1/reporting/balances",
        data_selector="balances",
        # One row per currency held by the account, as of the sync.
        primary_key=["account_id", "currency"],
        pagination="single",
        required_feature="Transaction search",
    ),
    "disputes": PayPalEndpointConfig(
        path="/v1/customer/disputes",
        data_selector="items",
        primary_key=["dispute_id"],
        pagination="page_token",
        # The documented maximum.
        page_size=50,
        # Sent as `update_time_after`, so a dispute whose status changed is read again.
        incremental_fields=[incremental_field("update_time")],
        partition_key="create_time",
        required_feature="Disputes",
    ),
    "invoices": PayPalEndpointConfig(
        path="/v2/invoicing/invoices",
        data_selector="items",
        primary_key=["id"],
        pagination="page_number",
        required_feature="Invoicing",
    ),
    "plans": PayPalEndpointConfig(
        path="/v1/billing/plans",
        data_selector="plans",
        primary_key=["id"],
        pagination="page_number",
        # The documented maximum.
        page_size=20,
        partition_key="create_time",
        required_feature="Subscriptions",
    ),
    "products": PayPalEndpointConfig(
        path="/v1/catalogs/products",
        data_selector="products",
        primary_key=["id"],
        pagination="page_number",
        # The documented maximum.
        page_size=20,
        partition_key="create_time",
        required_feature="Subscriptions",
    ),
}

ENDPOINTS = tuple(PAYPAL_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in PAYPAL_ENDPOINTS.items() if config.incremental_fields
}
