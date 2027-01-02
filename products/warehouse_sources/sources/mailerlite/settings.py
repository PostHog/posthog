from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, ResponseAction

# MailerLite caps list endpoints at 100 rows per page; default is 25.
PAGE_SIZE = 100


@dataclass(frozen=True)
class MailerLiteEndpointConfig:
    name: str
    path: str
    # Stable datetime field used for partitioning. Must be a created-style field that
    # never changes after a row is written (never updated_at). `None` disables partitioning.
    partition_key: Optional[str] = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    fanout: Optional[DependentEndpointConfig] = None
    # Runs on each fan-out parent row before the child binds to it; a list return explodes the row.
    parent_data_map: Optional[Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]] = None
    # Runs on each child row after the parent fields are attached; a list return explodes the row.
    row_map: Optional[Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]] = None
    page_size: int = PAGE_SIZE
    # Lookup endpoints return their whole list in one response and document no `limit` param.
    paginated: bool = True
    # Unused (every endpoint is full refresh); kept so the config satisfies FanoutEndpointLike.
    incremental_fields: list[Any] = field(default_factory=list)
    default_incremental_field: Optional[str] = None


# A parent deleted between the parent listing and its child fetch answers 404; ignoring it keeps
# the fan-out going instead of failing the whole table.
_CHILD_404_IGNORE: list[ResponseAction] = [{"status_code": 404, "action": "ignore"}]

# `filter[status]` is required on the automation activity endpoint and takes one value per
# request, so each automation row fans out into one parent row per status.
AUTOMATION_ACTIVITY_STATUSES: tuple[str, ...] = ("active", "completed", "canceled", "failed")


_SHOP_FANOUT = DependentEndpointConfig(
    parent_name="ecommerce_shops",
    resolve_param="shop_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "shop_id"},
    child_response_actions=_CHILD_404_IGNORE,
)


def _form_subscribers(form_type: str) -> MailerLiteEndpointConfig:
    # Defaults `filter[status]` to `active`, like the group and segment membership endpoints.
    return MailerLiteEndpointConfig(
        name=f"forms_{form_type}_subscribers",
        path="/forms/{form_id}/subscribers",
        partition_key="created_at",
        primary_keys=["form_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name=f"forms_{form_type}",
            resolve_param="form_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "form_id"},
            child_response_actions=_CHILD_404_IGNORE,
        ),
    )


def _explode_automation_statuses(automation: dict[str, Any]) -> list[dict[str, Any]]:
    return [{**automation, "activity_status": status} for status in AUTOMATION_ACTIVITY_STATUSES]


# The shop products list carries each product's `variants` and `categories` inline, so the variant
# and category join tables come from that one listing rather than a request per product or category.
def _explode_product_variants(product: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {**variant, "shop_id": product.get("shop_id"), "product_id": product.get("id")}
        for variant in product.get("variants") or []
        if isinstance(variant, dict)
    ]


def _explode_product_categories(product: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"shop_id": product.get("shop_id"), "category_id": category.get("id"), "product_id": product.get("id")}
        for category in product.get("categories") or []
        if isinstance(category, dict)
    ]


# MailerLite's current API (https://connect.mailerlite.com/api) exposes no server-side
# timestamp filter on any list endpoint, so every endpoint is full-refresh only. See
# api_inventory.md for the verification notes. All list responses are flat JSON objects
# wrapped in `{"data": [...], "links": {...}, "meta": {...}}` and paginate by following
# `links.next` (cursor for subscriber lists, page number for the rest).
MAILERLITE_ENDPOINTS: dict[str, MailerLiteEndpointConfig] = {
    "subscribers": MailerLiteEndpointConfig(
        name="subscribers",
        path="/subscribers",
        partition_key="created_at",
    ),
    "campaigns": MailerLiteEndpointConfig(
        name="campaigns",
        path="/campaigns",
        partition_key="created_at",
    ),
    "groups": MailerLiteEndpointConfig(
        name="groups",
        path="/groups",
        partition_key="created_at",
    ),
    "segments": MailerLiteEndpointConfig(
        name="segments",
        path="/segments",
        partition_key="created_at",
    ),
    "fields": MailerLiteEndpointConfig(
        name="fields",
        path="/fields",
        # Custom field definitions carry no creation timestamp, so they aren't partitioned.
        partition_key=None,
    ),
    "automations": MailerLiteEndpointConfig(
        name="automations",
        path="/automations",
        partition_key="created_at",
    ),
    "forms_popup": MailerLiteEndpointConfig(
        name="forms_popup",
        path="/forms/popup",
        partition_key="created_at",
    ),
    "forms_embedded": MailerLiteEndpointConfig(
        name="forms_embedded",
        path="/forms/embedded",
        partition_key="created_at",
    ),
    "forms_promotion": MailerLiteEndpointConfig(
        name="forms_promotion",
        path="/forms/promotion",
        partition_key="created_at",
    ),
    "webhooks": MailerLiteEndpointConfig(
        name="webhooks",
        path="/webhooks",
        partition_key="created_at",
    ),
    "campaign_subscriber_activity": MailerLiteEndpointConfig(
        name="campaign_subscriber_activity",
        path="/campaigns/{campaign_id}/reports/subscriber-activity",
        # Activity rows carry no creation timestamp of their own.
        partition_key=None,
        primary_keys=["campaign_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="campaigns",
            resolve_param="campaign_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "campaign_id"},
            # Reports only exist for sent campaigns, and the campaign list defaults to `ready`.
            parent_params={"filter[status]": "sent"},
            # Without `include=subscriber` a row holds only its counts, not who they belong to.
            child_params={"include": "subscriber"},
            child_response_actions=_CHILD_404_IGNORE,
        ),
    ),
    # Membership endpoints default `filter[status]` to `active`, so these tables hold active
    # members only, matching what the MailerLite app shows for a group or segment.
    "group_subscribers": MailerLiteEndpointConfig(
        name="group_subscribers",
        path="/groups/{group_id}/subscribers",
        partition_key="created_at",
        primary_keys=["group_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="groups",
            resolve_param="group_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "group_id"},
            child_response_actions=_CHILD_404_IGNORE,
        ),
    ),
    "segment_subscribers": MailerLiteEndpointConfig(
        name="segment_subscribers",
        path="/segments/{segment_id}/subscribers",
        partition_key="created_at",
        primary_keys=["segment_id", "id"],
        fanout=DependentEndpointConfig(
            parent_name="segments",
            resolve_param="segment_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "segment_id"},
            child_response_actions=_CHILD_404_IGNORE,
        ),
    ),
    "automation_activity": MailerLiteEndpointConfig(
        name="automation_activity",
        path="/automations/{automation_id}/activity?filter[status]={activity_status}",
        # `date` can move as a subscriber advances through the automation, so it isn't stable.
        partition_key=None,
        primary_keys=["automation_id", "id"],
        parent_data_map=_explode_automation_statuses,
        fanout=DependentEndpointConfig(
            parent_name="automations",
            resolve_param="automation_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "automation_id"},
            child_params={
                "activity_status": {"type": "resolve", "resource": "automations", "field": "activity_status"}
            },
            child_response_actions=_CHILD_404_IGNORE,
        ),
    ),
    "ecommerce_shops": MailerLiteEndpointConfig(
        name="ecommerce_shops",
        path="/ecommerce/shops",
        partition_key="created_at",
        # The shops list defaults to 50 rows per page and documents no higher cap.
        page_size=50,
    ),
    # Shop-scoped e-commerce ids aren't documented as globally unique, so the shop id is part of
    # each child key.
    "ecommerce_orders": MailerLiteEndpointConfig(
        name="ecommerce_orders",
        path="/ecommerce/shops/{shop_id}/orders",
        partition_key="created_at",
        primary_keys=["shop_id", "id"],
        fanout=_SHOP_FANOUT,
    ),
    "ecommerce_products": MailerLiteEndpointConfig(
        name="ecommerce_products",
        path="/ecommerce/shops/{shop_id}/products",
        # Product objects carry no creation timestamp.
        partition_key=None,
        primary_keys=["shop_id", "id"],
        fanout=_SHOP_FANOUT,
    ),
    "ecommerce_categories": MailerLiteEndpointConfig(
        name="ecommerce_categories",
        path="/ecommerce/shops/{shop_id}/categories",
        partition_key="created_at",
        primary_keys=["shop_id", "id"],
        fanout=_SHOP_FANOUT,
    ),
    "ecommerce_customers": MailerLiteEndpointConfig(
        name="ecommerce_customers",
        path="/ecommerce/shops/{shop_id}/customers",
        partition_key="created_at",
        primary_keys=["shop_id", "id"],
        fanout=_SHOP_FANOUT,
    ),
    "ecommerce_product_variants": MailerLiteEndpointConfig(
        name="ecommerce_product_variants",
        path="/ecommerce/shops/{shop_id}/products",
        # Variant objects carry no creation timestamp.
        partition_key=None,
        primary_keys=["shop_id", "product_id", "id"],
        fanout=_SHOP_FANOUT,
        row_map=_explode_product_variants,
    ),
    "ecommerce_category_products": MailerLiteEndpointConfig(
        name="ecommerce_category_products",
        path="/ecommerce/shops/{shop_id}/products",
        partition_key=None,
        primary_keys=["shop_id", "category_id", "product_id"],
        fanout=_SHOP_FANOUT,
        row_map=_explode_product_categories,
    ),
    # The forms list is split by type, so each type's signups come through that type's form table.
    "forms_popup_subscribers": _form_subscribers("popup"),
    "forms_embedded_subscribers": _form_subscribers("embedded"),
    "forms_promotion_subscribers": _form_subscribers("promotion"),
    "timezones": MailerLiteEndpointConfig(
        name="timezones",
        path="/timezones",
        paginated=False,
    ),
    "campaign_languages": MailerLiteEndpointConfig(
        name="campaign_languages",
        path="/campaigns/languages",
        paginated=False,
    ),
}

ENDPOINTS = tuple(MAILERLITE_ENDPOINTS.keys())


# MailerLite names its events `<resource>.<action>`, so the hog template routes on the part
# before the dot and one entry covers every subscriber event.
WEBHOOK_RESOURCE_MAP: dict[str, str] = {"subscribers": "subscriber"}

# Only the events whose delivery carries the whole subscriber object are subscribed, so a
# webhook row is a drop-in replacement for a polled one:
#   - flat events put the subscriber's fields at the payload root next to `event`/`account_id`
#   - the two group events nest the same object under `subscriber`
# Deliberately left out:
#   - `subscriber.deleted` needs `batchable: true`, which changes the delivery envelope, and a
#     deletion can't be expressed as a merge row anyway
#   - `subscriber.automation_triggered` / `subscriber.automation_completed` report automation
#     progress rather than a change to the subscriber's own fields
#   - every `campaign.*` event (see WEBHOOK_SCHEMA_NAMES)
SUBSCRIBER_WEBHOOK_EVENTS: tuple[str, ...] = (
    "subscriber.active",
    "subscriber.added_to_group",
    "subscriber.bounced",
    "subscriber.created",
    "subscriber.removed_from_group",
    "subscriber.spam_reported",
    "subscriber.unsubscribed",
    "subscriber.updated",
)

SCHEMA_TO_WEBHOOK_EVENTS: dict[str, tuple[str, ...]] = {"subscribers": SUBSCRIBER_WEBHOOK_EVENTS}

# `subscribers` is the only webhook-eligible table. `campaigns` is deliberately excluded:
# `campaign.sent` delivers just {id, name, total_recipients, preview_url, date}, a fraction of
# the polled campaign object (status, type, settings, filter, emails, stats), and once a schema
# has webhooks enabled the poll is skipped — so wiring it would drop the columns polling
# collects today. `campaign.open` / `campaign.click` are per-recipient engagement with no event
# id and no event timestamp in the payload, so they can't form a stable primary key or a
# partition/ordering column for a webhook-only table.
WEBHOOK_SCHEMA_NAMES: frozenset[str] = frozenset(SCHEMA_TO_WEBHOOK_EVENTS)

ALL_WEBHOOK_EVENTS: list[str] = sorted({event for events in SCHEMA_TO_WEBHOOK_EVENTS.values() for event in events})


# The new MailerLite API (connect.mailerlite.com) is date-versioned through the `X-Version`
# header and serves the latest version when it's absent. Framework version labels map to that
# header here: `v1` predates version pinning and sends no header (the exact behaviour existing
# sources sync under), `v2` pins MailerLite's documented version date so responses stay on a
# fixed shape instead of silently tracking "latest".
MAILERLITE_V1 = "v1"
MAILERLITE_V2 = "v2"

SUPPORTED_VERSIONS: tuple[str, ...] = (MAILERLITE_V1, MAILERLITE_V2)
DEFAULT_VERSION = MAILERLITE_V2

# `None` means "send no `X-Version` header". `2038-01-19` is the version-pin value MailerLite's
# own docs and official SDK publish for locking the API version.
API_VERSION_HEADERS: dict[str, str | None] = {
    MAILERLITE_V1: None,
    MAILERLITE_V2: "2038-01-19",
}

# A supported version missing from the map would fall through to `None` (no header) and
# silently track "latest" — the drift this framework exists to prevent. Fail loudly instead.
assert set(API_VERSION_HEADERS) == set(SUPPORTED_VERSIONS), (
    "API_VERSION_HEADERS must map every supported MailerLite version"
)
