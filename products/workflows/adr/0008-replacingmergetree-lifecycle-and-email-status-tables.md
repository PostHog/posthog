# Collapse invocation lifecycle, email status, and asset tables on auxiliary ClickHouse with monotonic versions

Status: Accepted | Date: 2026-12-01

## Context

The Invocations UI, transactional email log/status polling, email Assets viewer, and invocation rerun paginator need per-invocation state that updates across distinct processes (events consumer or intake consumer writes `running`/`queued`, Cyclotron worker writes `succeeded`/`failed`/`canceled`, SES webhooks write `delivered`/`bounced`/`complained`). ClickHouse `ReplacingMergeTree` collapses rows asynchronously by maximum `version`, so clock skew, duplicate timestamps, or mismatched keys cause runs to appear stuck in `running` forever or lose their original scheduled time.

## Decision

1. **Auxiliary ClickHouse cluster and Cyclotron WarpStream**: `hog_invocation_results`, `email_status`, `email_status_events`, and `message_assets` live on the auxiliary ClickHouse cluster fed from the Cyclotron WarpStream cluster (`WARPSTREAM_CYCLOTRON_PRODUCER`), decoupled from the main analytics events cluster. Rows partition on `invocation_id` in Kafka so all versions of one invocation land on the same partition and ClickHouse shard.
2. **Per-table UInt64 `version` layouts (serialized as strings to avoid JS's 53-bit integer cap)**:
   - `hog_invocation_results` (`hog-invocation-results.service.ts`): NTP-anchored, in-process monotonic microsecond `version` (`microsecondsSinceEpoch()`). Versions derive from `Date.now()` (NTP-disciplined across pods, unlike `performance.timeOrigin + performance.now()` which freezes its offset at boot and inverts across pods after NTP steps) clamped to strictly exceed the last timestamp issued by the current process.
   - `email_status` (`email-status.service.ts`): packs a monotonic status rank in the high bits above the 48-bit millisecond event timestamp: `(rank << 48n) + BigInt(statusAt.getTime())`. The storage-contract ranks are `scheduled`/`queued`: 0, `canceled` and `RUN_FAILED_RANK`: 1, `failed`: 2, `sent`: 3, `PROVIDER_REJECTED_RANK`: 4, `delivered`: 5, `bounced`: 6, `complained`: 7, `opened`: 8, `clicked`: 9. This guarantees monotonic precedence between ranks regardless of arrival order (while within rank 0, rescheduling an unclaimed `queued` send writes a newer `scheduled` status whose higher timestamp replaces the `queued` row), lets a successful rerun replace `failed`, keeps run-level failures (`RUN_FAILED_RANK`) below step-level failure reasons, and lets `PROVIDER_REJECTED_RANK` replace `sent` while still losing to `delivered` or later statuses. **Never renumber an existing rank**, because rows already written keep their encoded versions. Every lifecycle update also stamps the message's original `created_at` so queries prune to one partition.
3. **Preserving sticky fields across merges and reruns**:
   - `firstScheduledAt` is stamped on the initial `running` row before enqueueing and carried verbatim through fetch retries and reruns so `argMax(first_scheduled_at, version)` retains the true original schedule time.
   - `rerunAttempts` is kept separate from fetch-retry `attempts` and stays sticky across rerun executions so `max_attempts` guards apply uniformly to both hog functions and hog flows.
   - Canceled workflow runs always attach a minimal `hogFlow` stub carrying `id` even if the live flow was deleted (`invocation-utils.ts`), ensuring the terminal row keys under `function_kind = 'hog_flow'` and collapses the `running` row instead of stranding it.
4. **Compressed `invocation_globals` and rerun wrapper rows**:
   - `invocation_globals` is gzip+base64 compressed before Kafka produce (`decodeInvocationGlobals` detects legacy uncompressed JSON via leading `{`), cutting uncompressed WarpStream metering while keeping the outer envelope plain `JSONEachRow`.
   - Rerun jobs run as wrapper jobs (`*_rerun` function kinds) on the Cyclotron `rerun` queue (`cdp-rerun-worker.consumer.ts`) and emit their own lifecycle rows into `hog_invocation_results`, so the existing Invocations tab tracks in-flight reruns with no separate polling table.
   - `message_assets` captures delivered messages once at terminal outcome (skipping test sends and failing open on capture errors so already-delivered mail/push is never retried).
5. **Dual-write version attribution in `app_metrics2`**: Because `app_metrics2` is an `AggregatingMergeTree` whose sort key cannot gain a version column without re-keying existing parts, hog flow metrics carrying a version write twice: once under `hog_flow` and once under `hog_flow_version` keyed by `<flow_id>/<version>` (`hog-function-monitoring.service.ts`, see also `products/workflows/CONTRIBUTING.md`).

## Consequences

- Tests must never rewind `jest.setSystemTime()` below an already-issued version stamp within the same process, because the module-level monotonicity clamp will return `last + 1`.
- Queries over `message_assets` and `email_status` must filter stable fields (team, workflow, recipient) before `argMax` aggregation to hit bloom-filter skip indexes, filter mutable fields (`is_deleted`) post-collapse, use `latest_` alias prefixes to avoid ClickHouse aggregate-name collisions in outer `WHERE`, and use `GROUP BY` so no-match lookups return zero rows instead of one default row.
- ClickHouse `duration_ms` columns are `UInt32`; fractional `performance.now()` deltas must be rounded to integers before JSONEachRow serialization.
