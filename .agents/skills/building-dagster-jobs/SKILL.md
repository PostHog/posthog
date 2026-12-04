---
name: building-dagster-jobs
description: 'Design, change, or review a Dagster job, op, asset, schedule, or sensor in PostHog (`posthog/dags/`, `products/*/dags/`). Use before adding a job or a fan-out (`DynamicOut`, `.map()`, `.collect()`), changing a schedule cadence or a sensor, splitting work into batches or shards, adding a retry policy or a failure hook, or when a Dagster job costs too much, runs too long, or strands state after a failure. Covers the Dagster+ billing model (every op execution costs credits), the shared helpers in `posthog/dags/common` (`bounded_batches`, `run_in_processes`, `skip_if_already_running`, `dagster_tags`), the pitfalls that break runs or waste credits, and how to test jobs, schedules, and sensors. Trigger terms: dagster, op, job, asset, schedule, sensor, DynamicOut, fan-out, shard, batch, Dagster+ credits, dagster cost, re-execute from failure.'
---

# Building Dagster jobs

Setup, code locations, owners, Slack alerts, and local development live in [posthog/dags/README.md](../../../posthog/dags/README.md).
This skill is the design and review pass on top of it: how to shape a job so it is correct, recoverable, and cheap.

## The one number to estimate first

Dagster+ bills every op execution and every asset materialization, including retries and the ops of a run that does nothing.
Before you write or approve a job, write down:

```text
op executions per month = runs per day × ops per run × 30
```

Ops per run is where cost hides. A `DynamicOut` fan-out of one op per N rows scales with the fleet, and a sensor that launches one run per item scales with traffic.
Size both against today's production volume, not the test fixture.
[references/cost-model.md](references/cost-model.md) has the patterns that blew up and how to measure a job's real cost.

## Design checklist

Work through these in order. Each one names the shared helper that already solves it.

1. **Trigger.** A schedule for time-based work, a sensor for event-driven work, an asset for data that other assets depend on.
   A schedule or sensor that has nothing to do returns `dagster.SkipReason`. A skipped tick launches no run and costs nothing, so check for work there instead of in the first op.
2. **Overlap.** Decorate a schedule with `@skip_if_already_running`, or call `check_for_concurrent_runs`, unless overlapping runs are safe and cheap.
   Add `@skip_on_kill_switch` to schedules that query ClickHouse.
3. **Fan-out.** Split work into a fixed number of batches with `bounded_batches(items, max_batches=..., min_batch_size=...)`, not into one op per N rows.
   Start `max_batches` near the executor's `max_concurrent`: more batches add no parallelism, only ops. When items vary in cost, measure batch durations and allow a few batches per worker, so the slowest batch does not set the run time.
   Keep query sizes bounded by chunking inside the service function (`itertools.batched`), not by adding ops.
4. **CPU parallelism.** When shards exist only so CPU-bound Python gets its own process, run them with `run_in_processes(fn, shards)` inside one op instead of mapping one op per shard.
   Shard code takes a `LogContext`, so a child process can pass `ProcessLogContext(log=...)`.
5. **One run per item.** A sensor that launches a run per request or per team turns traffic into cost. Claim a batch of items in one run, and keep each item's state transition and locking per item.
6. **Sequential ops.** Ops that only hand data to the next op can be one op. Keep separate ops where a boundary buys something: a different retry policy, a re-executable step, or output another job reuses.
7. **Cadence.** Run as often as the consumer needs, not hourly by default. Check the TTL of whatever the job writes: a cache that lives for days does not need an hourly refresh.
8. **Thin ops.** Ops read config, call a function, and report metadata. Business logic goes in a plain function the op calls, so a test can call it directly.
9. **Owner and limits.** Tag the job with `JobOwners`, add `dagster/max_runtime` for anything that can hang, and request pod resources (`dagster-k8s/config`) for heavy runs.
10. **Query tagging.** Call `get_query_tags().with_dagster(dagster_tags(context))` at the start of ops that query ClickHouse, or pass `settings_with_log_comment(context)`.

## Failure and recovery

Decide what a failure leaves behind before you decide the retry policy.

- Retries re-run the whole op. Make the op idempotent, and do not let one bad item force a retry that redoes the finished items.
- Per-item failures inside a batch op: record the item as failed, finish the rest, then raise once at the end so the run still shows red.
- Failure hooks run when an op raises. They do not run when a run is cancelled or its pod dies, so state an op claims can be stranded. Give a re-execution (`context.run.parent_run_id`) a way to reclaim it.
- Sensors that launch runs need a `run_key` that changes on every launch of the same item, or Dagster silently drops the request.

[references/pitfalls.md](references/pitfalls.md) lists the traps with the symptom each one produces.

## Shared interfaces

All importable from `posthog.dags.common` unless noted.

| Helper                                                 | Use it for                                             |
| ------------------------------------------------------ | ------------------------------------------------------ |
| `JobOwners`                                            | The `owner` tag that routes failure alerts             |
| `skip_if_already_running`, `check_for_concurrent_runs` | Stop a schedule from stacking runs                     |
| `skip_on_kill_switch`                                  | Skip a schedule while the ClickHouse kill switch is on |
| `bounded_batches`                                      | Fixed-count batches for a fan-out                      |
| `run_in_processes`, `LogContext`, `ProcessLogContext`  | Shards as processes inside one op                      |
| `dagster_tags`, `settings_with_log_comment`            | ClickHouse query tags for the running op               |
| `chunk_ranges`                                         | Split a time range into windows, newest first          |
| `describe_runs`, `EXECUTING_RUN_STATUSES`              | Find other active runs before touching shared state    |
| `posthog.dags.common.ops.get_all_team_ids_op`          | Team-id fan-out with rollout and `max_batches` config  |
| `posthog.dags.common.resources`                        | ClickHouse, Postgres, Redis, and other resources       |

## Before you call it done

- Write the cost estimate in the PR: ops per run, runs per day, and the change against the current job.
- Test the job, its schedule or sensor, and any pure split or merge logic. [references/testing.md](references/testing.md) covers the harness and the local setup.
- Register new jobs, schedules, and sensors in the right `posthog/dags/locations/` file.
- After the first production runs, compare the job's op count and duration with the estimate.
