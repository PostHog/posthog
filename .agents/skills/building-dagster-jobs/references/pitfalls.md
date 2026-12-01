# Dagster pitfalls

Each entry gives the symptom you see, the cause, and the fix.

## Fan-out and outputs

- **Downstream ops never run on an empty day.** An optional `DynamicOut` (`is_required=False`) that yields nothing skips every mapped op and the `.collect()` consumer. A required `DynamicOut`, the default, skips the mapped ops but still runs the `.collect()` consumer with an empty list. Do not yield an empty batch from a required output to keep the consumer running: it only adds a mapped op execution.
- **`add_output_metadata` fails the op.** Each output takes metadata once. A loop that calls it per item, or a helper that calls it inside a function the op calls twice, raises. Return the values and report them once from the op.
- **`add_output_metadata` on a `DynamicOut` op fails.** It needs a `mapping_key`. Report run totals from the summarizing op instead.

## Retries, cancellation, and recovery

- **A retry redoes finished work.** A retry policy re-runs the whole op. Keep the op idempotent, and isolate per-item failures so one bad item does not force a full retry of a large batch.
- **Requests stay `IN_PROGRESS` after a cancel.** Failure hooks run only when an op raises. A cancel or a dead pod skips them. Store the run id on what the op claims, and let a re-execution (`context.run.parent_run_id`) reclaim items that run left behind.
- **"Re-execute from failure" reports success but did nothing.** The re-executed op only claims items in their original state, and the first attempt moved them to `FAILED`. Accept the parent run's failed items on re-execution.
- **A sensor stops launching one item.** Dagster drops a `RunRequest` whose `run_key` it has seen, even when that run failed or never started. Include something that changes per launch, such as a count of earlier runs for the item.

## Processes

- **A cancelled op keeps running for hours.** Dagster interrupts the op process, not processes it spawned. `run_in_processes` terminates its children on interrupt; hand-rolled pools must do the same.
- **One shard's `os._exit` kills the others.** A `ProcessPoolExecutor` treats a dead worker as a broken pool and stops every worker. Give each shard its own single-worker pool, as `run_in_processes` does.
- **A spawned child cannot use the op context.** It is not picklable. Pass plain data and a `ProcessLogContext`, and make the child function module-level.
- **Shard logs are missing from the Dagster UI.** Logs from child processes go to the pod output, which reaches PostHog Logs, not the run's event log.
- **Tests pass, production fails to spawn.** `run_in_processes` runs items in-process under tests because a spawned child does not use the test database. Keep one test that forces `TEST=False` with a pure function.

## Database connections

- **Connections leak across steps.** Call `connections.close_all()` in a `finally` at the end of ops that touch Postgres, but skip it under `settings.TEST`, where `execute_in_process` shares the test's transactional connection.

## Config and schedules

- **Saved Launchpad configs stop validating.** Removing or renaming a config field breaks every saved run config and re-execution that still sets it. Keep the old field as an ignored, documented field.
- **A schedule never runs.** A schedule function that returns `None` skips every tick with "Schedule function returned an empty result". Return a `RunRequest` or a `SkipReason`.
- **A new schedule or sensor does nothing in production.** Many are created with `default_status=STOPPED` and need an operator to turn them on in the Dagster UI. Replacing a schedule with a sensor resets that state.
- **The cache goes cold between runs.** When you slow a cadence, check that the TTL of what the job writes outlives the new interval.
