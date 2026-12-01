# Run Hog transformations on the Rust addon with strict Node fallback and migrate Redis to Valkey via dual-store

Status: Accepted | Date: 2026-12-01

## Context

Synchronous Hog transformations execute inline on the ingestion consumer hot path, where running every event on the JavaScript HogVM adds CPU and latency pressure and must stay strictly isolated from CDP delivery dependencies (Redis, fetch, email, push). Separately, CDP state (watcher token buckets, masker counters, duplicate observers) is migrating from legacy Redis to Valkey without losing state or risking blind cutovers.

## Decision

1. **Minimal synchronous transformation core (`hog-executor.service.ts`, `hog-transformer.service.ts`)**:
   - `HogExecutorService` owns synchronous bytecode execution with zero fetch, email, push, team, or Redis dependencies; anything that suspends or performs outbound I/O lives in `HogExecutorAsyncService`.
   - Transformations cannot overwrite protected AI-gateway verification properties stamped by capture, and retired properties are dropped on ingress.
   - Shipped GeoIP transformation versions whose early-return (`$geoip_disable or empty($ip)`) is a no-op are short-circuited via `geoip-noop.ts` keyed by SHA-256 of trimmed source (append-only version table because saved functions keep the source they were saved with).
2. **Rust HogVM primary execution with batch coalescing and strict Node fallback (`rust-vm.ts`, `rust-vm-executor.ts`, `rust-vm-batch-scheduler.ts`)**:
   - Transformations execute primarily on the `@posthog/hogvm-node` N-API addon. Programs are content-hashed by bytecode array and registered once per distinct bytecode (so thousands of teams running identical template bytecode share one registration and one batch).
   - `RustVmBatchScheduler` coalesces same-program invocations arriving within one event-loop tick (flushing early at a per-program cap to bound memory and tail latency) into a single off-thread `executeRegisteredBatch` FFI call; single-invocation `execute` runs synchronously on the JS thread because sub-millisecond runs cost less than a libuv thread-hop.
   - Callers feature-check optional registry bindings so older native binaries degrade cleanly to unregistered calls.
   - Execution falls back to the Node VM ONLY when the addon is unavailable, a boundary/marshalling exception occurs (for example `NaN`/`Infinity` globals or `marshal_error:`), or the Rust side returns one of four explicit unsupported-feature prefixes (`unsupported_ext_fn:`, `Unknown function`, `Unknown Global`, `Not implemented:`, pinned by tests on both sides). Real program execution errors NEVER fall back, preventing double execution. Boundary error messages are redacted before logging because they can quote secret inputs.
3. **Dual-store Redis-to-Valkey migration (`dual-store.ts`, `hog-watcher.service.ts`, `hog-masker.service.ts`)**:
   - Migrating CDP features write to both Redis and Valkey in parallel and read from Redis until explicitly named in `CDP_VALKEY_READ_FEATURES` (which throws at startup on unrecognized feature names so typos cannot silently stall a migration).
   - Non-read-store calls run under strict protocol `commandTimeout` plus a race backstop; their errors are logged and counted without affecting the primary path, and `dualRead` records equivalence metrics (`hog-watcher` compares `state` alone because wall-clock `tokens` refills differ across seconds).
   - `HogWatcherService.getPersistedStates` uses plain `HGET` calls instead of the write-heavy Lua script to cut Redis operations and permit read-replica routing, and pipelines single-key commands to avoid Redis/Valkey cluster `CROSSSLOT` errors.
   - `HogMaskerService.release()` tracks which stores each increment succeeded on and only decrements landed stores so failed increments never drive counters negative.

## Consequences

- Any change to the four Rust HogVM fallback error prefixes or `MARSHAL_ERROR_PREFIX` in `rust/common/hogvm/node/` must update `nodejs/src/cdp/hog-transformations/rust-vm.ts` in lockstep.
- `HogTransformerService` factory construction must remain free of CDP delivery services so ingestion workers never pull in email, push, or webhook infrastructure.
- Features listed in `dual-store.ts` flip from Redis to Valkey in risk order (caches and metrics first, execution-gating stores like watcher and masker last).
