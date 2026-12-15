database "posthog" {
  materialized_view "events_json_source_receipts_mv" {
    to_table = "posthog.sharded_event_source_receipts"
    query    = <<SQL
SELECT
    team_id,
    'sharded_events_json' AS target_table,
    'sharded_events_json-v1' AS target_generation,
    source_id,
    copy_id,
    uuid AS event_uuid,
    inserted_at,
    1 AS _source_inserted_at_version,
    now64() AS captured_at
FROM posthog.sharded_events_json
WHERE notEmpty(source_id) AND notEmpty(copy_id) AND team_id > 0
SQL

    column "team_id" {
      type = "Int64"
    }
    column "target_table" {
      type = "LowCardinality(String)"
    }
    column "target_generation" {
      type = "String"
    }
    column "source_id" {
      type = "String"
    }
    column "copy_id" {
      type = "String"
    }
    column "event_uuid" {
      type = "UUID"
    }
    column "inserted_at" {
      type = "Nullable(DateTime64(6, 'UTC'))"
    }
    column "_source_inserted_at_version" {
      type = "Int16"
    }
    column "captured_at" {
      type = "DateTime64(6, 'UTC')"
    }
  }
}
