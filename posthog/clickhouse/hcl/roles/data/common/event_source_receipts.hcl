database "posthog" {
  table "sharded_event_source_receipts" {
    order_by     = ["target_table", "target_generation", "team_id", "source_id", "copy_id"]
    partition_by = "toYYYYMMDD(captured_at)"
    ttl          = "captured_at + toIntervalDay(7)"
    settings = {
      index_granularity   = "8192"
      ttl_only_drop_parts = "1"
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
      sharding_key    = "sipHash64(team_id, source_id, copy_id)"
    }
  }
}
