from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "hail_events": {
        "description": (
            "One row per event on the Hail event stream: a status change or delivery outcome of a phone "
            "call, an SMS or an email of the workspace. The table holds no message content."
        ),
        "docs_url": "https://hail.so/docs/api/list_events_v1_events_get",
        "columns": {
            "id": "Unique identifier for this event.",
            "source": "Which channel this event belongs to: 'call', 'email', or 'sms'.",
            "call_id": "The call this event belongs to. Set only when source is 'call'.",
            "email_id": "The email this event belongs to. Set only when source is 'email'.",
            "sms_id": "The message this event belongs to. Set only when source is 'sms'.",
            "kind": (
                "Event kind within the source (e.g. 'queued', 'delivered', 'bounced'). The vocabulary differs per source."
            ),
            "occurred_at": "When this event occurred, ISO 8601 timestamp.",
            "resource_id": (
                "The call, email or message of the event, as '<source>:<uuid>' (e.g. 'call:<uuid>'), the form "
                "the id filter of the Hail events API takes."
            ),
        },
    },
}
