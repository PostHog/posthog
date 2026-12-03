# Dagster+ cost model

Dagster+ bills credits per op execution and per asset materialization.
Run length, CPU, and the amount of work inside an op do not change the bill.
A retry is another op execution. A run that finds nothing to do still pays for every op it starts.

So the cost of a job is a count:

```text
op executions per month = runs per day × ops per run × 30
```

## Patterns that multiplied cost

Each of these looked harmless on a small fleet and grew with it.

| Pattern                                                              | Why it grows                                 | Fix                                                                  |
| -------------------------------------------------------------------- | -------------------------------------------- | -------------------------------------------------------------------- |
| `DynamicOut` with one op per fixed-size batch (for example 500 rows) | Ops per run follow the row count             | `bounded_batches` with a fixed `max_batches`, chunking inside the op |
| One mapped op per CPU shard, every hour                              | Shards × 24 runs a day, for parallelism only | `run_in_processes` inside one op                                     |
| Split op → shard ops → summarize op                                  | Two extra ops per run that only move data    | Split and summarize inside the same op                               |
| Sensor launching one run per request                                 | One multi-op run per item of traffic         | One run claims a batch of items                                      |
| Schedule that launches a run every tick and usually finds nothing    | Runs per day fixed by the cron, not by work  | Return `SkipReason` from the schedule when nothing is due            |
| Two ops in sequence where the second only consumes the first         | One extra op per run                         | One op                                                               |
| Hourly cadence for data that changes daily or is cached for days     | Runs per day                                 | Run at the cadence the consumer needs                                |

The cheapest fix is usually a fixed number of ops per run. Run time stays close to the old run time when the batch count stays at or above the executor's concurrency and items take about the same time. `bounded_batches` balances item counts, not processing time. When item cost varies, measure how long each batch takes and keep more batches than workers, so one slow batch does not hold the run while other workers sit idle.

## Measuring a job's cost

- **Ops per run:** count the `STEP_START` events of one run in the Dagster UI, or count a per-batch log line in the `dagster` service of PostHog Logs. Jobs that log their fan-out ("fanning out into N batches") make this one line.
- **Runs per day:** the schedule's cron, or the run list for a sensor-launched job.
- **Billed credits:** the Dagster usage tables in the internal PostHog project (`finops_dagster_usage_latest`, monthly rows per job in `scope_name`). Calibrate them against a job with a fixed op count, such as a schedule with one op, before you trust a ratio.

Put the estimate in the PR: ops per run and runs per day, before and after.
