# Wake parked workflow waits from live streams and count conversions on standalone watchers

Status: Accepted | Date: 2026-12-01

## Context

`wait_until_condition` steps can park runs for days or weeks waiting for an event, a person property change, an internal event, a realtime cohort change, or an external task completion. Polling every parked job on a timer scales poorly on Postgres and introduces latency, while storing conversion goals only on `cyclotron_jobs` rows loses every conversion that happens after a workflow run finishes (when its Cyclotron job row is deleted) or after the workflow is paused or edited.

## Decision

1. **Deadline-only parking with multi-stream reactive waking (`cdp-hogflow-subscription-matcher.consumer.ts`)**:
   - `wait_until_condition` parks its Cyclotron job directly at its full `max_wait_duration` ceiling without periodic re-check ticks (`conditional_branch.ts`).
   - The subscription matcher consumes six streams: `clickhouse_events_json`, `clickhouse_person` (synthesizing `$person_updated` events for property conditions), `cdp_internal_events` (including Django step-resume signals), `clickhouse_person_distinct_id` (merge repoints and first mappings), `realtime_only_events_json` (`$feature_flag_called` for flag-evaluations-only orgs), and `cohort_membership_changed`.
   - `auto.offset.reset=latest` avoids replaying unconsumable historical backlogs on bootstrap; steady-state recovery relies on committed offsets. Any unhealthy stream marks the consumer unhealthy because polling is gone.
2. **Correlated tuple lookups across all queues**:
   - Parked-job lookups run two index-friendly `UNION` branches correlating `(team_id, distinct_id)` and `(team_id, person_id)` row-wise via `unnest(teams, ids)` (preventing cross-team false positives from independent `ANY`/`ANY` filters and avoiding Postgres sequential scans from `OR`).
   - Lookups deliberately do NOT filter `queue_name`: a workflow that routed onto `email` or another queue parks there, so `function_id` alone scopes to hogflow jobs.
   - State writes run inside `SELECT ... FOR UPDATE ORDER BY id` transactions so concurrent matcher instances serialize without deadlocking or clobbering flags.
   - Before evaluating a wait, the worker refreshes the person uncached (swallowing transient errors rather than falling through to the timeout edge) and rejects wall-clock functions or unbound group roots at save time (`wait_clock_conditions.py`) because no stream can wake them.
3. **Person merge and first-mapping re-keying**:
   - Consuming `clickhouse_person_distinct_id`, `version > 0` repoints rewrite parked waits and conversion watchers onto the merge survivor using a monotonic version watermark (keeping highest version per `distinct_id` within out-of-order batches so delayed moves cannot rewind onto obsolete persons).
   - `version === 0` fills null anchors on waits parked before the person existed, scoped strictly to null-anchored waits to stay off the insert firehose.
   - Re-keying sets `personIdRepointed` and wakes the job (`scheduled = NOW()`) so the worker resolves the survivor by `personId` instead of the stale ~1-minute `distinct_id` cache.
4. **Standalone `conversion_watchers` with delete-as-claim**:
   - Enrolling runs on workflows with a conversion goal insert a `conversion_watchers` row carrying the pinned compiled goal and attribution version (re-pinned when a message step actually sends so conversions attribute to the version whose message the person received).
   - Watchers outlive `cyclotron_jobs` for the conversion window (capped to keep storage bounded). Claiming a conversion runs `DELETE ... RETURNING` on the watcher so concurrent matcher pods count each conversion at most once without row locks.
   - Watchers handle counting for ALL goals (including measurement-only flows); `cyclotron_jobs` wakes occur ONLY on `exit_on_conversion` flows so measurement-only goals never perturb delays.
   - The matcher keeps teams with unexpired watchers admitted even after their workflow is paused or archived (loading from `workflows_hogflowconversiongoal` / watcher scans), and runs pre-filter checks with per-batch time budgets and random-filter bypasses to reduce Postgres read load.

## Consequences

- `delay` and `wait_until_time_window` steps must park WITHOUT advancing `currentAction`, otherwise the job looks like it already entered a following `wait_until_condition` and the matcher wakes it early, collapsing the delay.
- Property goals already satisfied at enrollment are counted inline at enrollment and skip writing a watcher, keeping enrollment-time and stream-time counting disjoint.
- `wait_until_condition` and conversion event entries with neither events nor actions are stripped on save and ignored at runtime because empty filters compile to always-true bytecode and would fire on every event.
