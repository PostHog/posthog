from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

HAIL_API_BASE_URL = "https://api.hail.so"

EVENTS = "hail_events"
EVENTS_PATH = "/v1/events"
# GET /v1/events takes `limit` from 1 to 1000.
EVENTS_PAGE_SIZE = 1000
EVENTS_PRIMARY_KEYS = ["id"]
# `occurred_at` is set one time, when the event happens, so it is a stable partition key.
EVENTS_PARTITION_KEY = "occurred_at"

# Hail can store an event with an `occurred_at` before events that are already in the stream: a
# provider timestamp on an email delivery event, or a database transaction that commits late. Each
# incremental sync reads the last hour again, and the merge on `id` drops the duplicates.
EVENTS_INCREMENTAL_LOOKBACK_SECONDS = 3600

# The issue that asked for this source scoped the table to event metadata. `payload` holds message
# content (SMS bodies), phone numbers and email addresses, so the source leaves it out.
EXCLUDED_EVENT_FIELDS = frozenset({"payload"})

ENDPOINTS = (EVENTS,)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    EVENTS: [
        IncrementalField(
            label="occurred_at",
            type=IncrementalFieldType.DateTime,
            field="occurred_at",
            field_type=IncrementalFieldType.DateTime,
        )
    ],
}
