from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen, incremental_field

BASE_URL = "https://marketplace.walmartapis.com"
TOKEN_PATH = "/v3/token"
SERVICE_NAME = "Walmart Marketplace"
# Access tokens last 15 minutes. Mint a new one a little before that.
TOKEN_LIFETIME_SECONDS = 14 * 60

# How each endpoint walks its rows:
#   cursor_windows -> one-day windows on a date filter, each walked with `nextCursor`
#   cursor         -> one `nextCursor` walk
#   recon          -> one JSON reconciliation report per available date, paged by offset
Pagination = Literal["cursor_windows", "cursor", "recon"]

# The orders list serves 180 days of history and at most 10,000 orders per query. One day of
# margin keeps the floor inside Walmart's moving cutoff.
ORDER_HISTORY_DAYS = 179
ORDER_WINDOW_DAYS = 1
MAX_ORDERS_PER_QUERY = 10_000
# A window that matches more orders than the cap is halved, down to this length.
MIN_ORDER_WINDOW_SECONDS = 60 * 60
# The orders list returns only seller-fulfilled orders unless it is asked for another node type.
SHIP_NODE_TYPES = ("SellerFulfilled", "WFSFulfilled", "3PLFulfilled")
# Rows per reconciliation report page (the documented maximum).
RECON_PAGE_SIZE = 1000


@frozen
class WalmartEndpointConfig:
    path: str
    primary_key: list[str]
    pagination: Pagination
    # Each path is a list of keys from the response root to the rows.
    rows_path: tuple[str, ...] = ()
    cursor_path: tuple[str, ...] = ()
    # The documented maximum.
    page_size: int = 200
    # Filter params a full refresh and an incremental run send for their date range.
    created_start_param: str | None = None
    created_end_param: str | None = None
    modified_start_param: str | None = None
    modified_end_param: str | None = None
    incremental_fields: tuple[IncrementalField, ...] = ()
    partition_key: str | None = None


WALMART_ENDPOINTS: dict[str, WalmartEndpointConfig] = {
    "orders": WalmartEndpointConfig(
        path="/v3/orders",
        primary_key=["purchaseOrderId"],
        pagination="cursor_windows",
        rows_path=("list", "elements", "order"),
        cursor_path=("list", "meta", "nextCursor"),
        created_start_param="createdStartDate",
        created_end_param="createdEndDate",
        modified_start_param="lastModifiedStartDate",
        modified_end_param="lastModifiedEndDate",
        # An order has no last-modified field, so the watermark is the newest order date. An
        # incremental run asks for orders modified since then, which covers every change made
        # after the previous run.
        incremental_fields=(incremental_field("orderDate", IncrementalFieldType.Integer),),
    ),
    "returns": WalmartEndpointConfig(
        path="/v3/returns",
        primary_key=["returnOrderId"],
        pagination="cursor",
        rows_path=("returnOrders",),
        cursor_path=("meta", "nextCursor"),
        modified_start_param="returnLastModifiedStartDate",
        modified_end_param="returnLastModifiedEndDate",
        # Same approach as orders: the newest return date bounds the next run's modified filter.
        incremental_fields=(incremental_field("returnOrderDate"),),
        partition_key="returnOrderDate",
    ),
    "reconciliation_report": WalmartEndpointConfig(
        path="/v3/report/reconreport/reconFileJson",
        # Report rows carry no id, and one transaction spans several rows (one per amount type).
        primary_key=["report_date", "row_number"],
        pagination="recon",
        page_size=RECON_PAGE_SIZE,
        incremental_fields=(incremental_field("report_date", IncrementalFieldType.Date),),
        partition_key="report_date",
    ),
}

AVAILABLE_RECON_FILES_PATH = "/v3/report/reconreport/availableReconFiles"

ENDPOINTS = tuple(WALMART_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: list(config.incremental_fields) for name, config in WALMART_ENDPOINTS.items() if config.incremental_fields
}
