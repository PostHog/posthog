from typing import Literal

from products.warehouse_sources.sources.sdk import frozen

BASE_URL = "https://api.fintoc.com"
API_VERSION = "2026-02-01"

LinkTokenKind = Literal["open_banking", "fiscal"]


@frozen
class FintocEndpoint:
    path: str
    page_size_param: str | None = "limit"
    primary_keys: tuple[str, ...] = ("id",)
    partition_key: str | None = "created_at"
    link_token: LinkTokenKind | None = None
    incremental_field: str | None = None
    # Name of the endpoint whose IDs fill `{<parent_key>}` in the path and the `parent_key` column.
    parent: str | None = None
    parent_key: str = "account_id"
    params: tuple[tuple[str, str], ...] = ()
    data_selector: str = "$"
    # One request series per value, sent as `resource_type` and stored as `payout_resource_type`,
    # because refund rows already have their own `resource_type` field.
    resource_types: tuple[str, ...] = ()
    webhook_object: str | None = None
    webhook_events: tuple[str, ...] = ()


# Creation-date filters miss later status changes; timestamp filtering also needs live verification.
ENDPOINTS: dict[str, FintocEndpoint] = {
    "payment_intents": FintocEndpoint(
        path="/v2/payment_intents",
        webhook_object="payment_intent",
        webhook_events=tuple(
            f"payment_intent.{status}" for status in ("succeeded", "rejected", "failed", "pending", "expired")
        ),
    ),
    "transfers": FintocEndpoint(
        path="/v2/transfers",
        webhook_object="transfer",
        webhook_events=(
            "transfer.inbound.succeeded",
            "transfer.inbound.returned",
            "transfer.inbound.return_failed",
            "transfer.inbound.rejected",
            "transfer.inbound.reversed",
            "transfer.outbound.succeeded",
            "transfer.outbound.partially_succeeded",
            "transfer.outbound.failed",
            "transfer.outbound.returned",
            "transfer.outbound.reversed",
        ),
    ),
    "transfer_batches": FintocEndpoint(path="/v2/transfer_batches"),
    "refunds": FintocEndpoint(
        path="/v1/refunds",
        page_size_param="per_page",
        webhook_object="refund",
        webhook_events=("refund.succeeded", "refund.failed", "refund.in_progress"),
    ),
    "charges": FintocEndpoint(
        path="/v1/charges",
        page_size_param="per_page",
        webhook_object="charge",
        webhook_events=("charge.succeeded", "charge.failed"),
    ),
    "checkout_sessions": FintocEndpoint(
        path="/v2/checkout_sessions",
        webhook_object="checkout_session",
        webhook_events=("checkout_session.finished", "checkout_session.expired"),
    ),
    "payout_resources": FintocEndpoint(
        path="/v1/payouts/{payout_id}/resources",
        page_size_param="per_page",
        primary_keys=("payout_id", "payout_resource_type", "id"),
        parent="payouts",
        parent_key="payout_id",
        resource_types=("payment_intent", "charge", "refund", "refund_adjustment"),
    ),
    "subscriptions": FintocEndpoint(path="/v2/subscriptions"),
    "invoices": FintocEndpoint(
        path="/v2/invoices",
        webhook_object="invoice",
        webhook_events=tuple(
            f"invoice.{status}"
            for status in (
                "created",
                "finalized",
                "paid",
                "payment_created",
                "payment_failed",
                "payment_succeeded",
                "voided",
            )
        ),
    ),
    "customers": FintocEndpoint(path="/v2/customers"),
    "links": FintocEndpoint(path="/v1/links", page_size_param="per_page"),
    "accounts": FintocEndpoint(
        path="/v1/accounts",
        page_size_param="per_page",
        partition_key=None,
        link_token="open_banking",
    ),
    "movements": FintocEndpoint(
        path="/v1/accounts/{account_id}/movements",
        page_size_param="per_page",
        primary_keys=("account_id", "id"),
        partition_key=None,
        link_token="open_banking",
        parent="accounts",
    ),
    "payment_methods": FintocEndpoint(path="/v2/payment_methods"),
    # The disputes list documents no pagination parameters.
    "disputes": FintocEndpoint(path="/v1/disputes", page_size_param=None),
    "business_accounts": FintocEndpoint(path="/v2/accounts", partition_key=None),
    "business_account_movements": FintocEndpoint(
        path="/v2/accounts/{account_id}/movements",
        primary_keys=("account_id", "id"),
        partition_key="transaction_date",
        parent="business_accounts",
    ),
    "account_numbers": FintocEndpoint(path="/v2/account_numbers"),
    "fiscal_invoices": FintocEndpoint(
        path="/v1/invoices",
        page_size_param="per_page",
        partition_key="date",
        link_token="fiscal",
    ),
    "tax_returns": FintocEndpoint(
        path="/v1/tax_returns",
        page_size_param="per_page",
        partition_key=None,
        link_token="fiscal",
    ),
    "tax_statements": FintocEndpoint(
        path="/v1/tax_statements",
        page_size_param="per_page",
        partition_key=None,
        link_token="fiscal",
    ),
    "payment_links": FintocEndpoint(path="/v1/payment_links", page_size_param="per_page"),
    # Events never change after creation, so the `since` creation filter is a safe incremental cursor.
    "events": FintocEndpoint(path="/v2/events", incremental_field="created_at"),
    "entities": FintocEndpoint(path="/v2/entities", partition_key=None),
}

# Fintoc has no endpoint that lists payouts, so payout IDs come from the `payout.created` events.
PARENT_ENDPOINTS: dict[str, FintocEndpoint] = {
    "payouts": FintocEndpoint(
        path="/v2/events",
        partition_key=None,
        params=(("type", "payout.created"),),
        data_selector="[*].data",
    ),
}

AUTH_ERROR = "Your Fintoc API key or link token is invalid or expired. Check your credentials and reconnect."
PERMISSION_ERROR = "Your Fintoc API key cannot access this resource. Check your Fintoc product permissions."
LINK_TOKEN_ERROR = (
    "Add link tokens to import open-banking accounts and movements. Fintoc does not return tokens when listing links."
)
FISCAL_LINK_TOKEN_ERROR = (
    "Add fiscal link tokens to import fiscal invoices, tax returns, and tax statements. "
    "Fintoc does not return tokens when listing links."
)
LINK_TOKEN_ERRORS: dict[LinkTokenKind, str] = {"open_banking": LINK_TOKEN_ERROR, "fiscal": FISCAL_LINK_TOKEN_ERROR}
