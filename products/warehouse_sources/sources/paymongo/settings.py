from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, frozen

BASE_URL = "https://api.paymongo.com/v1/"
INVOICES_BASE_URL = "https://invoices-api.paymongo.com/v1/"
PAGE_SIZE = 10
WEBHOOK_EVENTS = ("payment.paid", "payment.failed", "payment.refunded", "payment.refund.updated")


@frozen
class PaymongoEndpoint:
    path: str
    pagination: Literal["after", "ledger", "payout", "single"] = "after"
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: str = "created_at"
    base_url: str = BASE_URL
    cursor_param: str = "after"
    parent: str | None = None


ENDPOINTS = {
    "payments": PaymongoEndpoint(path="payments"),
    "refunds": PaymongoEndpoint(path="refunds?data.attributes.payment_id={payment_id}", parent="payments"),
    "links": PaymongoEndpoint(path="payment_links", pagination="single"),
    "payouts": PaymongoEndpoint(path="payouts", pagination="payout"),
    "webhooks": PaymongoEndpoint(path="webhooks"),
    # PayMongo documents no uniqueness for transaction IDs across payouts, so key them per payout.
    "payout_transactions": PaymongoEndpoint(
        path="payouts/{payout_id}/transactions",
        pagination="payout",
        primary_keys=("_payouts_id", "id"),
        parent="payouts",
    ),
    "subscriptions": PaymongoEndpoint(path="subscriptions"),
    "invoices": PaymongoEndpoint(path="invoices", base_url=INVOICES_BASE_URL, cursor_param="starting_after"),
    # The Customer API documents no pagination parameters for its list.
    "customers": PaymongoEndpoint(path="customers", pagination="single"),
    "subscription_plans": PaymongoEndpoint(path="subscriptions/plans"),
    "ledger_transactions": PaymongoEndpoint(path="ledger_transactions", pagination="ledger"),
}

# Creation-time filters cannot capture later refunds or status changes, and remain unverified.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}
