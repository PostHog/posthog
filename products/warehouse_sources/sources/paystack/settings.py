from dataclasses import dataclass, field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig


@dataclass(frozen=True)
class PaystackEndpointConfig:
    # API path relative to https://api.paystack.co (e.g. "/transaction").
    path: str
    # Paystack list resources expose a globally-unique integer `id`, unique across the account.
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Most list endpoints take `perPage`; a few newer ones document `per_page` instead.
    page_size_param: str = "perPage"
    # Paged by an opaque `meta.next` cursor instead of `page` / `perPage`.
    cursor_paginated: bool = False
    # Query param that carries the `meta.next` cursor on the next request.
    cursor_param: str = "cursor"
    # The whole list comes back in one response with no paging.
    single_page: bool = False
    params: dict[str, Any] = field(default_factory=dict)
    # False for a resource that is only listed as a fan-out parent and is not a table.
    selectable: bool = True
    # Set for resources only listed per parent row; the parent is re-listed each sync.
    fanout: Optional[DependentEndpointConfig] = None


# Paystack list endpoints. Each returns a `{"status", "message", "data": [...], "meta": {...}}`
# envelope and paginates by `page` / `perPage` (default 50, max 100). The schema name (dict key)
# is what `get_schemas` reports and what the synced warehouse table is named after.
#
# All endpoints are full-refresh today. Paystack list endpoints return rows newest-first
# (descending by creation time) and expose no documented stable ascending sort parameter, and the
# `from` / `to` creation-time filters could not be verified against the live API (no test
# credentials). Declaring incremental on unverified ordering risks watermark corruption, so
# incremental sync is intentionally deferred — see the note in `paystack.py`.
PAYSTACK_ENDPOINTS: dict[str, PaystackEndpointConfig] = {
    "Transactions": PaystackEndpointConfig(path="/transaction"),
    "Customers": PaystackEndpointConfig(path="/customer"),
    "Subscriptions": PaystackEndpointConfig(path="/subscription"),
    "Plans": PaystackEndpointConfig(path="/plan"),
    "Products": PaystackEndpointConfig(path="/product"),
    "PaymentRequests": PaystackEndpointConfig(path="/paymentrequest"),
    "Settlements": PaystackEndpointConfig(path="/settlement"),
    "Refunds": PaystackEndpointConfig(path="/refund"),
    "Transfers": PaystackEndpointConfig(path="/transfer"),
    "TransferRecipients": PaystackEndpointConfig(path="/transferrecipient"),
    "Disputes": PaystackEndpointConfig(path="/dispute"),
    "Subaccounts": PaystackEndpointConfig(path="/subaccount"),
    "PaymentPages": PaystackEndpointConfig(path="/page"),
    "TransactionSplits": PaystackEndpointConfig(path="/split", page_size_param="per_page"),
    "BalanceLedger": PaystackEndpointConfig(path="/balance/ledger"),
    "SettlementTransactions": PaystackEndpointConfig(
        path="/settlement/{settlement_id}/transactions",
        # A transaction id is unique on its own, but the key is scoped to the settlement so the
        # table stays unique even if Paystack ever lists one transaction under two settlements.
        primary_keys=["settlement_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="Settlements",
            resolve_param="settlement_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "settlement_id"},
        ),
    ),
    # The page size is left at Paystack's default because the endpoint documents no maximum.
    "DirectDebitMandateAuthorizations": PaystackEndpointConfig(
        path="/directdebit/mandate-authorizations", cursor_paginated=True
    ),
    "DedicatedAccounts": PaystackEndpointConfig(path="/dedicated_account"),
    "BulkCharges": PaystackEndpointConfig(path="/bulkcharge"),
    "BulkChargeCharges": PaystackEndpointConfig(
        path="/bulkcharge/{batch_code}/charges",
        primary_keys=["batch_code", "id"],
        fanout=DependentEndpointConfig(
            parent_name="BulkCharges",
            resolve_param="batch_code",
            resolve_field="batch_code",
            include_from_parent=["batch_code"],
            parent_field_renames={"batch_code": "batch_code"},
        ),
    ),
    "Countries": PaystackEndpointConfig(path="/country", single_page=True, selectable=False),
    # Without a `country` filter `/bank` lists Nigerian banks only, so the table fans out over
    # `/country`. The filter takes the country name: ISO codes match nothing, and the `currency`
    # filter leaves out some banks. `page` / `perPage` are ignored unless `use_cursor` is set.
    "Banks": PaystackEndpointConfig(
        path="/bank?country={country}",
        primary_keys=["country_id", "id"],
        cursor_paginated=True,
        cursor_param="next",
        params={"use_cursor": "true", "perPage": 100},
        fanout=DependentEndpointConfig(
            parent_name="Countries",
            resolve_param="country",
            resolve_field="name",
            include_from_parent=["id"],
            parent_field_renames={"id": "country_id"},
        ),
    ),
}

ENDPOINTS = tuple(name for name, config in PAYSTACK_ENDPOINTS.items() if config.selectable)
