# Exposure lazy computation

Every time an experiment query runs, it scans the events table to find all users who were exposed to the experiment. This is the "exposures" CTE built by `_build_exposure_select_query()` in `experiment_query_builder.py`:

```sql
SELECT
    person_id AS entity_id,
    argMin(properties.$feature_flag_response, timestamp) AS variant,
    min(timestamp) AS first_exposure_time,
    max(timestamp) AS last_exposure_time,
    argMin(uuid, timestamp) AS exposure_event_uuid,
    argMin($session_id, timestamp) AS exposure_session_id
FROM events
WHERE event = '$feature_flag_called'
    AND properties.$feature_flag = 'my-experiment-flag'
    AND timestamp >= '2026-01-01'
    AND timestamp < '2026-01-15'
GROUP BY person_id
```

This scans millions of events. If the experiment results page is viewed 10 times, this same scan runs 10 times. Precomputation computes the exposures once, stores them, and subsequent queries read from the stored results.

---

## Data flow

### Step 1: Query runner starts

`ExperimentQueryRunner` is created with an experiment ID. It loads the experiment configuration:

```python
self.experiment = Experiment.objects.get(id=self.query.experiment_id)
self.feature_flag = self.experiment.feature_flag
self.variants = [variant["key"] for variant in self.feature_flag.variants]
self.as_of = as_of if as_of is not None else (self.experiment.end_date or datetime.now(UTC))
self.date_range = experiment_window(self.experiment, self.team, self.as_of)
```

---

### Step 2: Ensure exposures are lazy-computed

The runner calls `_ensure_exposures_precomputed()` which gets the exposure query template from the builder and passes it to the lazy computation system:

```python
def _ensure_exposures_precomputed(self, builder: ExperimentQueryBuilder) -> LazyComputationResult:
    query_string, placeholders = builder.get_exposure_query_for_precomputation()

    date_from = self.experiment.start_date
    date_to = experiment_window_end(self.experiment, self.as_of)

    return ensure_precomputed(
        team=self.team,
        insert_query=query_string,
        time_range_start=date_from,
        time_range_end=date_to,
        ttl_seconds=DEFAULT_EXPOSURE_TTL_SECONDS,
        table=ComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
        placeholders=placeholders,
    )
```

The query template uses `{time_window_min}` and `{time_window_max}` placeholders that the lazy computation system fills in for each time window. Other placeholders (entity_key, variant_expr, etc.) are returned in a dict and passed through.

---

### Step 3: Compute query hash

`ensure_precomputed()` computes a stable hash from the query structure:

```python
hash_placeholders = {
    **base_placeholders,
    "time_window_min": ast.Constant(value="__TIME_WINDOW_MIN__"),
    "time_window_max": ast.Constant(value="__TIME_WINDOW_MAX__"),
}
parsed_for_hash = parse_select(insert_query, placeholders=hash_placeholders)

hash_input = {
    "query": repr(parsed_for_hash),
    "timezone": team.timezone,
    "breakdown_fields": [...],
}
query_hash = sha256(hash_input)
```

Time placeholders are replaced with fixed sentinels before hashing, so the hash doesn't change when the time range changes. This allows reuse of previously computed windows. Different feature flags, variants, or filters produce different hashes.

---

### Step 4: Find existing jobs

```python
PreaggregationJob.objects.filter(
    team=team,
    query_hash=query_hash,
    time_range_start__lt=end,
    time_range_end__gt=start,
    status__in=[PreaggregationJob.Status.READY, PreaggregationJob.Status.PENDING],
).filter(
    expires_at__gte=now() + timedelta(hours=1)
)
```

Example: jobs covering Jan 1-10 exist, but Jan 11-15 is missing.

---

### Step 5: Create job for missing time range

```python
PreaggregationJob.objects.create(
    team=team,
    query_hash=query_hash,
    time_range_start=datetime(2026, 1, 11),
    time_range_end=datetime(2026, 1, 15),
    status=PreaggregationJob.Status.PENDING,
    expires_at=now() + timedelta(hours=6),
)
```

---

### Step 6: Run INSERT into ClickHouse

The lazy computation system wraps the SELECT query in an INSERT and executes it:

```sql
INSERT INTO experiment_exposures_preaggregated (
    team_id, job_id, entity_id, variant, first_exposure_time,
    last_exposure_time, exposure_event_uuid, exposure_session_id,
    breakdown_value, expires_at
)
SELECT
    123 AS team_id,
    'job-uuid-123' AS job_id,
    person_id AS entity_id,
    argMin(properties.$feature_flag_response, timestamp) AS variant,
    min(timestamp) AS first_exposure_time,
    max(timestamp) AS last_exposure_time,
    argMin(uuid, timestamp) AS exposure_event_uuid,
    argMin($session_id, timestamp) AS exposure_session_id,
    [] AS breakdown_value,
    today() + INTERVAL 1 DAY AS expires_at
FROM events
WHERE event = '$feature_flag_called'
    AND properties.$feature_flag = 'my-experiment-flag'
    AND properties.$feature_flag_response IN ('control', 'test')
    AND timestamp >= '2026-01-11 00:00:00'
    AND timestamp < '2026-01-15 00:00:00'
GROUP BY person_id
```

`team_id` and `job_id` are prepended automatically. The time range comes from the job's window.

---

### Step 7: Mark job as ready

```python
job.status = PreaggregationJob.Status.READY
job.computed_at = now()
job.save()
```

---

### Step 8: Return job IDs

```python
LazyComputationResult(
    ready=True,
    job_ids=['job-uuid-for-jan-1-10', 'job-uuid-for-jan-11-15']
)
```

---

### Step 9: Build experiment query using lazy-computed data

`_build_exposure_from_precomputed(job_ids)` in the builder reads from the lazy-computed table instead of scanning events:

```sql
SELECT
    t.entity_id AS entity_id,
    argMin(t.variant, t.first_exposure_time) AS variant,
    min(t.first_exposure_time) AS first_exposure_time,
    max(t.last_exposure_time) AS last_exposure_time,
    argMin(t.exposure_event_uuid, t.first_exposure_time) AS exposure_event_uuid,
    argMin(t.exposure_session_id, t.first_exposure_time) AS exposure_session_id
FROM experiment_exposures_preaggregated AS t
WHERE t.job_id IN ('job-uuid-for-jan-1-10', 'job-uuid-for-jan-11-15')
    AND t.team_id = 123
GROUP BY t.entity_id
```

The `GROUP BY` with `argMin`/`min`/`max` is needed because a user can appear in multiple jobs. For example, if exposures were lazy-computed in two phases (Jan 1-10, then Jan 11-15), a user with events in both windows has a row in each job. The re-aggregation merges them into one row per user. This is cheap — the lazy-computed table has one row per user per job, so even with multiple jobs the data volume is small.

This method returns the same columns as `_build_exposure_select_query()`, so the rest of the experiment query works unchanged regardless of which path produced the exposures.

---

### Step 10: Rest of query runs normally

Only the exposures CTE source changes. The metric_events CTE, entity_metrics CTE, and final aggregation are identical:

```sql
WITH exposures AS (
    -- reads from lazy-computed table (step 9)
    ...
),

metric_events AS (
    SELECT ...
    FROM events
    WHERE event = 'purchase_completed'
    ...
),

entity_metrics AS (
    SELECT
        exposures.entity_id,
        exposures.variant,
        sum(...) AS value
    FROM exposures
    LEFT JOIN metric_events
        ON exposures.entity_id = metric_events.person_id
        AND metric_events.timestamp >= exposures.first_exposure_time
    GROUP BY exposures.entity_id, exposures.variant
)

SELECT
    variant,
    count() AS num_users,
    sum(value) AS total_sum,
    ...
FROM entity_metrics
GROUP BY variant
```

---

## Key files

| File                                                          | Purpose                                                                                                                                                                                     |
| ------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `experiment_query_runner.py`                                  | Orchestrates experiment query execution, including `_ensure_exposures_precomputed()`                                                                                                        |
| `precompute_policy.py`                                        | TTL schedule, job width cap, and the gates (`team_precompute_skip_reason()`) that decide whether a query may precompute at all                                                              |
| `experiment_query_builder.py`                                 | Builds the SQL query: `_build_exposure_select_query()` (events scan), `_build_exposure_from_precomputed()` (lazy-computed read), `get_exposure_query_for_precomputation()` (write template) |
| `lazy_computation_executor.py`                                | Core lazy computation logic: `ensure_precomputed()`, job management                                                                                                                         |
| `models/preaggregation_job.py`                                | PostgreSQL model for tracking computation jobs                                                                                                                                              |
| `hogql/database/schema/experiment_exposures_preaggregated.py` | HogQL schema for the lazy-computed ClickHouse table                                                                                                                                         |

---

## Notes

1. **Time precision**: Lazy computation uses daily windows for job management, but stores full timestamp precision. The final query filters to exact experiment start/end times.

2. **Query hash determines cache sharing**: Different feature flags, variants, or exposure criteria produce different hashes. Each experiment typically has its own lazy-computed data.

3. **TTL and expiration**: Jobs use variable TTL based on data age (current day: 30 min, yesterday: 6 hours, 2-4 days ago: 18 hours, 5+ days: 60 days). The 2-4 day band stays recomputable so the daily warmer folds in late-arriving exposure events before a window freezes — a frozen window keeps a stale `first_exposure_time` if an earlier exposure event arrives after it was computed. This avoids recomputing genuinely frozen historical data while still re-folding the late-arrival tail. The system ignores jobs expiring within 1 hour to avoid race conditions. ClickHouse TTL automatically deletes expired rows.

4. **Job width cap**: Missing ranges are split into jobs of at most `PRECOMPUTE_MAX_WINDOW_DAYS` (7) days via `TtlSchedule.max_window_days` (see `experiment_precompute_ttl_schedule`). Without the cap, the frozen band (everything older than 4 days shares one TTL) merges into a single INSERT, so a cold or expired long-running experiment would scan its entire history in one query and hit the per-query bytes-to-read cap, timeout, or memory limit on high-volume teams. Completed chunk jobs persist even when a later chunk fails, so wide backfills converge across successive runs.

5. **Frozen-band expiry jitter**: A backfill builds all frozen chunks on the same day, so with a uniform 60-day TTL the whole history would expire at once, and the next read would rebuild everything while its fallback scan exceeds the per-query read cap on high-volume teams. `PRECOMPUTE_TTL_JITTER_SECONDS` (14 days) adds a stable per-chunk offset to the frozen TTL, derived from the chunk's window start date, so chunks expire days apart and a read only finds a chunk or two missing. Frozen data never changes, so the longer lifetime changes no results. The offset comes from the window date, not from randomness, so a rebuild gives each chunk the same offset again and chunks do not go back to expiring together.

6. **Fallback**: If precomputation fails or isn't ready, the query falls back to scanning the events table directly.

7. **Future: GROUP BY (entity_id, variant)**: Currently the query groups by entity_id only and resolves the variant during precomputation (e.g., argMin for first-seen). This bakes the variant handling strategy into the stored data, so switching between "first seen" and "exclude multiple" requires recomputation. A better approach is to GROUP BY (entity_id, variant) so we store one row per user-variant pair, then resolve multiple variants at query time.

8. **Metric events**: The same lazy computation system also precomputes the metric_events half into `experiment_metric_events_preaggregated`, for ordered funnel metrics (one row per matching event with step indicators in `steps`), count/sum mean metrics (one row per matching event with its value in `numeric_value`), and retention metrics (one row per event matching the start or completion predicate, flagged as `steps[1]`/`steps[2]`; start anchoring, the retention window, and maturity stay read-time). Eligibility is gated by `_metric_events_precompute_applicable()` in `experiment_query_runner.py`; breakdowns and data warehouse sources fall back to a direct scan of the metric_events CTE (a data warehouse metric can still read precomputed exposures, see note 10), and so does a CUPED metric unless the `experiments-cuped-metric-events-preaggregation` flag is on, in which case its build and read start `lookback_days` before the experiment. The scan extends past the experiment end by the conversion window — plus, for retention, `retention_window_end`, since a completion can land that much after a start event.

9. **Person merges**: A row stores the person that its event had at build time. When two persons merge after the build, the cache still holds two entities and the events scan counts one. With the `experiments-precompute-person-resolution` flag on for a team, a build of either table also stores the `distinct_id` of the event (for an exposures row, of the first exposure event). A person-aggregated read then takes the entity from the `person_id` field of the table, which joins `person_distinct_id_overrides` on that `distinct_id` and falls back to the stored person. A build with the flag on has a different query hash, so the jobs of the team are built again when the flag turns on. Both tables are deletion and squash targets in `posthog/models/deletion_targets.py`, and the flag has no effect if they stop being so. A `distinct_id` identifies a person directly, so person deletion must sweep the rows that store it. The squash of person overrides into events deletes override rows, so it must also rewrite `person_id` here. Otherwise a row whose override is deleted resolves to its stored person again. Event removal and property removal skip both tables; a row expires on its TTL. See docs/internal/clickhouse-deletion-coverage.md.

10. **Data warehouse metrics**: A data warehouse metric joins exposures to its table on `exposure_identifier`, the value of its `events_join_key` on the first exposure of each entity.
    The precomputed table stores no join key, so most data warehouse metrics scan their exposures from the events table and report the `data_warehouse` skip reason.
    A mean or funnel metric whose data warehouse sources all set `events_join_key` to `person_id` needs no stored key.
    The events scan groups exposures by that same `person_id`, so the identifier of each entity is its `entity_id`, and the precomputed read emits `entity_id AS exposure_identifier` (`ExposureQueryBuilder.exposure_identifier_expr`).
    Such a metric reads precomputed exposures when the default-off `experiments-data-warehouse-exposures-preaggregation` flag is on for its team, and no precomputation mode overrides the flag.
    The key must be exactly `person_id`: `person.id` reads the persons table in some persons-on-events modes, so it can differ from the entity.
    The flag covers mean and funnel metrics only, so a ratio metric keeps the events scan.
    A data warehouse source never reads `$feature_flag_called`, so its exposure build query is the same as that of an event metric that doesn't read it either, and the two metrics share jobs.
    After a person merge, the precomputed entity differs from the events scan in the same way as for event metrics (note 9).
