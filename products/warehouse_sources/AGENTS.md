# Warehouse sources agent guide

This product imports customer data from external sources into the warehouse.
It owns the source and schema API, the models, the import pipeline (Temporal workflows, extract, load, CDC, destinations) and the vendor sources.
This file says where each kind of logic goes.
The detail is in the linked docs. Each link says when to read it.

Two nested guides apply in their trees too:
[`sources/AGENTS.md`](sources/AGENTS.md) for vendor directories,
and [`backend/temporal/data_imports/sources/AGENTS.md`](backend/temporal/data_imports/sources/AGENTS.md) for source tests.

## Read the doc for your area first

| Read                                                                                                                                  | When you                                                                                                     |
| ------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| [`pipelines/README.md`](backend/temporal/data_imports/pipelines/README.md)                                                            | Change the sync flow, the v3 extract or load, CDC, destinations, chunk sinks, post-load or post-import steps |
| The `implementing-warehouse-sources` skill                                                                                            | Build or change a source, its fields, its errors, its pagination or its HTTP calls                           |
| [`data_imports/README.md`](backend/temporal/data_imports/README.md)                                                                   | Debug an OOM, a repartition, a stuck load, a resync or orphaned S3 data                                      |
| [`presentation/README.md`](../data_warehouse/backend/presentation/README.md) (in `data_warehouse`)                                    | Change a view or serializer in `backend/presentation/`                                                       |
| [`warehouse_sources_queue/backend/README.md`](../warehouse_sources_queue/backend/README.md)                                           | Change how load batches are queued, claimed, retried or kept                                                 |
| [`posthog/temporal/AGENTS.md`](../../posthog/temporal/AGENTS.md) and [`posthog/temporal/README.md`](../../posthog/temporal/README.md) | Change any workflow or activity, or its tests                                                                |

## The pipeline: extractor, queue, loader

The import pipeline has two sides, the extractor and the loader.
Each side has one job, and the split between them is strict.
Paths in this section are under `backend/temporal/data_imports/`, and `pipeline_v3/` is `pipelines/pipeline_v3/`.

```text
source ──> extractor ──> S3 stage (parquet) ──> queue row ──> loader ──> Delta Lake and other destinations
```

- **The extractor gets data out of a source.** `PipelineV3` (`pipeline_v3/pipeline.py`) runs in a Temporal activity under the schema's sync lock. It reads the source, writes each batch as a parquet file under `data_pipelines_extract/<date>/<team>/<schema>/<run>/` (`pipeline_v3/s3/`), and then inserts one queue row for each batch (`pipeline_v3/postgres_queue/producer.py`).
- **The loader writes staged data out.** It runs in its own deployment (`run_warehouse_sources_load`), not in the workflow. It claims queue rows, reads their parquet files, writes Delta Lake through `core/delta/` and other destinations through `destinations_load/`, then finalizes the job. The code is in `pipeline_v3/load/` and `pipeline_v3/postgres_queue/consumer.py`.
- **Data passes from one side to the other only through the S3 files and the queue row.** The queue row is an `ExportSignalMessage` (`pipeline_v3/messages.py`). The extractor does not call the loader, and the loader does not call the source. The extractor can finish its run before the loader starts.

### What each side owns

| The extractor owns                                                                 | The loader owns                                                                |
| ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| Connecting to the source, credentials, pagination and retries against the source   | Reading the staged parquet files                                               |
| Cursors, resume state and incremental bookkeeping                                  | Merge, append and overwrite writes, schema evolution and partitioning in Delta |
| The row shape and the schema of each batch                                         | Batch idempotency, so a redelivered batch does not write twice                 |
| The write instructions: sync type, primary keys, partition settings, replace scope | Delivery of each batch to every destination                                    |
| How a CDC or webhook source becomes ordered batches                                | The job status, the promotion of the staged cursor, and the start of post-load |

### The loader does not know what it loads

The loader writes the batches it gets.
It does not care which source or which schema made them.
It reads only the write instructions in the `ExportSignalMessage`: sync type, primary keys, partition settings, replace scope, write mode and destinations.

- **A new load behavior is a generic write instruction that the extractor sets.** The loader never branches on a source type, a vendor or a schema name. `replace_scope` is the model: the extractor decides which rows a run replaces, and the loader only deletes and appends.
- **Source concerns stay in the extractor, CDC included.** The order of changes, delete handling and position tracking are source concerns.
- **Existing exceptions are debt.** `load/processor.py` imports from `cdc/` for delete enrichment, position resolution, SCD2 history and CDC metrics. It also deletes consumed webhook files. Do not add to these. When you change one, move the source part to the extractor, or turn it into a generic write instruction.

### Complex sources read from an S3 stage

A source that pushes data, or that streams it, never writes to the queue or to Delta itself.
Its data lands in an S3 stage first, and an ordinary scheduled extraction run reads that stage as its source.
So the extractor stays the only producer of load batches, and the loader sees the same batches for every source.

- **CDC:** the `cdc-extraction` workflow tails the source's change log and writes change files to the S3 change buffer (`cdc/buffer.py`). The table's scheduled sync reads the buffer as its source (`cdc/source_manager.py`).
- **Webhooks:** deliveries are buffered to S3, and the next scheduled sync drains them as source rows.
- **A new push-based or streaming source** follows the same pattern: a stage in S3, read by an extraction run.

### The queue

The queue is a Postgres queue in its own database, owned by the `warehouse_sources_queue` product.
It is the only path between the extractor and the loader.
Read [its README](../warehouse_sources_queue/backend/README.md) before you change a queue query, a table or a sweep.

What it gives the pipeline:

- **One row for each staged batch.** `sourcebatch` holds the batches. `sourcebatchstatus` is an append-only status log. Each status write also copies the latest state onto the batch row, in the same statement.
- **One batch at a time for each schema.** A lease on `(team_id, schema_id)` (300 s TTL) lets one loader own a schema. The batches of a run load in order, and a run with a failed batch stops.
- **Fairness across teams.** A claim reads a bounded window of teams in round-robin order, so one team's backlog does not block the others.
- **Retries and recovery.** A batch retries up to its maximum attempts. A shutdown for a deploy does not use an attempt. Sweeps take back batches from dead loaders, fail the jobs of failed runs, and fail runs that stalled or aged out.
- **Fixed retention.** Daily partitions are kept for 7 days. A batch is claimable for 6.5 days, and S3 expires the staged files after 8 days. A loader that falls behind longer than that must extract the data again.
- **Generic jobs for later work.** `queuejob` adds job kinds, lanes, follow-up jobs, deduplication and an overlap policy. The shadow scheduler uses it. No load runs on it yet.

How it stays fast:

- **Every query on the queue tables scales with the size of its answer, never with retained history.** `[review]` Failure history is largest when the fleet is least healthy. Earlier stalls came from queries that sorted or probed the whole backlog.
- **Hot paths read the copied state on the batch row through partial indexes.** `[review]` The claim and the sweeps do not scan the status log.
- **Each query bounds `created_at`, so Postgres prunes dropped partitions.** `[review]`
- **Retention drops whole partitions.** `[review]` Do not delete rows from the batch tables.
- **A new `sourcebatch` index is built per partition.** `[review]` Create the parent index `ON ONLY`, build each partition index `CONCURRENTLY`, then attach it. Migration `0008_sourcebatch_superseded` is the reference.
- **Plan-shape tests pin the hot queries.** `[review]` A change to the claim or a sweep updates `test_jobs_db.py` with the new plan shape.
- **All queue SQL lives in `warehouse_sources_queue/backend/core/jobs_db.py`.** `[review]` New SQL against the queue tables goes there, not in this product. Prefer the queue's `sdk/` to its `core/` modules.
- **The health signal is `warehouse_pg_queue_oldest_unclaimed_batch_seconds`.** It rises when loading stalls, for any reason.

## Where logic goes

| Concern                                                                                                       | Place                                                                                                                                   |
| ------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Something another product or core needs                                                                       | `backend/facade/`: read functions in `api.py`, frozen dataclasses in `contracts.py`, wiring in `temporal.py`, `tasks.py` and the like   |
| DRF viewsets and serializers                                                                                  | `backend/presentation/views/`, routed in `backend/routes.py`                                                                            |
| Domain logic that the API, the facade and workers share                                                       | `backend/logic/`                                                                                                                        |
| ORM models                                                                                                    | `backend/models/` (this includes `DataWarehouseTable` and `DataWarehouseCredential`)                                                    |
| A new vendor                                                                                                  | `sources/<vendor>/`, under the rules in `sources/AGENTS.md`                                                                             |
| Shared source building blocks (base classes, `SourceResponse`, `rest_source/`, `sql/`, tracked HTTP and gRPC) | `backend/temporal/data_imports/sources/common/`                                                                                         |
| How one vendor behaves                                                                                        | The vendor's source class, never the API, the pipeline or the workflow                                                                  |
| The import workflow and its activities                                                                        | `external_data_job.py` and `workflow_activities/`                                                                                       |
| Reading a source and staging its batches (the extractor)                                                      | `pipeline_v3/pipeline.py`, `pipeline_v3/s3/`, `pipeline_v3/postgres_queue/producer.py`, plus the source class                           |
| Writing staged batches out (the loader)                                                                       | `pipeline_v3/load/`, `pipeline_v3/postgres_queue/consumer.py`, `pipeline_v3/destinations_load/`                                         |
| Shared pipeline code that neither side owns                                                                   | `pipelines/core/` and `pipelines/common/`                                                                                               |
| Delta Lake reads, writes and maintenance                                                                      | `pipelines/core/delta/`, one concern per module                                                                                         |
| Queue SQL and the claim, retry and recovery engine                                                            | `products/warehouse_sources_queue/backend/core/`. The producer and the Delta consumer adapter stay in `pipeline_v3/postgres_queue/`     |
| A step that reads the loaded table (signals, statistics, size, enrichment)                                    | An entry in `POST_IMPORT_STEPS` (`post_import_job.py`), with its gate in the resolve activity                                           |
| A side effect right after the load commits                                                                    | An entry in `POST_LOAD_STEPS` (`pipelines/common/load.py`)                                                                              |
| Work that another product owns (signals, revenue analytics, person properties)                                | A `register_*` hook in `external_product_hooks.py`, which that product calls from its `AppConfig.ready()`                               |
| Temporal schedules for a schema, CDC or schema discovery                                                      | `products/data_warehouse/backend/logic/data_load/service.py`                                                                            |
| Per-environment config (sizes, timeouts)                                                                      | `DATA_WAREHOUSE_*` settings in `posthog/settings/data_warehouse.py`                                                                     |
| Task queue names                                                                                              | `posthog/settings/temporal.py`                                                                                                          |
| A rollout or kill switch                                                                                      | A feature flag, evaluated through `schema_flags.py`                                                                                     |
| Ops entry points                                                                                              | A thin management command in `backend/management/commands/` or a PostHog Admin action in `backend/console.py`, both calling shared code |

## Rules

### Boundaries

- **Other products import this product only through `backend/facade/`.** `[review]` The product is isolated in `hoglint.ledger`. `hoglint public-surface` reports an import past the facade, but it does not block. A facade returns contracts, never ORM objects, and a contract carries no `job_inputs` or secret. To expose more, add a function to a facade module. Do not edit `hoglint.ledger` or `hoglint.exceptions.toml` to make a check pass.
- **The pipeline (`backend/temporal/`) never imports signals, revenue analytics or another product that depends on this product.** `[review]` Those products import this product, so the import would make a cycle. Two views in `backend/presentation/views/external_data_source/` import the revenue analytics facade today. Do not add more. Add a registration hook (`register_...`) to `external_product_hooks.py` instead. When nothing registers, the pipeline does nothing.
- **Read [`sources/AGENTS.md`](sources/AGENTS.md) before you change a vendor directory.** It holds the import and test rules for vendors.
- **Source capabilities never import `data_warehouse` types.** `[review]` The source says what it supports. `data_warehouse` builds the `DataWarehouseTable` rows, viewsets and HogQL from that answer.

### Behavior lives on the source

- **The presentation layer never branches on a source type.** `[lint: check-dwh-source-agnostic.py]` No `ExternalDataSourceType.<NAME>` or `is_direct_<engine>` in `backend/presentation/`. The guard baseline is empty, so any new reference fails CI.
- **The pipeline and the workflow do not branch on a source type either.** `[review]` A value the caller reads is a flag on `_BaseSource` with a safe default. Methods that only some sources have are a capability mixin, dispatched with `isinstance`. Direct-query engine behavior dispatches on `source.direct_engine`.

### Stores that own one resource

- **Only `logic/source_inputs.py` (`SourceInputsStore`) reads or writes `ExternalDataSource.job_inputs`.** `[lint: warehouse-source-inputs-go-through-store]`
- **Only `logic/source_credentials.py` reads or writes the `Integration` rows that hold typed-in source credentials.** `[review]`
- **Every reader that reports a source status uses `effective_source_status` (`backend/source_status.py`).** `[review]`
- **Stopping a schema's sync tears down its in-flight run through `backend/sync_teardown.py`.** `[review]` Setting `should_sync=False` alone leaves the workflow, the job and the queued batches alive.
- **A run outside the schema's schedule starts through `backend/ad_hoc_sync.py`.** `[review]` The schedule's stored input is always billable, so a run that must not be billed, or that must stage a reset first, cannot use the schedule. The partition-tuning staff actions in `logic/schema_staff_actions.py` keep their own copy of the sequence on purpose.

### Temporal

- **A change to the commands that a workflow body emits is gated with `workflow.patched(...)`.** `[review]` `external_data_job.py` and `post_import_job.py` have long-running executions. Read `.claude/rules/temporal-workflow-versioning.md` first.
- **A workflow never gates its commands on a flag, a database read or the wall clock that it reads in the workflow body.** `[review]` An activity decides and returns the value. The workflow carries it as recorded history. `create_job_model.py` and `destinations/enablement.py` show the pattern. Static config, such as a task queue name from `settings`, and `workflow.now()` are safe.
- **A new post-import step is a `POST_IMPORT_STEPS` entry, not new code in the workflow body.** `[review]` The gate runs on the activity side, so the command sequence stays a loop over recorded step keys.
- **Code on the `django.setup()` path never imports temporalio, deltalake or pyarrow.** `[review]` This covers models, `AppConfig.ready()` and the facade modules that they load. Put a value that a model needs in a leaf module, as `retry_limits.py` does. Import `facade/temporal.py` only from the worker bootstrap and activity modules. Setup-time code uses `facade/hooks.py`.

### Pipeline

- **`pipelines/core/` imports from no pipeline.** `[review]` `pipeline_v3/` imports from `core/` and `common/`. Some `core/` modules still import write metrics from `pipeline_v3/load/metrics.py`. Do not add more.
- **A watermark moves only when its batches are safe in every destination.** `[review]` Read the append, incremental and destination sections of [`pipelines/README.md`](backend/temporal/data_imports/pipelines/README.md) before you change when a cursor, `sync_type_config` or a job status changes.

### Errors

- **A vendor's non-retryable errors go in its `get_non_retryable_errors()`.** `[review]` The key is a substring of the exception text, and the value is the message the user sees (or `None`). A match fails the job and disables the schema, so a key must match only errors the user can fix.
- **`Any_Source_Errors` in `external_data_job.py` holds only errors that apply to every source.** `[review]` Use `auth_non_retryable_errors()` for the usual 401 and 403 map. It lives in `backend/temporal/data_imports/sources/common/errors.py`, and a vendor imports it from `sources.sdk`.
- **An error that PostHog causes (app database, warehouse bucket) is never shown as a customer error.** `[review]` Finalization marks it as a platform failure.
- **Keep the text of a raised error stable.** `[review]` The non-retryable maps match on it, so a reworded message can stop the match.

## Tests

- Source tests follow [`backend/temporal/data_imports/sources/AGENTS.md`](backend/temporal/data_imports/sources/AGENTS.md).
- Vendor tests under `sources/<vendor>/` run in their own CI job. [`sources/AGENTS.md`](sources/AGENTS.md) says what that job does not have. Tests of the in-tree sources under `backend/` run in the product shard.
- A new test goes in the test directory that is already next to its module, `test/` or `tests/`. A new test directory is `tests/`. `backend/tests/` holds API tests and tests that cover more than one module. `backend/test/` holds helpers that other tests import.
- Run the tests for the files you change: `hogli test products/warehouse_sources/backend/<path>`.
