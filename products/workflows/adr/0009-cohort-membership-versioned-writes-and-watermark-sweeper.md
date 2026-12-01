# Delete stale realtime cohort members via two-flag versioned writes and a watermark-gated sweeper

Status: Accepted | Date: 2026-12-01

## Context

Realtime cohorts maintain their Postgres `cohort_membership` rows via a Kafka consumer (`cdp-cohort-membership.consumer.ts`) consuming `cohort_membership_changed` events from the `cohort-stream-processor`. When a cohort definition changes or a full reconcile completes, members that no longer belong to the cohort must be removed without racing against in-flight writes, deleting rows written by pods running older builds during a rolling restart, or causing workflow exit checks to misread lag as a departure.

## Decision

1. **Monotonic version-stamped upserts**: Each reconcile run assigns a version stamp written onto every asserted `cohort_membership` row. Upserts preserve newer versions so out-of-order replays cannot rewind a member's state.
2. **Two ordered rollout flags (`nodejs/src/cdp/config.ts`)**: Version writes and mark-and-sweep deletion sit behind two separate flags. Version writes must turn on first (and off last) across the entire fleet; sweeping must turn on last (and off first). Mixing a sweeping pod with an un-versioned writer leaves re-asserted rows carrying stale stamps that the sweeper would delete.
3. **64-partition bitmap completion markers and high-watermark gate**: The processor emits per-partition completion markers onto a dedicated marker topic. The sweeper tracks partition completion in a 64-bit bitmap and waits for the membership consumer to catch up past the Kafka high-watermark before sweeping stale rows for a cohort version, guaranteeing every re-asserted write from the reconcile has committed before any deletion runs.
4. **Keyset cursor with `-infinity` sentinel and claim-token fencing**: Sweeping pages through `cohort_membership` using a keyset cursor anchored at `-infinity` (so rows with null or minimal keys are never skipped) and fences updates with a claim token so overlapping sweep workers cannot race on the same cohort.
5. **US-only fail-fast startup guard**: Because the `cohort-stream-processor` pipeline and marker topic are deployed only in environments that run realtime cohorts, `start()` probes partitions through the membership consumer (before the marker consumer connects, so `CONSUMER_AUTO_CREATE_TOPICS` cannot mask a missing topic) and fails fast if `COHORT_MEMBERSHIP_SWEEP_ENABLED` is enabled without the marker topic present rather than idling forever. When this guard trips, the recovery is to unset `COHORT_MEMBERSHIP_SWEEP_ENABLED`, never to create an empty marker topic with no processor behind it (an empty topic turns the loud startup error back into runs stuck in `collecting` until abandonment).
6. **Cohort-triggered workflow catch-up check (`hogflow-executor.service.ts`)**: Because the membership writer and the workflow trigger consumer read `cohort_membership_changed` independently, an exit check on a cohort-triggered run waits until the membership row's version reflects the enrolling change (or matches the trigger state when unstamped) before treating a missing row as "left cohort". Cohort membership lookups in `conditional_branch` retry on transient DB failures and abort the run on exhaustion instead of falling through the default `continue` edge (which would misroute members as non-members).

## Consequences

- Batch workflows targeting a realtime cohort park their resolver until the cohort finishes calculating (`hog_flow_batch_job.py`, `batch-resolver-resume.ts`), with a post-park resume check closing the race where the cohort finishes between the readiness check and the park write.
- `seed` and `reconcile` events on `cohort_membership_changed` restate existing membership and are ignored by workflow wait and conversion matchers so they never spuriously wake waits or count conversions (`cdp-hogflow-subscription-matcher.consumer.ts`).
- The public capture topic cannot spoof `$cohort_membership_changed`; only messages originating on the cohort membership topic can satisfy cohort waits or goals.
