-- AUTO-GENERATED from the declarative HCL by ops/gen-sql.sh — do not edit.
-- Full CREATE schema for the local-multi/events node. Apply to a fresh ClickHouse to build it.

CREATE TABLE posthog.series_values_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  time_window_end DateTime64(6, 'UTC'),
  series_key String,
  value Float64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_series_values_preaggregated', sipHash64(job_id));
