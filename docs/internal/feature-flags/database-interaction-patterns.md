# Database Interaction Patterns

This document explains how the Rust feature flags service interacts with PostgreSQL, including connection pooling, query routing, error handling, and observability.

## Architecture overview

The service uses a four-pool architecture (with an optional fifth pool for behavioral cohorts) to separate concerns and optimize for different access patterns:

```text
┌─────────────────────────────────────────────────────────────────┐
│                        DatabasePools                            │
├─────────────────────────────────────────────────────────────────┤
│  ┌───────────────────────────────────────────────────────────┐  │
│  │                    PostgresRouter                         │  │
│  │  ┌─────────────────┐  ┌─────────────────┐                │  │
│  │  │ persons_reader  │  │ persons_writer  │  ← Persons DB  │  │
│  │  └─────────────────┘  └─────────────────┘    (optional)  │  │
│  │  ┌─────────────────┐  ┌─────────────────┐                │  │
│  │  │ non_persons_    │  │ non_persons_    │  ← Main DB     │  │
│  │  │ reader          │  │ writer          │                │  │
│  │  └─────────────────┘  └─────────────────┘                │  │
│  └───────────────────────────────────────────────────────────┘  │
│  ┌─────────────────────────────────────┐                        │
│  │ behavioral_cohorts (optional)       │  ← Behavioral cohorts  │
│  └─────────────────────────────────────┘    database             │
└─────────────────────────────────────────────────────────────────┘
```

When the persons database is not configured separately, the persons pools alias to the non-persons pools, effectively creating a two-pool architecture.

When `BEHAVIORAL_COHORTS_READ_DATABASE_URL` is configured, a separate reader pool is created for realtime cohort membership lookups. This pool has tight limits (max 5 connections, 1s statement timeout, and a configurable `REALTIME_COHORT_LOOKUP_TIMEOUT_MS` bound covering pool acquire + query, default 1s to match the statement timeout) to avoid impacting flag evaluation latency. When not configured, no pool is created and a NoOp provider resolves every realtime cohort lookup to non-membership, with no impact on existing flag evaluation.

## Connection pooling

### Pool configuration

The service uses SQLx's `PgPool` with configurable parameters per pool:

```rust
pub struct PoolConfig {
    pub min_connections: u32,        // Minimum idle connections to maintain
    pub max_connections: u32,        // Maximum connections in the pool
    pub acquire_timeout: Duration,   // Timeout for acquiring a connection
    pub idle_timeout: Option<Duration>, // Close idle connections after this duration
    pub test_before_acquire: bool,   // Validate connection health before use
    pub statement_timeout_ms: Option<u64>, // PostgreSQL statement_timeout per connection
    pub pool_name: Option<String>,   // Pool identity for connection creation metrics
}
```

### Default values

| Parameter              | Library default | Service default | Purpose                                    |
| ---------------------- | --------------- | --------------- | ------------------------------------------ |
| `min_connections`      | 0               | 0 per pool      | Start with no connections, scale on demand |
| `max_connections`      | 10              | 10              | Maximum connections per pool               |
| `acquire_timeout`      | 10s             | 1s              | Wait time for connection from pool         |
| `idle_timeout`         | 300s (5 min)    | 300s            | Close unused connections                   |
| `test_before_acquire`  | true            | true            | Validate connection before use             |
| `statement_timeout_ms` | None            | per pool        | Cancel queries exceeding this duration     |

### Per-pool statement timeouts

Different pools can have different statement timeouts to match their workload:

| Pool                 | Config key                                | Typical use                        |
| -------------------- | ----------------------------------------- | ---------------------------------- |
| `non_persons_reader` | `NON_PERSONS_READER_STATEMENT_TIMEOUT_MS` | Flag definitions, team data        |
| `persons_reader`     | `PERSONS_READER_STATEMENT_TIMEOUT_MS`     | Person lookups, cohort membership  |
| `persons_writer`     | `WRITER_STATEMENT_TIMEOUT_MS`             | Hash key override writes           |
| `non_persons_writer` | `WRITER_STATEMENT_TIMEOUT_MS`             | Same as persons_writer             |
| `behavioral_cohorts` | hardcoded (1000ms)                        | Realtime cohort membership lookups |

Statement timeouts are set via `SET statement_timeout = {ms}` on each new connection using SQLx's `after_connect` hook.

Behind a PgBouncer pooler in transaction mode, that session `SET` lands on whichever server connection the pooler assigns, and later clients on that connection inherit it.
The pooler sets the timeout itself with `connect_query`.
List those pools in `POOLER_STATEMENT_TIMEOUT_POOLS`, and they send no `SET`.
Their statement timeouts still count in the `REQUEST_TIMEOUT_MS` check, so keep each one equal to the pooler's value. For `behavioral_cohorts` that is the fixed 1000ms.
An aliased pool uses the setting of the pool it aliases. At startup the service logs the pools that send no `SET`, and warns about a listed pool that the service does not create, because it aliases another pool or has no database URL.

The same hook also increments the `db_connection_created_total` counter when `pool_name` is set, providing visibility into connection churn per pool.

### Persons DB deadline

`PERSONS_DB_DEADLINE_MS` (default 2500ms) bounds all persons DB work in one flag evaluation.
The hash key override check, write, and read, the group type mapping lookup, and the person, cohort, and group properties fetch share one deadline, so sequential calls cannot add up past it.
The budget starts when the matcher is built, just before evaluation.
The request timeout (`REQUEST_TIMEOUT_MS`) starts earlier, when the request arrives and before it waits for a concurrency permit.
So the deadline is the earlier of two instants: the budget's end, and `PERSONS_DB_DEADLINE_RESERVE_MS` (default 500ms) before the request timeout ends.
After a long permit wait, the second instant comes first.
A request that starts evaluation before that instant has the full reserve to finish after its persons DB calls stop.
A request that waited past that instant has less than the reserve left, so the request timeout can still return a 503.
Its persons DB calls fail without taking a connection.
Those flags report `timeout:persons_db_deadline` even when the persons DB is healthy.
`persons_db_deadline_bound` on the canonical log line says which limit set the deadline: `request_timeout` for the cap, `budget` otherwise.
`request_timeout` means time spent before evaluation shortened the deadline.
It does not show that the persons DB was healthy, because a stall lengthens permit waits and makes the cap set the deadline more often.
When the cap sets the deadline, raising `PERSONS_DB_DEADLINE_MS` has no effect.
Setting it to `0` removes the cap, and it also removes the bound on a stalled persons DB.
The realtime cohort lookup runs after the persons DB calls, and only `REALTIME_COHORT_LOOKUP_TIMEOUT_MS` (default 1000ms) bounds it.
The default lookup timeout exceeds the default reserve, so a request near the cap that evaluates realtime cohorts can still reach the request timeout.
Startup clamps the reserve to between 100ms and 2000ms.
Startup logs a warning when `REQUEST_TIMEOUT_MS` is not more than the reserve, because every `/flags` persons DB call then fails.
It also logs a warning when `PERSONS_DB_DEADLINE_MS` plus the reserve is at least `REQUEST_TIMEOUT_MS`, because the budget then has no effect on `/flags`.
Postgres `statement_timeout` cannot cancel a query on a database that has stopped answering, so once a query is in flight this client-side timer is the only bound.
When the pool has no free connection, the pool acquire timeout (`ACQUIRE_TIMEOUT_SECS`) can fire first, and the call fails with `timeout:pool_timeout` instead.

When the deadline passes, the call fails with `FlagError::TimeoutError("persons_db_deadline")` and the existing degrade path runs:

- Flags that need persons data return `reason.code = "timeout:persons_db_deadline"`. Experience continuity flags return `hash_key_override_error`.
- The other flags evaluate normally.
- The request returns a 200 with `errorsWhileComputingFlags: true`.

A call that would start after the deadline fails without taking a connection.
The group type mapping cache runs its coalesced fetch in a separate task.
A cache hit still succeeds after the deadline, each request stops waiting at its own deadline, and a request that stops waiting does not cancel the fetch for the others.
The shared fetch has its own 5s cap instead of any request's deadline.
Without the cap, a fetch stuck on an unreachable database keeps running.
Every later request for the team then waits on that fetch instead of starting a new one.
A slow group type lookup uses up the shared deadline, so the properties fetch after it can fail even when person queries are fast.
When the group type lookup stops at the deadline, a flag whose answer depends on a group condition also returns `timeout:persons_db_deadline`, unless another of its conditions settles the answer.
A condition that aggregates by a group depends on the lookup when the request sends a usable group key, which is a non-empty string or a number.
A condition that filters on a group property depends on the lookup when the request sends a usable group key or a group property override.
That includes a flag that skips DB preparation because its only group filter has no resolved group type.
See [Unfetched properties fail closed](flag-evaluation-engine.md#unfetched-properties-fail-closed).
Each stopped call increments `flags_database_error_total` with `timeout_type="persons_db_deadline"` and the call's `operation`.
The canonical log line records the first stopped call in `persons_db_deadline_exceeded`.
The internal batch evaluation endpoint applies the deadline to each person's evaluation.
A person that fails at the deadline is evaluated once more with a fresh deadline, up to `MAX_PERSON_RETRIES_PER_PAGE` retries per page.
The deadline bounds each person, not the page.
`REQUEST_TIMEOUT_MS` does not cover this endpoint, so its deadline is the budget alone, with no reserve.
A persons database that stays unresponsive still ends the page at `BATCH_FLAG_EVAL_TIMEOUT_MS`.
When a person's evaluation still returns an error, Django leaves that person out of the static cohort, keeps the persons that matched, and records the run as failed.
Set `PERSONS_DB_DEADLINE_MS=0` to disable the deadline.

A query that the deadline drops mid-flight keeps its connection until sqlx's on-release ping finishes.
The ping waits for the dropped query.
If the query completes, the connection goes back to the pool.
If `statement_timeout` cancels the query, the ping fails and sqlx closes the connection.
If the database never answers, the connection stays checked out.
Keep the persons statement timeouts below the deadline so that Postgres cancels ordinary slow queries before the deadline drops them.

`rust/feature-flags/tests/stall_recovery.rs` runs persons DB faults under load with the production pool and timeout settings, and checks that the server recovers without a restart. Only the lock-wait fault changes a setting: it raises the persons statement timeout above the persons DB deadline. Each fault runs in the production topology, through a PgBouncer container configured like the production persons poolers, with the faults between PgBouncer and Postgres. Most faults also run straight to Postgres as a baseline. Two faults run only through PgBouncer: silent connections between PgBouncer and Postgres, and a PgBouncer restart. The tests are ignored by default, because they lock `posthog_person`. Run them alone with `cargo nextest run -p feature-flags -E 'binary(stall_recovery)' --run-ignored only --test-threads=1`. The PgBouncer tests need Docker; with a non-default Docker socket, set `DOCKER_HOST`. CI runs them on master and on pull requests that change `rust/feature-flags`.

### Total connection count

```text
With persons DB routing enabled:  4 pools × max_connections
With persons DB routing disabled: 2 pools × max_connections (pools are aliased)
```

For production with `max_connections=10`:

- **Routing enabled**: 40 connections max per service instance
- **Routing disabled**: 20 connections max per service instance

When `BEHAVIORAL_COHORTS_READ_DATABASE_URL` is configured, an additional 5 connections (hardcoded max) are added to the total.

## Query routing

The `PostgresRouter` routes queries to the appropriate pool based on the table being accessed:

```rust
pub struct PostgresRouter {
    pub persons_reader: PostgresReader,
    pub persons_writer: PostgresWriter,
    pub non_persons_reader: PostgresReader,
    pub non_persons_writer: PostgresWriter,
}
```

### Routing rules

| Tables                                                                              | Pool            |
| ----------------------------------------------------------------------------------- | --------------- |
| `posthog_person`, `posthog_persondistinctid`, `posthog_featureflaghashkeyoverride`  | `persons_*`     |
| `posthog_featureflag`, `posthog_team`, `posthog_grouptypemapping`, `posthog_cohort` | `non_persons_*` |
| `customer_analytics_account`, `customer_analytics_custompropertyvalue`              | `non_persons_*` |

**Note:** `cohort_membership` queries bypass `PostgresRouter` entirely. They are served by the `behavioral_cohorts` pool on `DatabasePools`, accessed directly via `DatabasePools.behavioral_cohorts_reader`. See [Architecture overview](#architecture-overview).

### Usage pattern

```rust
// Read person data - always include team_id for partition efficiency
let mut conn = router.get_persons_reader().get_connection().await?;
let person = sqlx::query(
    "SELECT * FROM posthog_person WHERE team_id = $1 AND id = $2"
)
    .bind(team_id)
    .bind(person_id)
    .fetch_optional(&mut *conn)
    .await?;

// Read flag definitions
let mut conn = router.get_non_persons_reader().get_connection().await?;
let flags = sqlx::query("SELECT * FROM posthog_featureflag WHERE team_id = $1")
    .bind(team_id)
    .fetch_all(&mut *conn)
    .await?;
```

**Important**: Always include `team_id` in queries against persons tables. These tables are partitioned by `team_id`, and queries without it will scan all partitions instead of targeting the correct one via the index.

## Parallel query execution

The `fetch_and_locally_cache_all_relevant_properties` function in `flag_matching_utils.rs` uses parallel execution to optimize property fetching when groups are needed.

### Query branches

The function decomposes into two independent query branches:

1. **Person + cohort branch** (`fetch_person_and_cohorts`): Fetches person data followed by static cohort membership. These queries run sequentially because cohort lookup depends on `person_id` from the person query.

2. **Group properties branch** (`fetch_group_properties`): Fetches group properties independently of person data.

### Execution pattern

```text
When groups needed:
┌──────────────────────────────────────────────────────────────┐
│                    tokio::try_join!                          │
│  ┌─────────────────────────┐  ┌─────────────────────────┐   │
│  │  fetch_person_and_      │  │  fetch_group_           │   │
│  │  cohorts                │  │  properties             │   │
│  │  ┌───────────────────┐  │  │  ┌───────────────────┐  │   │
│  │  │ 1. Person query   │  │  │  │ Group query       │  │   │
│  │  │ 2. Cohort query   │  │  │  └───────────────────┘  │   │
│  │  └───────────────────┘  │  │                         │   │
│  └─────────────────────────┘  └─────────────────────────┘   │
└──────────────────────────────────────────────────────────────┘

When no groups needed:
┌─────────────────────────┐
│  fetch_person_and_      │
│  cohorts                │
│  ┌───────────────────┐  │
│  │ 1. Person query   │  │
│  │ 2. Cohort query   │  │
│  └───────────────────┘  │
└─────────────────────────┘
```

### Connection pool implications

Both branches acquire connections from the same `persons_reader` pool:

- `fetch_person_and_cohorts`: Acquires one connection for person + cohort queries
- `fetch_group_properties`: Acquires a separate connection for group query

For requests requiring groups, two connections are held simultaneously from the same pool.

### Task-local safety

`tokio::try_join!` runs both futures cooperatively on the **same task**. This is required for `with_canonical_log` which uses a task-local `RefCell`. The synchronous borrows (no `.await` while borrowed) prevent double-borrow panics.

**Do not refactor to `tokio::spawn`**: Spawned tasks do not inherit the `CANONICAL_LOG` task-local scope (see `handler/canonical_log.rs`). This would cause `with_canonical_log` to silently no-op and drop canonical-log counters.

### Error handling

On error, `tokio::try_join!` short-circuits and cancels the other future. If one branch fails (e.g., connection timeout), the entire operation fails and no partial state is applied.

## Error handling

### Transient error detection

The `common_database` crate provides error classification for retry logic:

```rust
pub fn is_transient_error(error: &SqlxError) -> bool
```

Transient errors (suitable for retry):

| SQLSTATE class | Meaning                                             |
| -------------- | --------------------------------------------------- |
| `08***`        | Connection exception                                |
| `53***`        | Insufficient resources                              |
| `57***`        | Operator intervention (includes query cancellation) |
| `58***`        | System error                                        |
| `40001`        | Serialization failure                               |
| `40003`        | Statement completion unknown                        |
| `40P01`        | Deadlock detected                                   |

The `57***` class includes 57014, which is a statement timeout.
The hash key override retry predicate checks `is_timeout_error` first, so it does not retry a timeout.

Non-transient errors (fail immediately):

| SQLSTATE class | Meaning                          |
| -------------- | -------------------------------- |
| `23***`        | Integrity constraint violation   |
| `42***`        | Syntax error or access violation |
| `22***`        | Data exception                   |

### Timeout detection

```rust
pub fn is_timeout_error(error: &SqlxError) -> bool
pub fn extract_timeout_type(error: &SqlxError) -> Option<&'static str>
```

Timeout types detected:

| Type                          | Source                             |
| ----------------------------- | ---------------------------------- |
| `pool_timeout`                | Pool acquisition timed out         |
| `io_timeout`                  | Network/socket timeout             |
| `protocol_timeout`            | Protocol-level timeout             |
| `query_canceled`              | SQLSTATE 57014 (statement_timeout) |
| `lock_not_available`          | SQLSTATE 55P03 (lock_timeout)      |
| `idle_in_transaction_timeout` | SQLSTATE 25P03                     |

### Foreign key constraint detection

```rust
pub fn is_foreign_key_constraint_error(error: &SqlxError) -> bool
```

Used for retrying hash key override writes when a person is deleted during the operation (race condition).

## Retry strategies

The hash key override calls use the `tokio-retry` crate with exponential backoff.
Each call passes `should_retry_on_error` to `RetryIf`.
It retries a transient error and a foreign key violation, which means a person was deleted during a write.
It does not retry a timeout, because a second attempt could wait the full acquire and statement timeouts again.

### Read operations

`get_feature_flag_hash_key_overrides`:

```rust
let retry_strategy = ExponentialBackoff::from_millis(50)
    .max_delay(Duration::from_millis(300))
    .take(1)  // 1 retry = 2 attempts total
    .map(jitter);
```

- **Initial delay**: 50ms
- **Max delay**: 300ms
- **Max attempts**: 2

### Write operations

`should_write_hash_key_override` and `set_feature_flag_hash_key_overrides`:

```rust
let retry_strategy = ExponentialBackoff::from_millis(100)
    .max_delay(Duration::from_millis(300))
    .take(2)  // 2 retries = 3 attempts total
    .map(jitter);
```

- **Initial delay**: 100ms
- **Max delay**: 300ms
- **Max attempts**: 3

## Observability

### Prometheus metrics

| Metric                                     | Labels                                               | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------------------ | ---------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `flags_db_connection_time`                 | `pool`, `operation`                                  | Connection acquisition latency (sub-ms precision, bucket floor 0.05ms)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `flags_person_query_time`                  | -                                                    | Person lookup query duration                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `flags_definition_query_time`              | -                                                    | Flag definition query duration                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `flags_pool_utilization_ratio`             | `pool`                                               | Pool utilization (0.0-1.0)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `flags_connection_hold_time_ms`            | `pool`, `operation`                                  | How long connections are held                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `flags_hash_key_retries_total`             | `team_id`, `operation`                               | Retries that started. A failed attempt counts only when its retry starts                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `flags_flag_evaluation_error_total`        | `error_type`                                         | Error counter                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `flags_database_error_total`               | `error_type`, `operation`, `retried`, `timeout_type` | Database errors by operation. `timeout_type="persons_db_deadline"` counts persons DB calls stopped by `PERSONS_DB_DEADLINE_MS`, including calls skipped because it had passed                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `db_connection_created_total`              | `pool`                                               | Connection creation events (physical TCP/TLS, not pool reuse)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `flags_request_outcome_total`              | `outcome`, `needs_persons`                           | One count per `/flags` request, including requests the request timeout or a client disconnect drops. `outcome` is `ok`, `degraded` (a 2xx where a flag failed on a database or a timeout), `error` (5xx or a handler panic), `rejected` (4xx) or `abandoned` (the client left first). `needs_persons` is `true` once evaluation reaches a step that needs persons DB data, such as person properties or group type mappings. A request that ends before that, for example while it waits for a concurrency permit, counts as `false`                                                                                               |
| `flags_db_prep_duration_ms`                | `source`, `needs`, `outcome`                         | Wall time of the join that prepares an evaluation's database data (bucket floor 0.25ms), including the group type lookup, the cohort lookups and the account custom property fetch. `needs` is `overrides` (hash key override lookup), `evaluation` (properties fetch) or `both`. A join with neither, or dropped before it ends, records nothing. Batch evaluation records it too. `source` is where persons reads go (`postgres`). `outcome` is `error` when a lookup or fetch in the join failed, except the realtime cohort lookup, which counts as `success`, and the account fetch, which `flags_account_fetch_total` counts |
| `flags_account_query_time_ms`              | `outcome`                                            | One account custom property query on `non_persons_reader` (bucket floor 0.25ms). `outcome` is `found`, `empty` (no account or no values) or `error`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `flags_account_fetch_total`                | `outcome`                                            | Account custom property fetches, one per request that evaluates an account filter with the account's group key. `outcome` is `success`, `error` or `disabled` (`ACCOUNT_PROPERTY_FETCH_ENABLED` is false)                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `flags_db_connection_pool_size`            | `pool`                                               | Total pool size (should equal active + idle)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `flags_db_connection_pool_active_total`    | `pool`                                               | Active (in-use) connections                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `flags_db_connection_pool_idle_total`      | `pool`                                               | Idle (available) connections                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `flags_db_connection_pool_max_total`       | `pool`                                               | Configured maximum connections                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `flags_queue_time_ms`                      | `team_id`                                            | Request queue wait time (bucket ceiling 30000ms)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `flags_pre_handler_time_ms`                | `team_id`                                            | Pre-handler work timing (UA parse, rate limit checks, token extract)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `flags_rate_limit_check_ms`                | `kind`                                               | Rate limit check duration (`kind="ip"` or `kind="token"`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `flags_token_extract_ms`                   | -                                                    | Token extraction timing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `flags_concurrency_limit_wait_ms`          | -                                                    | Concurrency limit permit wait time (pod-level, no `team_id`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `flags_realtime_cohort_query_time`         | `team_id`                                            | Realtime cohort lookup at the evaluation site, including cache hits (sub-ms precision)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `flags_realtime_cohort_query_error_total`  | `team_id`                                            | Realtime cohort lookups that failed and degraded to non-membership                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `flags_realtime_cohort_db_query_time`      | `outcome`                                            | Behavioral cohorts DB query latency (`success`, `error`, `timeout`; sub-ms precision, 20ms SLO bucket)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `flags_db_cohort_membership_reads_total`   | -                                                    | Successful behavioral cohorts DB reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `flags_db_cohort_membership_errors_total`  | -                                                    | Failed or timed-out behavioral cohorts DB reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `flags_cohort_membership_cache_hit_total`  | -                                                    | Membership lookups fully served from the Moka cache                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `flags_cohort_membership_cache_miss_total` | -                                                    | Membership lookups that issued a behavioral cohorts DB query                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `flags_cohort_membership_cache_entries`    | -                                                    | Current entries in the membership cache (one per team + person pair)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |

### Example PromQL queries

```promql
# Connection creation rate per pool
rate(db_connection_created_total{pool="non_persons_reader"}[5m])

# Pool reuse rate (fraction of acquires that reused an existing connection)
1 - (
  rate(db_connection_created_total[5m])
  /
  sum without(operation) (rate(flags_db_connection_time_count[5m]))
)
```

### Pool stats

Each pool exposes stats via `get_pool_stats()`:

```rust
pub struct PoolStats {
    pub size: u32,      // Current number of connections
    pub num_idle: usize, // Connections not currently in use
}
```

Utilization is calculated as: `(size - num_idle) / size`

### Slow query warnings

Queries exceeding 500ms are logged at WARN level with timing information.

## Configuration reference

### Environment variables

| Variable                                    | Default  | Purpose                                                          |
| ------------------------------------------- | -------- | ---------------------------------------------------------------- |
| `READ_DATABASE_URL`                         | required | Main database read replica URL                                   |
| `WRITE_DATABASE_URL`                        | required | Main database primary URL                                        |
| `PERSONS_READ_DATABASE_URL`                 | empty    | Persons database read replica (enables routing)                  |
| `PERSONS_WRITE_DATABASE_URL`                | empty    | Persons database primary (enables routing)                       |
| `MAX_PG_CONNECTIONS`                        | 10       | Max connections per pool                                         |
| `MIN_NON_PERSONS_READER_CONNECTIONS`        | 0        | Min idle connections for non-persons reader                      |
| `MIN_NON_PERSONS_WRITER_CONNECTIONS`        | 0        | Min idle connections for non-persons writer                      |
| `MIN_PERSONS_READER_CONNECTIONS`            | 0        | Min idle connections for persons reader                          |
| `MIN_PERSONS_WRITER_CONNECTIONS`            | 0        | Min idle connections for persons writer                          |
| `ACQUIRE_TIMEOUT_SECS`                      | 1        | Connection acquisition timeout                                   |
| `IDLE_TIMEOUT_SECS`                         | 300      | Idle connection timeout                                          |
| `TEST_BEFORE_ACQUIRE`                       | true     | Validate connections before use                                  |
| `NON_PERSONS_READER_STATEMENT_TIMEOUT_MS`   | 2000     | Statement timeout for non-persons reads                          |
| `PERSONS_READER_STATEMENT_TIMEOUT_MS`       | 1000     | Statement timeout for persons reads                              |
| `WRITER_STATEMENT_TIMEOUT_MS`               | 2000     | Statement timeout for writes                                     |
| `POOLER_STATEMENT_TIMEOUT_POOLS`            | empty    | Comma-separated pool names whose pooler sets statement_timeout   |
| `BEHAVIORAL_COHORTS_READ_DATABASE_URL`      | empty    | Behavioral cohorts database (enables realtime cohort evaluation) |
| `BATCH_FLAG_EVAL_SCAN_STATEMENT_TIMEOUT_MS` | 10000    | Statement timeout for the batch evaluation person scan           |
| `PERSONS_DB_DEADLINE_MS`                    | 2500     | Deadline shared by all persons DB calls in one evaluation        |
| `PERSONS_DB_DEADLINE_RESERVE_MS`            | 500      | Time left for the rest of the request after that deadline        |

### Tuning guidance

**High traffic deployment**:

```bash
MAX_PG_CONNECTIONS=25  # Increase pool size
MIN_NON_PERSONS_READER_CONNECTIONS=5  # Keep connections warm
MIN_PERSONS_READER_CONNECTIONS=5
```

**Bursty traffic**:

```bash
IDLE_TIMEOUT_SECS=600  # Keep connections warm longer
MIN_NON_PERSONS_READER_CONNECTIONS=3  # Pre-warm some connections
```

**Raising timeouts**:

One database call can wait the full acquire timeout and then run until the statement timeout cancels its query.
Keep `ACQUIRE_TIMEOUT_SECS` plus each pool's statement timeout well under `REQUEST_TIMEOUT_MS`.
Otherwise the request can time out while its query still runs, and sqlx closes the connection instead of returning it to the pool.
The service logs a warning at startup for each pool where the sum does not fit.
It skips a pool that aliases another pool, because an aliased pool runs with the other pool's statement timeout.
Hash key override calls do not retry a timeout.
They do retry a transient error.
Each retry waits for a connection and runs the query again, so this sum bounds one acquire and one statement, not the whole call.
A hash key override write chains two acquires and four statements across two pools in one attempt.
The foreign key from `posthog_featureflaghashkeyoverride` to `posthog_person` is deferred, so Postgres checks it at `COMMIT`.
`statement_timeout` does not cover `COMMIT`.
The write runs `SET CONSTRAINTS ALL IMMEDIATE` first, so the foreign key check on the person row runs inside the insert, under the writer statement timeout.
The batch evaluation endpoint shares these pools, so its per-person lookups get the same limits.
When a transient database fault or a timeout fails a person, the endpoint evaluates the person a second time before it counts them in `errors_count`.
A `database_error` gets no second attempt, because it comes from a query that fails the same way every time.
Each page allows at most 20 of these retries, so a sustained stall cannot spend the page timeout on retries.
Django leaves a person in that count out of the static cohort and records the run as failed.
`flags_batch_eval_person_retries_total` counts these retries by `outcome` (`recovered` or `failed`).

## Related files

| File                                                  | Purpose                                               |
| ----------------------------------------------------- | ----------------------------------------------------- |
| `rust/common/database/src/lib.rs`                     | Pool configuration, error classification              |
| `rust/feature-flags/src/database_pools.rs`            | Pool architecture (including behavioral cohorts pool) |
| `rust/feature-flags/src/database/postgres_router.rs`  | Query routing                                         |
| `rust/feature-flags/src/config.rs`                    | Environment configuration                             |
| `rust/feature-flags/src/flags/flag_matching_utils.rs` | Query patterns, retry logic                           |
| `rust/feature-flags/src/metrics/consts.rs`            | Metric constants                                      |
| `rust/feature-flags/src/metrics/buckets.rs`           | Per-metric histogram bucket overrides                 |
