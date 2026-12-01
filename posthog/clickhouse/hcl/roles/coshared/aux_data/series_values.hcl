# The read table for stored series values, whose storage is sharded_series_values_preaggregated
# on the aux cluster. The aux and data stacks compose this file with the rest of aux_data. The
# events stack composes this file alone, because a Trends query for a project on the events
# cluster runs there and reads stored values in the same query. It stays inside aux_data so that
# posthog-cloud-infra, which vendors aux_data for its aux and data stacks, keeps the abstract
# that roles/auxiliary/shared extends.
database "posthog" {
  table "_series_values_preaggregated_columns" {
    abstract = true
    column "team_id" {
      type = "Int64"
    }
    column "job_id" {
      type = "UUID"
    }
    column "time_window_start" {
      type = "DateTime64(6, 'UTC')"
    }
    column "time_window_end" {
      type = "DateTime64(6, 'UTC')"
    }
    column "series_key" {
      type = "String"
    }
    column "value" {
      type = "Float64"
    }
    column "computed_at" {
      type    = "DateTime64(6, 'UTC')"
      default = "now()"
    }
    column "expires_at" {
      type    = "DateTime64(6, 'UTC')"
      default = "now() + toIntervalDay(7)"
    }
  }
  table "series_values_preaggregated" {
    extend = "_series_values_preaggregated_columns"
    engine "distributed" {
      cluster_name    = "aux"
      remote_database = "posthog"
      remote_table    = "sharded_series_values_preaggregated"
      sharding_key    = "sipHash64(job_id)"
    }
  }
}
