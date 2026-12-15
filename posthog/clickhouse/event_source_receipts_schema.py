SHARDED_EVENT_SOURCE_RECEIPTS_TABLE = "sharded_event_source_receipts"
EVENT_SOURCE_RECEIPTS_TABLE = "event_source_receipts"
SOURCE_INSERTED_AT_VERSION = 1
EVENT_SOURCE_RECEIPT_TTL_DAYS = 7
# Each generation identifies a physical event table. When replacing a table,
# increment the generation so receipts from the old table do not match.
EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS = {
    "sharded_events": "sharded_events-v1",
    "sharded_events_json": "sharded_events_json-v1",
}
