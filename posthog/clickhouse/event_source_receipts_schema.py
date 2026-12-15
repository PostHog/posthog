SHARDED_EVENT_SOURCE_RECEIPTS_TABLE = "sharded_event_source_receipts"
EVENT_SOURCE_RECEIPTS_TABLE = "event_source_receipts"
EVENT_SOURCE_RECEIPTS_MV = "event_source_receipts_mv"
EVENTS_JSON_SOURCE_RECEIPTS_MV = "events_json_source_receipts_mv"
SHARDED_EVENT_SOURCE_RECEIPT_GUARDS_TABLE = "sharded_event_source_receipt_guards"
EVENT_SOURCE_RECEIPT_GUARDS_TABLE = "event_source_receipt_guards"
EVENT_SOURCE_RECEIPT_GUARDS_MV = "event_source_receipt_guards_mv"
SOURCE_INSERTED_AT_VERSION = 1
EVENT_SOURCE_RECEIPT_TTL_DAYS = 7
# Each generation is embedded in its materialized view and HCL declaration. When
# replacing a physical target table, increment the generation and update the
# deployed view and HCL literal together so old receipts stop matching.
EVENT_SOURCE_RECEIPT_TARGET_GENERATIONS = {
    "sharded_events": "sharded_events-v1",
    "sharded_events_json": "sharded_events_json-v1",
}
