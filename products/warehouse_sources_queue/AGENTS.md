# Warehouse sources queue agent guide

This product is the Postgres queue between the warehouse sources extractor and its loader.
Read [`backend/README.md`](backend/README.md) before you change a queue query, a table, a sweep or a migration. It holds the design, the numbers (lease TTL, retention, claim window) and the history of each query change.
Read [`products/warehouse_sources/AGENTS.md`](../warehouse_sources/AGENTS.md) for how the pipeline uses the queue.

## Where queue SQL lives

- **Batch table SQL (`sourcebatch`, `sourcebatchstatus`, `sourcegrouplease`) lives in `backend/core/jobs_db.py`.** `[review]` One exception: the producer in `products/warehouse_sources/backend/temporal/data_imports/pipelines/pipeline_v3/postgres_queue/producer.py` builds its own batch inserts.
- **Generic job SQL lives in `backend/core/generic_jobs.py`, and scheduler SQL lives in `backend/core/scheduler_state.py`.** `[review]`
- **New queue SQL goes in `backend/core/`, never in the workload product.** `[review]` A workload uses `backend/sdk/`. Only an adapter that implements `BatchConsumerAdapter` imports `core/` directly.

## Queries stay fast

- **Every query on the queue tables scales with the size of its answer, never with retained history.** `[review]` Failure history is largest when the fleet is least healthy. Earlier stalls came from queries that sorted or probed the whole backlog.
- **Hot paths read the state that each status write copies onto the batch row, through partial indexes.** `[review]` The claim and the sweeps do not scan the status log.
- **Each query bounds `created_at`, so Postgres prunes dropped partitions.** `[review]`
- **Retention drops whole partitions.** `[review]` Do not delete rows from the batch tables.
- **A new `sourcebatch` index is built per partition.** `[review]` Create the parent index `ON ONLY`, build each partition index `CONCURRENTLY`, then attach it. Migration `0008_sourcebatch_superseded` is the reference.
- **Plan-shape tests pin the hot queries.** `[review]` A change to the claim or a sweep updates the plan-shape tests in `products/warehouse_sources/backend/temporal/data_imports/pipelines/pipeline_v3/postgres_queue/tests/test_jobs_db.py`.
- **Claim eligibility stays shorter than retention.** `[review]` `CLAIM_ELIGIBILITY_INTERVAL` must stay below the partition retention, or a partition drop can delete a claimed batch. `TestClaimEligibilityWindow` checks it.
