# Recalculation workflow architecture

This document describes the **recalculation workflow** for experiment metrics: what it does, how it's built, and why we made the design choices we made. For the daily timeseries family of workflows (the ones in `products/experiments/backend/temporal/timeseries/`), see that package's `README.md`.

## What it does

When a user opens an experiment and the cached results look stale, they click **Reload metrics**. The recalculation workflow takes a snapshot of all that experiment's metrics, runs them against ClickHouse in parallel, and stores the results so the UI can show the user a frozen "as of now" view of their experiment.

It's distinct from the daily timeseries workflows in two ways:

- **One experiment per run.** Triggered by the user, by experiment lifecycle events like launch/stop, or by the hourly scheduled recalculation for enabled teams. Every trigger starts the same per-experiment run; there is no sweep across experiments inside one workflow. See "Scheduled recalculation".
- **Snapshot per run.** Each click creates a new run with its own results, identifiable by `recalculation_id`. The timeseries family keeps one result per metric per daily window and updates it in place; we keep every run. (Two exceptions: a stopped experiment has a fixed window, and a `METRIC_CONFIG_CHANGE` run reuses the previous window, so those runs share result rows rather than each getting a distinct snapshot. See "Snapshot semantics for the user".)

## End-to-end flow

```mermaid
sequenceDiagram
    autonumber
    actor User

    box Browser
        participant FE as Frontend (experimentLogic)
    end
    box DRF (web request cycle)
        participant API as DRF viewset
        participant Service as recalculation/
    end
    box Temporal (worker process)
        participant Worker as Worker (metrics interceptor)
        participant Workflow as Recalc workflow
        participant Activity as Calc activity
    end
    box Persistence (Postgres)
        participant DB as ExperimentMetricsRecalculation
        participant Result as ExperimentMetricResult
    end

    User->>FE: click "Reload metrics"
    FE->>API: POST /metrics_recalculation/
    API->>Service: request_recalculation(experiment, user, trigger)
    Service->>DB: lock experiment, create or fetch active run
    DB-->>Service: row (id, status)
    Service-->>API: payload + is_existing
    API->>Service: start_metrics_recalculation_workflow(recalculation_id)
    Service->>Workflow: start_workflow(recalculation_id)
    API-->>FE: 201 (or 200 if reusing active run)

    Worker->>Workflow: wrap execute (latency + finished counter)
    Workflow->>Activity: discover all metrics, stamp query_to once
    Workflow->>Activity: fan out one calc activity per metric at once (asyncio.gather, Temporal owns retries)
    Worker->>Activity: wrap execute (latency + success/failure counters)
    Activity->>Result: upsert recalc-fingerprinted row (scoped by query_to)
    Activity->>DB: merge metric_errors on final-attempt failure
    Workflow->>Activity: persist the failure of a metric Temporal ended from the outside (backstop)
    Workflow->>DB: mark completed/failed (first-write-wins)

    loop poll until terminal
        FE->>API: GET /metrics_recalculation/{id}/
        API->>Service: get_recalculation_by_id + get_run_results
        Service->>DB: load job row
        Service->>Result: filter by recalc fingerprint
        API-->>FE: status + counts + results
    end
```

## Key design decisions

### One `query_to` for the whole run

Every metric in a single recalc shares one `query_to` timestamp, stamped by the workflow's start activity. Without this, two metrics calculated 90 seconds apart in the same run would have slightly different time windows, making them not directly comparable. The start activity stamps `query_to` exactly once under a first-write-wins guard (`UPDATE ... WHERE query_to IS NULL`), so even Temporal retries can't shift the window.

### Recalc fingerprint, not config fingerprint

Every result row is keyed by a `recalc_fp = sha256(config_fp + "recalculation")` (`_recalc_fingerprint` in `metric_calculation/results.py`). The config part is the calculation key that the daily timeseries workflows use too: `MetricCalculationConfig.calculation_key()` in `metric_calculation/config.py`. The salt is a fixed string, so the recalc fingerprint is deterministic per config, not per run.

Two key versions exist, and `calculation_key()` returns the one of `settings.key_version`. `resolve_calculation_key_version` decides the version when an operation starts, from the team's `experiment-calculation-key-v2` flag evaluated locally; queued work carries it in its key, so a worker never re-decides it. Key version 1 (`legacy_key()`) hashes only the effective metric definition, the start date, the stats method, the stored exposure criteria, maturity and the excluded variants.

A metrics recalculation run carries its version in the `calculation_key_version` workflow input, and the workflow passes it to the calc activity only when it is not 1. It is the seventh positional argument, after the precompute mode, so a version 2 calc sends the mode too, as `None` for AUTO. Every worker in a region must run that code before any team uses version 2: an older activity worker rejects the extra argument with a `TypeError`, and an older workflow worker drops the field and runs the run as version 1.

Key version 2 hashes the effective metric definition and every analytical setting of the calculation config: start date, flag key, entity, variants, the resolved baseline, excluded variants, the exposure criteria, test account filters, the resolved statistics method and settings, CUPED with team defaults applied, maturity, and the team timezone. Every metric type keys on the timezone, because date property filters, the CUPED lookback and retention windows all read it. Floats are rounded to 12 significant digits first, so stored float noise such as `1 - 0.95` does not split a key. Nested settings enter through explicit field lists, so a schema change that adds a defaulted field to a model changes no key. The key version is part of the hashed payload: a change that makes the engine compute a different result for an existing config bumps `CALCULATION_KEY_VERSION`, so older results stop counting for reuse.

Key version 2 reads the exposure criteria as stored, with the product defaults applied (`normalize_exposure`). It does not read the event that `settings.EXPERIMENT_EXPOSURE_EVENT_CUTOFF` picks as the default exposure event, because a deployment that sets or moves the cutoff would otherwise re-key every affected experiment. A stored result therefore stays reusable for its window when the setting changes, as with key version 1. A cutoff change is an engine change, which bumps `CALCULATION_KEY_VERSION` if older results must stop counting for reuse.

Rows keep the key they were written with. Readers find a config's rows under both key versions. The newest compatible row wins, and rows under the current settings win only a tie, while `has_completed` requires the active key. A version 1 row's exact analytical settings are unknown, so no conversion may assign it a version 2 key without recomputing it.

Writes can also store the version 1 key in `display_key`, salted for run rows. The chart, current outcome and significance baseline use it to preserve history across project setting changes. Ended experiments also use it for `for_run` and cold-start display, so a project edit does not create a gap that automatically overwrites their decided result. Running experiments still recompute. Results carry `configuration_status` (`current`, `previous`, or `unknown`) and charts carry the same information in `configuration_by_day`. The page offers an explicit recalculation for earlier or unrecorded settings.

The display key omits confidence, baseline and CUPED settings as well as project settings, so it must never authorize calculation reuse. Metric definition, start date, stats method, stored exposure criteria, maturity and excluded-variant edits change the display key too and hide incompatible history.

This matters because the recalc workflow shares the `ExperimentMetricResult` table with the timeseries workflows. If we used the config fingerprint, every recalc would overwrite the cached daily timeseries row, wrecking the timeseries reads. The constant salt keeps the recalc family distinct from the timeseries family on the same table, so they never collide.

Runs of a **running** experiment are told apart by `query_to`, not by the fingerprint. Each run advances `query_to` toward "now", so it accumulates one row per run under the same fingerprint, one per window end. `MetricResultStore.for_run`, behind `get_run_results`, filters `fingerprint__in=(...) AND query_to=recalc.query_to`, so a read returns exactly the rows for that run's window.

A run never recomputes a completed result for the same config and window.
Before it queries, the calc activity looks for a `COMPLETED` row with the same recalc fingerprint and `query_to`.
If it finds one, it marks the metric succeeded and leaves the row as it is.
Otherwise it runs the query and upserts the result on `(experiment, metric_uuid, query_to)`, so a `FAILED` row at that window is updated in place.
`_REUSE_WINDOW_TRIGGERS` depends on this: a `METRIC_CONFIG_CHANGE` run reuses the previous window, so only new or changed metrics run a query.
A changed metric has a new fingerprint, so it recomputes, and the upsert replaces the previous run's row for that metric at the shared window.
The previous `recalculation_id` then reads the new result for that metric, the same as a stopped experiment after a config change (below).

**Stopped experiments never get per-run isolation.**
A stopped experiment has a fixed window: `_resolve_query_to` returns `end_date` for every run (`recalculation/progress.py`).
So every run of a stopped experiment uses the same `(experiment, metric_uuid, query_to)` row for a metric, and the rule above decides what a reload does:

- **Same config, completed row:** the reload skips the query and keeps the row. It never recomputes the fixed window, so late events and data warehouse corrections for that window do not reach the stored result.
- **Same config, failed row:** the reload recomputes the metric and updates the row in place.
- **Config or stats change:** the fingerprint changes, so no completed row matches and the reload recomputes. The unique key `(experiment, metric_uuid, query_to)` does not include the fingerprint, so the new result replaces the old row in place, fingerprint included. A failure keeps the old completed row and goes to `metric_errors` only, so the run still reads the earlier result.

The snapshot for such an experiment is the one row at `end_date` for the current config, not a distinct frozen copy per `recalculation_id`.

### No FK from results to the recalc row

`ExperimentMetricResult` has no foreign key pointing back to `ExperimentMetricsRecalculation`. The scoping key lives entirely in the fingerprint plus `query_to`. This avoided a migration on a shared table to add a nullable column, and makes the two workflow families uniform in how they write results.

Run reads rebuild the current keys and match the run's window. A configuration change can leave a running experiment uncovered; an ended experiment keeps compatible completed results through the display key.

Every read and write of `ExperimentMetricResult` goes through `MetricResultStore` (`metric_calculation/results.py`), so the salt and the sync's copy window stay in one module.
The current result of a metric (`current_outcome`) is the completed row whose data ends last under the metric's current calculation key, salted or bare.
A row's data ends at the earlier of its `query_to` and its `completed_at`, because the backfill stamps the current day with the end of that day but holds data only up to the moment it ran.
Without such a row, the row under the other key version, or whose display key is the version 1 key, whose data ends last stands in.
The experiment-completed event reads it for the first primary metric in display order, inline or saved, and the setup context reads it for its outcomes.
A backfilled past window does not win over a newer window, a backfilled current day does not win over a later run of that day, and a row under an earlier configuration, for example from before a relaunch, does not count.
When several rows share `(experiment, metric_uuid, query_to)`, each query returns the row with the newest `completed_at`, then the highest id.
The unique constraint on that key allows only one row, so this order decides nothing until the constraint goes.
Every writer (the calc activity, the daily activities, the backfill and the timeseries sync) looks the row up on `(experiment, metric_uuid, query_to)` and stores its fingerprint as an updated field.
A row that holds the window under another fingerprint is therefore updated in place, so no write can fail on the unique constraint or create a second row for a window.
A daily write and a recalculation share a window only when an experiment stops while its daily run is in flight, so both use `end_date`.
A successful daily write then takes over the recalculation's row, and the next reload recomputes that metric.
A failed write leaves a completed row under another fingerprint in place, because it has no result to replace it with. A failed recalculation also leaves a completed row under its own key in place, while a failed daily point replaces it, so the chart shows the latest attempt.
The calc activity's write keeps its lock order and its terminal-run guard (see [cancellation and result-write protection](../../../../docs/internal/experiment-metric-recalculation.md)).

Backfill requests lock the experiment while checking for an active job by metric UUID, deleting its daily results, and creating the new job in one transaction. Failed job creation preserves the existing results. The active-job unique index includes the metric UUID as well as the experiment and calculation key, so equivalent metrics can backfill independently. Keeping the key in the index allows existing jobs for one UUID under different keys to coexist during a rolling deployment; the locked UUID lookup prevents new requests from adding another job for that metric.

### Counters are derived, not stored

`completed_metrics` and `failed_metrics` aren't columns on the recalc row. They're computed at read time from `ExperimentMetricResult` rows and `metric_errors`: a metric with a `status=FAILED` row or a `metric_errors` entry counts as failed, and any other metric with a `status=COMPLETED` row counts as completed. A failed calculation keeps the completed row that held its window, so its `metric_errors` entry is what counts it as failed. A rejected run carries the earlier run's rows, so its error counts only for a metric without a row. This eliminates a class of bug: when Temporal retries an activity, there's no counter to double-increment.

### Idempotency + concurrency at the API boundary

Two safeguards on the POST endpoint:

- **Idempotent reuse.** If an active recalc (pending or in-progress) exists for this experiment and is younger than 30 minutes, the POST returns it instead of creating a new one. Frontend can click Reload twice and get the same `recalculation_id`.
- **Per-experiment lock.** The service runs inside `transaction.atomic()` with `Experiment.objects.select_for_update()` to serialize concurrent POSTs. Without this, two simultaneous clicks would both see no active row, both reach `.create()`, and the second would hit the per-experiment unique constraint and return HTTP 500.
- **User refresh window.** A `manual`, `agent_mcp`, `api` or `api_retry` POST within `MIN_USER_RECALCULATION_INTERVAL` (five minutes) after the latest completed run's `completed_at` gets a 429 with a `Retry-After` header (`RecalculationRateLimited`, raised by `check_refresh_window` in `recalculation/rate_limit.py`), so a client or an agent knows when the next run is allowed. The window measures from completion, not `query_to`, because a stopped experiment pins `query_to` to `end_date`. For the token-authenticated triggers (`agent_mcp`, `api`, `api_retry`) a finished failed run anchors the window too, so a client cannot rerun failing metrics back to back; for `manual` a failed latest run never anchors it, so a person can retry at once. A `timeseries_sync` run never anchors the window, because it may lack metrics the daily workflow does not compute. Web triggers other than `manual` (`cold_run`, `heal_latest_run`, `manual_retry`, `stale_refresh`, config changes) are exempt. The `experiment-metric-recalculation-rate-limit` flag, targeted by organization, turns the window on; the backend evaluates it by organization id and the frontend reads the same flag to block the reload button. Local development (`DEBUG` on, outside tests) skips the window, and the frontend mirrors that through the `is_debug` preflight field.
- **Organization budget.** A new `agent_mcp`, `api` or `api_retry` run spends one token from a Redis token bucket per organization (`ORGANIZATION_RECALCULATION_BUDGET` in `recalculation/rate_limit.py`: burst 10, refill 20 per hour). The window works per experiment, and token-client bursts spread across many experiments, so only this budget bounds them. An empty bucket answers 429 `recalculation_budget_exhausted` with `Retry-After` set to the wait for the next token. Reused, rate-limited and rejected requests spend nothing. Admission spends the token after it creates the run, so an admission that fails earlier spends nothing. A run that dispatch marks failed gets its token back; a run whose start Temporal accepted keeps the token, also when the start call raised. The check holds the experiment row lock, so its Redis client times out after 0.5 seconds. Web triggers never spend a token. No flag gates the budget. When Redis cannot answer, the run starts and the `experiment_metrics_recalculation_organization_budget` counter records `unavailable`.
- **Experiment age limit.** When the `experiment-recalculation-age-limit` flag is on for the organization, a POST for an experiment that started more than `RECALCULATION_MAX_EXPERIMENT_AGE` (180 days) ago starts no workflow, because a run scans every event from the start date to now. `request_recalculation` creates a rejected run instead: FAILED, `completed_at` set, a `recalculation_window_too_long` entry in `metric_errors` for every metric (step `request`, not retriable), and the `query_to` of the latest terminal run, so the `latest` read returns the rejection message together with the earlier results. The API answers 201, and the backend sends the `experiment recalculation rejected` event. The check runs after the idempotent reuse, so an active run is still returned, and after the stale cleanup, so a stale run is still failed and its workflow cancelled. The frontend never heals a gap in a rejected run, because every heal gets the same rejection. The admin panel calls `request_recalculation_without_age_limit`, so staff can still recalculate an old experiment. Scheduled runs never reach the limit, because their discovery selects only experiments younger than 60 days.
- **Kill switch.** Staff set the `EXPERIMENTS_RECALCULATION_ENABLED` instance setting to False on `/instance/settings` to stop metric recalculations. A POST still returns an active run to reuse. Without one, it gets a 503 with a `Retry-After` header (`RecalculationPaused`) and no row is created. The workflow's discovery activity reads the setting before any other query, and discovery or the start activity fails a pending run without `completed_at`, so the run does not replace the latest results. A run that already started finishes its calcs. Each process caches the setting for 60 seconds, and a failed read counts as enabled. The timeseries backfill workflow does not read the setting.
- **Team pause.** To stop metric recalculations for one team, staff turn on the `experiment-recalculation-paused` flag for it. The flag aggregates by project, and its condition filters on both the project `id` and `region` (`US` or `EU`). Both regions evaluate the same flag definitions and each region allocates its own team ids, so a condition on `id` alone also pauses the same-numbered team in the other region. A paused team gets the same 503 and the same failed pending runs as the kill switch, at the same check points. The workflow's discovery activity reads the run first to find the team. A process sees a flag change at its next poll of the flag definitions, which takes up to two minutes in EU. A failed flag read counts as not paused. The timeseries backfill workflow does not read the flag.

### Activity-aware staleness

The "still active" check uses different timestamps depending on the row's status: PENDING anchors on `created_at` (workflow never reached the start activity), IN_PROGRESS anchors on `started_at` (workflow began executing then stalled). Past the 30-minute threshold, the row is treated as dead, marked FAILED, and a fresh run is allowed.
The calc activity's total budget keeps a healthy run below that threshold; see "Per-metric time budget" below. This protects against the failure mode where a Temporal-connect failure leaves a PENDING row behind and the rollback UPDATE also fails: without this, the experiment would be permanently locked out of recalculations.

### Terminal-failure backstop

The workflow body is wrapped so any unhandled exception, or a finalize write that exhausts its own retries, still tries to mark the row terminal before the workflow fails (`_best_effort_mark_terminal`). This closes the gap where a run really finished but the finish write failed, leaving a non-terminal row that would otherwise report the wrong status until the staleness TTL reaps it. The backstop is gated on `workflow.patched("recalc-terminal-fail-on-error-2026-07")` so it does not break the replay of executions that started before it landed. If the backstop write also fails, the workflow re-raises rather than reporting success on a non-terminal row, and the staleness TTL is the last line of defense.

### Snapshot semantics for the user

The user doesn't see the cache. They see a specific run, identified by `recalculation_id`. If they bookmark the URL or share it, anyone who follows it reads that run's numbers at the run's `query_to`, independent of cache state. This is the fundamental difference from the timeseries family, which is essentially "what does the query engine say right now."

The snapshot is distinct per run only when the run has its own `query_to`.
A `METRIC_CONFIG_CHANGE` run on a running experiment reuses the previous run's window, so a changed metric replaces the previous run's row (see "Recalc fingerprint" above).
For a **stopped** experiment the window is fixed at `end_date`, so all runs share one result row per metric (see "Recalc fingerprint" above).
A same-config reload reuses that row, so an earlier `recalculation_id` keeps showing the same numbers, and those numbers never include data that arrived after the first completed computation.
After a config or stats change, the next run replaces the row, so an earlier `recalculation_id` then shows the new numbers.
Between the edit and that run, it shows no result for a metric whose fingerprint changed, because of the fingerprint-divergence hazard above.

### Triggers and the cold-start payload

A recalc row records what caused it, in `trigger` (`Trigger` on the model).
The set is more than a manual click.
User and frontend triggers: `MANUAL`, `MANUAL_RETRY`, `COLD_RUN`, `HEAL_LATEST_RUN`, `STALE_REFRESH`, `EXPERIMENT_CONFIG_CHANGE`, `METRIC_CONFIG_CHANGE`.
The page sends `STALE_REFRESH` when results stop more than 12 hours before the window end, which is now for a running experiment and the end date for a stopped one.
`_results_are_stale` in `recalculation/admission.py` checks the same rule with server time, so a final result is never recalculated.
The health endpoint's `stale_before` is one day before the cutoff of the same rule, through `results_stale_before` in the same module, because the exposure answer and the scan of the flag's calls are cached for up to a day.
Server-side triggers: `AGENT_MCP`, `API` and `API_RETRY` (set by the view), `TIMESERIES_SYNC` and `SCHEDULED` (written by their workflows).
The view keeps the body trigger only for a request authenticated with a web session. A token request with the MCP user agent (`is_mcp_request`) records `AGENT_MCP`. Any other token request records `API_RETRY` when it sends `MANUAL_RETRY`, `METRIC_CONFIG_CHANGE` or `HEAL_LATEST_RUN`, and `API` otherwise (`api_client_trigger` in `recalculation/admission.py`).
Deprecated values stay for old rows: `AUTO_REFRESH`, `CONFIG_CHANGE`, `EXPERIMENT_LAUNCH`, `EXPERIMENT_STOP`, `EXPERIMENT_UPDATE`.
`RequestTrigger` is the subset a client may send on POST; the request serializer rejects the rest.
This lets the analytics and the UI tell a user click apart from an automatic heal.

The trigger decides the window.
`_resolve_query_to` reuses the latest terminal run's `query_to` for `METRIC_CONFIG_CHANGE`, `MANUAL_RETRY`, `HEAL_LATEST_RUN` and `API_RETRY` (`_REUSE_WINDOW_TRIGGERS`), so the metrics that already have rows load from cache and only the missing or failed ones recompute.
Every other trigger advances the window to now, so every metric recomputes.
A window-reusing run keeps the current values on screen and shows a loading tag on the metrics it recomputes; a `cold_run` has nothing prior to keep.

#### What the frontend sends, by the state of `latest`

The frontend reads `GET /metrics_recalculation/latest` on page load and starts at most one run from it.
It never heals a pending or in-progress run; it polls that run instead.

| State of `latest`                                                     | Trigger                                        | Window   |
| --------------------------------------------------------------------- | ---------------------------------------------- | -------- |
| 404: no run and no timeseries point                                   | `cold_run`                                     | advances |
| Timeseries fallback with a gap (`result_source: timeseries_fallback`) | `cold_run`                                     | advances |
| Terminal run with a result row missing, and no error for that metric  | `heal_latest_run`                              | reuses   |
| Terminal run with a failed metric whose error is retriable            | nothing; the retry button sends `manual_retry` | reuses   |
| Terminal run with a failed metric whose error is not retriable        | nothing, and the metric shows no retry button  | none     |
| Refresh button                                                        | `manual`                                       | advances |
| Metric added or changed                                               | `metric_config_change`                         | reuses   |
| Experiment config changed                                             | `experiment_config_change`                     | advances |

A run that failed before discovery has no metrics and no anchored window.
The frontend treats it as a gap and sends `heal_latest_run`; `_resolve_query_to` skips a run without `query_to`, so it reuses the newest earlier window, or advances when there is none, as a `cold_run` would.
This is rare: Temporal retries the workflow before it reaches that state.

```mermaid
flowchart TD
    latest[GET latest] --> status{status}
    status -->|404| cold[cold_run]
    status -->|pending or in_progress| poll[poll the active run]
    status -->|terminal| source{result_source}
    source -->|timeseries_fallback with a gap| cold
    source -->|recalculation| gap{missing row?}
    gap -->|yes| heal[heal_latest_run]
    gap -->|no, retriable failure| retry[retry button sends manual_retry]
    gap -->|no| done[show results]
    classDef advance fill:#f54e00,stroke:#f54e00,color:#fff;
    classDef reuse fill:#1d4aff,stroke:#1d4aff,color:#fff;
    class cold advance;
    class heal,retry reuse;
```

Red nodes advance the window; blue nodes reuse it.

#### Retriable failures

A metric's terminal failure lands in `metric_errors` as `{step, message, error_type, retriable, timestamp}`, plus `exposures_path` (`precomputed` or `direct_scan`) once the runner has built the query.
`error_type` is the same taxonomy as the `experiment metric error` event (`classify_experiment_query_error`).
`retriable` is the backend's own decision, not a frontend mapping of `error_type`: it is true when a transient error (`timeout`, `rate_limited`, `server_error`) used its final attempt, and false when the calc activity failed permanently (`validation_error`, `out_of_memory`, `byte_limit`, `insufficient_data`, a `ValueError`, or a discovery failure) or the request was rejected (`recalculation_window_too_long`).
A failure, retriable or not, is not a gap, so the page load never heals it.
A retriable failure shows the retry button, which sends `manual_retry`.
A non-retriable one shows no retry button, because a new run with the same inputs fails the same way; the refresh button (`manual`) still runs it again.
An entry without the flag predates it and counts as non-retriable.

#### Remembered byte-limit failures

The calc activity and the daily timeseries activities run each metric through `QueryRunner.run`, so the core query breaker (`posthog/query_cache/failures.py`) can refuse the run and replay the failure it remembers for the runner's cache key.
That key leaves out the window end of a running experiment, and the window only grows, so a scan that went over the ClickHouse byte limit (`TOO_MANY_BYTES`) goes over it again on every later run, after a full read.
The core backoff stops after a few hours, which a daily run always waits out, so `ExperimentQueryRunner` reads the breaker through `ExperimentQueryFailureCache` (`hogql_queries/query_failure_cache.py`):

- A byte-limit failure refuses a later run for `BYTE_LIMIT_FAILURE_BACKOFF` (7 days) after the last failure, and its record lives at least that long. The replay ends with "It can run again in about 7 days".
- Only a run whose window contains the failed window gets the long wait. The record stores the end of the failed run's window (`read_until`), so a rerun of the same pinned `query_to` is refused too. A run of an earlier window gets the core wait, because a smaller window can fit.
- A record written before `read_until` existed falls back to the time of the failure, which ends the failed window at the latest. That fallback can only shorten the wait.
- Only a key that carries the calculation key (key version 2) gets the long wait. Key version 1 leaves settings that change the read, such as the CUPED lookback, out of the cache key.
- Every other failure kind keeps the core policy. A longer record life would let timeouts days apart reach the open threshold of the timeout kind.
- A run with the trigger `manual` or `manual_retry` (`QUERY_FAILURE_CLEARING_TRIGGERS` in `recalculation/calculation.py`) clears the record of each metric's cache key before it runs, so a person can always ask for a new scan. Of the API requests, only one with the web app's session can record these triggers, which the refresh and the retry buttons send. Staff runs from PostHog Admin record them too, `retry_failures` included.
- A call with a personal API key, an OAuth token or any other credential gets the replay, because the view records it as `api`, `api_retry` or `agent_mcp`. A new path that starts runs without a person must record another trigger, or its runs skip the wait.
- The breaker check runs before the precompute builds, so a refused metric also skips its builds. A metric that a finished precompute would bring under the limit recovers when the wait ends or when a person starts a run.
- A change to a definition that the metric references, such as an action or a cohort, does not change the cache key, so it does not end the wait either.

The timeseries backfill and the precompute canary call the calculation directly, so the breaker neither refuses them nor records their failures.

#### The cold-start payload

`TIMESERIES_SYNC` is the one trigger no user or lifecycle event emits. The daily timeseries workflows write it as soon as each experiment's own metric activities finish: one completed row per experiment per daily run, with the run's timeseries points copied under the recalc fingerprint at a shared `query_to`, so the `latest` read serves fresh daily data without a recompute. The inline and saved metric workflows share that row: the first to finish creates it, the second adds the copies it lacks. See "Handing fresh points to the recalculation reader" in `products/experiments/backend/temporal/timeseries/README.md`.

`GET /metrics_recalculation/latest` returns a synthetic "completed" payload built from each metric's latest timeseries point (`build_timeseries_cold_start_payload`) when no real recalc run exists yet. This is the cold-start placeholder: the user sees the freshest cached timeseries values instead of a bare 404 on first open. Only points younger than `TIMESERIES_FALLBACK_MAX_AGE` (24 hours) count, so an older point reads as a gap and the frontend starts a `cold_run` for it; a fallback that covers every metric is accepted as is. The GET path never triggers a recompute itself; it only reads.

### Live query progress on the GET path

For an in-progress run, `get_live_query_progress` reads `system.processes` and `system.query_log` by client-query-id prefix to surface cumulative ClickHouse `rows_read` while the run executes. Nothing is stored: each metric query is tagged with a deterministic `client_query_id`, so the progress is reconstructable from ClickHouse alone. It is best-effort and decorative; a failure there returns null and never sinks the core status payload.

### Scheduled recalculation

`ScheduledExperimentRecalculationWorkflow` (`scheduled_recalculation/workflow.py`) runs on one hourly schedule at `:30`, after the daily timeseries schedule at `:00`. It is behind the `experiments-scheduled-recalculation` flag. Each firing starts ordinary recalculation runs with trigger `SCHEDULED`, through the same dispatch the API uses.

- **Kill switch.** While `EXPERIMENTS_RECALCULATION_ENABLED` is False, discovery returns no candidates. A pause that starts later makes each remaining exposure check and start return before any query (`recalculation_paused`). Discovery leaves out the experiments of a team with the `experiment-recalculation-paused` flag on. When that pause starts later, the exposure check skips the team before its exposure query, and the start returns `recalculation_paused` without a run row.
- **Discovery** (`find_scheduled_recalculation_candidates`) selects running experiments whose team recalculates at the current UTC hour (`experiment_recalculation_times`, default 02:00). It skips, before any ClickHouse query, a flag that serves nobody, no computable metric, an active or recent run, and an exposure back-off. Candidates come oldest scheduled run first, never-run first, so an experiment deferred one day starts first the next day.
- **Exposure gate.** `check_experiment_exposures` runs one cheap query per candidate and skips experiments below `MIN_TOTAL_EXPOSURES`.
- **Admission cap.** One experiment holds a slot of `MAX_CONCURRENT_EXPERIMENTS` from its exposure check until its run's workflow finishes (`wait_for_scheduled_recalculation`). A run fans out all its metrics, so the multiplier on ClickHouse load is the number of runs in flight, not the metrics per run. Without the wait, one team with many running experiments starts every run within minutes and exhausts the per-user concurrency limit of its ClickHouse user for every other workload on it.
- **Start window.** No run starts later than `RUN_START_WINDOW` after the firing. The deadline bounds the activity timeouts, and `start_scheduled_recalculation` checks it again before it creates the row, so a delayed retry cannot start a run late. Candidates left over are counted as `deferred`. The window plus the start budget plus `RUN_WAIT_TIMEOUT` (the staleness threshold) stays under the hourly interval, because the schedule's `SKIP` overlap policy would otherwise drop the next hour's teams. `test_last_run_ends_before_the_next_hourly_firing` keeps that sum below an hour.
- **Fail closed on unknown outcomes.** A start activity that fails, a dispatch that raised after Temporal may have accepted the run (`dispatch_uncertain`), or a wait that cannot observe the run each stop new admissions for the rest of the batch. The run may still be live, so releasing its slot could exceed the cap.
- **Replay safety.** The wait, the window and the stop are gated on `workflow.patched("scheduled-recalc-wait-for-runs-2026-10")`.
- **Scheduled worker queue.** `run_scheduled_recalculation` is the only activity on `EXPERIMENTS_SCHEDULED_RECALCULATION_TASK_QUEUE`, so that worker's slot count caps the scheduled runs in flight. It starts one run with no start window and holds its slot until the run's workflow is closed or never started (`NOT_FOUND`). A Temporal error during the wait does not free the slot. Past `RUN_WAIT_BUDGET`, the slot frees once `get_active_recalculation` no longer returns the run, which happens by the queued run ceiling of one hour. A retry never starts a second run: it waits on the experiment's active run. When that run's workflow is `NOT_FOUND` and the row is a scheduled row created before the retry, the retry fails the row with the dispatch rollback guard (still `PENDING`, no `query_to`) and starts the run again. A start that fails, or a dispatch whose workflow never started, raises so that Temporal retries the activity and no experiment loses its run. The workflow does not call the activity yet.

## Eviction

We don't currently delete old recalcs or their results. Power users compound rows fast: 50 clicks × 10 metrics × 90 days = 45k rows for one team. The plan is a bi-weekly Temporal Schedule that deletes both tables past a cutoff:

- `DELETE FROM ExperimentMetricResult WHERE experiment_id = X AND query_to < cutoff`
- `DELETE FROM ExperimentMetricsRecalculation WHERE experiment_id = X AND created_at < cutoff`

No fingerprint recompute needed: the table has `experiment_id` and timestamps directly, so eviction is trivial. The two deletes don't need to be transactional with each other; nothing reads results "through" the recalc row.

## Observability

Two parallel surfaces:

- **Prometheus / Grafana.** The worker-side interceptor (`recalculation/metrics.py`) emits per-activity and end-to-end latency histograms, success/failure counters per activity type, and a `workflow_finished{status}` counter. These power dashboards and alerts about worker health (latency p95, recalc success rate, infrastructure failure rate). The `status` attribute on `workflow_finished` uses the business-level outcome (any failed metric → `"failed"`), so a 9-of-10-failed run is correctly counted as a failure.
- **PostHog events.** Frontend captures a consolidated `experiment metric recalculation` event with a `status` property (`triggered` / `polled` / `completed` / `failed`) at each lifecycle moment. These power user-behavior dashboards (how often do users click Reload, what fraction of recalcs end in failure from the user's perspective). See `docs/superpowers/specs/2026-06-04-experiment-metric-recalculation-events.md`.

The split is intentional: Grafana tells you about the worker process, PostHog tells you about the user experience. Alerts can live in either depending on what's being monitored.

## Performance notes

- **Fan out all metrics at once, Temporal owns retries.** The workflow schedules one calc activity per metric in a single `asyncio.gather` (`recalculation/workflow.py`), with no concurrency of its own. The activity slots of the worker that runs the calc activity set the pacing. The per-org ClickHouse app-query limiter does not apply inside Temporal activities. Scheduling every metric up front also keeps the task-queue backlog honest for the autoscaler. The per-run fan-out is unbounded by design; the scheduled path bounds how many runs it starts at once instead (see "Scheduled recalculation"). The workflow runs on its own `experiments-recalculation-task-queue` (see `EXPERIMENTS_RECALCULATION_TASK_QUEUE`), served by a dedicated worker deployment, so recalc load can be scaled and throttled independently of the general-purpose worker. That deployment autoscales on backlog, so its slots (`MAX_CONCURRENT_ACTIVITIES` times the pod count) do not cap the number of concurrent queries. The activity task queue below does.

- **Activity task queue with a fixed cap.** A scheduled burst can send more concurrent queries than the ClickHouse default user allows, and the rejections then also hit other products that share that user. The calc activity is also registered on `experiments-recalculation-activity-task-queue` (`EXPERIMENTS_RECALCULATION_ACTIVITY_TASK_QUEUE`), with no workflows. A fixed worker with no autoscaling polls it in each region, so its pod count times its slot count is a hard cap on concurrent recalculation queries for the runs routed there. The workflow and its light Postgres activities stay on the main queue.

  Routing is per run. `start_metrics_recalculation_workflow` evaluates the `experiment-recalculation-activity-queue` flag for the run's organization, locally and without flag events, and stores the queue in the `activity_task_queue` workflow input. A flag error leaves the input empty. The workflow passes the input as `task_queue=` to the calc activity, gated on `workflow.patched("recalc-activity-task-queue-2026-10")`, and an empty input keeps the workflow's own queue. The workflow never reads the flag, so replay stays deterministic, and a flag change never moves a run in flight: Temporal retries an activity on the queue it was first scheduled on.

- **Precompute queue for calcs that read precomputed data.** Only the metric-events precompute table is on the aux ClickHouse cluster, so precompute builds and direct scans load different nodes. Discovery gives each metric a route only for an organization on the `experiment-recalculation-activity-queue` flag, with the same local flag check as the start step. When the flag is off, or the check fails, discovery builds no runner and sets no route, so every metric keeps the AUTO mode on the run's queue. A metric for which `ExposuresPrecompute.applicable` and `MetricEventsPrecompute.applicable` both hold goes to `experiments-recalculation-precompute-task-queue` (`EXPERIMENTS_RECALCULATION_PRECOMPUTE_TASK_QUEUE`) in the AUTO mode, and the runner checks the gates again when it calculates. A metric for which only `ExposuresPrecompute.applicable` holds goes to the activity queue in the AUTO mode, so the raw scan covers only its metric events. Unordered funnels and data warehouse metrics joined on `person_id` take this route, for example. Any other metric goes to the activity queue with `PrecomputationMode.DIRECT`, so it never starts a build there. A failed check routes to the precompute queue in the AUTO mode, which is what every run used before this routing.

  As a second check, the workflow uses the route only for a run with an `activity_task_queue`. Runs off the flag keep the workflow's own queue and the AUTO mode. The route needs no patch marker: on replay, sdk-core matches a scheduled activity only by its id and type (`on_activity_task_scheduled` in `activity_state_machine.rs`), not by its queue or arguments, and a discovery result from before routing has no route, so it dispatches as before. The DIRECT mode is a sixth positional argument of the calc activity, and an AUTO calc keeps five. In a rolling deploy, a worker that predates the argument fails a DIRECT calc with a retryable `TypeError` until it rolls.

  Operating rules. The `experiment-recalculation-activity-queue` flag is the one rollout and rollback control for recalculation: the queue also picks the ClickHouse user (see "Calc queries run on the offline ClickHouse nodes"). Turn the flag on for an organization only after the activity worker and the precompute worker poll their queues in that region, because a queue with no poller holds the calculations, and a calculation on those queues has no `schedule_to_close` budget to fail it. To roll back, turn the flag off, then remove the worker only after every recalculation workflow that started before the flag change has closed. A fixed wait is not enough: such a run keeps its queue choice and schedules its calculations only after discovery and the start step, which take up to about 20 minutes of attempts and have no limit on queue wait. A calculation on the activity or precompute queue then has no limit on queue wait either, and the workflow has no execution timeout.

  Retries live in Temporal's `RetryPolicy` on the calc activity, not in the workflow. The policy is exponential: `initial_interval=5s`, `backoff_coefficient=2.0`, `maximum_interval=60s`, `maximum_attempts=MAX_METRIC_ATTEMPTS` (currently 8). So a metric backs off 5s, 10s, 20s, 40s, 60s, 60s, 60s across its retries, then the eighth attempt is final. `asyncio.gather(..., return_exceptions=True)` lets healthy metrics finish while a failing one retries; a retrying metric never blocks the others, because each activity retries on its own worker slot rather than holding a shared queue slot.

  A permanent failure fails fast rather than burning the retry budget. `NON_RETRYABLE_ERROR_TYPES` (`out_of_memory`, `byte_limit`, `validation_error`, `recalculation_window_too_long`) plus `ValueError` are raised non-retryable, so the metric is terminal on the first trip. A different bucket, the cluster at-capacity error (`ClickHouseAtCapacity`, from `TOO_MANY_SIMULTANEOUS_QUERIES` or `CANNOT_SCHEDULE_TASK`) and `ConcurrencyLimitExceeded`, is retried after a random delay in a band that doubles with each attempt, 10 to 20 seconds first and 160 to 300 seconds at most (the `CAPACITY_RETRY_*` constants), via `ApplicationError(next_retry_delay=...)`, out-of-band from the RetryPolicy schedule, because that error means "come back later", not "this query is wrong". A refused query costs nothing, so the first retry comes fast and catches the common case of a pool that frees up within seconds; the later, longer waits keep a sustained full pool from being polled constantly. The random position in the band spreads out metrics that bounced in the same burst, so their retries do not arrive together and hit the same saturated cluster again.

  Two error classes have a lower attempt cap than `MAX_METRIC_ATTEMPTS`, because their retries rarely succeed within one run: capacity errors stop at `CAPACITY_MAX_METRIC_ATTEMPTS` (6, one attempt per band of the delay schedule) and the `timeout` class at `TIMEOUT_MAX_METRIC_ATTEMPTS` (2). The activity compares the attempt number with the cap of the error it just got. At the cap it persists the failure with `retriable=True` and raises non-retryable, so Temporal stops early without a change to the workflow's `RetryPolicy`. A user retry can recover the metric later.

- **`is_final_attempt` is derived inside the activity.** Because Temporal now owns retries, the activity reads its own attempt count from `activity.info().attempt` and compares it against `MAX_METRIC_ATTEMPTS` (the same constant the workflow's `RetryPolicy` is built from, so both sides agree on which attempt is last). The activity persists a transient failure (FAILED row + `metric_errors`) only on the final attempt (or at the error class cap above), so a metric still being retried stays in its loading/dim state on the frontend instead of flashing an error that may yet resolve. Non-final transient state is tracked separately in the `metric_retries` column for the UI.

- **Per-metric time budget.** A calc on the workflow's own queue gets `schedule_to_close_timeout` set to `METRIC_CALC_SCHEDULE_TO_CLOSE_TIMEOUT_SECONDS` (20 minutes). It covers all attempts of one metric, the retry delays between them, and the time each attempt waits in the task queue. Without it, one metric could use 8 attempts of 300s plus backoff, which is more than the 30-minute staleness threshold, and a slow but healthy run could be marked stale while it still ran.
  A calc on the activity queue or the precompute queue gets no `schedule_to_close_timeout` (the calc's `execute_activity` call in `_run_recalculation`). Those queues have a fixed slot count, so a full queue is backpressure: the calc waits for a slot instead of failing at the budget. `start_to_close`, the heartbeat timeout and the retry policy still bound each attempt and the number of attempts. Replay needs no patch marker, because sdk-core matches a scheduled activity only by its id and type. A run that waits longer than `STALE_RECALC_THRESHOLD` can still be marked FAILED and cancelled by a new request.
  On the workflow's own queue, the IN_PROGRESS phase is this budget, the failure backstop below (120s `schedule_to_close_timeout`, queue wait included), and the finish step (3 attempts of 90s), about 26 minutes in the worst case. `test_in_progress_phase_ends_before_the_staleness_ttl` keeps that sum below `STALE_RECALC_THRESHOLD`.
  With the budget, a metric with slow attempts can stop before `MAX_METRIC_ATTEMPTS`.

- **Failure backstop for metrics Temporal ends from the outside.** The activity can persist its own failure only when an attempt runs to the end. Temporal ends a metric without that in three cases: the budget has no room for the next retry, the last attempt passes `start_to_close_timeout`, or the last attempt misses its heartbeats (a dead worker). The workflow detects these from the activity error (a `TIMEOUT` retry state or a timeout cause) and runs `record_metric_out_of_time_failure` for each such metric. That activity writes the FAILED row, a `metric_errors` entry with `error_type="timeout"` and `retriable=True`, and the terminal `experiment metric error` event. It does nothing when the metric already has a `metric_errors` entry from its final attempt. It also keeps a COMPLETED row, because a last attempt can write its result and then die before it reports success. The check and both failure writes run under the result store's run-write locks. If the killed attempt's thread still finishes later, its result write removes the timeout entry from `metric_errors`, so the frontend shows the result. The new commands are gated on `workflow.patched("recalc-persist-out-of-time-metrics-2026-10")`, so executions that started before the gate replay without them.

- **Per-org fairness.** Each calc activity is dispatched with `priority=Priority(fairness_key=inputs.fairness_key)`, where the key is the org id. Under backlog, Temporal round-robins across orgs so one org's large recalc does not starve another's. It is a no-op on namespaces without fairness support.

- **In-query execution guard.** The calc activity sets ClickHouse `max_execution_time=270s` (`METRIC_CALC_MAX_EXECUTION_TIME_SECONDS`), deliberately below the 300s activity timeout. A slow query then fails inside the activity with a typed ClickHouse timeout error, so the FAILED result row and the terminal event still get written, instead of Temporal killing the attempt from the outside and losing all of that.

- **5-minute per-attempt budget.** `start_to_close_timeout=timedelta(minutes=5)` limits the attempt in Temporal, but cannot stop the synchronous calculation thread.
  Local activity cancellation kills the ClickHouse query and waits for that thread with a bounded cleanup deadline.
- **Heartbeat.** The calc activity heartbeats through `Heartbeater` every `METRIC_CALC_HEARTBEAT_TIMEOUT_SECONDS / 4` (15s) while the thread runs, and the call sets a 60s `heartbeat_timeout`.
  Temporal delivers a cancellation only in a heartbeat response, so a workflow cancel or a server-side timeout now reaches the running attempt and starts the cleanup above.
  A dead worker misses its heartbeats, so Temporal retries the metric after 60s instead of after the full 300s attempt.
  See [cancellation and result-write protection](../../../../docs/internal/experiment-metric-recalculation.md) for the locking contract and cleanup limits.
- **Calc queries run on the offline ClickHouse nodes.** Recalculation runs only on the offline replicas by design; it has no online tier. The calc activity builds its `ExperimentQueryRunner` with `workload=Workload.OFFLINE`, so the query tag states where the queries run. The recalculation worker deployments set no `CLICKHOUSE_OFFLINE_CLUSTER_HOST`, so `OFFLINE` falls back to `CLICKHOUSE_HOST`, which those deployments set to the offline host. The activity task queue above caps how many of the queries run at once.

  The workload stays set explicitly rather than left to `Workload.DEFAULT`, which follows the process default and changes with how the activity is invoked.

  The ClickHouse user follows the task queue of the calc. The calc activity reads its queue from `activity.info().task_queue` and passes it to `recalculation_clickhouse_user`, which returns the dedicated `experiments` user (`ClickHouseUser.EXPERIMENTS`) for the activity, precompute, build and direct-heavy queues. Those queues have a fixed slot count, so the `experiments` user always runs under a cap on concurrent queries. The calc sets the user as `ch_user` in the `tags_context` around the runner. Every query in that context that names no user takes it, the precompute inserts too. The tag wins over the cache-warming fallback. Some queries keep their own user: the HogQL metadata lookups name theirs, the query kill on cancellation uses the pod's user, and the live-progress read on the GET path runs as `app`.

  A calc on the main queue sets no `ch_user`. The calc tags its queries with the cache-warming feature, so `sync_execute` asks for the `cache_warmup` user. The recalculation workers do not wire that user, so `get_clickhouse_creds` falls back to the pod's `default` user, and the queries count against its per-node limit on concurrent queries, which other products share. A queue that has the same name as the main queue counts as the main queue. Local development and single-queue mode collapse all the recalculation queues into one, so they run as `default`.

  Operating rules:
  - The activity, precompute, build and direct-heavy workers need the `experiments` user, its token grant, and the token mount (`CLICKHOUSE_EXPERIMENTS_USER` and `CLICKHOUSE_EXPERIMENTS_PASSWORD_FILE`). A query sent as a user the cluster does not know fails.
  - Verify with `query_log_archive`: group the calc queries by `lc_service_name` (the worker deployment, one per queue) and `user`. The activity, precompute, build and direct-heavy workers send only `experiments`, the main worker only `default`. A worker without `CLICKHOUSE_EXPERIMENTS_USER` or `CLICKHOUSE_EXPERIMENTS_PASSWORD_FILE` falls back to `default` with no error. A worker with both variables set but no file at that path still sends `experiments`, with an empty password, so its queries fail authentication and the activity retries them.
  - To roll back, turn the `experiment-recalculation-activity-queue` flag off. New runs then stay on the main queue and run as `default`. A run in flight keeps its queue, and so its user, for all retries.

- **No saved-metric snapshot.** Each calc activity that processes a saved/shared metric re-queries the M2M through-model to resolve the metric definition. For a 5–10 metric experiment this is fine; for larger experiments the per-call query starts to add up. Tracked as a deferred optimization (snapshot resolved metric dicts on the recalc row at discovery time).

## What this doc doesn't cover

- The legacy timeseries family of workflows (`products/experiments/backend/temporal/timeseries/`, three workflows). See that package's `README.md`.
- The Temporal SDK basics. See `posthog/temporal/README.md`.
- Frontend polling and rendering in depth. The kea logic has landed (`experimentMetricsLogic.ts`, with `RecalculationStatus.tsx` for rendering); this doc covers only the backend contract it polls. See the "GET path" decisions above and the poll loop in that logic.
- Eviction implementation. The plan above is design intent; the actual workflow is a separate PR.
