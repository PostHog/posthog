# Cohort definitions and the realtime catalog

This page explains how a cohort definition saved in Django becomes something the Rust services can evaluate.
It covers the cohort filter tree, what the cohort API compiles on save, the two identities every leaf gets, how the Rust services load and classify definitions, and what each kind of edit changes.

Every other page in this directory builds on the vocabulary introduced here.
Read it first.

## A cohort is a boolean tree of leaves

A dynamic cohort stores its criteria in the `filters` JSON column.
The root is always a group, and groups nest.

```json
{
  "properties": {
    "type": "OR",
    "values": [
      {
        "type": "AND",
        "values": [
          { "type": "behavioral", "value": "performed_event_multiple", "key": "$pageview", "...": "..." },
          { "type": "person", "key": "email", "operator": "is_set", "...": "..." }
        ]
      }
    ]
  }
}
```

A group is `{"type": "AND" | "OR", "values": [...]}`.
Everything else is a **leaf**, one criterion of the cohort.
Groups carry no negation.
Negation lives on each leaf as `negation: true`.

The realtime pipeline understands three types of leaf, one of them in two variants.

| Leaf                                                | What it asks                                                                                      | Example                                              |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| `behavioral` with `value: performed_event`          | Did the person perform this event at least once inside the window?                                | Viewed `/pricing` in the last 30 days                |
| `behavioral` with `value: performed_event_multiple` | Did the person perform this event a number of times inside the window, compared with an operator? | Viewed `/pricing` 3 or more times in the last 7 days |
| `person`                                            | Does a person property match?                                                                     | `email` is set                                       |
| `cohort`                                            | Is the person in another cohort?                                                                  | In cohort 17                                         |

Every other behavioral value, such as `performed_event_first_time`, `performed_event_sequence`, `performed_event_regularly`, `stopped_performing_event` and `restarted_performing_event`, is not supported in realtime.
Neither are behavioral leaves that match an action instead of an event name, and `person_metadata` leaves, which read top-level person columns such as "first seen".
The save treats a leaf as an action when its `event_type` is `actions`, whether the action id in its `key` is stored as a number or a string.
One unsupported leaf makes the whole cohort non-realtime.

## What the cohort API compiles on save

The cohort API validates the filter tree and compiles each leaf before the row is written.
The Rust services never call Django.
They read the columns Django writes, so everything they need has to be derived at save time.
A cohort created directly through the ORM, bypassing the API serializer, gets no bytecode and no `cohort_type`.

```mermaid
flowchart LR
    Editor[Cohort editor / API] --> Validate[Validate the filter tree<br/>compile each leaf]
    Validate --> Filters["filters JSON<br/>bytecode + conditionHash per leaf"]
    Validate --> Type["cohort_type = realtime or null"]
    Filters --> Hashes["shape hashes"]
    Hashes --> Stamps["readiness stamps<br/>cleared when a shape moves"]
    Filters --> Rust["Processor and seeder"]
    Type --> Rust
    Hashes --> Rust
    Type --> Flags["Feature flags service"]
    Stamps --> Flags
```

### Bytecode and the condition hash

Each supported leaf gets two fields written into the stored `filters` JSON.

- `bytecode` is a HogVM program that answers the leaf's matcher.
  For a behavioral leaf the matcher is `event = <key> AND <event property filters>`.
  For a person leaf it is the property predicate, including its operator.
  For a cohort reference it is `inCohort` or `notInCohort`.
- `conditionHash` is the first 16 hex characters of a SHA-256 over the bytecode serialized as JSON with sorted keys.

The condition hash names the matcher and nothing else.
The window, the count operator, the count threshold, the cohort id and the team id are all outside it.
A person or behavioral leaf's negation is outside it too, because negation is not compiled into those leaves' bytecode.
Two leaves that match the same events with the same property filters share one condition hash, even when their windows differ and even across cohorts.

The Rust services treat the hash as 16 opaque ASCII bytes.
They never hex-decode it and never recompute it from the bytecode.
A hash that is not exactly 16 bytes makes its leaf unusable.

### The realtime decision

The API serializer sets `cohort_type = 'realtime'` when all of the following hold:

- every leaf compiled to bytecode without an error,
  and a call to a function outside the Hog standard library counts as an error,
  because the realtime evaluator would count that call as `false` without raising one,
- no leaf is `person_metadata`,
- every cohort reference points to a cohort that is itself realtime at the moment of this save,
- the cohort does not use `filterTestAccounts`, because the test-account filters are added at query time and the realtime evaluator cannot see them,
- no behavioral leaf looks back more than `REALTIME_COHORT_MAX_HISTORY_DAYS` (400 by default), because the seeder backfills no further than its own lookback cap,
- on edits, the last known person count is under a size cap.

The cohort API reports which of these kept a `daily` cohort off realtime, as its `realtime.reason` ([what readiness unlocks](completion-and-readiness.md#in-django)).
The decision does not cover the processor's time range rules, so a cohort can be typed realtime and still have a criterion the pipeline drops for its window.
The cohort API reports that case as `realtime.reason: unsupported_time_range` on an `off` or `needs_attention` cohort, and a turn-on of an `off` cohort refuses it.
The decision does not cover a negated root either, which the API reports as `realtime.reason: negated_criteria` in the same states.

A sliding window counts by its length, with a month as 30 days and a year as 365, the same lengths the Rust evaluator uses.
An absolute start date counts from its written date to the team's current day, and a range with only an end date always counts as too long.
The history limit is not rechecked as time passes.
A realtime cohort whose start date later passes the limit stays realtime until a save that changes its criteria.
A backfill for it in the meantime, such as a disaster-recovery run, is truncated at the seeder's cap.
A resave through `resave_cohorts` or team enablement rechecks every cohort, so it does take such a cohort off realtime.
Keep `REALTIME_COHORT_MAX_HISTORY_DAYS` at or below the seeder's `SEEDER_MAX_LOOKBACK_DAYS`.

`REALTIME_COHORT_MAX_HISTORY_DAYS` is the pipeline's own cap, and it is the same for every plan.
The plan's history limit is a separate and lower limit, and it never changes `cohort_type` ([plan limits](#plan-limits)).

The rule reads the criteria, plus the team's current day for the history limit.
No team allowlist or rollout flag is involved, so any project can hold `realtime` cohorts, and the Rust services choose which teams they actually process.
The rule also checks no composition, which matters later on this page.

### Plan limits

Two billing features limit what a project can have on.
`products/cohorts/backend/realtime_limits.py` reads them from the organization's `available_product_features`.

| Feature                    | Limit                                                | Without the feature                        |
| -------------------------- | ---------------------------------------------------- | ------------------------------------------ |
| `realtime_cohorts`         | Cohorts per project with realtime on                 | `REALTIME_COHORT_DEFAULT_MAX_COHORTS`      |
| `realtime_cohorts_history` | Days back the criteria of a realtime cohort can look | `REALTIME_COHORT_DEFAULT_MAX_HISTORY_DAYS` |

A feature with a null limit sets no limit, and so does an unset setting.
The history limit is never above `REALTIME_COHORT_MAX_HISTORY_DAYS`, also when the plan sets none.
A cohort holds a slot while it is `realtime`, on, not static and not deleted.

The limits only gate turning realtime on.
`cohort_enablement.py` refuses a turn-on that needs more slots than are left, or whose criteria look back further than the plan allows.
The cohort API refuses the same for a criteria edit of a cohort that is on, when the request's user sees realtime cohorts.
A cohort that is on keeps its switch while it is daily, static or deleted, so the API judges an edit that brings it back, such as a restore, like a turn-on.
It judges an edit in the transaction that saves it, under the same team lock as a turn-on.
A cohort that is on keeps running when the plan changes or its start date ages past the limit, and a rename that resends the same criteria is not judged again.
Such a save of a realtime cohort is not recompiled either, so the history limit and the size cap that the recompile applies are not checked again.
Its stamps and its realtime type stay as they were, and the lock on cohorts that active flags use lets it through.
A cohort whose own tree the processor excludes is the exception, because that save clears any stamps it still holds.
The refusal is a `400` with code `realtime_limit_reached`, and it is captured as the `cohort realtime limit reached` event.

Before that transaction, and after the check for active workflows, the cohort API refuses an edit that would make a cohort that is on daily, or a criteria edit that keeps it `realtime` with criteria its backfill refuses.
It refuses only when the request's user sees realtime cohorts.
The refusal is a `400` with code `realtime_criteria_unsupported`, and it is captured as the `cohort realtime edit blocked` event.
A cohort that an active workflow relies on gets `cohort_used_by_workflows` instead.
An edit of a cohort that is deleted or already daily, a delete that keeps the criteria, and a switch to static are not refused, so a restore that changes the criteria can still take a cohort out of realtime.
A criteria edit that queues a behavioral backfill that can't read the cohort's flag calls gets the same code for every user, before the check for active workflows, and records no event.

Other writers can take `realtime` away after a save.
The batch recalculation clears it when a cohort's count grows past the size cap, and a resave management command clears it for some nested references.

Legacy ClickHouse recalculation keeps running for every dynamic cohort, realtime or not.
Insights, person counts and person lists still come from that path.
The realtime membership serves two readers: feature flags on teams enabled in the flags service, and workflow conditions that check cohort membership.
[Membership output and readers](membership-output-and-readers.md) covers both.

### Shape hashes

For realtime, non-static, non-deleted cohorts on teams the pipeline processes ([gates](backfill-coordination.md#gates)), every save that includes `filters` also maintains three hash columns on the cohort row.

| Column                          | What it fingerprints                                                                           | Read by                                                                                                                      |
| ------------------------------- | ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `behavioral_filters_shape_hash` | The behavioral leaves, each identified by its condition hash plus every window and count field | The processor, to reject reconcile work for a stale definition. Django's finalizer, as the key of the events readiness stamp |
| `person_filters_shape_hash`     | The person leaves, each identified by its condition hash                                       | The same, for the person readiness stamp                                                                                     |
| `filters_shape_hash`            | The whole definition, including AND/OR structure, leaf negation and cohort references          | Django only                                                                                                                  |

The two kind hashes ignore the order of leaves, where a leaf sits in the tree, and whether it is negated.
Duplicate leaves still count.
The definition hash sees composition.
A fourth fingerprint, the person view of the tree, is computed on the fly and never stored.
[Backfill coordination](backfill-coordination.md) explains how Django uses the definition hash and the person view to decide which backfill an edit owes.
Backfill runs pin a copy of the kind hashes when they are created.
[Reconcile](seed-apply-and-reconcile.md#reconcile) and the finalizer compare that pinned copy with the current one.

When a kind hash moves, the same `UPDATE` that stores the new definition also clears that kind's readiness stamp.
A composition-only edit, which moves no kind hash, clears the stamp of each kind Django decides to re-run.
An edit that leaves a definition whose own tree the processor excludes, such as a dropped leaf, an empty group, or a negated root, clears every readiness stamp and supersedes the cohort's in-flight runs of both kinds, because the processor no longer maintains its membership.
A later save that resends the same criteria, such as a rename, clears the stamps of such a cohort too, if it still holds any.
An exclusion that depends on other cohorts, such as a cohort reference with cascades off, does not clear the stamps.
No run stamps a cohort excluded by its own tree again until an edit makes the tree composable, because the run creators refuse it.
The finalizer also refuses to stamp it, because a run can finish after the edit commits and before the edit supersedes the run.
An edit that makes the tree composable again rebuilds both kinds.
While the cohort stays realtime and the maintenance succeeds, a stamp therefore never outlives the definition it was earned for.
The maintenance is best effort: if hashing raises an error, Django logs it, saves the new definition anyway, and leaves the old stamps in place.
An edit that takes the cohort out of realtime, a soft delete, a switch to static, or the size-cap clear skips this maintenance and leaves the stamps in place.
[Completion and readiness](completion-and-readiness.md) covers the stamps.

## Two identities per leaf: condition hash and leaf state key

The pipeline keeps per-person state for each behavioral and person leaf.
The condition hash cannot be the key for that state, because two leaves with the same matcher but different windows need different state.
"Viewed pricing 3 or more times in 7 days" and "viewed pricing in the last 30 days" match exactly the same events, yet one needs 8 daily counters and the other needs one boolean.

So every behavioral and person leaf has two identities.
A cohort reference has neither: it keeps no state of its own, and Stage 2 reads the referenced cohort's membership instead.

- The **condition hash** identifies the matcher.
  The processor runs each condition hash's program once per event.
- The **leaf state key** (LSK) identifies one leaf's state.
  For a behavioral leaf it is a SHA-256 over the condition hash plus the leaf's `value`, `time_value`, `time_interval`, `explicit_datetime`, `explicit_datetime_to`, `operator` and `operator_value`, truncated to 16 bytes.
  For a person leaf it is the condition hash itself, because a person predicate has no window.

```text
          condition hash H  (event = '$pageview' AND url ILIKE '%/pricing%')
                 |
       evaluated once per event
                 |
      +----------+-----------+
      |                      |
   LSK A                   LSK B
   multiple, gte 3, 7 days  single, 30 days
      |                      |
   cohorts 42, 51          cohort 60
```

Three consequences follow.

- **Evaluate once, fan out.**
  One VM run per condition hash per event, however many windows, operators or cohorts use it.
  The result fans out to every LSK that shares the hash.
- **Cohorts share state.**
  Two cohorts on the same team with an identical leaf get the same LSK and share one row of state per person.
  Teams never share state, because every store key includes the team.
- **Negation and the event name are not in the key.**
  The event name is already inside the condition hash.
  Negation lives only in the tree, so `A` in one cohort and `NOT A` in another share state.

The LSK derivation is frozen.
A golden vector test in Rust pins the bytes, and Django's behavioral shape hash normalizes exactly the same eight fields the same way.
Changing the derivation would re-key every behavioral state row in every store, orphaning all of it.

## How the Rust services load definitions

Every Rust service that needs definitions builds a **catalog**: an immutable, per-team index of parsed cohorts.
The shared `cohort-core` crate owns the parsing, classification and indexing, so the processor and the seeder interpret a definition with the same code.

- The **processor** loads every row with `cohort_type = 'realtime' AND realtime_enabled_at IS NOT NULL AND is_static = false AND deleted = false AND filters IS NOT NULL`, joined to the team's timezone.
  It keeps only the teams in its own copy of `REALTIME_COHORT_TEAM_ALLOWLIST` and the teams that a `cohort_realtime_team_access` row grants, builds the catalog off the async runtime, and swaps it in atomically.
  A refresh whose read of that table fails builds nothing, so the catalog never misses a team that the table granted before the refresh began, as long as the database it reads is current.
  It refreshes every few minutes with jitter, and within about 15 seconds of a grant or a revoke.
  A failed refresh keeps the previous catalog, so a database outage freezes definitions instead of emptying them.
- The **seeder** never loads the live definitions.
  It builds a catalog from the filters Django pinned into each backfill run, so a run's seeds replay exactly the definition it was created for.
  That catalog holds only the run's cohorts, and it always has cascades off.
  A run's reconcile is different, because it runs on the processor against the processor's live catalog.
  See [the seeder](seeder.md).
- The **shuffler** only needs to know which teams have a realtime cohort that is on.
  It reads them through `cohort-core`, whose team query and catalog load share one predicate.
  See [event routing](event-routing.md).

Definitions do not travel through Kafka.
Each service polls Postgres, so an edit reaches the processor within one refresh interval.

### Parsing

The parser turns the JSON tree into groups and leaves exactly as written.
It never merges siblings, flattens groups or simplifies the tree.
When a leaf is dropped, its group stays in place, possibly empty.

### Leaf classification

Each leaf is kept, dropped with a reason, or recorded as a cohort reference.
A kept behavioral leaf also gets a **state variant**, which decides how its state is stored and counted.

| Leaf                       | Window                                                                                      | State variant                                                              |
| -------------------------- | ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `performed_event`          | Any window that resolves, including sub-day ones                                            | `BehavioralSingle`: remembers whether it matched and the most recent match |
| `performed_event`          | No window at all                                                                            | Dropped                                                                    |
| `performed_event_multiple` | A sliding window of 1 to 180 whole days                                                     | `BehavioralDailyBuckets`: one counter per team-timezone day                |
| `performed_event_multiple` | A sliding window of more than 180 days                                                      | `BehavioralCompressedHistory`: a compact per-day history                   |
| `performed_event_multiple` | Anything else: no window, an absolute date range, or an hour or minute window of any length | Dropped                                                                    |
| `person`                   | None                                                                                        | `PersonProperty`: a bit in the person's record                             |

A few window rules are worth knowing.

- A month is 30 days and a year is 365 days.
  The batch ClickHouse query uses calendar months and years instead, so month and year windows differ from it at the edges.
  The gap grows with the window: one month can be a day or two off, and 12 months are 360 days here against 365 or 366 in the batch query.
- `explicit_datetime` and `explicit_datetime_to` take precedence over `time_value` and `time_interval`.
  Absolute dates are calendar days in the team's timezone, not instants.
  A `performed_event` leaf with absolute dates has a fixed window, so its membership never expires.
- A relative upper bound, an unparseable bound, or a mix of relative lower bound and absolute upper bound drops the leaf.
- Operators other than `gte`, `lte`, `gt` and `lt` behave as equality.
  A count of zero is never a match, even for `lt 1`.

A leaf is also dropped when its behavioral value is unsupported, when its `key` is a numeric action id, when its condition hash or bytecode is missing or malformed, or when its type is unknown.
The processor does not read `event_type`, so it keeps a leaf whose action id is stored as a string and matches it as an event with that name.
The save refuses such a leaf, so a cohort whose criteria are saved with one is not realtime and the processor does not load it.
A cohort already typed realtime keeps that leaf, and that wrong match, until a save changes its criteria or `resave_cohorts` recompiles it.
Every drop is counted by reason.

## Eligibility: which cohorts the processor composes

After classification, each cohort gets an **eligibility class**.
The class decides whether the processor emits membership for the cohort and how it computes it.
Stage 1 and Stage 2 below are the two halves of live evaluation: Stage 1 keeps each leaf's state, and Stage 2 combines leaves into a cohort.
[Live evaluation](live-evaluation.md) explains both.

| Class                 | Meaning                                                                                                                                                                                                                                       |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SingleLeaf`          | Exactly one leaf. The leaf's own state is the membership, so no composition is needed                                                                                                                                                         |
| `Stage2Composable`    | Two or more leaves under a root that is not negated. Membership is the tree folded over the leaf answers                                                                                                                                      |
| `Stage2ComposableRef` | The cohort references other cohorts, and cascades are enabled. Every positively referenced cohort must be in the team's catalog and eligible itself, as a single-leaf, composable or referencing cohort, and there must be no reference cycle |
| `Excluded(reason)`    | Nothing is emitted for this cohort                                                                                                                                                                                                            |

The exclusion checks run in a fixed order, and the first match wins.

1. **Dropped leaf.** Any dropped leaf excludes the whole cohort, even when other leaves are fine.
   A cohort evaluated without one of its leaves would produce wrong members.
   A missing cohort is the safe failure.
2. **Empty group.** Any group with no children.
3. **Negated root.** An `AND` group is negated when all its children are negated.
   An `OR` group is negated when any child is.
   So `AND[A, NOT B]` is composable, while `OR[A, NOT B]` and a lone `NOT A` are excluded.
   A negated root would match every person with no state at all, and the processor has no way to enumerate those persons.
4. **Cohort reference.** Excluded unless cascades are enabled, which they are not by default.
   [Merges and cascades](merges-and-cascades.md#cascades-cohorts-that-reference-cohorts) explains cascades, cycle detection and why a negated reference to an untracked cohort does not block.

Excluded cohorts still cost work.
Their valid leaves stay in the index, so the processor keeps maintaining that leaf state even though it emits nothing for the cohort.

The processor and the seeder reach the same class for every cohort without references.
For a cohort with references, the processor may compose it through cascades while the seeder, which never enables cascades, excludes it.

### Where Django and Rust disagree

Django's realtime rule is looser than Rust's eligibility.
Django marks these shapes `realtime`, and Rust excludes them:

- a negated root, such as a cohort whose only criterion is "did not perform event X",
- an empty group,
- any behavioral leaf whose window Rust cannot represent, such as a `performed_event` with no window or a `performed_event_multiple` over less than a day,
- a cohort reference when cascades are disabled.

Such a cohort gets `cohort_type = 'realtime'`, is loaded into the catalog, and produces no membership.
A turn-on refuses the first three shapes.
The cohort API reports a negated root as [`realtime.reason`](#the-realtime-decision) `negated_criteria` and a window Rust cannot represent as `unsupported_time_range`.
It reports no reason for an empty group.
Keep this in mind when a realtime cohort appears to match nobody.
The `cohort_eligibility_total{class}` metric counts every loaded cohort by class, and an excluded class names its reason, for example `excluded_top_level_negation`.
Both the processor and the seeder emit it, so filter by job.

## The reverse index

The frozen catalog for a team is a set of lookup maps built once per refresh.
The processor's hot path never walks all cohorts.
It goes from an event to the few map entries that matter.

| Map                                 | From → to                                                        | Used for                                                                                             |
| ----------------------------------- | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| Behavioral candidates by event name | event name → the condition hashes whose leaf `key` is that event | The event-name gate. An event whose name no behavioral condition mentions runs no behavioral program |
| Condition → program                 | condition hash → decoded HogVM program                           | The program to run, decoded once per catalog build                                                   |
| Condition → leaf state keys         | condition hash → every LSK that shares it                        | Fan-out after a match, and when applying a backfill tile                                             |
| Leaf state metadata                 | LSK → variant, window, count operator                            | The parameters of the Stage 1 update                                                                 |
| Single-leaf cohorts                 | LSK → cohorts whose only leaf this is                            | A leaf flip is the cohort flip                                                                       |
| Composable cohorts                  | LSK → cohorts that contain this leaf                             | Which cohorts Stage 2 recomposes when the leaf flips                                                 |
| Referencing cohorts                 | cohort → cohorts that reference it                               | Cascades                                                                                             |
| Person conditions, ordered          | sorted list of person condition hashes                           | The person evaluation order                                                                          |
| Catalog fingerprint                 | digest of the evaluator version and person condition hashes      | Skipping person re-evaluation while nothing changed                                                  |
| Eligibility and trees               | cohort → class, cohort → parsed tree                             | Stage 2 composition                                                                                  |
| Shape hashes                        | cohort → behavioral and person shape hash                        | Rejecting reconcile work for a stale definition                                                      |
| Timezone                            | the team's IANA timezone                                         | Every calendar-day computation                                                                       |

The catalog build is deterministic.
Conditions are sorted, teams freeze in id order, and a shared static-analysis budget is spent in that order, so every replica derives the same catalog from the same rows.

## The HogVM evaluation contract

Leaves are evaluated with the Rust HogVM, configured the same way in every process that links `cohort-core`.

- The stored bytecode has no trailing `RETURN`, so the loader appends one before decoding.
  Each program is decoded once per catalog build.
- The cohort evaluator enables type-coercing comparisons, as the Python and TypeScript HogVMs do, and orders dates by their instant, as ClickHouse does.
  A string compares as a number only when the other side is a number, and `1 == 1.0` is true.
- A boolean and a string compare as text in `==`, `!=`, `in`, `not in`, `has`, `indexOf` and `in()`: the boolean becomes `"true"` or `"false"`, and the comparison is case-sensitive.
  The batch calculation reads an untyped or String-typed property as its JSON text, so `$feature/<flag> = 'variant'` skips events where the flag was off on both paths.
  It reads a Boolean-typed property through a case-sensitive `transform` of that text, so a stored string `"True"` does not equal the constant `true` on either path.
  A bare read and an ordering of a boolean keep boolean semantics.
- A top-level person property stored as `""` or `"null"` reads as null, as the batch calculation reads one through a non-nullable `pmat_` column or a Numeric, DateTime or Boolean property definition.
  So `is_set` is false, `is_not_set` is true, and `exact ""` matches no person.
  A text operator such as `icontains` or `regex` reads that null as the text `null`, as it reads a missing key.
  On a null, the batch calculation matches no text operator and matches every negated one, so the two paths disagree on a pattern that matches `null`, such as `regex '.+'`.
  For a person property with neither, which includes a String-typed one without a non-nullable `pmat_` column, the batch calculation reads the JSON blob or a nullable `pmat_` column, which keep both texts, and the two paths disagree.
  Event properties keep both texts, because cloud reads an event property without a `mat_` column through its property group, which keeps them too.
- A program that fails at runtime, calls an unknown function, or returns a non-boolean counts as `false`.
  Failures are counted by reason.
  The save path refuses a leaf that calls a function outside the Hog standard library, so an unknown function reaches the evaluator only in bytecode stored before that check.
  A function name typed in another case, such as `NOT (x)` or `COALESCE(a, b)`, compiles to its lowercase library function when HogQL reads both spellings as the same function.
- An event with malformed `properties` JSON skips only the behavioral side.
  Malformed `person_properties` skips the whole event when the person side has to evaluate.
  An event with an unparseable timestamp is skipped.

The processor builds two kinds of globals for the VM.
Behavioral globals mirror what the Node CDP filters see: the event name, uuid, distinct id, timestamp, properties, and the person with its properties.
Person globals hold only the person id, the person properties and the project id.

### Static analysis of conditions

At catalog build, `cohort-core` analyzes each behavioral program without running it.
The analysis computes the set of globals and property paths the program can read.
Two consumers use it.

- The processor builds only the globals an event's candidate conditions can read, and parses a JSON payload only when some behavioral condition of the team can read it.
  On a team whose behavioral conditions read only `event` and `properties.$current_url`, the behavioral side never parses person properties.
- The seeder asks ClickHouse only for the columns and property keys its conditions read.

The analysis fails wide.
Any construct it does not model, and any program that exceeds its budget, falls back to "reads everything".
A read set that is too small would silently change answers, while one that is too wide only costs time.
Each consumer has its own test in `rust/cohort-core/tests/`.
A property-based test in `analysis_equivalence.rs` covers the seeder: evaluating on an event pruned to the read set, the way the projected scan returns it, must match evaluating on the full event.
A fixture test in `analysis_parity_corpus.rs` covers the processor: each fixture must decide the same way from globals that hold only its planned roots.

## What an edit changes

Because state is keyed per LSK and the kind hashes follow the LSK fields, the effect of an edit follows directly from which identity it moves.

| Edit                                                      | Condition hash | LSK  | Kind hash        | Definition hash                                                 | Effect on live state                                                                                                        |
| --------------------------------------------------------- | -------------- | ---- | ---------------- | --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Change a behavioral leaf's event or event property filter | New            | New  | Behavioral moves | Moves                                                           | The new leaf starts empty, unless another cohort on the team already uses it                                                |
| Change a behavioral leaf's window, operator or threshold  | Same           | New  | Behavioral moves | Moves                                                           | Same as above                                                                                                               |
| Change a person leaf's property, operator or value        | New            | New  | Person moves     | Moves                                                           | The new leaf starts empty                                                                                                   |
| Toggle a person or behavioral leaf's negation             | Same           | Same | Same             | Moves                                                           | State is reused. Composition changes, and eligibility can too: negating the only leaf excludes the cohort                   |
| Switch AND and OR, or regroup                             | Same           | Same | Same             | Moves, unless the group has one child or only the order changed | State is reused. Composition changes, and eligibility can too                                                               |
| Add or remove a cohort reference                          | n/a            | n/a  | Same             | Moves                                                           | With cascades off, adding a reference excludes the cohort. Referencing a non-realtime cohort makes this cohort non-realtime |
| Rename the cohort                                         | Same           | Same | Same             | Same                                                            | Nothing                                                                                                                     |

A new LSK has no history.
Live events fill it from the moment the processor sees the new definition, and a backfill run fills the past.
Rows of an LSK that no cohort uses any more stay on disk, and nothing reclaims them.

A composition-only edit keeps every leaf's state.
But the live path recomposes a person only when one of their leaves flips, so a person whose leaf answers do not change keeps the old composition.
That is why Django owes a repair run even for composition-only edits.
[Backfill overview](backfill-overview.md) explains how that repairs them.

## Worked example

Team 7 is in `REALTIME_COHORT_TEAM_ALLOWLIST`.
It saves cohort 42, "Pricing regulars":
viewed a page whose URL contains `/pricing` 3 or more times in the last 7 days, and has an email.

### What Django stores

The stored filters after validation, trimmed:

```json
{
  "properties": {
    "type": "OR",
    "values": [
      {
        "type": "AND",
        "values": [
          {
            "type": "behavioral",
            "value": "performed_event_multiple",
            "key": "$pageview",
            "event_filters": [{ "type": "event", "key": "$current_url", "operator": "icontains", "value": "/pricing" }],
            "time_value": 7,
            "time_interval": "day",
            "operator": "gte",
            "operator_value": 3,
            "negation": false,
            "bytecode": ["_H", 1, 32, "$pageview", 32, "event", 1, 1, 11, "..."],
            "conditionHash": "b938e32d52f73122"
          },
          {
            "type": "person",
            "key": "email",
            "operator": "is_set",
            "negation": false,
            "bytecode": ["_H", 1, 31, 32, "email", 32, "properties", 32, "person", 1, 3, 12],
            "conditionHash": "b165e0485bac04e7"
          }
        ]
      }
    ]
  }
}
```

- The behavioral bytecode encodes `event = '$pageview' AND toString(properties.$current_url) ILIKE '%/pricing%'`.
  The 7-day window and `gte 3` are not in it.
- The person bytecode encodes `person.properties.email != null`.
- `cohort_type` is `realtime`.
  Both kind hashes are set, because team 7 is allowlisted, and both readiness stamps are empty until a backfill completes.

### What the catalog builds

```text
cohort 42, team 7
  OR
  └── AND
      ├── behavioral  H_b = "b938e32d52f73122"  variant BehavioralDailyBuckets
      │               window 7 days, gte 3       LSK_b = sha256(H_b ‖ fields)[..16]
      └── person      H_p = "b165e0485bac04e7"  variant PersonProperty
                                                 LSK_p = H_p
eligibility: Stage2Composable  (two leaves, root not negated)
```

The index entries for team 7:

```text
behavioral candidates by event name  "$pageview" → [H_b]
condition → leaf state keys          H_b → [LSK_b]      H_p → [LSK_p]
leaf state metadata                  LSK_b → daily buckets, 7 days, gte 3
                                     LSK_p → person property
composable cohorts                   LSK_b → [42]       LSK_p → [42]
person conditions, ordered           [H_p]
```

A `$pageview` event from any person on team 7 runs one behavioral program, `H_b`.
A `$autocapture` event runs no behavioral program and parses no event properties.
Because team 7 has a person condition, any event that carries person properties still has them fingerprinted.
They are parsed and `H_p` runs when the person has no record yet or the properties changed since the last evaluation.

### Two edits

- The user changes "3 or more" to "5 or more".
  `H_b` stays the same, because the bytecode did not change.
  `LSK_b` changes, because `operator_value` is part of it.
  The new leaf starts empty, the behavioral shape hash moves, the events readiness stamp is cleared, and a behavioral backfill is owed.
- The user changes the inner `AND` to `OR`.
  No condition hash, LSK or kind hash moves, so every leaf keeps its state.
  The definition hash moves.
  Django clears both readiness stamps and owes repair runs, so that every person's membership is recomposed under `OR`.

## Invariants on this page

Invariants 1 to 5 and 26 in [invariants](invariants.md#definitions-and-the-catalog) state the rules this page depends on.
