from dataclasses import field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    frozen,
)

PaginationStyle = Literal["cursor", "single_page"]

# Every cursor-paginated Kirora list takes `limit` from 1 to 100.
PAGE_SIZE = 100

# Late events: an SDK can send an event some time after it happened, and Kirora orders and
# filters accepted events by when they happened.
EVENTS_INCREMENTAL_LOOKBACK_SECONDS = 24 * 60 * 60
# A message row changes after it is created (delivered, opened, clicked, bounced), so an
# incremental read goes back 3 days to pick up most of those changes.
MESSAGES_INCREMENTAL_LOOKBACK_SECONDS = 3 * 24 * 60 * 60


def _datetime_field(name: str) -> IncrementalField:
    return {
        "label": name,
        "type": IncrementalFieldType.DateTime,
        "field": name,
        "field_type": IncrementalFieldType.DateTime,
    }


@frozen
class KiroraEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    pagination: PaginationStyle = "cursor"
    params: dict[str, Any] = field(default_factory=dict)
    # Only creation timestamps are stable enough to partition on.
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # The query param that takes the lower bound of an incremental read (inclusive).
    incremental_start_param: Optional[str] = None
    incremental_lookback_seconds: Optional[int] = None
    # The API key scopes the table needs. Each scope has a probe path in SCOPE_PROBE_PATHS.
    scopes: tuple[str, ...] = ()
    fanout: Optional[DependentEndpointConfig] = None
    page_size: int = PAGE_SIZE

    @property
    def default_incremental_field(self) -> Optional[str]:
        return self.incremental_fields[0]["field"] if self.incremental_fields else None


KIRORA_ENDPOINTS: dict[str, KiroraEndpointConfig] = {
    config.name: config
    for config in [
        KiroraEndpointConfig(
            name="contacts",
            scopes=("contacts:read",),
            path="/v1/contacts",
            primary_keys=["id"],
            partition_key="createdAt",
        ),
        KiroraEndpointConfig(
            name="events",
            scopes=("events:read",),
            path="/v1/events",
            primary_keys=["id"],
            # A rejected event can have no `occurredAt`; every event has `receivedAt`.
            partition_key="receivedAt",
            incremental_fields=[_datetime_field("occurredAt")],
            incremental_start_param="occurredAfter",
            incremental_lookback_seconds=EVENTS_INCREMENTAL_LOOKBACK_SECONDS,
        ),
        KiroraEndpointConfig(
            name="messages",
            scopes=("messages:read",),
            path="/v1/messages",
            primary_keys=["id"],
            partition_key="createdAt",
            incremental_fields=[_datetime_field("createdAt")],
            incremental_start_param="createdAfter",
            incremental_lookback_seconds=MESSAGES_INCREMENTAL_LOOKBACK_SECONDS,
        ),
        KiroraEndpointConfig(name="campaigns", scopes=("campaigns:read",), path="/v1/campaigns", primary_keys=["id"]),
        # The campaign and form lists leave archived rows out unless `archived=true`, which
        # lists only the archived ones.
        KiroraEndpointConfig(
            name="archived_campaigns",
            scopes=("campaigns:read",),
            path="/v1/campaigns",
            primary_keys=["id"],
            params={"archived": "true"},
        ),
        KiroraEndpointConfig(name="journeys", scopes=("journeys:read",), path="/v1/journeys", primary_keys=["id"]),
        KiroraEndpointConfig(name="lists", scopes=("lists:read",), path="/v1/lists", primary_keys=["id"]),
        KiroraEndpointConfig(name="segments", scopes=("segments:read",), path="/v1/segments", primary_keys=["id"]),
        KiroraEndpointConfig(name="topics", scopes=("topics:read",), path="/v1/topics", primary_keys=["id"]),
        KiroraEndpointConfig(name="tags", scopes=("tags:read",), path="/v1/tags", primary_keys=["id"]),
        KiroraEndpointConfig(
            name="attributes", scopes=("attributes:read",), path="/v1/attributes", primary_keys=["key"]
        ),
        KiroraEndpointConfig(
            name="event_catalog",
            scopes=("events:read",),
            path="/v1/events/catalog",
            primary_keys=["name"],
            # The default order is by `lastSeenAt`, which moves while a sync pages through it.
            params={"sort": "name"},
        ),
        KiroraEndpointConfig(name="templates", scopes=("templates:read",), path="/v1/templates", primary_keys=["id"]),
        KiroraEndpointConfig(
            name="shared_blocks", scopes=("templates:read",), path="/v1/shared-blocks", primary_keys=["id"]
        ),
        KiroraEndpointConfig(name="assets", scopes=("templates:read",), path="/v1/assets", primary_keys=["id"]),
        KiroraEndpointConfig(name="forms", scopes=("forms:read",), path="/v1/forms", primary_keys=["id"]),
        KiroraEndpointConfig(
            name="archived_forms",
            scopes=("forms:read",),
            path="/v1/forms",
            primary_keys=["id"],
            params={"archived": "true"},
        ),
        KiroraEndpointConfig(
            name="form_submissions",
            # Listing forms needs `forms:read`; reading submissions needs `contacts:read`.
            scopes=("forms:read", "contacts:read"),
            path="/v1/forms/{form_id}/submissions",
            # Submission ids are not documented as unique across forms.
            primary_keys=["formId", "id"],
            partition_key="createdAt",
            incremental_fields=[_datetime_field("createdAt")],
            incremental_start_param="createdAfter",
            fanout=DependentEndpointConfig(
                parent_name="forms",
                resolve_param="form_id",
                resolve_field="id",
                # Each submission already carries `formId`.
                include_from_parent=[],
            ),
        ),
        KiroraEndpointConfig(
            name="email_suppressions",
            scopes=("suppressions:read",),
            path="/v1/suppressions",
            primary_keys=["id"],
            partition_key="createdAt",
            params={"channel": "email"},
            incremental_fields=[_datetime_field("createdAt")],
            incremental_start_param="createdAfter",
        ),
        KiroraEndpointConfig(
            name="sms_suppressions",
            scopes=("suppressions:read",),
            path="/v1/suppressions",
            primary_keys=["id"],
            partition_key="createdAt",
            params={"channel": "sms"},
            incremental_fields=[_datetime_field("createdAt")],
            incremental_start_param="createdAfter",
        ),
        KiroraEndpointConfig(
            name="sending_domains", scopes=("domains:read",), path="/v1/sending-domains", primary_keys=["id"]
        ),
        KiroraEndpointConfig(
            name="senders", scopes=("domains:read",), path="/v1/senders", primary_keys=["id"], pagination="single_page"
        ),
        KiroraEndpointConfig(
            name="push_projects", scopes=("push:read",), path="/v1/push-projects", primary_keys=["id"]
        ),
        KiroraEndpointConfig(
            name="sms_senders",
            scopes=("sms:read",),
            path="/v1/sms-senders",
            primary_keys=["id"],
            pagination="single_page",
        ),
        KiroraEndpointConfig(name="webhooks", scopes=("webhooks:read",), path="/v1/webhooks", primary_keys=["id"]),
        KiroraEndpointConfig(
            name="webhook_deliveries",
            scopes=("webhooks:read",),
            path="/v1/webhooks/deliveries",
            primary_keys=["id"],
            partition_key="createdAt",
        ),
    ]
}

ENDPOINTS = tuple(KIRORA_ENDPOINTS)

# One cheap list call per scope: a 403 there means the key lacks the scope.
SCOPE_PROBE_PATHS: dict[str, str] = {
    "contacts:read": "/v1/contacts",
    "events:read": "/v1/events",
    "messages:read": "/v1/messages",
    "campaigns:read": "/v1/campaigns",
    "journeys:read": "/v1/journeys",
    "lists:read": "/v1/lists",
    "segments:read": "/v1/segments",
    "topics:read": "/v1/topics",
    "tags:read": "/v1/tags",
    "attributes:read": "/v1/attributes",
    "templates:read": "/v1/templates",
    "forms:read": "/v1/forms",
    "suppressions:read": "/v1/suppressions",
    "domains:read": "/v1/sending-domains",
    "push:read": "/v1/push-projects",
    "sms:read": "/v1/sms-senders",
    "webhooks:read": "/v1/webhooks",
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in KIRORA_ENDPOINTS.items()
}

INCREMENTAL_LOOKBACK_SECONDS: dict[str, int] = {
    name: config.incremental_lookback_seconds
    for name, config in KIRORA_ENDPOINTS.items()
    if config.incremental_lookback_seconds is not None
}
