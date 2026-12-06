# Order Cyclotron v2 queues by priority class and team interleave, with durable poison-pill recovery and trickle sweeps

Status: Accepted | Date: 2026-12-01

## Context

Workflow runs, batch fan-out resolvers, email sends, and rerun wrappers execute on the Postgres-backed `cyclotron_jobs` queue (`nodejs/src/cdp/services/cyclotron-v2/`). Without isolation and fairness, one tenant's large broadcast would starve transactional emails and small tenants' sends; sparse traffic on rate-limited queues would drain shared SES token buckets; stalled poison-pill jobs would vanish silently when abandoned; and timing edits on workflows with hundreds of thousands of parked runs would trigger thundering-herd mass wakes.

## Decision

1. **Priority classes and per-team fair dequeue**:
   - The `email` queue orders rows by `(priority ASC, dequeue_seq ASC NULLS FIRST)` (`worker.ts`, `manager.ts`). Priority class separates transactional sends (fast lane) from marketing/broadcast bulk sends. Within each class, `dequeue_seq` is precomputed at insert or cross-queue re-route (`cyclotron_email_team_seq`) to interleave teams fairly instead of strict FIFO.
   - When a workflow routes onto the `email` queue (`hog-executor-async.service.ts`), its pre-email `originPriority` is stashed so returning to `hogflow` restores the original priority without leaking email priority classes into `hogflow`.
   - `NULLS FIRST` drains pre-migration legacy rows ahead of fair-ordered ones; cross-queue re-routing onto `email` assigns a fresh `dequeue_seq` while same-queue retries preserve their existing position.
2. **Pre-sized token-bucket dequeue (`CyclotronV2RateLimitedWorker`)**: Before claiming SES tokens from Valkey, the email worker runs a cheap partial-index `countWork` pre-check capped at `batchMaxSize`. Idle polls (`count === 0`) skip Valkey entirely, and sparse polls claim only what is ready so a single ready job never drains the bucket. Startup and runtime Valkey errors fail closed (sleeping instead of sending unthrottled).
3. **Atomic fan-out check-in and cooperative cancellation**:
   - Batch resolvers use `bulkCreateAndCheckIn` (`worker.ts`) to insert child jobs and advance their own cursor in one Postgres transaction, asserting the self `UPDATE ... WHERE lock_id` affects exactly one row (preventing split-brain after a janitor lock takeover) and checking a `FOR UPDATE` cancel tombstone inside the same transaction so a cancel sweep can never miss a concurrently committed page.
   - `cancelJobs` flags in-flight rows in bounded chunks: parked rows wake immediately to terminate through the normal result pipeline (writing terminal `canceled` lifecycle rows and metrics), while held rows terminate on release instead of sleeping their next delay.
4. **Durable poison-pill recovery and consecutive stall budgeting**:
   - Deliberate releases and self-check-ins zero `janitor_touch_count` so long-lived healthy workflows never accumulate strikes.
   - Each janitor stall reset applies jittered exponential backoff (`stallBackoffBaseMs`) to stagger fleet recovery.
   - When a job on an invocation queue exhausts its stall budget, the janitor durably produces a terminal `failed` lifecycle row to ClickHouse (`recordTerminalFailureDurably`) and awaits broker ack BEFORE deleting the job row, leaving it replayable via reruns. If produce fails transiently, the job stays in Postgres; unbuildable/oversized payloads are handled separately; a kill switch (`poisonPillRecoveryEnabled`) allows instant rollback.
5. **Trickle reschedule sweeps**: Editing a delay, time window, or wait ceiling sweeps parked jobs for affected `action_id`s (`rescheduleParkedJobs`) across a computed time window floored past the worst-case flow cache staleness and capped to steady-state throughput. Subsequent slices thread the initial window bounds so tails are not re-compressed, and the sweep stops if the workflow is disabled or deleted mid-sweep.
6. **Bounded retries and small rows**: Queue `state` stays small (no blobs/files; transient `groups`/`person` stripped before persistence) to avoid Postgres TOAST bloat. Heartbeat-bounded retry queries run on a separate retry pool using transaction-local `SET LOCAL statement_timeout` (PgBouncer rejects startup `statement_timeout` and leaks session `SET`).

## Consequences

- `UPDATE ... RETURNING` does not preserve the CTE's `ORDER BY`; fairness is guaranteed across batches rather than strictly within one batch.
- Routing-only reschedules between `hogflow` and `email` carry a suppression flag (`hogflow-executor.service.ts`) so internal queue hops never pollute customer-facing workflow logs with spurious pause/resume lines.
- Queue utilization metrics (`cdp_cyclotron_batch_utilization`) must be emitted on every poll including empty ones so KEDA can scale idle workers down.
