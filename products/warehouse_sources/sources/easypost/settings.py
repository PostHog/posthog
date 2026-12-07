from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType


@dataclass(frozen=True)
class EasypostEndpointConfig:
    name: str
    # Path segment under https://api.easypost.com/v2/. EasyPost list responses wrap the array
    # under a key matching the resource (e.g. `/shipments` -> {"shipments": [...]}), so the
    # endpoint name doubles as the response collection key.
    path: str
    incremental_fields: list[IncrementalField]
    # Stable creation timestamp used both as the incremental cursor and partition key. EasyPost
    # orders list results newest-first by creation time, so `created_at` is the only field whose
    # ordering the descending pagination + watermark logic can rely on.
    partition_key: Optional[str] = "created_at"
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Events are immutable once emitted, so they're append-only. Mutable resources (shipments,
    # trackers, …) still expose `created_at` incremental sync, which appends newly created rows;
    # later mutations to an existing row are only picked up by a full refresh.
    append_only: bool = False
    should_sync_default: bool = True
    # Cursor pagination (before_id + has_more). The lookup endpoints answer with the whole
    # collection in one response and carry no cursor.
    paginated: bool = True
    # Server-side `created_at` filter. Absent from /end_shippers and the lookup endpoints.
    supports_start_datetime: bool = True
    # /carrier_accounts answers with a bare JSON array instead of the usual {"<name>": [...]}.
    returns_bare_list: bool = False
    # Top-level keys dropped from every row before it reaches the warehouse.
    redacted_fields: tuple[str, ...] = ()
    # Collection key of the list response when it differs from the endpoint name.
    response_key: Optional[str] = None
    # /users/children pages oldest-first with `after_id` and documents no `before_id`.
    ascending: bool = False
    # Values substituted for `{}` in `path`. Each value is walked in turn into the same table.
    path_values: tuple[str, ...] = ()
    # Fan-out child: `{}` in `path` is the id of each row of this parent endpoint. Child rows
    # carry that id in `parent_id_field`.
    parent_endpoint: Optional[str] = None
    parent_id_field: str = "parent_id"
    # Monthly snapshot: `{}` in `path` is each closed `YYYY-MM` month from this one on.
    first_month: Optional[str] = None


def _created_at_fields() -> list[IncrementalField]:
    return [
        {
            "label": "created_at",
            "type": IncrementalFieldType.DateTime,
            "field": "created_at",
            "field_type": IncrementalFieldType.DateTime,
        },
    ]


# Cursor-paginated list endpoints (before_id/after_id + has_more) that all share the EasyPost
# object shape: a globally-unique prefixed `id`, plus `created_at` / `updated_at` ISO-8601
# timestamps. `start_datetime` filters server-side on `created_at`. `/carrier_accounts`,
# `/carrier_types` and `/metadata/carriers` are lookups answered in a single unpaginated response. `/parcels` has no
# list endpoint and `/webhooks` is unpaginated, so neither is exposed as a sync table here.
EASYPOST_ENDPOINTS: dict[str, EasypostEndpointConfig] = {
    "addresses": EasypostEndpointConfig(
        name="addresses",
        path="/addresses",
        incremental_fields=_created_at_fields(),
    ),
    "batches": EasypostEndpointConfig(
        name="batches",
        path="/batches",
        incremental_fields=_created_at_fields(),
    ),
    "carrier_accounts": EasypostEndpointConfig(
        name="carrier_accounts",
        path="/carrier_accounts",
        # No cursor and no time filter, so full refresh only. EasyPost serves this endpoint to
        # production API keys only, so a source connected with a test key cannot sync it — leave
        # it unselected rather than failing a table the user never asked for.
        incremental_fields=[],
        partition_key=None,
        should_sync_default=False,
        paginated=False,
        supports_start_datetime=False,
        returns_bare_list=True,
        # Carrier credentials. EasyPost masks password-type values but returns the rest in
        # plaintext, and anyone who can query the warehouse can read the synced row.
        redacted_fields=("fields", "credentials", "test_credentials"),
    ),
    "carriers": EasypostEndpointConfig(
        name="carriers",
        path="/metadata/carriers",
        # Platform-wide carrier metadata (service levels, predefined packages, supported
        # options), keyed by the single-word carrier name. It carries no id and no timestamps,
        # so full refresh only.
        incremental_fields=[],
        partition_key=None,
        primary_keys=["name"],
        paginated=False,
        supports_start_datetime=False,
    ),
    "carrier_types": EasypostEndpointConfig(
        name="carrier_types",
        path="/carrier_types",
        # The credential fields each carrier account type needs. Labels and visibility only, no
        # values. Like /carrier_accounts it is production-key only and unpaginated.
        incremental_fields=[],
        partition_key=None,
        primary_keys=["type"],
        should_sync_default=False,
        paginated=False,
        supports_start_datetime=False,
        returns_bare_list=True,
    ),
    "child_users": EasypostEndpointConfig(
        name="child_users",
        path="/users/children",
        # No time filter, so full refresh only. Production-key only.
        incremental_fields=[],
        should_sync_default=False,
        supports_start_datetime=False,
        response_key="children",
        ascending=True,
        # A User object can carry its API keys.
        redacted_fields=("api_keys",),
    ),
    "claims": EasypostEndpointConfig(
        name="claims",
        path="/claims",
        incremental_fields=_created_at_fields(),
    ),
    "claim_messages": EasypostEndpointConfig(
        name="claim_messages",
        path="/claims/{}/messages",
        # One request per claim, and the list takes no time filter, so full refresh only. A new
        # message can land on an old claim, so a `created_at` filter on the claims would miss it.
        incremental_fields=[],
        should_sync_default=False,
        supports_start_datetime=False,
        response_key="messages",
        ascending=True,
        primary_keys=["claim_id", "id"],
        parent_endpoint="claims",
        parent_id_field="claim_id",
    ),
    "claim_payout_reports": EasypostEndpointConfig(
        name="claim_payout_reports",
        path="/claim_payout_reports/{}",
        # One snapshot per closed month. Accounts outside the monthly payout flow get a 404 for
        # every month, so it stays unselected by default. A snapshot still changes after it is
        # closed (`status`, and `payout_id` once the payout is sent), so full refresh only.
        incremental_fields=[],
        partition_key=None,
        should_sync_default=False,
        paginated=False,
        supports_start_datetime=False,
        # The EasyPost client libraries added the Claims API in July 2024. No payout month is earlier.
        first_month="2024-07",
    ),
    "end_shippers": EasypostEndpointConfig(
        name="end_shippers",
        path="/end_shippers",
        # /end_shippers paginates by cursor but takes no start_datetime, so the descending
        # client-side watermark stop is what bounds an incremental run. EasyPost opens this API
        # to enabled accounts only, so it stays unselected by default.
        incremental_fields=_created_at_fields(),
        should_sync_default=False,
        supports_start_datetime=False,
    ),
    "events": EasypostEndpointConfig(
        name="events",
        path="/events",
        incremental_fields=_created_at_fields(),
        append_only=True,
    ),
    "insurances": EasypostEndpointConfig(
        name="insurances",
        path="/insurances",
        incremental_fields=_created_at_fields(),
    ),
    "pickups": EasypostEndpointConfig(
        name="pickups",
        path="/pickups",
        incremental_fields=_created_at_fields(),
    ),
    "refunds": EasypostEndpointConfig(
        name="refunds",
        path="/refunds",
        incremental_fields=_created_at_fields(),
    ),
    "referral_customers": EasypostEndpointConfig(
        name="referral_customers",
        path="/referral_customers",
        # Forge partner accounts only, and production-key only. No time filter, so full refresh only.
        incremental_fields=[],
        should_sync_default=False,
        supports_start_datetime=False,
        # A User object can carry its API keys.
        redacted_fields=("api_keys",),
    ),
    "reports": EasypostEndpointConfig(
        name="reports",
        path="/reports/{}",
        # Reports change status after creation (new -> available) and the list takes no time
        # filter, so full refresh only. Ids carry a per-type prefix, so `id` stays unique.
        incremental_fields=[],
        should_sync_default=False,
        supports_start_datetime=False,
        path_values=("cash_flow", "insurance", "payment_log", "refund", "shipment", "shipment_invoice", "tracker"),
        # Signed download link to the report CSV.
        redacted_fields=("url",),
    ),
    "scan_forms": EasypostEndpointConfig(
        name="scan_forms",
        path="/scan_forms",
        incremental_fields=_created_at_fields(),
    ),
    "shipments": EasypostEndpointConfig(
        name="shipments",
        path="/shipments",
        incremental_fields=_created_at_fields(),
    ),
    "trackers": EasypostEndpointConfig(
        name="trackers",
        path="/trackers",
        incremental_fields=_created_at_fields(),
    ),
    "usps_claims": EasypostEndpointConfig(
        name="usps_claims",
        path="/carrier_claims/usps_claims",
        # USPS lost/damaged claims, separate from insurance /claims. A claim carries no
        # `created_at` and the list takes no time filter, so full refresh only. Accounts not
        # enrolled in USPS claims get a 422, so it stays unselected by default.
        incremental_fields=[],
        partition_key=None,
        should_sync_default=False,
        supports_start_datetime=False,
    ),
}

ENDPOINTS = tuple(EASYPOST_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in EASYPOST_ENDPOINTS.items()
}
