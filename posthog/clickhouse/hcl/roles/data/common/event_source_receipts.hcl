database "posthog" {
  table "sharded_event_source_receipts" {
    order_by = ["target_table", "target_generation", "team_id", "source_id", "copy_id"]
    ttl      = "captured_at + toIntervalDay(7)"
    settings = {
      index_granularity = "8192"
    }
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
      type    = "DateTime64(6, 'UTC')"
      default = "now64()"
    }
    engine "replicated_merge_tree" {
      zoo_path     = "/clickhouse/tables/{shard}/posthog.sharded_event_source_receipts"
      replica_name = "{replica}"
    }
  }

  table "event_source_receipts" {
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
      type    = "DateTime64(6, 'UTC')"
      default = "now64()"
    }
    engine "distributed" {
      cluster_name    = "posthog"
      remote_database = "posthog"
      remote_table    = "sharded_event_source_receipts"
    }
  }

  table "sharded_event_source_receipt_guards" {
    order_by = ["target_table", "target_generation", "team_id", "key_hash"]
    settings = {
      index_granularity = "8192"
    }
    column "team_id" {
      type = "Int64"
    }
    column "target_table" {
      type = "LowCardinality(String)"
    }
    column "target_generation" {
      type = "String"
    }
    column "key_hash" {
      type = "String"
    }
    column "captured_at" {
      type    = "DateTime64(6, 'UTC')"
      default = "now64()"
    }
    column "erased" {
      type    = "UInt8"
      default = "0"
    }
    column "_version" {
      type = "Int64"
    }
    engine "replicated_replacing_merge_tree" {
      zoo_path       = "/clickhouse/tables/{shard}/posthog.sharded_event_source_receipt_guards"
      replica_name   = "{replica}"
      version_column = "_version"
    }
  }

  table "event_source_receipt_guards" {
    column "team_id" {
      type = "Int64"
    }
    column "target_table" {
      type = "LowCardinality(String)"
    }
    column "target_generation" {
      type = "String"
    }
    column "key_hash" {
      type = "String"
    }
    column "captured_at" {
      type    = "DateTime64(6, 'UTC')"
      default = "now64()"
    }
    column "erased" {
      type    = "UInt8"
      default = "0"
    }
    column "_version" {
      type = "Int64"
    }
    engine "distributed" {
      cluster_name    = "posthog"
      remote_database = "posthog"
      remote_table    = "sharded_event_source_receipt_guards"
    }
  }

  materialized_view "event_source_receipt_guards_mv" {
    to_table = "posthog.sharded_event_source_receipt_guards"
    query    = <<SQL
SELECT
    team_id,
    target_table,
    target_generation,
    hex(sipHash128(source_id, copy_id)) AS key_hash,
    captured_at,
    0 AS erased,
    -toInt64(toUnixTimestamp64Micro(captured_at)) AS _version
FROM posthog.sharded_event_source_receipts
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
    column "key_hash" {
      type = "String"
    }
    column "captured_at" {
      type = "DateTime64(6, 'UTC')"
    }
    column "erased" {
      type = "UInt8"
    }
    column "_version" {
      type = "Int64"
    }
  }

  materialized_view "event_source_receipts_mv" {
    to_table = "posthog.sharded_event_source_receipts"
    query    = <<SQL
SELECT
    team_id,
    'sharded_events' AS target_table,
    'sharded_events-v1' AS target_generation,
    source_id,
    copy_id,
    uuid AS event_uuid,
    inserted_at,
    1 AS _source_inserted_at_version,
    now64() AS captured_at
FROM posthog.sharded_events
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
