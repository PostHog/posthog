from dataclasses import field
from datetime import timedelta

from products.warehouse_sources.sources.sdk import Endpoint, IncrementalField, frozen, incremental_field

BASE_URLS = {
    "production": "https://b2b.revolut.com/api/1.0",
    "sandbox": "https://sandbox-b2b.revolut.com/api/1.0",
}

# A transaction's state changes after it is created (pending to completed, declined or reverted),
# and the API can only filter on `created_at`. The default schema lookback reads this window again.
# Card pre-authorizations (hotels, car rentals) can stay pending for weeks, so the window is 30 days.
INCREMENTAL_LOOKBACK = timedelta(days=30)


@frozen
class RevolutBusinessEndpoint:
    endpoint: Endpoint
    page_size_param: str | None = None
    page_size: int | None = None
    # Set for lists that page by an exclusive upper bound on a timestamp (`to` or `created_before`).
    bound_param: str | None = None
    bound_field: str | None = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    partition_key: str | None = "created_at"
    parent: str | None = None
    parent_id_column: str | None = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Maps each incremental field to the query parameter that filters it from below, inclusive.
    incremental_filter_params: dict[str, str] = field(default_factory=dict)
    production_only: bool = False
    # Fields removed from each row before it is stored.
    dropped_fields: tuple[str, ...] = ()


def _bare_list(path: str) -> Endpoint:
    return {"path": path, "data_selector": None, "data_selector_required": True}


def _page_token_list(path: str, data_selector: str) -> Endpoint:
    return {
        "path": path,
        "data_selector": data_selector,
        "data_selector_required": True,
        "paginator": {"type": "cursor", "cursor_path": "next_page_token", "cursor_param": "page_token"},
    }


def _created_before(path: str, page_size: int) -> RevolutBusinessEndpoint:
    return RevolutBusinessEndpoint(
        endpoint=_bare_list(path),
        page_size_param="limit",
        page_size=page_size,
        bound_param="created_before",
        bound_field="created_at",
    )


def _page_token(path: str, data_selector: str) -> RevolutBusinessEndpoint:
    return RevolutBusinessEndpoint(
        endpoint=_page_token_list(path, data_selector), page_size_param="limit", page_size=500
    )


ENDPOINTS: dict[str, RevolutBusinessEndpoint] = {
    "accounts": RevolutBusinessEndpoint(endpoint={**_bare_list("/accounts"), "paginator": "single_page"}),
    "transactions": RevolutBusinessEndpoint(
        endpoint=_bare_list("/transactions"),
        page_size_param="count",
        page_size=1000,
        bound_param="to",
        bound_field="created_at",
        incremental_fields=[incremental_field("created_at")],
        incremental_filter_params={"created_at": "from"},
    ),
    "expenses": RevolutBusinessEndpoint(
        endpoint=_bare_list("/expenses"),
        page_size_param="count",
        page_size=500,
        bound_param="to",
        bound_field="expense_date",
        # `expense_date` moves from the transaction's creation time to its completion time, and an
        # expense has no creation time, so the table is not partitioned.
        partition_key=None,
        production_only=True,
    ),
    "counterparties": _created_before("/counterparties", 1000),
    "cards": _created_before("/cards", 100),
    "card_invitations": _created_before("/card-invitations", 100),
    "payout_links": RevolutBusinessEndpoint(
        endpoint=_bare_list("/payout-links"),
        page_size_param="limit",
        page_size=1000,
        bound_param="created_before",
        bound_field="created_at",
        # Anyone who has an active link and the recipient name can claim the payout.
        dropped_fields=("url",),
    ),
    "team_members": _created_before("/team-members", 1000),
    "roles": _created_before("/roles", 1000),
    "accounting_categories": _page_token("/accounting-categories", "accounting_categories"),
    "label_groups": _page_token("/label-groups", "label_groups"),
    "labels": RevolutBusinessEndpoint(
        endpoint={
            **_page_token_list("/label-groups/{group_id}/labels", "labels"),
            "params": {"group_id": {"type": "resolve", "resource": "label_groups", "field": "id"}},
        },
        page_size_param="limit",
        page_size=500,
        # Label IDs are only documented as unique within their label group.
        primary_keys=["label_group_id", "id"],
        parent="label_groups",
        parent_id_column="label_group_id",
    ),
    "tax_rates": _page_token("/tax-rates", "tax_rates"),
    "departments": _page_token("/departments", "departments"),
    "payment_drafts": RevolutBusinessEndpoint(
        endpoint={
            "path": "/payment-drafts",
            # Without `source`, the API returns only the drafts that were created with the API.
            "params": {"source": "all"},
            "data_selector": "payment_orders",
            "data_selector_required": True,
            "paginator": "single_page",
        },
        # A payment draft has no creation time.
        partition_key=None,
    ),
}

INCREMENTAL_FIELDS = {name: endpoint.incremental_fields for name, endpoint in ENDPOINTS.items()}

# The API key permission (scope) that each table needs, from the API reference.
READ_SCOPES: dict[str, str] = {
    "accounts": "accounts:read",
    "transactions": "transactions:read",
    "expenses": "expenses:read",
    "counterparties": "counterparties:read",
    "cards": "cards:read",
    "card_invitations": "card-invitations:read",
    "payout_links": "payout-links:read",
    "team_members": "team-members:read",
    "roles": "team-members:read",
    "accounting_categories": "accounting-categories:read",
    "label_groups": "labels:read",
    "labels": "labels:read",
    "tax_rates": "tax-rates:read",
    "departments": "departments:read",
    "payment_drafts": "payment-drafts:read",
}
