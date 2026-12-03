# Testing Dagster jobs

Follow `/writing-tests` for whether a test should exist. This file covers the Dagster harness.

## What to test, cheapest first

1. **Pure split, merge, and decision functions** (batch splitting, shard assignment, summing shard results, "is anything due"). Plain pytest or `SimpleTestCase`, no Dagster.
2. **The service function the op calls**, with a real database. This is where per-item failure handling and chunking live.
3. **One wiring test per job** with `job.execute_in_process(...)`, so a broken op graph or config fails a test.
4. **Schedules and sensors** with `build_schedule_context()` and `build_sensor_context(instance=dagster.DagsterInstance.ephemeral())`. Assert the `RunRequest` (job name, run config, run key) or the `SkipReason`.

## Harness

- Call an op directly with `op_fn(dagster.build_op_context(), ...)`.
- Run a job with `job.execute_in_process(run_config=..., resources={...}, raise_on_error=False)` when the test expects a failure, then read `result.success` and `result.all_events`.
- Evaluate a schedule tick with `schedule.evaluate_tick(context)`, which runs decorators such as `@skip_if_already_running`.
- Fake resources at the boundary: `fakeredis.FakeRedis()` for Redis, then assert on the stored keys rather than on mock calls.
- To check a sensor's run key across launches, record a finished run with `instance.create_run_for_job(..., tags=request.tags, status=...)` and evaluate again.

## Local setup

- Tests under `posthog/dags/tests/` use a Postgres-backed Dagster instance. Point `DAGSTER_TEST_POSTGRES_URL` at a `test_dagster` database when the default `localhost:5432` is not available.
- Jobs that touch ClickHouse need the local ClickHouse container. A missing column error at setup usually means a stale test schema: drop the `posthog_test` database and rerun.
- `run_in_processes` runs items in-process under tests. To cover the spawn path, override `TEST=False` and pass a module-level function that uses no database.
