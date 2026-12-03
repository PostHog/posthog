# Web analytics cache warming

Hourly Dagster job (`web_analytics_cache_warming_job`) that keeps web analytics
precompute buckets and result caches fresh for the fleet's hot query shapes.
Selection scans `query_log_archive` for shapes real users ran, groups them by
normalized shape, and replays a representative per shape through the production
query runners.

## Architecture

The logic lives in `products/web_analytics/backend/warming/`: `volume_floor.py`,
`demand_selection.py`, `replay_runner.py` and `warm_pass.py`. `cache_warming.py` here
only wires those into Dagster ops.

`get_warmable_queries_op` (fleet-wide selection, cached in object storage)
→ `warm_queries_op` (scopes the selection, splits it into team-disjoint
shards, and warms every shard in its own spawned process inside this one op).

Each shard runs as its own process, because Dagster+ bills every op execution
and one op per shard multiplied the cost of each hourly run. HogQL
compilation is CPU-bound Python, so parallelism comes from shard processes, not
threads; threads inside a shard overlap the IO-bound parts (ClickHouse reads
and inserts, cache lookups). Sharding is by `team_id % shards`, which keeps
every potential duplicate `(team, cache_key)` inside one shard so per-shard
dedupe needs no coordination. The run pod requests 6 CPUs / 16Gi via the
`dagster-k8s/config` tag on the job — the ceiling the 8-core dagster nodes can
actually schedule (~7.9 allocatable), so the default 8 shards deliberately
oversubscribe CPU slightly; that's fine because shards idle during their
IO-bound stretches. Don't size shards one-to-one with cores.

## Live-tunable settings (instance settings, no redeploy)

| Setting                                       | Default | Meaning                                                                                                                                                            |
| --------------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `WEB_ANALYTICS_WARMING_SHARDS`                | 8       | Shard subprocesses per run (clamp 1-16). Real CPU parallelism is capped by the pod's 6-CPU request (the node-schedulable ceiling), so shards beyond ~8 add little. |
| `WEB_ANALYTICS_WARMING_SHARD_THREADS`         | 6       | Worker threads inside each shard (clamp 1-64). Total ClickHouse-side concurrency ≈ shards × this.                                                                  |
| `WEB_ANALYTICS_WARMING_DAYS`                  | 14      | query_log lookback for demand selection.                                                                                                                           |
| `WEB_ANALYTICS_WARMING_MIN_QUERY_COUNT`       | 2       | Per-shape demand floor for selection.                                                                                                                              |
| `WEB_ANALYTICS_WARMING_MAX_SHAPES`            | 400000  | Fleet-wide selection cap.                                                                                                                                          |
| `WEB_ANALYTICS_WARMING_SELECTION_TTL_SECONDS` | 7200    | Selection cache TTL (the expensive fleet scan re-runs on this cadence).                                                                                            |

Settings are read at run start; changes apply to the next run.

## Targeted runs (Launchpad)

Config binds under `ops.warm_queries_op.config`:

```yaml
ops:
  warm_queries_op:
    config:
      mode: backfill # full (default) | refresh | backfill
      team_ids: [] # optional scoping
      limit: 0 # hottest-first cap; bound manual backfills
```

- `full`: everything selected — skip fresh, refresh stale, cold-build the rest.
- `refresh`: only shapes already warmed once (cache entry exists) — cheap freshness pass.
- `backfill`: only never-warmed shapes — coverage expansion without re-touching the warm set.

Launches share a concurrent-run guard with the hourly schedule, so bound manual
backfills with `limit`.

## Observability

- Per-shape log line (`web_analytics_warming_shape`): outcome, duration, team,
  kind, breakdown, requested and replayed date range. Slow shapes (≥15s full
  wall-clock) escalate to WARNING.
- Per-shard heartbeat every ~2 minutes: progress, rate, ETA, outcome breakdown.
- Prometheus: `posthog_web_analytics_warming_queries_total{outcome=...}`,
  `posthog_web_analytics_warming_shapes_selected`.

## Temporal workflow (migration in progress)

The same warming runs as the `web-analytics-cache-warming` Temporal workflow on
`web-analytics-warming-task-queue`, served by the `temporal-worker-web-analytics-warming`
fleet. Its schedule (`web-analytics-cache-warming-schedule`, hourly at :03) is created
paused. Unpause it in the Temporal UI only after stopping the Dagster schedule, so the
two warmers never run the same hour. Deploys keep the pause.

Each run publishes the volume floor and writes the selection to object storage, one file
per shard, under `web_analytics/warming_runs/<start hour>/<run id>/<shard>.json.gz`. It
then warms one activity per shard (each in its own spawned process) and deletes the
files, along with any files a run older than the execution timeout left behind. Every run,
manual starts included, starts no shard attempt more than 6 hours after it began, so that
sweep never deletes files a live run still reads. Queries run as the `web_analytics`
ClickHouse user.

Start a targeted run with the same inputs the Launchpad config takes, plus `dry_run`:

```sh
temporal workflow start --type web-analytics-cache-warming \
  --task-queue web-analytics-warming-task-queue --workflow-id web-analytics-cache-warming-manual \
  --input '{"mode": "refresh", "team_ids": [2], "limit": 500, "release_window_seconds": 0, "dry_run": false}'
```

Invalid inputs fail the run before it does any work. A run scoped by `team_ids` or
`limit` skips the fleet-wide volume floor and reuses the last published one. A manual
run is not blocked by the scheduled run, so keep `limit` small and start it outside the
:03 to :25 window. Pause the schedule before a manual run with no scope.
