# Duckling Backfill System

This document describes the Dagster jobs and sensors for backfilling ClickHouse data to customer-specific "ducklings" - isolated DuckLake instances with their own RDS catalog and S3 bucket.

## Architecture

```text
DuckgresServer (Django model) + control-plane team rows
    │ DuckgresServer stores the org connection; control-plane rows gate each team's enablement
    ▼
ClickHouse (events/person/groups tables)
    │ export via s3() - bucket policy allows ClickHouse EC2 role
    ▼
Duckling S3 Bucket (parquet files)
    │ register via ducklake_add_data_files
    ▼
Duckling RDS Catalog (PostgreSQL)
```

### IAM Access

- **ClickHouse EC2 role**: Allowed in duckling bucket policy for direct S3 writes
- **Dagster IRSA role**: Can assume duckling cross-account roles for DuckDB registration

### Registration through Trino

Organizations with the `managed-warehouse-trino-import-registration` flag register the events, persons, and groups backfills through the organization's Trino catalog instead of duckgres.
An organization that duckgres does not have also registers through Trino.
hogtower creates new warehouses without a duckgres organization, and duckgres refuses their connection with `this server requires connecting via <org-id>.<managed suffix>`.
The run does not retry a refused connection. It registers through Trino instead.
duckgres sends the same message when the run connects to a host that is not a managed warehouse hostname. That run fails without a retry and does not fall back to Trino.
An export-only v1 or dry run opens no duckgres or Truffle catalog connection, so it follows only the flag.
For an organization that duckgres does not have, such a run needs `register_through_trino: true` to write files that `add_files` can register later.
The ClickHouse export is the same, except that it casts each column to the Parquet type that DuckLake writes for its Trino column, because `add_files` refuses any type conversion.
An export-only run (`skip_ducklake_registration: true`) writes the same types, so `add_files` can register its files later.
The v2 events export (`events_export_source_inserted_at`) requires a verified destination and cannot run with `skip_ducklake_registration`.
An existing events table must have nullable `inserted_at` and `_source_inserted_at_version` columns whose DuckLake `initial_default` is NULL.
The ClickHouse source must prove `inserted_at` provenance for the exported team and dates: every events part that contains rows in that slice must match an active part with the same name and data version, store `inserted_at`, and must not have been produced by a merge or rewritten by a mutation.
Validation left-joins the selected parts to active `system.parts` and `system.parts_columns` metadata and counts a selected part with no matching active metadata as unproven instead of dropping it.
The metadata proof is bounded to the exported date range using `system.parts` min/max times.
The export query joins each row's `_database`, `_table`, `_part`, and `_part_data_version` to the same metadata on the shard that serves the query and fails the query if any part lacks proof or changes, so the export validates the snapshot it reads and each retry rechecks it.
The v2 events export cannot run with `delete_tables`, because dropping the destination before a guarded export can leave it empty when the source changes and block retries.
ClickHouse evaluates the current column DEFAULT for a part that lacks the column and can persist that synthesized value during a merge or mutation, so the export refuses missing-column, merged, and mutated parts that contain slice rows instead of marking synthesized values as version 1.
Unrelated parts outside the slice do not block the export.
ClickHouse metadata does not record whether a merged part synthesized a missing column's default, so rows in merged parts stay blocked until a source-side per-row or part-level provenance marker exists.
Truffle-backed DuckLake cannot prove the active catalog's `initial_default` values: DuckLake has no immutable catalog identity to bind the organization's `DuckgresServer.catalog_*` connection to the active Truffle catalog, and no verified active-catalog read of initial defaults exists.
A matching `data_path` and snapshot counters do not prove identity because two catalogs can share both while holding different initial defaults.
V2 events export on Truffle-backed DuckLake therefore fails closed before creating or replacing an events table until the catalog exposes an authoritative identity or initial defaults.
Duckgres-backed DuckLake validates the attached catalog metadata, and Hoglake has no column defaults.
ClickHouse lists the files it exported, because nothing else on the path can list the duckling bucket.
Each export writes under a new file prefix, so a retry never overwrites a file that DuckLake has already registered.
A Trino backfill connects through the normal Trino hostname.
Set `use_trino_canary: true` in the run config to connect through the canary hostname instead, which needs `MANAGED_WAREHOUSE_TRINO_CANARY_DOMAIN` to be set. Without it, the run fails.
The flag `managed-warehouse-trino-canary` does not apply to backfills.
A run with `register_through_trino: true` registers through Trino even when the organization is not on the flag, and scheduled runs keep following the flag and the duckgres refusal.
Before each statement that removes rows from the base `events`, `persons` or `groups` table, Trino checks that no other team has rows in the range it removes, and the run refuses otherwise.
A team without a control-plane row cannot fall back to a base table that another team of the organization writes, so its backfill fails instead.

One `add_files` call registers the files of an export and removes the rows they replace in a single DuckLake snapshot:

- A daily export replaces the rows of its UTC day, by `timestamp` for events and by `_timestamp` for persons and groups.
- A full persons or groups export replaces the whole table.
- An export with no files deletes the rows it would replace.
- With `cleanup_existing_partition_data: false`, the files are added and no rows are removed.

Tables that duckgres created can hold unsigned columns, which Trino shows as other types, so `add_files` refuses the export's files.
Daily and other Trino runs refuse such a table and fail with a message.
To change an organization over:

1. Run `duckling_trino_conversion_job` for the team, with `dry_run: true` first.
   It widens the columns that DuckLake can widen in place, such as groups `group_type_index`, and reports the tables that still need a rebuild.
   It fails when the events table needs a rebuild, because no snapshot run can rebuild events.
2. A column that DuckLake cannot widen, such as persons `person_version`, needs a full backfill with `rebuild_mismatched_table: true`.
   Run it with the organization on the Trino flag or with `register_through_trino: true`, and without `skip_schema_validation`, because the validation finds the mismatch.
   The run replaces the table after the export and keeps the columns that the export does not write.
   Readers see an empty table until the run registers the files, and a run that fails after the rebuild leaves the table empty until the next full backfill.

The duckgres path accepts the converted layout, so turning the flag off still works.

The call has an import ID, so a retry after a lost response adds nothing.
A statement that fails for a transient reason, such as a DuckLake commit conflict, a lost coordinator, or a cluster fault, runs again up to four times.
Readers never see a day without rows or with two copies of it, so this path needs no delete-then-register replay.
Day and table replacements remove rows without a team filter, so the Trino path refuses to replace rows in the shared `events`, `persons`, and `groups` tables, or to drop them with `delete_tables: true` or rebuild them.
Trino-created tables have no year/month/day partitioning.
Each file holds one day, so file statistics still prune reads.

### Registration in hoglake

A warehouse whose Trino catalog uses the hoglake connector has no duckgres organization and no DuckLake tables.
The backend comes from the hogtower Trino status (`backend`), and it never changes after the warehouse exists.
Dagster reads it at the start of each run and on each sensor tick, even for a tenancy that is not enabled yet.
A failed or refused lookup fails the run, so Dagster retries it. The one exception is an organization whose stored bucket is named `posthog-duckling-*`, a per-org DuckLake bucket, which keeps running as DuckLake. Hoglake warehouses live under a per-warehouse prefix of a shared bucket.

Routing for a hoglake warehouse:

- With the `managed-warehouse-hoglake-backfill-registration` flag, or `register_through_hoglake: true` in the run config, the run registers through hoglake.
- Without either, the run fails with `HoglakeBackfillNotEnabled` before it exports anything, and records the skip reason `hoglake_not_enabled`.
  The run fails instead of finishing, because a finished run would mark its days as backfilled.
- The sensors create no partitions for such a team, so its days appear once the flag turns on.
- The sensors also create no partitions for a team whose backend they cannot tell, and record the skip reason `backend_unknown`. A later tick creates them.
  A tick reuses a reported backend for six hours, because the backend is fixed when the warehouse is created.
  After 20 seconds it stops asking the control plane for backends and the flags service for the hoglake flag, and records `backend_unknown` or `hoglake_flag_deferred`.
  Without an answer, a `posthog-duckling-*` bucket still counts as DuckLake, as it does for a run.
- A DuckLake warehouse keeps the paths above. If the control plane reports a `bucket_prefix` for it, the run refuses with an error, because ClickHouse can neither list nor reach files under a prefix of a shared bucket.
  The sensors still create partitions for such a team, so its runs keep failing with that error.

The tables are `team_<team_id>.events`, `.persons` and `.groups`, partitioned by `day(timestamp)` for events and `day(_timestamp)` for persons and groups.
Dagster creates the tables, but not the `team_<team_id>` namespace, which hogtower creates when it enables the team.
A missing namespace fails the run with a message that names hogtower.
Column validation and `rebuild_mismatched_table` work as for DuckLake, and the rebuild runs `CREATE OR REPLACE TABLE ... WITH (partitioning = ...)`.
Each table holds one team, so there is no shared-table guard.

ClickHouse writes the same Trino-typed Parquet as above, under the data path of the warehouse that the control plane returns:

- Day export: `<data_path>data/team_<id>/_ph_backfill/<table>/day=YYYY-MM-DD/<run>_<token>_<n>.parquet`
- Full persons or groups export: `<data_path>data/team_<id>/_ph_backfill/<table>/full/<run>_<token>_<query>_<day>_<n>.parquet`

Every hoglake file holds one UTC day, because `add_files` refuses a file whose `_timestamp` range spans two days.
A full persons or groups export therefore partitions its queries by UTC day and hash bucket.
It runs one ClickHouse query per range of consecutive days, as long as each query keeps its writers within the row-group buffer budget.
All queries write into the same `full/` directory, and one `add_files` call registers them together, which takes at most 10,000 files.
The files per day follow the busiest UTC day, and shrink as needed to keep the whole export within that limit.
The first query has no lower bound on `_timestamp` and the last none above, and they run oldest first.
An update only moves a row to a later `_timestamp`, so a row updated during the export can be exported twice, as with the daily exports, but never left out.
Daily exports select the UTC day with an explicit `'UTC'` zone.

ClickHouse lists nothing.
One `add_files` call names the directory and the file prefix of the export, and the procedure lists the files itself:

```sql
ALTER TABLE <catalog>.team_2.events EXECUTE add_files(
    location => 's3://<bucket>/warehouses/<org>/data/team_2/_ph_backfill/events/day=2026-11-09/',
    file_prefix => '<run>_<token>_', import_id => '<run>_<token>',
    allow_missing => true, delete_on_failure => true,
    replace_range_column => 'timestamp',
    replace_range_start => '2026-11-09 00:00:00.000000 UTC',
    replace_range_end => '2026-11-10 00:00:00.000000 UTC')
```

A full persons or groups run passes `replace => true` instead of the range, and `cleanup_existing_partition_data: false` passes neither, so the files are only added.
The procedure ends the replaced files and adds the new ones in one commit.
A call with no matching files still ends the day.
When the procedure rejects the files before it commits, it deletes them.
A retry with the same import ID adds nothing.
A statement that fails with `TRANSACTION_CONFLICT` or `HOGLAKE_SNAPSHOT_EXPIRED`, or for the transient reasons above, runs again up to four times.
The DuckLake Trino conversion job refuses a hoglake team.

## Jobs and Sensors

### Events Backfill

| Component                               | Description                                         |
| --------------------------------------- | --------------------------------------------------- |
| `duckling_events_backfill`              | Asset that exports events for a team/date partition |
| `duckling_events_backfill_job`          | Job wrapping the asset                              |
| `duckling_events_daily_backfill_sensor` | Hourly sensor for yesterday's data (top-up)         |
| `duckling_events_full_backfill_sensor`  | Sensor for historical backfill (monthly batches)    |

### Persons Backfill

| Component                                | Description                                          |
| ---------------------------------------- | ---------------------------------------------------- |
| `duckling_persons_backfill`              | Asset that exports persons for a team/date partition |
| `duckling_persons_backfill_job`          | Job wrapping the asset                               |
| `duckling_persons_daily_backfill_sensor` | Hourly sensor for yesterday's data (top-up)          |
| `duckling_persons_full_backfill_sensor`  | Sensor for historical backfill (full export)         |

### Groups backfill

`duckling_groups_backfill_job` supports full-team and daily exports, like persons.
A numeric team partition (for example, `12345`) exports the full current state.
A team/date partition (for example, `12345_2026-01-01`) exports groups whose `_timestamp` falls within that UTC day.
`duckling_groups_full_backfill_sensor` discovers teams with backfills enabled in a ready warehouse and retries failed full runs.
`duckling_groups_daily_backfill_sensor` creates yesterday's team/date partitions for teams with a successful full backfill.
The daily date appears in the partition key, run key, and `groups_backfill/refresh_date` tag.
A successful full run does not replace the daily partition's own success record; previews do not count as completed imports.
Failed daily runs retry with a new run key after the backoff window. An active full run or an active run for that day blocks another daily request.
Each sensor tick checks at most 25 teams, performs at most four bounded run-storage reads per team, schedules at most three runs, and advances a cursor so repeated failures cannot block discovery.
Both sensors check every 10 minutes. The daily sensor can submit at most 18 refreshes per hour; failures and available run capacity can reduce throughput.
Failed snapshots retry with exponential backoff from 10 minutes to a maximum of 320 minutes.
The sensor checks active runs separately from real snapshot history; previews do not hide a successful or active snapshot.
The export reads ClickHouse groups with `FINAL` and follows the persons delete-and-register flow.
Deduplication follows the table engine: the highest `_timestamp` wins, with equal timestamps resolved by insertion order.
The export does not apply an explicit sort.
With the default `cleanup_existing_partition_data: true`, a full run deletes the team's rows before export; a daily run deletes only that team's rows in the UTC `_timestamp` day.
Immediately before registering files, the job repeats the same scoped delete; reconnect retries replay that delete-and-register unit to avoid duplicate rows.
Daily runs preserve other days' rows and can retain older versions of a group, like persons; HogQL groups queries select the latest version.
Daily imports do not remove older versions when a source group disappears. Rerun the full team partition to replace the complete state.
Registration uses autocommit, matching persons; failures can leave an empty or partially registered partition until a retry succeeds.
There is no generation marker or table-comment dependency. Avoid overlapping manual runs for the same team because an older export can replace newer data.
`delete_tables` is refused for the legacy shared `groups` table.
The job supports `dry_run` and `skip_ducklake_registration`.
As with persons, setting `cleanup_existing_partition_data: false` appends files instead of replacing rows and disables replay deduplication.

Groups exports default to a 100 GiB query memory limit, matching full persons exports.
Override it with `clickhouse_settings.max_memory_usage` when launching a run.
For a memory failure, lower `max_s3_file_fanout` and rerun the same team partition with `delete_tables: false`.
A failed export leaves the affected partition empty when cleanup is enabled; only a successful export proceeds to registration.

Both groups sensors default to stopped. Use a manual snapshot to validate rollout before enabling automatic discovery:

1. Deploy the job and confirm both `duckling_groups_full_backfill_sensor` and `duckling_groups_daily_backfill_sensor` are stopped in Dagster. The default does not override a previously stored running state.
2. Add the selected team's ID to the `duckling_groups_backfill` dynamic partition set through **Materialize… → Add a partition**.
3. Launch `duckling_groups_backfill_job` for that partition with `dry_run: false`, `skip_ducklake_registration: false`, and `delete_tables: false`.
4. Verify the latest groups per type/key against ClickHouse and run a managed warehouse HogQL groups query. Use Dagster run status and output metadata to inspect registration.
5. Start `duckling_groups_full_backfill_sensor` to discover all teams with `backfill_enabled: true` in ready warehouses. The successful manual snapshot is skipped.
6. Start `duckling_groups_daily_backfill_sensor` after the initial snapshot succeeds. It imports yesterday's UTC `_timestamp` day under a separate team/date partition.

To retry an older day manually, add its `team_id_YYYY-MM-DD` partition and materialize it with `delete_tables: false`. Like the persons sensor, automatic daily discovery targets yesterday.

Stop both sensors to pause new discovery and daily refreshes. Stop queued or active runs separately if they must not finish.
Groups query mapping is available before the first snapshot completes; queries can fail before table creation or read an empty table during the initial export.

## Partition Strategy

Partitions use a composite key format: `{team_id}_{YYYY-MM-DD}`

Example: `12345_2024-01-15` for team 12345's data on January 15, 2024.

## Sensor Behavior

### Discovery Sensors (Hourly)

- Run every hour
- Create partitions for **yesterday's** data only
- Retry failed partitions automatically
- Skip partitions already in progress

### Full Backfill Sensors (Daily)

- Run once per day (controlled by cursor)
- Query ClickHouse for earliest event/person date per team
- Create up to 100 partitions per evaluation
- Progress through historical data day by day

### Persons retry backoff

The persons daily and full sensors wait before they retry a failed run.
The first retry waits one sensor interval after the failed run ended: one hour for the daily sensor, 10 minutes for the full sensor.
Each further consecutive failure doubles the wait, up to 32 intervals.
The daily sensor only looks at yesterday's partition, so its last tick of the day retries a failed run without waiting for the backoff.

## Managing Backfills

### Triggering a Manual Full Backfill

To run the full backfill immediately (without waiting for tomorrow):

1. Go to Dagster UI → Sensors
2. Find the relevant sensor (e.g., `duckling_events_full_backfill_sensor` or `duckling_persons_full_backfill_sensor`)
3. Click "Reset cursor"
4. The sensor will run on its next tick (within 60 seconds)

### Running a Specific Partition

1. Go to Dagster UI → Jobs → `duckling_events_backfill_job`
2. Click "Launchpad"
3. Select the partition (e.g., `12345_2024-01-15`)
4. Optionally configure:
   - `dry_run: true` - Preview without writing data
   - `skip_ducklake_registration: true` - Export to S3 only
   - `delete_tables: true` - Reset duckling tables first

#### Rewriting one events day with the default Parquet layout

Events exports use a 512 MiB uncompressed row-group byte target by default. To pin that layout when rewriting a day, select exactly one daily `<team_id>_YYYY-MM-DD` partition in `duckling_events_backfill_job`, then use this Launchpad configuration:

```yaml
ops:
  duckling_events_backfill:
    config:
      events_parquet_row_group_size_bytes: 536870912 # 512 MiB
      target_rows_per_file: 5000000
      cleanup_existing_partition_data: true
      skip_ducklake_registration: false
      delete_tables: false
```

The 250,000-row cap also applies. ClickHouse closes a row group when either the row or byte target is reached, so wide rows may reach the byte target first. The exporter limits fan-out automatically so `fan-out × events_parquet_row_group_size_bytes` does not exceed the nominal 32 GiB row-group buffer budget. A 512 MiB target therefore allows at most 64 writers. The day's row count and `max_s3_file_fanout` can reduce it further. Encoding and other query memory are not included in the 32 GiB estimate; ClickHouse's `max_memory_usage` remains the hard query limit.

The rewrite is not atomic. The existing DuckLake day is removed before export and registration finish, so queries may temporarily see no rows for that day. After a transient failure, rerun the same daily partition with the same configuration. After a memory or resource failure, lower `max_s3_file_fanout` and rerun. Keep `cleanup_existing_partition_data: true` so the retry clears partial registration and regenerates the day from current ClickHouse data. Do not manually delete the run's S3 objects.

To rewrite the active DuckLake day with the default layout, rerun the same day without the row-group and fan-out overrides. This regenerates the day from current ClickHouse data; it does not restore a pinned snapshot or remove old unreferenced run objects from S3.

### Resetting a Duckling

To completely reset a duckling's data and re-backfill:

1. Run a partition with `delete_tables: true` - this drops and recreates the tables
2. Reset the full backfill sensor cursor to trigger historical backfill
3. The sensor will recreate all partitions from the earliest date

## Configuration Options

```python
class DucklingBackfillConfig:
    clickhouse_settings: dict | None = None  # Custom ClickHouse settings
    skip_ducklake_registration: bool = False  # Export to S3 only
    skip_schema_validation: bool = False      # Skip pre-flight schema check
    cleanup_existing_partition_data: bool = True  # Delete existing DuckLake data before re-processing
    create_tables_if_missing: bool = True     # Auto-create events/persons tables
    delete_tables: bool = False               # DANGER: Drop and recreate tables
    dry_run: bool = False                     # Preview mode, no writes
    use_trino_canary: bool = False            # Trino path only: connect through the canary hostname
    events_parquet_row_group_size_bytes: int = 536_870_912  # Events only; 512 MiB
    target_rows_per_file: int = 5_000_000      # Target rows per exported file
    max_s3_file_fanout: int = 256              # Maximum before the automatic buffer-budget limit
```

## Adding a New Duckling

1. Provision the org's managed warehouse, typically with the Django admin
   "Provision managed warehouse" action. This creates the org's `DuckgresServer`
   connection record and the first control-plane team row. The relevant local fields are:
   - `organization`: the org that owns the warehouse
   - `bucket` / `bucket_region`: S3 bucket name and AWS region
   - `catalog_host` / `catalog_database` / `catalog_username` / `catalog_password`: the
     DuckLake catalog RDS connection

   Ensure the runtime IAM role can read from and write to the configured S3 bucket.

2. Enable another team's backfill with the "Enable warehouse backfill for a team" admin
   action or the managed warehouse onboarding API. This creates the control-plane team row
   with backfill enabled. The discovery sensor will pick up the team on its next run.
   A new managed SQL-editor source uses short-lived `duckgres_service` credentials and appears as the built-in
   `PostHog (Managed warehouse)` connection. Existing static and `project_reader` sources keep their current
   authentication mode. The chooser prefers dynamic authentication, then a ready reader, and otherwise exposes
   the canonical valid static source as an external connection. Reader provisioning and rotation remain separate
   from this enablement flow.

3. To trigger immediate historical backfill, reset the full backfill sensor cursor

Each Dagster backfill session mints a new short-lived Duckgres service credential.
Concurrent sessions use the same `dagster:events-backfill` audit principal but receive
different credential IDs and secrets. A reconnect refreshes only the credential ID held
by that session.

## Troubleshooting

### Partition stuck in "Running"

Check the Dagster run logs. Common issues:

- ClickHouse timeout: Increase `max_execution_time` in clickhouse_settings
- S3 permission denied: Verify bucket policy allows ClickHouse EC2 role
- RDS connection failed: Check VPC peering and security groups

### Schema mismatch warnings

The job logs warnings if the duckling table schema differs from expected columns. DuckLake's `ducklake_add_data_files` handles schema evolution automatically, so this is usually informational.

### Orphaned files in S3

Failed or re-run partitions may leave orphaned Parquet files in S3. These files are harmless - each run writes its files under a unique `{run_id}_` prefix, registration globs only that run's files, and the `cleanup_existing_partition_data` option clears the partition's DuckLake rows via DELETE before re-registering. A re-run therefore registers exactly its own fan-out (no duplicates, none missed); a prior run's physical files are simply no longer in the catalog. Do NOT delete S3 files that may have been registered with DuckLake, as this causes catalog corruption.

### Table creation race condition

If multiple partitions for the same team run concurrently, they may race to create tables. The code handles this gracefully - one worker creates the table, others detect it exists and continue.

## File Locations

- **Job definition**: `posthog/dags/events_backfill_to_duckling.py`
- **Tests**: `posthog/dags/test_events_backfill_to_duckling.py`
- **Dagster registration**: `posthog/dags/locations/data_stack.py`
- **DuckgresServer model**: `products/managed_warehouse/backend/models.py`
- **Control-plane team state**: `products/managed_warehouse/backend/cp_teams.py` and `products/managed_warehouse/backend/team_state.py`

Backfill sensors only schedule teams with backfills enabled in a managed warehouse that reports `state: ready`.
The sensor skips provisioning, failed, deleting, deleted, and resharding warehouses.
If either control-plane listing is unavailable, the sensor tick schedules no new work and retries on its next tick.

## S3 Path Structure

Each export fans a partition out across many right-sized Parquet files (one per
ClickHouse `PARTITION BY` bucket) instead of one giant per-day object, so reads get
parallelism and per-file scans stay cheap. The fan-out is **computed per export** from
a cheap `count()` estimate — `ceil(row_count / target_rows_per_file)`, clamped to
`[1, max_s3_file_fanout]` — so a tens-of-millions-of-rows team-day spreads across many
~GB-scale files while a tiny team-day stays a single file. Events exports apply one
more limit: `floor(32 GiB / events_parquet_row_group_size_bytes)`, which keeps the
nominal row-group staging buffers within budget. These settings are tunable per run
via `DucklingBackfillConfig`. The `{_partition_id}` is the bucket id (`0 … fanout-1`); registration globs
`{run_id}_*.parquet` to enumerate every file a run produced.

```text
s3://{bucket}/backfill/events/{team_id}/year={year}/month={month}/day={day}/{run_id}_{_partition_id}.parquet
s3://{bucket}/backfill/persons/{team_id}/year={year}/month={month}/{run_id}_{_partition_id}.parquet
```
