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

## Where logic goes

| Concern                                                                                                       | Place                                                                                                                                   |
| ------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Something another product or core needs                                                                       | `backend/facade/`: read functions in `api.py`, frozen dataclasses in `contracts.py`, wiring in `temporal.py`, `tasks.py` and the like   |
| DRF viewsets and serializers                                                                                  | `backend/presentation/views/`, routed in `backend/routes.py`                                                                            |
| Domain logic that the API, the facade and workers share                                                       | `backend/logic/`                                                                                                                        |
| ORM models                                                                                                    | `backend/models/` (this includes `DataWarehouseTable` and `DataWarehouseCredential`)                                                    |
| A new vendor                                                                                                  | `sources/<vendor>/`, importing shared code only from `sources/sdk/`                                                                     |
| Shared source building blocks (base classes, `SourceResponse`, `rest_source/`, `sql/`, tracked HTTP and gRPC) | `backend/temporal/data_imports/sources/common/`                                                                                         |
| How one vendor behaves                                                                                        | The vendor's source class, never the API, the pipeline or the workflow                                                                  |
| The import workflow and its activities                                                                        | `external_data_job.py` and `workflow_activities/`                                                                                       |
| Extract and load mechanics                                                                                    | `pipelines/`: the kernel in `core/` and `common/`, the v3 pipeline in `pipeline_v3/`                                                    |
| Delta Lake reads, writes and maintenance                                                                      | `pipelines/core/delta/`, one concern per module                                                                                         |
| Queue SQL and the claim, retry and recovery engine                                                            | `products/warehouse_sources_queue/backend/core/`. The producer and the Delta consumer adapter stay in `pipeline_v3/postgres_queue/`     |
| A step that reads the loaded table (signals, statistics, size, enrichment)                                    | An entry in `POST_IMPORT_STEPS` (`post_import_job.py`), with its gate in the resolve activity                                           |
| A side effect right after the load commits                                                                    | An entry in `POST_LOAD_STEPS` (`pipelines/common/load.py`)                                                                              |
| Work that another product owns (signals, revenue analytics, person properties)                                | A `register_*` hook in `external_product_hooks.py`, which that product calls from its `AppConfig.ready()`                               |
| Temporal schedules for a schema, CDC or schema discovery                                                      | `products/data_warehouse/backend/logic/data_load/service.py`                                                                            |
| Per-environment config (sizes, timeouts, task queues)                                                         | `DATA_WAREHOUSE_*` settings in `posthog/settings/data_warehouse.py`                                                                     |
| A rollout or kill switch                                                                                      | A feature flag, evaluated through `schema_flags.py`                                                                                     |
| Ops entry points                                                                                              | A thin management command in `backend/management/commands/` or a PostHog Admin action in `backend/console.py`, both calling shared code |

## Rules

### Boundaries

- **Other products import this product only through `backend/facade/`.** `[review]` The product is isolated in `hoglint.ledger`. `hoglint public-surface` reports an import past the facade, but it does not block. A facade returns contracts, never ORM objects, and a contract carries no `job_inputs` or secret. To expose more, add a function to a facade module. Do not edit `hoglint.ledger` or `hoglint.exceptions.toml` to make a check pass.
- **This product never imports signals, revenue analytics or another product that depends on it.** `[review]` Those products import this product, so the import would make a cycle. Add a registration hook (`register_...`) to `external_product_hooks.py` instead. When nothing registers, the pipeline does nothing.
- **A vendor directory imports only `sources.sdk` and itself.** `[lint: hoglint sources-vendors-use-sdk, hoglint sources-vendors-independent]` See [`sources/AGENTS.md`](sources/AGENTS.md).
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
- **Code on the `django.setup()` path never imports temporalio, deltalake or pyarrow.** `[review]` This covers models, `AppConfig.ready()` and the facade modules that they load. Put a value that a model needs in a leaf module, as `retry_limits.py` and `schema_flags.py` do. Import `facade/temporal.py` only from the worker bootstrap and activity modules. Setup-time code uses `facade/hooks.py`.

### Pipeline

- **`pipelines/core/` imports from no pipeline.** `[review]` `pipeline_v3/` imports from `core/` and `common/`. Some `core/` modules still import write metrics from `pipeline_v3/load/metrics.py`. Do not add more.
- **All queue SQL lives in `warehouse_sources_queue/backend/core/jobs_db.py`.** `[review]` New SQL against the queue tables goes there, not in this product. Prefer the queue's `sdk/` to its `core/` modules.
- **A watermark moves only when its batches are safe in every destination.** `[review]` Read the append, incremental and destination sections of [`pipelines/README.md`](backend/temporal/data_imports/pipelines/README.md) before you change when a cursor, `sync_type_config` or a job status changes.

### Errors

- **A vendor's non-retryable errors go in its `get_non_retryable_errors()`.** `[review]` The key is a substring of the exception text, and the value is the message the user sees (or `None`). A match fails the job and disables the schema, so a key must match only errors the user can fix.
- **`Any_Source_Errors` in `external_data_job.py` holds only errors that apply to every source.** `[review]` Use `auth_non_retryable_errors()` in `sources/common/errors.py` for the usual 401 and 403 map.
- **An error that PostHog causes (app database, warehouse bucket) is never shown as a customer error.** `[review]` Finalization marks it as a platform failure.
- **Keep the text of a raised error stable.** `[review]` The non-retryable maps match on it, so a reworded message can stop the match.

## Tests

- Source tests follow [`backend/temporal/data_imports/sources/AGENTS.md`](backend/temporal/data_imports/sources/AGENTS.md).
- Tests under `sources/<vendor>/` run in their own CI job with no Postgres, ClickHouse, Redis or Kafka. See [`sources/AGENTS.md`](sources/AGENTS.md). Tests of the in-tree sources under `backend/` run in the product shard, which has these services.
- A test sits in the `tests/` directory next to the module that it tests. `backend/tests/` holds API tests and tests that cover more than one module. `backend/test/` holds helpers that other tests import.
- Run the tests for the files you change: `hogli test products/warehouse_sources/backend/<path>`.
