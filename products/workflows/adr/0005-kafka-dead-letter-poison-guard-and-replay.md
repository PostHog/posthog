# Park unattributed CDP Kafka failures with source-scoped replay headers, batch circuit breakers, and crash guards

Status: Accepted | Date: 2026-12-01

## Context

CDP Kafka consumers (`cdp-events`, `cdp-intake`, `cdp-internal-events`, `cdp-legacy-events`) process multi-tenant high-volume event streams. Letting one malformed message or one broken destination stall a partition drops delivery for every tenant on that partition, while silently swallowing failures or replaying whole events after a partial failure either loses data or double-delivers to healthy destinations.

## Decision

1. **Header-first parsing and team-id verification (`message-parsing.ts`)**: Consumers read `team_id` and `event` headers before parsing JSON bodies so teams with no active functions or workflows skip body parsing completely. Once parsed, the body's `team_id` is verified against the header's `team_id` so one team's event can never evaluate against another team's destinations. Pure parse errors skip (or park) the malformed message, while retriable dependency lookup errors fail the batch so offsets do not advance.
2. **Scoped dead-letter parking (`cdp-dead-letter.service.ts`, `replay-policy.ts`)**:
   - Events that match functions or workflows but fail during filter/input building or processing are parked onto a dedicated Cyclotron WarpStream dead-letter topic, awaited before offsets commit.
   - Headers carry `dlq_step`, failing source IDs (`dlq_hog_function_ids` / `dlq_hog_flow_ids`, parsed by `replayTargetIds`), and failing pipeline kinds (`dlq_kinds`: `hog_function` / `hog_flow`, parsed by `replayTargetKinds`) as two separate replay restrictions. Non-empty source ID lists restrict replay strictly to those failed sources so already-delivered destinations do not double-fire for a single parked record; an empty ID list returns `null` (all sources within the allowed kinds). Non-empty `dlq_kinds` restricts replay strictly to those pipeline kinds; `null` (empty `dlq_kinds`) rebuilds both pipelines only when nothing was built on the first pass. When one pipeline queues its invocations and the other throws a `process` error, the record names the failing pipeline kind in `dlq_kinds` with empty source IDs so replay rebuilds all sources in that kind alone without re-delivering the pipeline that succeeded. Note: when `cdp-dlq-replay.consumer.ts` coalesces multiple parked records for the same event, it unions target IDs and kinds independently (`null` widens to unrestricted), so coalescing an unrestricted destination `process` failure with a named workflow filter failure admits all matching workflows for that event.
   - Diagnostic headers (team, reason, truncated error message) are for operators only; the replay worker never branches on them.
3. **Batch circuit breaker**: When the share of unexpected failures in a batch exceeds the configured threshold (kept low, with a minimum batch size so 1-of-1 does not trip), `produceForBatch` refuses to park and fails the batch instead. Stalling the partition on a broken deploy is strictly safer than silently draining the entire event stream into a side topic while lag and health look green. Consumers whose primary failure mode is decode errors (like `cdp-intake`) opt into `parseFailuresStallBatch`.
4. **Bytecode contract stamps and error ownership (`filter-runtime.ts`, `hog-error-classification.ts`)**: A generated runtime contract hash is stamped onto compiled bytecode at save time. At runtime, errors classify into `data`, `legacy`, `drift`, `bug`, `limit`, `config`, and `platform`. Only platform/drift/bug failures (ours to fix) are replay-worthy; owner `data`/`config`/`limit` errors are not held for replay because retrying reproduces the same failure.
5. **Poison-batch crash guard and zero-replica replay worker**:
   - A Valkey Lua single-key crash counter tracks repeated batch crashes per consumer group and partition; past the cap, the batch diverts to dead-letter quarantine for single-message isolation.
   - The replay worker (`cdp-dlq-replay-worker`) deploys at zero replicas, is scaled up manually by operators to drain parked records, and directly rebuilds invocations rather than re-producing to `clickhouse_events_json`.

## Consequences

- Known accepted gap: a destination with multiple mappings is named as a whole function in DLQ headers because mappings have no stable ID, so replaying that function can re-run a mapping that already delivered.
- Dead-letter topics are feature-gated off until provisioned on the cluster, because producing to a missing topic fails every batch; startup probes verify topic presence where configured.
- `cdp-events.consumer.ts` must never swallow dependency lookup errors unless the dead-letter service explicitly confirms the message was retained.
