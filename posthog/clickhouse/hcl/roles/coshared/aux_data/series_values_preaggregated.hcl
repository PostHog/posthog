# The Distributed proxy onto the series values preaggregated table on the aux cluster, with its column list. It sits in
# its own file so the events cluster can compose it without the rest of aux_data, because migration 0402 creates it there.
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
