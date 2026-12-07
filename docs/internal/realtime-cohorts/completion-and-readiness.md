# Completion and readiness

A backfill run is only useful if something can tell, safely, that it finished and that its result still matches the cohort's definition.
This page covers the completion protocol between the seeder, the processor and Django, the readiness stamps it produces, and what a stamp does and does not unlock.

It uses terms from [backfill overview](backfill-overview.md) and [backfill coordination](backfill-coordination.md): a run pins a cohort's definition into a **participation**, one per cohort, and each kind of run is tied to one **shape hash**, a fingerprint of the cohort's leaves of that kind.

## The question completion answers

"Every chunk was produced" is not enough to call a run done.
The processor may still be holding tiles behind the fence, and reconcile may not have re-told downstream yet.
A run is complete for a cohort only when **every one of the 64 processor partitions** has finished reconciling that cohort for this run.
Each partition proves it by producing a `reconcile_complete` marker.
A partition that cannot certify the run says so with a `reconcile_withheld` marker instead, and the seeder supersedes that cohort's participation.

Completion is split three ways:

- the **seeder** dispatches reconcile, watches markers, and records each cohort's outcome in Postgres,
- the **processor** walks each cohort and produces the markers,
- **Django's finalizer** reads only Postgres, closes the run, and writes the readiness stamp.

```mermaid
sequenceDiagram
    participant S as Seeder
    participant PG as Postgres (run rows)
    participant K as Seed topic
    participant P as Processor (64 partitions)
    participant M as Marker topic
    participant F as Django finalizer
    S->>PG: seeding → reconciling (planning proof, all chunks confirmed)
    S->>M: record the marker topic's start positions
    S->>K: one reconcile request per cohort per partition
    S->>PG: record request offsets and dispatch epoch
    alt the partition can certify the run
        P->>M: reconcile_complete (cohort, run, partition)
    else the catalog or the partition's slice rules it out
        P->>M: reconcile_withheld (cohort, run, partition, reason)
    end
    S->>M: watcher folds markers into per-cohort bitmaps, supersedes withheld cohorts
    opt a cohort is short
        S->>K: read the processor's committed seed offsets
        S->>M: capture the marker topic's ends, read up to them
    end
    S->>PG: participation complete / retryable / superseded
    S->>PG: reconcile_observed_at (last write)
    F->>PG: stamp readiness, run → completed
```

## Gates

Every stage of completion is off by default, except the finalizer's run allowlist, which admits every run.

| Setting                                        | Stage                                                                                                                                                                                                                                                                             |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `COHORT_SEED_CONSUMER_ENABLED`                 | The processor consumes the seed topic. Without it, no request is ever committed, so the liveness proof below never passes and runs stay in `reconciling`                                                                                                                          |
| `COHORT_SEED_RECONCILE_ENABLED`                | The processor walks reconcile requests and produces markers. Without it, requests are skipped and committed, and every cohort ends as a retryable shortfall                                                                                                                       |
| `COHORT_SEED_PERSON_APPLY_ENABLED`             | The processor applies person seeds. Without it, person seeds are skipped and committed while reconcile still produces every marker, so a person run can complete and be stamped ready over state the seeds never wrote. Turn it on everywhere before any person run is dispatched |
| `SEEDER_RECONCILE_AUTO_DISPATCH_ENABLED`       | The seeder dispatches reconcile on its own. It also requires `SEEDER_CONFIRM_REGISTER_BACKFILLED`. Without it, an operator dispatches with the `reconcile_dispatch` tool                                                                                                          |
| `SEEDER_RECONCILE_OBSERVER_ENABLED`            | The seeder watches markers and records outcomes, for runs dispatched either way                                                                                                                                                                                                   |
| `SEEDER_PERSON_RECONCILE_DISPATCH_ENABLED`     | Completion also covers person runs                                                                                                                                                                                                                                                |
| `BEHAVIORAL_BACKFILL_FINALIZER_ENABLED`        | Django finalizes observed runs and writes stamps                                                                                                                                                                                                                                  |
| `BEHAVIORAL_BACKFILL_FINALIZER_RUN_ALLOWLIST`  | Which observed runs the finalizer may close. The default, `all`, admits every run                                                                                                                                                                                                 |
| `BEHAVIORAL_BACKFILL_PERSON_READINESS_ENABLED` | Whether person runs are finalized at all                                                                                                                                                                                                                                          |

Two orderings matter.
The processor switches must be on across the fleet before the seeder dispatches, or no marker arrives.
And a stamp cannot be undone, so set the run allowlist to `none`, or to a list of run ids someone has checked, in every region before turning the finalizer on.
Otherwise the finalizer stamps every observed run at once, including runs nobody reviewed.

## Dispatch

The seeder dispatches reconcile for a run when its planning proof is stamped and every chunk is confirmed.

1. A compare-and-set moves the run from `seeding` to `reconciling`.
   It requires the planning proof and no unconfirmed chunk, and planning locks the run row, so no chunk can appear between the check and the move.
2. The seeder records the current end of each marker-topic partition as the watcher's **start positions**.
   Markers already on the topic before this dispatch are not counted.
3. It produces one reconcile request per participating cohort to each of the 64 seed partitions, and records the highest offset it produced on each partition.
4. In one transaction it stores those offsets, the start positions, and a **dispatch epoch**.
   For every participation that is not superseded, it clears the marker bitmap, the completion time and any error.
   It also clears `reconcile_observed_at`, which is how a dispatch reopens a run that was held on a shortfall.

Every later write for this dispatch is conditioned on the dispatch epoch, so a newer dispatch of the same run makes an older one's writes miss.
Markers themselves carry no epoch.
A marker from an earlier dispatch of the same run that lands after the start positions still counts, which is harmless because it certifies a walk of the same run and pinned hash.

If every participation was superseded while the run was seeding, the seeder marks the run observed without dispatching, and the finalizer moves it to `superseded`.

## Watching markers

A single watcher task in the seeder tails the marker topic.
For each marker it sets the partition's bit in the matching participation's 64-bit bitmap.
Setting a bit twice changes nothing, so duplicate markers are harmless.
When a cohort reaches 64 of 64, the watcher writes its bits to Postgres at once instead of waiting for its timer.
That write records the bits only.
The observation pass, below, decides when the participation is marked complete.

A `reconcile_withheld` marker is a final answer for its cohort, so it needs no settlement proof.
The watcher supersedes the participation, with an error naming the partition and the reason.
The first withheld marker of a cohort decides the error.
A withheld marker from a partition that already certified the cohort is ignored, because a later refusal cannot revoke that certificate.
A participation that already completed or carries a readiness stamp is left alone.
For `partial_coverage`, the error also names the instant the partition's history begins, which is the boundary a [disaster-recovery run](backfill-overview.md) needs.

The supersede rides the same transaction that persists the bits and the watcher's read positions.
A restarted watcher resumes from the persisted positions, so a verdict persisted any later would be skipped.

## Deciding the outcome

When every active participation of the run has all 64 bits, the next observation pass marks them all **complete**, and no further check is needed.

When any participation is short, the pass needs more.
Deciding that a cohort is **short** is harder: the seeder must be sure no more markers are coming.
It proves that in two steps.

1. **Liveness.**
   The processor's seed consumer must have committed past every reconcile request on all 64 partitions.
   The processor produces a partition's marker, and waits for its acknowledgment, before it lets that request's offset be committed.
   A request the processor withholds is committed only after its withheld marker is acknowledged, too.
   Only a request skipped because reconcile is disabled is committed with no marker.
   So after this point every marker of the dispatch is already on the marker topic.
2. **Read to the end.**
   The seeder records the marker topic's current end, and waits until the watcher has read that far.

Only then does it settle the run.
Participations with all 64 bits are marked complete at this point, so in a team run a cohort with every marker waits for the proof its short siblings need.
Each short participation gets one of these outcomes:

| Participation                                                                                  | Outcome written                                                             |
| ---------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| Markers missing, and the cohort's current shape hash for this kind still equals the pinned one | Retryable shortfall: an error is recorded, and the participation stays open |
| Markers missing, and this kind's shape hash moved or cannot be read, or the cohort is deleted  | Superseded                                                                  |

Missing markers with an unchanged hash usually mean the processor skipped the request because reconcile was disabled on it.
A withheld cohort is never short: its participation is superseded before the run settles, so the finalizer finishes the run without it.
An edit that moved only the other kind's hash also leaves this kind's hash unchanged and gives a retryable shortfall.
A composition-only edit that owes this kind a repair run is different: Django supersedes the participation when the edit commits, so the seeder never settles it.
For a behavioral participation, that is any composition-only edit on a cohort with a hashed behavioral leaf.
A retryable shortfall needs an operator to dispatch the run again.
Until then the run keeps the cohort's run slot for that kind, and the automatic driver never retries an observed run.

Two rarer cases hold a run with no outcome at all, so the finalizer never sees it.
If the marker topic's retention passes a run's start positions before the watcher reads them, the watcher drops the run and counts `seeder_reconcile_watch_truncated_total`.
If the marker topic gains partitions after a dispatch, the watcher never reads the new ones.
In both cases a run still short of markers never finishes the read-to-end step, and only a new dispatch with `reconcile_dispatch` recovers it.

The seeder writes `reconcile_observed_at` **last**, after every participation's outcome.
Django never sees an observed run with an undecided participation.

## Finalization in Django

A Celery beat task runs every two minutes, when finalization is enabled.
It picks up runs in `reconciling` with `reconcile_observed_at` set, for each kind that may be finalized, and handles each run in its own transaction:

1. Lock the run row, skipping it if another worker holds it.
2. For each participation:
   - superseded: count it as superseded,
   - already stamped: count it as stamped,
   - complete: try to stamp, below,
   - otherwise: hold the run for a later pass.
3. When every participation is decided, move the run to `completed` if at least one stamped, or to `superseded` if none did.
4. After the transaction commits, invalidate the team's cached cohort data and trigger a rebuild of the flags cache.
   Stamps are written with a queryset update that bypasses model signals, so the finalizer has to do this itself.

### The stamp

Each kind has its own stamp column on the cohort:

| Kind            | Stamp                                |
| --------------- | ------------------------------------ |
| Behavioral      | `last_backfill_events_at`            |
| Person property | `last_backfill_person_properties_at` |

Stamping is a compare-and-set, under a lock on the cohort row:

```sql
UPDATE posthog_cohort
SET <stamp> = now()
WHERE id = <cohort> AND team_id = <team>
  AND <kind shape hash> = <hash pinned on the participation>
  AND realtime_enabled_at <= <the run's created_at>
  AND <stamp> IS NULL
```

together with marking the participation `stamped_at` in the same transaction.

- If the cohort's shape hash for this kind has moved since pinning, the update matches nothing, and the participation is superseded, as is a cohort-scoped run.
- A composition edit moves no kind hash, so before the update the finalizer also compares the pinned filters with the current filters.
  If the edit owes a repair run of this kind, or either definition cannot be parsed, the stamp is refused and the participation superseded.
- A participation that was ever superseded never stamps, even if the definition was later edited back to the pinned one.
- A cohort whose realtime is off never stamps, and the participation is superseded.
  Neither does a run created before realtime was last turned on, whose seeds can predate a time when nothing maintained the membership.
  Turning realtime off clears the stamps under the same row lock but supersedes the cohort's runs only after it commits, and that supersede can fail, so this check is what refuses those runs.
- If the stamp is already set and the hash still matches, the participation is ratified without changing the timestamp.

Stamps are written once.
A stamp is cleared by a save that invalidates its kind, while the cohort is realtime, not static and not deleted, on an allowlisted team.
Turning realtime on or off clears all of the cohort's stamps, because nothing maintains the membership of a cohort that is off.
The cohort API's edit leaves the switch and the stamps out of its save, so an edit that read the row before a stamp, a turn-on or a turn-off cannot write the old values back.

Keying the stamp on the kind's own shape hash, not on the whole definition, means a person-only leaf edit does not invalidate a still-valid behavioral backfill, and the reverse.
A structural edit can still owe both kinds a run.

### Why person readiness has its own gate

Person runs are finalized only when person readiness is enabled.
Until then they wait, observed, in `reconciling`.

The reason is the flags service's stamp policy.
Under the default policy, `any_backfill_stamp`, either stamp routes a cohort with behavioral conditions to the membership table.
A person stamp alone would then route a mixed cohort whose behavioral half was never backfilled: "in cohort" would match nobody, and "not in cohort" would match everybody.
The other policy, `events_or_calculation_stamp`, requires the events stamp, or the legacy calculation stamp on a `realtime` cohort.
Person readiness may be enabled only once every region's flags service runs that policy.

## What readiness unlocks

### In Django

`Cohort.is_flag_compatible` is true when the cohort is realtime, realtime is on for it, and **every** stamp its filters need is set, and they need at least one:

- a behavioral leaf needs the events stamp,
- a person leaf needs the person stamp,
- a mixed cohort needs both.

A `person_metadata` leaf makes a cohort non-realtime in the first place, so such a cohort is never compatible.
A cohort made only of references needs no stamp, so it is never compatible either.
On a team whose access row is at `processing` or `off` and that is not on `REALTIME_COHORT_TEAM_ALLOWLIST`, no stamp counts, even one from before the grant, so its cohorts are never compatible.
A team with no row and not on the env list still counts the stamps it had before the levels existed, and `realtime_cohort_team_access enable` clears them before it grants the team.

When a run sets the last stamp a cohort was missing, and the cohort is flag-compatible after the run commits, the finalizer captures `cohort realtime ready` for the team.
It sends the seconds since the run was created and, for a `cohort_created` run (the build that turning realtime on queues), the seconds since realtime was turned on.
A team enablement, an edit and a repair leave `realtime_enabled_at` where it was, so their runs send no turn-on time.
The event is not a count of every cohort that becomes usable: a cohort stamped while its team is below `serving` reports nothing then, and nothing reports it when the team is promoted.
An edit that clears a stamp makes the cohort report again once it is rebuilt, and an event that fails to send after the commit is lost.

In the same pass, the finalizer sends an in-app notification, of type `cohort_realtime_ready`, to the user who turned realtime on for a cohort.
The turn-on records that user in `realtime_ready_notify_user_id` (see [turning realtime on and off](backfill-coordination.md#turning-realtime-on-and-off)).
For each team with a cohort that became ready in the pass, the finalizer reads the cohorts of the team that still have a recipient and are not static.
It notifies for a cohort only when the flag API's readiness check passes for it: every cohort that has event criteria and is not static, whether the cohort itself or one it includes, is flag-compatible, and the check does not follow a static cohort to the cohorts it includes.
It does not check the realtime cohorts gate described below, which the request that turned the cohort on had passed.
So the notification can come in a later pass than the cohort's own `cohort realtime ready` event, when a cohort it includes becomes ready after it.
When `create_notification` returns the notification, the finalizer queues an email to the same user with `send_cohort_realtime_ready_email` on the email queue.
It sends the task by name, because `posthog/tasks/__init__.py` imports the finalizer, so a static import of `posthog.tasks.email` there is circular.
The email has no notification setting of its own, so it follows the notification: it goes only to organizations the `real-time-notifications` flag is on for, and muting the in-app "Cohorts ready" type stops the email too.
The task returns without sending when the instance can't send email, when the user is inactive or has left the organization, and when they have no access to the project.
After queuing the email, the finalizer clears the recipient with a conditional update, so a turn-off or a new turn-on that committed in between stays as it is.
A notification that `create_notification` drops also clears it, and the finalizer logs `cohort_backfill_finalizer_ready_notice_dropped`.
It drops one when the flag is off for the organization, when the user has muted the type or has no access to the project, and also when the evaluation of the flag fails.
A dropped notification queues no email, so a flags service error means the person gets neither.
A notification, an email queue or a clear of the recipient that raises leaves the recipient in place, and the next pass that makes a cohort of the team ready tries again.
On that pass `create_notification` returns the notification it stored before, so the email is queued again.
The notification's idempotency key and the email's campaign key both hold the cohort and the turn-on time, so one turn-on sends at most one notification and one email.
The task hands the message to the shared send task in `posthog/email.py`, which retries a failed send on the transport's own schedule and skips an address the provider refuses as undeliverable.
An email queued while a worker on the email queue runs a release without the task is discarded by that worker, and the recipient is already clear, so it is not sent.
A recipient stays set, and nothing sends until another cohort of the team becomes ready, in these cases:

- The process stops between the stamp's commit and this step.
- The cohort's stamps land while its team is at `processing`, so they do not count, and the team is promoted to `serving` later.
- The cohort is deleted. A delete leaves the recipient in place, so a restored cohort can still send the notification.
- The cohort is made static. The switch and the recipient stay in place, but a static cohort holds no slot and the flag API's check skips it, so the finalizer skips it until it is dynamic again.

The realtime cohorts gate (`is_realtime_cohort_flag_targeting_enabled`) is open for a team whose access row is `serving`, and for a team on `REALTIME_COHORT_TEAM_ALLOWLIST` when the realtime targeting rollout flag is on for the user.
That list also holds load-test teams, which is why the flag still decides there.
The flag API accepts a cohort with event-based criteria, or one that depends on such a cohort, only when the gate is open and every such cohort is flag-compatible.
Inside the gate, it refuses a realtime cohort that is off or not yet ready with the code `realtime_cohort_not_ready`, and any other such cohort with `behavioral_cohort_found`.
The survey API adds its event-trigger and static-copy advice to the second code only.
The same gate lets the flag editor's cohort picker list these cohorts, and the team's `realtime_cohorts` field tells the frontend about it.
Under each condition set, the flag editor lists the cohorts the set targets that flags can't target yet, and turns realtime on for an `off` one through the cohort API's `realtime` action, the same action the cohort page calls.
The survey wizard's audience rules show the same list and turn-on for the cohorts they target, but the wizard's picker lists cohorts with event-based criteria for every team, inside the gate or not.
For a team inside the gate, that field also carries how many of the project's cohorts hold a slot and the plan's slot limit, and it carries nulls for every other team.

Behind the same gate, for teams at the `serving` level, the cohort API's `realtime` field reports one state per cohort that has event or person criteria: `static`, `person_properties`, `daily`, `off`, `building`, `rebuilding`, `ready`, or `needs_attention`.
`off` is a cohort with event criteria that could be realtime and that nobody turned realtime on for.
An `off` cohort whose criteria look back further than the [plan's history limit](definitions-and-eligibility.md#plan-limits) carries `reason: history_over_limit`, because it can't be turned on.
An `off` or `needs_attention` cohort carries `reason: unsupported_time_range` when the pipeline drops one of its event criteria for its time range, such as an event counted several times since a fixed date.
It carries `reason: negated_criteria` when its root is [negated](definitions-and-eligibility.md#eligibility-which-cohorts-the-processor-composes), so that some people match it only through negated criteria, and the processor finds no dropped leaf or empty group first.
Both reasons are read at request time with the rules a turn-on checks, so an `off` cohort with either reason is one a turn-on refuses.
Either reason wins over `history_over_limit`, because a turn-on checks the pipeline first, and `unsupported_time_range` wins over `negated_criteria`, because the processor excludes a cohort for a dropped leaf before it checks for a negated root.
The converse does not hold: an `off` cohort with no reason can still be refused, because the reason reads only the cohort's own criteria, not the cohorts it includes, and covers none of a turn-on's other refusals.
A `daily` cohort carries the first check of the [realtime decision](definitions-and-eligibility.md#the-realtime-decision) that kept it off realtime, in the order the save applies them.
The reason is read at request time from what the save stored, with no query and no second compile:

- `unsupported_criteria`: a leaf has a `bytecode_error` and no bytecode, or a leaf is `person_metadata`.
- `action_criteria`: such a leaf is behavioral, and its `event_type` is `actions` or its `key` is a number. It wins over another leaf with a `bytecode_error`, but not over a `person_metadata` leaf.
- `includes_non_realtime_cohort`: every other leaf compiled, and a cohort reference has no bytecode, because the cohort it names was not realtime at that save.
- `history_over_limit`: its criteria look back further than `REALTIME_COHORT_MAX_HISTORY_DAYS`.
- `members_over_limit`: its current `count` is above `REALTIME_COHORT_MAX_PERSON_COUNT`.
- `test_account_filter`: its filters set `filterTestAccounts`.

A leaf that carries both bytecode and an error is one the save refuses, but what is stored can't say whether the bytecode or the error is stale.
When no other leaf gives a criteria reason, that cohort gets no reason at all, and no later check is named, because fixing a later check would leave it `daily`.
A leaf with neither that is not a cohort reference was never compiled, so what is stored can't say whether the criteria keep the cohort off realtime.
Unless another leaf is `person_metadata` or carries both, that cohort gets no criteria reason, and the later checks still apply.
The reason is as stale as `cohort_type`: a cohort that includes another one keeps `includes_non_realtime_cohort` after that cohort becomes realtime, until it is saved again.
Every `history_over_limit` carries the plan's limit in `history_limit_days`, because that is the limit a person can raise.
A `needs_attention` cohort carries `reason: too_large_to_build` when the save path refused its behavioral run on the scan limit, see [backfill coordination](backfill-coordination.md#when-things-go-wrong).
Sending `enabled: true` to the `realtime` action for a `needs_attention` cohort with no reason queues a build for each kind that has not stamped and has no active run, after the same eligibility and plan history checks a turn-on runs, and the cohort page offers this as "Try again".
When it can queue nothing, for a team whose saves trigger no backfills or a kind whose run is `blocked`, it refuses with `realtime_refused` and reports no `cohort realtime retried` event.

A cohort that needs two backfill kinds reads `building` or `rebuilding` while every kind that has not stamped is being prepared, and `needs_attention` when nothing is preparing one of those kinds.
A kind that has stamped is finished for this cohort, so neither its runs nor its debounce key are consulted, including a team run of that kind that stays active while it holds for other cohorts.
While `BEHAVIORAL_BACKFILL_PERSON_READINESS_ENABLED` is off, person runs wait in `reconciling` and never stamp, so a cohort that needs both kinds reads `building` or `rebuilding` in the `checking` phase from the moment its events kind stamps until the gate opens.

### In the feature flags service

The Rust flags service reads cohorts from the flags cache, or from Postgres through a short-lived cache when the flags cache has none.
It routes a cohort to the membership table when all of these hold:

- the team is in `REALTIME_COHORT_EVALUATION_TEAM_IDS`, or its team access row is at `serving`,
- the cohort's type is `realtime`, or the legacy `behavioral` type,
- its `condition_type` marks a behavioral or lifecycle condition,
- its stamps satisfy the configured stamp policy.

Otherwise the cohort is evaluated dynamically from person properties, where behavioral leaves can never match.
A routed cohort that a dynamically evaluated cohort includes keeps its table answer.
[Membership output and readers](membership-output-and-readers.md#feature-flags) describes the read path.

The Django rule and the Rust rule are separate predicates.
Django decides whether a flag may be **saved** with the cohort.
Rust decides, on every request, where to **read** membership from.
They diverge in both directions.
The stamp policy can accept fewer stamps than Django requires, so an existing flag can keep reading the table in a state where Django would refuse a new one.
And Django can accept a flag that Rust then evaluates dynamically, for example when the team is not in the flags service's list.

## What a stamp does not mean

- **It does not mean downstream has caught up.**
  The finalizer trusts the seeder's observation of markers.
  Neither checks how far the membership consumer has applied the reconcile rows, or whether the stale-row sweep has run.
- **It does not mean fresh.**
  A stamp says a backfill of the current definition completed once.
  Live changes lost afterwards are repaired only by a later reconcile.
- **It does not mean complete history.**
  A person stamp covers persons updated since the run's horizon.
  A behavioral stamp covers history only up to the seeder's lookback cap.
  Django keeps a cohort that looks back further off realtime when its criteria are saved, unless `REALTIME_COHORT_MAX_HISTORY_DAYS` is set above that cap.
- **It does not cover leaving the realtime set.**
  The finalizer does not check whether the cohort was deleted, made static or stopped being realtime while the run was in flight.

## Worked example

Run R for cohort 42 on team 7 has one participation, pinned with behavioral shape hash `B7`.

1. **10:05:45.**
   All 7 chunks are confirmed.
   The seeder moves R to `reconciling`, records the marker topic's start positions, produces 64 reconcile requests for cohort 42, and records their offsets and dispatch epoch E1.
2. **10:05:50 to 10:15:35.**
   Partitions finish their walks at different times, the last ones only after their held tiles apply.
   The watcher sets bits as markers arrive.
3. **10:15:35.**
   The last marker arrives.
   The bitmap reads 64 of 64, and the watcher writes it.
4. **10:15:45.**
   The seeder's next pass finds every participation complete, marks it complete without any liveness check, and writes `reconcile_observed_at`.
5. **10:16:00.**
   The finalizer locks R, finds the participation complete, locks cohort 42, confirms the current filters owe no repair, and runs the stamp update with `behavioral_filters_shape_hash = 'B7'`.
   One row matches.
   It marks the participation stamped, moves R to `completed`, and after commit triggers the flags cache rebuild for team 7.

**Variant: an edit at 10:10.**
The user changes the cohort's window, which moves the behavioral hash to `B14`.
When the edit commits, its supersede hook marks the participation and R superseded.
The finalizer never sees R.
The stamp's hash check is only the backstop for an edit that commits before that hook runs.
The edit's own run will build readiness for the new definition.

**Variant: one processor had reconcile disabled.**
Every partition that processor owns skips the request, so markers for those partitions never arrive.
The seeder waits for the liveness proof, reads the marker topic to its end, and finds partitions missing.
The hash still matches, so it records a retryable shortfall and marks the run observed.
The finalizer holds R on every pass until an operator dispatches it again.
