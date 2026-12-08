# Flag evaluation engine

The Rust feature flags service evaluates flags using a deterministic, hash-based algorithm. This document covers the full evaluation pipeline: dependency resolution, condition matching, rollout hashing, variant selection, feature enrollment, holdout groups, and experience continuity.

## Architecture overview

Stored configuration dispatch reads `filters.version`; the row's `FeatureFlag.version` remains a concurrency counter.
An absent discriminator or numeric 1 (including 1.0) selects v1.
Numeric 2 (including 2.0) selects the closed v2 parser; other discriminator values are unsupported.
The service evaluates v1 and a successfully parsed v2 configuration; every other non-v1 document is rejected per flag.
The classification converts the discriminator to correctly rounded binary64, matching Python's `detect_config_format` (`products/feature_flags/backend/facade/config.py`) and its cache producer's normalization.

Cache and PostgreSQL ingress classify the original document before decoding v1 fields.
Non-v1 objects retain their original JSON in `FlagFilters.non_v1`, alongside the v2 parse result when applicable.
PostgreSQL decodes filters as raw JSON through the same reader used by service-cache records.
V2 validation checks the retained tokens for duplicate object keys, nonzero numeric underflow, and excess percentage precision before admitting the typed configuration.
These checks share one token pass with the compact document-size limit; original tokens survive cache round trips.
Validation cannot recover precision or duplicate keys already lost by an upstream producer, so writers must enforce these constraints before ordinary JSON decoding.
The prepared cache retains this data through an `Arc`; requests reuse the parse result, and its byte estimate includes raw JSON, typed rules, property values, seeds, and compiled regexes.
Manually constructed opaque filters still use the passthrough-map serialization fallback.

The parser accepts person-assigned boolean configurations with ordered targeted-release and percentage-rollout rules.
It validates required fields, closed semantic objects, unique UUID rule IDs, boolean values, canonical person-property operators, rollout policies, assignment literals, and seeds.
Missing defaults and miss policies are errors; explicit null defaults and empty rule/targeting arrays are valid.
Experiment and holdout semantics, group assignment, non-boolean outputs, and cohort/group/flag predicates remain unsupported.
One unsupported predicate or rule rejects the whole flag's configuration.
Parser diagnostics and debug output omit raw configuration values.

The reader enforces 100 rules, 100 predicates per rule, 1–400 character percentage-rule seeds, and finite percentages in [0, 100] with at most two decimal places.
Its compact UTF-8 document ceiling reads `MAX_FEATURE_FLAG_FILTER_SIZE_BYTES` once per process, with the same 512 KiB default as the writer; the reader counts stored token bytes, excluding whitespace outside strings.
Writers must also enforce their deployment-specific document limit and explicit metadata limit; the parser adds no separate metadata-size policy.
Set `MAX_FEATURE_FLAG_FILTER_SIZE_BYTES` to the same value on the reader and writer deployments before admitting stored v2 data.
Presentation metadata stays in the original JSON and does not enter typed targeting.

The service-cache envelope remains separate from the canonical definitions-entry envelope, where team identity can be omitted.
Parser tests adapt canonical definition filters to service records without adding a definitions-v2 route or allowing the legacy definitions endpoint to publish v2.
Parser fixtures from harness release 1.6.0 are pinned under contract version 2.1.0, separately from the unchanged v1 corpus pin.
The Rust suite checks parser field sets, limits, and literals against the released schema and registry.
Definitions-feed artifacts belong to the future definitions route and are not part of this parser pin.

The evaluator classifies eligible non-v1 flags once per request, next to `filtered_out_flag_ids`, rather than failing per flag inside `get_match`: an eligible non-v1 flag whose document the v2 parser did not accept gets a `flag_data_parsing_error` response entry, is skipped by regex, cohort, dependency, and property preparation, and is pre-seeded false like any other skipped flag, so a dependent's `flag_evaluates_to: false` condition still resolves.
Detailed responses mark them failed.
The legacy `/flags` map and `/decide?v=3` retain false entries with `errorsWhileComputingFlags=true`; older `/decide` formats omit them.
Healthy siblings still evaluate, and request eligibility remains unchanged.
Malformed v1 documents retain the existing ingress error behavior.
Each recognized v2 ingress increments `flags_v2_config_parse_total` with a fixed `outcome` label: `success`, `malformed`, `unsupported`, or `limit_exceeded`.
These outcomes cover cache and PostgreSQL reads and contain no configuration values.

The internal batch evaluation endpoint rejects a non-v1 target with HTTP 400 and `unsupported_config_format` before it pages the team, so cohort generation treats the failure as permanent.
The Rust and Python cache builders omit an unsupported non-v1 flag and its dependents instead of failing the team's rebuild, as the [service cache section](./hypercache-system.md#service-cache-rust) describes; the PostgreSQL fallback applies the same omission, so a Redis miss does not change which flags a team serves.
`/remote_config` stays outside this boundary: it reads `filters.payloads["true"]` raw, as Django's shadow-compared view does.
This boundary does not make legacy definitions producers or older cache writers safe for persisted v2 rows.
Those paths need independent exclusion and deployment-floor protection before such rows can exist.
To roll back parsing, remove its reader consumer first while retaining opaque non-v1 reads and evaluator/producer rejection.
Never restore a reader that interprets v2 data as v1.

The `evaluate_v2::Evaluator` consumes the reader's successful typed person-boolean config by reference.
The reader compiles each regex predicate once at parse time and stores it on the cached config, counted as a fixed `ESTIMATED_COMPILED_REGEX_BYTES` (2048) per compiled regex, as v1 does; an invalid pattern is stored rather than rejected, so its error surfaces only when evaluation reaches it.
Its caller supplies the resolved person distinct ID, complete or partial properties (or unavailable context), timezone, exact-matching setting, and a fixed evaluation time.
`get_match` runs it for an active flag whose parse succeeded, with the request distinct ID as the subject (hash key overrides, device identifiers and experience continuity do not apply), the team timezone and exact-matching setting, and the matcher's request time.
Person properties come from the same override-and-database acquisition v1 conditions use: a v2 predicate key absent from the request overrides triggers database preparation, and the merged map is `Complete` once the database was consulted or the request restricted evaluation to its overrides (`only_use_override_person_properties`, which the historical `test_evaluation` endpoint sets with the reconstructed property set, so a missing key means not set, as for v1), and `Partial` when the overrides covered every predicate key without a database read.
A partial map is passed as `Complete` when every predicate key is in it or listed as known absent, so a listed key evaluates as not set instead of reporting missing context.
A request always carries its distinct ID as an override, so a predicate never sees `Unavailable` context; that variant is passed only for a rule set without predicates, where it is never read.
The typed outcome is projected onto the existing match shape and reaches every response format unchanged: a targeting match sets `enabled` to the rule value with `condition_match` and the rule index, a terminal rollout miss and no rule match set `enabled` to the flag default (`false` for a null default) with `out_of_rollout_bound` or `no_condition_match`, never a variant or a payload.
An evaluation error (missing context, an invalid property value, an invalid regex, a hash failure) returns that flag with `failed: true`, `enabled: false` and the `flag_evaluation_error` reason, and sets `errorsWhileComputingFlags`, so a configured `false` stays distinct from an error and from omission.
Detailed condition analysis describes v1 release conditions, so a v2 flag reports an empty `conditions` list when a request asks for it; the field stays present because Django's `test_evaluation` reads its absence as a rejected internal request.
The core truncates only the hashing subject to 200 Unicode scalar values without normalization; device and experience-continuity overrides are not part of this input.
The service adapter must retain eligibility and load/merge property context before invoking it.

Rules and their ANDed predicates run in stored order.
The first conclusive predicate miss skips that rule; a reached error fails the evaluation, and negation applies only after a conclusive result.
The property adapter reuses existing operator semantics and an explicit clock for relative dates.
Invalid compiled regexes are errors in this evaluator, so negation cannot turn invalid syntax into success; v1 keeps its existing invalid-pattern behavior.
Targeted matches and percentage inclusions return the rule's boolean, including false, with its UUID, kind, and original index.
With `on_rollout_miss: return_default`, a rollout miss returns the configured boolean/null default and reports the missed rule.
With `on_rollout_miss: continue`, evaluation moves to the next rule and the missed rule is not reported in the result.
Exhaustion returns the default with no matched rule.
Null means no configured value for the caller.
Errors and flags left out of the `/flags` response remain separate from a successful false or null.

Percentage rules use the stored seed and the shared SHA1/60-bit binary64 primitive with an empty salt.
The comparison is inclusive, including hash zero at 0%.
An empty subject always misses; a nonempty subject at 100% bypasses hashing.
Repeated seeds reuse their hash within one evaluation.
The evaluator has no database access, writes, events, identity allocation, or gate decisions.
`get_match` is its response consumer; the cache builders and the PostgreSQL fallback carry supported v2 rows beside v1.
Evaluator fixtures from harness release 1.8.0 are pinned under contract version 2.2.0.
`SOURCE.json` lists the vendored subset; its README, manifest, and checksum index keep the upstream bytes, and the integrity test checks each vendored file against that index.
To roll back evaluation, remove the `get_match` dispatch first; supported v2 rows then follow the per-request rejection path, and the format-aware readers required by stored data stay.

The production `v1_bucketing` functions accept prescribed hashes for contract tests.
Rollout returns included at 100% before identifier resolution or hashing; other percentages use `hash <= percentage / 100.0`.
Variant selection adds each `weight / 100.0` from left to right and uses `hash < cumulative`.
V1 returns no variant beyond the final boundary, including at hash 1.

```text
┌─────────────────────────────────────────────────────────────────┐
│                     evaluate_all_feature_flags                  │
├─────────────────────────────────────────────────────────────────┤
│  1. Build dependency graph (DAG) from all flags                 │
│  2. Filter graph to requested flag_keys (+ transitive deps)    │
│  3. Process experience continuity (hash key overrides)          │
│  4. Fetch person/group properties and cohort memberships        │
│  5. Evaluate flags in topological order (parallel per stage)    │
└─────────────────────────────────────────────────────────────────┘
         │              │                │
         ▼              ▼                ▼
   ┌──────────┐  ┌───────────┐   ┌────────────┐
   │ SHA1     │  │ Property  │   │ Dependency │
   │ hashing  │  │ matching  │   │ graph      │
   │ (rollout │  │ (23       │   │ (pre-built │
   │  + vars) │  │ operators)│   │  or DAG)   │
   └──────────┘  └───────────┘   └────────────┘
```

## Core data model

### FeatureFlag

```rust
pub struct FeatureFlag {
    pub id: FeatureFlagId,                          // i32
    pub team_id: i32,
    pub name: Option<String>,
    pub key: String,
    pub filters: FlagFilters,
    pub deleted: bool,
    pub active: bool,
    pub ensure_experience_continuity: Option<bool>,
    pub version: Option<i32>,
    pub evaluation_runtime: Option<String>,         // "server", "client", or "all"
    pub evaluation_tags: Option<Vec<String>>,
    pub bucketing_identifier: Option<String>,        // "distinct_id" or "device_id"
}
```

### EvaluationMetadata

Pre-computed dependency metadata, built by Django at cache-write time and shipped as a top-level field alongside the flags array in the HyperCache.

```rust
pub struct EvaluationMetadata {
    pub dependency_stages: Vec<Vec<i32>>,           // flag IDs grouped by stage (stage 0 first)
    pub flags_with_missing_deps: Vec<i32>,          // flag IDs with broken dependencies
    pub transitive_deps: HashMap<i32, HashSet<i32>>, // flag ID → transitive dep IDs
}
```

On the wire (JSON), `transitive_deps` keys are stringified integers (`{"1": [2, 3]}`).
Custom serde converts between this and the in-memory `HashMap<i32, HashSet<i32>>`.

### FlagFilters

```rust
pub struct FlagFilters {
    pub groups: Vec<FlagPropertyGroup>,                  // condition sets (OR'd together)
    pub multivariate: Option<MultivariateFlagOptions>,   // variant definitions
    pub aggregation_group_type_index: Option<i32>,       // None=person, 0=project, 1=org, etc.
    pub payloads: Option<serde_json::Value>,             // variant key -> payload map
    pub feature_enrollment: Option<bool>,                // early access feature gate
    pub holdout_groups: Option<Vec<FlagPropertyGroup>>,  // holdout/control conditions
}
```

### FlagPropertyGroup (a single condition set)

```rust
pub struct FlagPropertyGroup {
    pub properties: Option<Vec<PropertyFilter>>,    // filters (AND'd together)
    pub rollout_percentage: Option<f64>,             // 0.0-100.0, defaults to 100.0
    pub variant: Option<String>,                    // variant override for this condition
}
```

### PropertyFilter

```rust
pub struct PropertyFilter {
    pub key: String,
    pub value: Option<serde_json::Value>,
    pub operator: Option<OperatorType>,
    pub prop_type: PropertyType,                    // Person, PersonMetadata, Group, Cohort, Flag, or AccountCustomProperty
    pub negation: Option<bool>,
    pub group_type_index: Option<i32>,
    #[serde(skip)]
    pub compiled_regex: Option<CompiledRegex>,       // Pre-compiled regex (see below)
}
```

### CompiledRegex

Pre-compiled regex state for `Regex`/`NotRegex` operators, populated by `prepare_regex()` at flag-load time. Skipped during serde (de)serialization.

```rust
pub enum CompiledRegex {
    Compiled(fancy_regex::Regex),  // Valid pattern, compiled with backtrack_limit(10_000)
    InvalidPattern,                 // Pattern failed to compile — always returns Ok(false)
}
```

`fancy_regex::Regex` uses `Arc<Prog>` internally, so `Clone` is cheap and the enum is `Send + Sync` for concurrent evaluation across tokio tasks.

### Regex pre-compilation

Regex patterns are compiled once per request rather than on every `match_property()` call.

**Entry point:** `FeatureFlagList::prepare_regexes_in_place()` is called in `PreparedFlags::seal()` (in `flags/feature_flag_list.rs`) when the flag list is constructed, before any evaluation begins.

- `PropertyFilter::prepare_regex()` — compiles the filter's value as a regex with `backtrack_limit(10_000)` for `Regex`/`NotRegex` operators. No-op for other operators or when `compiled_regex` is already `Some` (idempotent). Stores `CompiledRegex::Compiled` on success or `CompiledRegex::InvalidPattern` on failure. If `value` is `None`, leaves `compiled_regex` as `None` (fallback path).
- `FeatureFlagList::prepare_regexes_in_place()` — walks all flags → `filters.groups` → property filters, calling `prepare_regex()` on each.

The fallback on-the-fly compilation path (`compiled_regex: None`) is retained for cohort property filters (constructed dynamically in `cohort_operations.rs`, not from the flag cache) and for test code that constructs `PropertyFilter` directly.

## Per-flag evaluation flow

The `get_match` function in `rust/feature-flags/src/flags/flag_matching.rs` evaluates a single flag:

```text
┌────────────────────────────┐
│  Flag active?              │──── No ──▶ false (FlagDisabled)
└────────────────────────────┘
               │ Yes
               ▼
┌────────────────────────────┐
│  Resolve hashed_identifier │
│  (group key, device_id,   │
│   hash override, or       │
│   distinct_id)             │
└────────────────────────────┘
               │
               ▼
┌────────────────────────────┐
│  Group flag with empty     │──── Yes ──▶ false (NoGroupType)
│  group key?                │
└────────────────────────────┘
               │ No
               ▼
┌────────────────────────────┐
│  Evaluate feature_enrollment│──── Has property ──▶ return result (SuperConditionValue)
│  (early access gate)       │
└────────────────────────────┘
               │ No property / not applicable
               ▼
┌────────────────────────────┐
│  Evaluate holdout_groups   │──── In holdout ──▶ true + holdout variant
│  (holdout check)           │                    (HoldoutConditionValue)
└────────────────────────────┘
               │ Not in holdout
               ▼
┌────────────────────────────┐
│  Iterate condition groups  │
│  (OR logic - first match   │
│   wins)                    │
│                            │
│  For each group:           │
│    1. Check flag-value     │
│       filters              │
│    2. Check property       │
│       filters (AND logic)  │
│    3. Check cohort filters │
│    4. Rollout hash check   │
└────────────────────────────┘
               │
       ┌───────┴────────┐
       ▼                 ▼
   Matched            No match
   ┌──────────┐       ┌──────────┐
   │ Resolve  │       │ Return   │
   │ variant  │       │ false    │
   │ + payload│       │ (highest │
   └──────────┘       │  reason) │
                      └──────────┘
```

## Hash-based rollout

Flag rollout uses SHA1 hashing to deterministically assign users to buckets.

### Hash calculation

```rust
// rust/feature-flags/src/flags/flag_matching_utils.rs
pub fn calculate_hash(prefix: &str, hashed_identifier: &str, salt: &str) -> f64 {
    let hash_key = format!("{prefix}{hashed_identifier}{salt}");
    let hash_value = Sha1::digest(hash_key.as_bytes());
    let hash_val: u64 = u64::from_be_bytes(hash_value[..8].try_into().unwrap()) >> 4;
    hash_val as f64 / LONG_SCALE as f64  // LONG_SCALE = 0xfffffffffffffff
}
```

The hash produces a deterministic float in `[0, 1)` from `SHA1("{flag_key}.{identifier}{salt}")`.

### Rollout check

```text
hash = SHA1("{flag_key}.{identifier}") → float [0, 1)

if hash <= rollout_percentage / 100.0 → user is IN the rollout
if hash >  rollout_percentage / 100.0 → user is OUT (OutOfRolloutBound)
```

A 100% rollout skips the rollout hash entirely. Variant selection still hashes, with its own
salt, unless the condition pins a variant by name.

### Identifier resolution priority

The identifier used for hashing depends on the flag configuration:

| Flag type   | Bucketing     | Identifier (in priority order)                                     |
| ----------- | ------------- | ------------------------------------------------------------------ |
| Group flag  | N/A           | Group key from `groups` map                                        |
| Person flag | `device_id`   | `$device_id` from request (see below when it is absent)            |
| Person flag | `distinct_id` | DB hash_key_override > request `$anon_distinct_id` > `distinct_id` |

A person condition on a `device_id`-bucketed flag needs the `$device_id` only when the hash
decides its outcome. If the request carries no `$device_id`, a partial rollout, or an unpinned
variant set that splits the hash range, is withheld and reports `OutOfRolloutBound`. It is not
bucketed on `distinct_id`. A condition at 100% rollout is evaluated as usual when the condition
pins a variant by name, or when every hash gets the same variant: the flag has no variants, the
first variant with a non-zero share has 100%, or every share is 0%. The identifier then changes
nothing about the result.

## Condition matching

Each flag has one or more condition groups (OR'd). Within each group, property filters are AND'd.

### Condition evaluation order

1. **Flag-value filters** (`prop_type: Flag`): Check dependent flag results first. If any fail, the condition fails immediately.
2. **Non-cohort property filters** (`prop_type: Person`, `Group` or `AccountCustomProperty`): Checked next (cheaper than cohort lookups).
3. **Cohort filters** (`prop_type: Cohort`): Checked last (may require DB lookups for static cohorts or recursive property evaluation for dynamic cohorts).
4. **Rollout hash check**: Only performed if all filters pass.

### Property operators

Defined in `rust/feature-flags/src/properties/property_matching.rs`. The service supports 23 operators:

| Category     | Operators                                                                       | Behavior                                                                                                                                                                                                                                                                                             |
| ------------ | ------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Existence    | `is_set`, `is_not_set`                                                          | Key presence check in property map. With the team's `null_counts_as_not_set` setting on (off by default), a JSON `null` value also counts as not set. See [Property matching rollout](rust-service-overview.md#property-matching-rollout).                                                           |
| Equality     | `exact`, `is_not`                                                               | Case-insensitive comparison. Arrays checked with contains. Boolean normalization for `"true"`/`"false"` strings.                                                                                                                                                                                     |
| String       | `icontains`, `not_icontains`                                                    | ASCII-case-insensitive substring match                                                                                                                                                                                                                                                               |
| Regex        | `regex`, `not_regex`                                                            | `fancy_regex` with 10,000 step backtrack limit (ReDoS protection). Patterns are pre-compiled once per request via `prepare_regexes()`. Three-state dispatch in `match_property()`: pre-compiled fast path → `InvalidPattern` short-circuit to `Ok(false)` → fallback on-the-fly compilation.         |
| Numeric      | `gt`, `gte`, `lt`, `lte`                                                        | Parse both sides as `f64`                                                                                                                                                                                                                                                                            |
| Range        | `between`, `not_between`                                                        | Inclusive on both ends, parsed as `f64`. A value that is missing, JSON null, or not a number is out of range (`between` false, `not_between` true), mirroring HogQL where it reads as NULL. NaN is a non-match for both. Malformed bounds are a `ValidationError` even when the property is missing. |
| Semver       | `semver_gt`, `semver_gte`, `semver_lt`, `semver_lte`, `semver_eq`, `semver_neq` | Direct `Version` comparison                                                                                                                                                                                                                                                                          |
| Semver range | `semver_tilde`, `semver_caret`, `semver_wildcard`                               | `VersionReq` parsing (`~1.2.3`, `^1.2.3`, `1.2.x`)                                                                                                                                                                                                                                                   |
| Date         | `is_date_exact`, `is_date_after`, `is_date_before`                              | Supports relative dates, ISO 8601, Unix timestamps                                                                                                                                                                                                                                                   |
| Cohort       | `in`, `not_in`                                                                  | Handled by cohort matching, not property matching                                                                                                                                                                                                                                                    |
| Flag         | `flag_evaluates_to`                                                             | Handled by flag dependency matching                                                                                                                                                                                                                                                                  |

## Multivariate flags (variant selection)

Multivariate flags define multiple variants with rollout percentages that must sum to 100%.

### Variant hash

Variant selection uses a **separate hash** from rollout, with salt `"variant"`:

```text
hash = SHA1("{flag_key}.{identifier}variant") → float [0, 1)
```

Variants are walked in order with cumulative percentages:

```text
Variants: [A: 33%, B: 33%, C: 34%]

hash < 0.33        → variant A
hash < 0.66        → variant B
hash < 1.00        → variant C
```

### Variant overrides

A condition group can specify a `variant` field that overrides the computed variant when that condition matches. This allows targeting specific user segments with specific variants.

### Payloads

Each variant (or `"true"` for boolean flags) can have a JSON payload stored in `filters.payloads`. The payload is included in the evaluation result.

## Feature enrollment (early access features)

Feature enrollment acts as a gate for early access opt-in. Enabled by the boolean `filters.feature_enrollment`.

### Evaluation

1. Only runs when `filters.feature_enrollment` is `true`
2. Derives the enrollment key `$feature_enrollment/{flag_key}` and reads it from the person properties (request overrides first, then the database)
3. If the person has the property, the result is returned immediately (reason: `SuperConditionValue`): `true` when the value means enrolled, `false` otherwise
4. If the person does not have the property, evaluation falls through to normal conditions

Feature enrollment takes the highest priority in match reasons (score: 6). The reason keeps the legacy name `SuperConditionValue`.

See [feature-enrollment.md](feature-enrollment.md) for the full design, including the removed `super_groups` representation.

## Holdout groups

Holdout groups exclude users from experiments to serve as a baseline. Defined in `filters.holdout_groups`.

### Evaluation

1. Only the first holdout group is evaluated
2. Uses a **separate hash prefix** `"holdout-"` (not the flag key), so holdout assignment is independent of individual flag rollout
3. If the user's hash falls within the holdout percentage, they are in the holdout and the flag returns `true` with a holdout variant (default: `"holdout"`)
4. If the user is outside the holdout, normal condition evaluation proceeds

Holdout evaluation happens after feature enrollment but before normal conditions.

## Flag dependencies

Flags can depend on other flags via `PropertyFilter` with `prop_type: Flag` and `operator: flag_evaluates_to`.

### Dependency graph

The dependency graph determines evaluation order so that flags are evaluated after their dependencies.

#### Pre-computed path (HyperCache)

Django pre-computes all dependency metadata at cache-write time and ships it as a top-level `evaluation_metadata` alongside the flags array in the HyperCache:

```json
{
  "flags": [...],
  "evaluation_metadata": {
    "dependency_stages": [[3], [2], [1]],
    "flags_with_missing_deps": [5],
    "transitive_deps": {"1": [2, 3], "2": [3]}
  }
}
```

- `dependency_stages`: Flag IDs pre-grouped by evaluation stage. Stage 0 (no deps) first.
- `flags_with_missing_deps`: Flag IDs with missing, cyclic, or transitively broken dependencies (fail closed).
- `transitive_deps`: Flag ID → transitive dependency flag IDs. Keys are stringified ints (JSON requirement).

Rust deserializes `EvaluationMetadata` and maps pre-grouped stages directly to `Vec<Vec<FeatureFlag>>` — no graph construction or Kahn's algorithm needed.

#### Fallback path (PostgreSQL)

On a hypercache miss or a hypercache infrastructure error (anything other than a JSON or pickle parse error, which fails the request), the service loads flags from Postgres and computes the same metadata with `compute_flag_dependencies_or_single_stage()` in `cache_builder.rs`, which builds a DAG using `petgraph`:

1. Extract dependencies from all flag property filters
2. Build a directed graph (edges from dependent -> dependency)
3. Detect and remove cycles (cycle-starting nodes and all their dependents are removed)
4. Track missing dependencies (flags depending on non-existent flags)
5. Compute topological evaluation stages using Kahn's algorithm

If `compute_flag_dependencies()` returns an error, every flag goes in one stage.

### Evaluation stages

Flags are evaluated in batched stages. Each stage contains flags whose dependencies are all resolved:

```text
Stage 0: [flag_A, flag_B]       ← no dependencies
Stage 1: [flag_C, flag_D]       ← depend on flags in stage 0
Stage 2: [flag_E]               ← depends on flags in stage 1
```

Flags within a stage are evaluated in parallel using **Rayon** (`par_iter`).

### Flag value matching

```rust
// How flag dependency filters are resolved:
match filter.value {
    true  => flag_value != Boolean(false)   // "truthy" -- any non-false value
    false => flag_value == Boolean(false)    // "falsy"
    String(s) => flag_value == String(s)    // exact variant match
}
```

Evaluated results are cached in `FlagEvaluationState.flag_evaluation_results` for subsequent dependent flags. Flags with missing or cyclic dependencies evaluate to `false` with reason `MissingDependency`.

A failed flag records no result, so a dependent would otherwise read its `flag_evaluates_to` condition as a non-match.
Instead, when a flag fails earlier in the request, for example because the persons database fetch failed, the dependent compares two answers: the answer it would give if the failed flag matched, and the answer from its other conditions.
A filter on the failed flag passes, and the other filters and the rollout of its condition still apply, so that condition can still be a definite non-match.
A condition is also a definite non-match when no single value of the failed flag satisfies all its filters on that flag, for example `true` together with `false`.
If that condition matches, its variant is the first answer.
With `early_exit`, the condition can instead stop on its rollout, and then the first answer is no match.
The dependent returns `failed: true` with the `dependency_failed` reason when the two answers differ, and its normal value when they agree.
An SDK can then tell the error apart from a configured `false`.
The two answers agree, for example, when an earlier condition matches, or when a later condition matches with the same variant.
The check is conservative.
Two conditions on the same failed flag can fail a dependent even when every value of that flag gives the same answer.
The failure reaches transitive dependents stage by stage.
The check runs only after a flag has failed in the request.
An unsupported non-v1 flag is the exception: it fails, but its dependents read it as false, as described above.
The batch evaluation endpoint adds a person to the cohort when the target is enabled, and it never reads the variant.
So it compares the two answers by match only for the target, and for each dependency that only `true` or `false` filters read.
A failed flag that could change only the variant of one of these flags does not fail it.
A dependency that an evaluated flag filters on by variant keeps the variant comparison.
The batch evaluation endpoint retries a target that failed with `dependency_failed` only when every dependency that failed on its own reports a transient code.
An unsupported non-v1 dependency does not count, because its dependents read it as false.

### Partial flag evaluation

When `flag_keys` is provided in the request, the dependency graph is filtered to include only the requested flags and their transitive dependencies. This avoids evaluating unrelated flags.

## Experience continuity

Experience continuity ensures users see the same flag value even when their `distinct_id` changes (e.g., anonymous user logs in). It applies to person-based flags with `ensure_experience_continuity` enabled and `distinct_id` bucketing. See [experience-continuity.md](experience-continuity.md) for the full design, including the hash key override flow and optimization for 100%-rollout flags.

## Cohort matching

### Dynamic cohorts

Dynamic cohorts define membership via property filters. The service resolves them by:

1. Fetching cohort definitions (from moka in-memory cache, backed by PostgreSQL)
2. Building a dependency graph for nested cohorts (cohorts can reference other cohorts)
3. Evaluating cohort property filters against person/group properties

### Static cohorts

Static cohorts have pre-computed membership lists in the `posthog_cohortpeople` table. The service uses a batched query with `unnest` to check membership for multiple cohorts at once:

```sql
WITH cohort_membership AS (
    SELECT c.cohort_id,
           CASE WHEN pc.cohort_id IS NOT NULL THEN true ELSE false END AS is_member
    FROM unnest($1::integer[]) AS c(cohort_id)
    LEFT JOIN posthog_cohortpeople AS pc
      ON pc.person_id = $2 AND pc.cohort_id = c.cohort_id
)
SELECT cohort_id, is_member FROM cohort_membership
```

### Cohort caching

Cohort definitions are cached in-memory using `moka`:

| Parameter       | Default        | Purpose                                |
| --------------- | -------------- | -------------------------------------- |
| Capacity        | 256 MB         | Memory-based eviction                  |
| TTL             | 5 minutes      | Time-based expiration                  |
| Thundering herd | `try_get_with` | Per-key coalescing                     |
| Error caching   | Disabled       | Failed fetches are retried immediately |

## Match reasons

Each evaluation result includes a reason explaining why the flag matched or didn't match:

| Reason                  | Score | Meaning                                           |
| ----------------------- | ----- | ------------------------------------------------- |
| `SuperConditionValue`   | 6     | Matched via feature enrollment (early access)     |
| `HoldoutConditionValue` | 5     | In holdout group                                  |
| `ConditionMatch`        | 4     | Matched a condition group + rollout               |
| `NoGroupType`           | 3     | Group flag but no group key provided              |
| `OutOfRolloutBound`     | 2     | Conditions matched but outside rollout percentage |
| `NoConditionMatch`      | 1     | No condition group matched                        |
| `FlagDisabled`          | 0     | Flag is not active                                |
| `MissingDependency`     | -1    | A required dependency flag was not found          |

When multiple conditions are checked, the highest-priority reason is returned even when no condition ultimately matches (e.g., `OutOfRolloutBound` is more informative than `NoConditionMatch`).

## Per-request state

The `FlagEvaluationState` struct caches all data needed for a single request, avoiding redundant DB lookups when evaluating multiple flags:

```rust
pub struct FlagEvaluationState {
    person_id: Option<PersonId>,
    person_uuid: Option<Uuid>,
    person_property_state: PersonPropertyState,
    group_properties: HashMap<GroupTypeIndex, HashMap<String, Value>>,
    account_properties: HashMap<GroupTypeIndex, HashMap<String, Value>>,
    cohorts: Option<Arc<[Cohort]>>,
    cohort_matches: Option<HashMap<CohortId, bool>>,
    flag_evaluation_results: HashMap<FeatureFlagId, FlagValue>,
}
```

Property overrides from the request body are merged on top of DB-fetched properties. Request overrides take precedence.
GeoIP-derived `$geoip_*` properties follow the same rule. They are added to the request overrides before evaluation, but only fill keys the request didn't supply.
See [GeoIP enrichment of `person_properties`](rust-service-overview.md#geoip-enrichment-of-person_properties).

Keys the request lists in `person_property_keys_known_absent` or `group_property_keys_known_absent` are removed from the merged map before and after synthesis (`$initial_*` copies and the `$os`/`$os_name` alias). A listed key therefore loses its database and override values, never feeds a synthesized key, and never receives a synthesized value.
Every reader takes its map from these merges: condition filters, feature enrollment, cohorts evaluated from properties, flag dependencies (through the dependency's own evaluation), v2 flags, and detailed analysis.
Static and realtime cohort membership comes from stored tables, so known absence doesn't change it. Holdouts read no properties.
See [Known-absent property keys](rust-service-overview.md#known-absent-property-keys).

### Unfetched properties fail closed

A property map that was never fetched is not the same as a property map that came back empty. An empty map means the property is unset, which makes a negative operator such as `is_not` match. A map that was never fetched says nothing, so treating it as empty grants the flag to exactly the people or groups the condition excludes.

Both property sources record whether their fetch ran, and a filter whose source never ran evaluates to no match whichever way the filter points:

- `person_property_state` distinguishes `Pending` (prep has not run) from `Skipped` (request overrides cover every key the batch needs) and `Fetched`.
- The key set of `group_properties` carries the same distinction per group type. A missing index means the fetch never ran; a present index is authoritative, so an empty map there means the group has no stored properties.
- The key set of `account_properties` works the same way per group type. An account filter also fails closed in a person-aggregated condition, because that condition has no account.
- `group_type_mapping` records `Uninitialized`, `Loaded`, or `Failed`. A group filter fails closed unless the mapping resolves its group type index: a loaded mapping that lacks the index — a cache entry from before the group type was added — says nothing about that group.

A key the request lists as known absent is unset whatever the fetch state, so a filter on it never fails closed. A listed key also counts as supplied when the matcher decides whether to fetch, so it never forces a fetch.

One case deliberately keeps the old behavior: a group type the request supplies no key for. It applies when the request carries no usable group key and no group property override, or when the mapping resolves the filter's index to a group type name and the request omits that name. The request never claimed to be in a group of that type, so there is no group context to fail closed on, and filters on it match as before. A request without group context therefore gets the same answer under a loaded, stale, or failed mapping.

A failed lookup says nothing about any group in the request, so a condition that aggregates by a group or filters on a group property cannot be evaluated when the request sends group context.
The matcher cannot tell which group type the condition's index names, so a key or override for any group type counts.
The matcher skips that condition and evaluates the others.
A later condition that matches still decides the flag, although the skipped condition could have picked a different variant.
With `early_exit`, a skipped condition below 100% rollout could instead stop on its rollout with no match, so a later match then returns `failed: true` too.
When no condition matches, the flag returns `failed: true` with the lookup's own error code, such as `timeout:persons_db_deadline` or `database_unavailable`, instead of `false`.
Client SDKs then keep their cached value.

Self-hosted upgrades across this change can see different `/flags` and `/decide` responses without any change to the request or the flag. A negative group filter that previously matched because of a fetch miss now stops matching. A condition that combines person and group filters now loads the group types referenced only by those filters, so the group's stored properties decide the filter where an empty map used to.

## Data fetching strategy

The evaluation engine follows a lazy-but-batched approach:

1. **Flag definitions**: Fetched once per request from HyperCache (Redis -> S3 -> PostgreSQL), including pre-computed `evaluation_metadata` when available
2. **Group type mappings**: Fetched once per request if any flag references a group type, through flag-level or condition-level aggregation or through an individual group property filter. The outcome is reused for the rest of the request, so a failed lookup is not retried
3. **Person properties**: Fetched once per request from PostgreSQL, merged with request overrides
4. **Group properties**: Fetched once per request from PostgreSQL, merged with request overrides. A group filter keeps its flag in this preparation only when the fetch can serve it — the mapping resolves the filter's index, the request carries a usable key for that group type, and no request override or known-absent listing already supplies the filtered property — so a flag whose only database need is an unservable group filter skips the person and group queries entirely
5. **Cohort definitions**: Fetched from moka cache (backed by PostgreSQL)
6. **Static cohort memberships**: Fetched once per request via batched query
7. **Account custom properties**: Fetched once per request, in parallel with the person and group preparation, when an evaluated flag has an `account_custom_property` filter and the request carries a key for the condition's aggregation group type. The filter key is the property definition id, and the account is the one whose `external_id` is that group key. The query reads the customer analytics tables in the main database on `non_persons_reader`. Request overrides do not apply. If the query fails, or `ACCOUNT_PROPERTY_FETCH_ENABLED` is false, only the flags with account filters return `failed: true`. A cohort leaf of this type never matches
8. **Hash key overrides**: Fetched once per request if any flag uses experience continuity
9. **Flag evaluation results**: Accumulated during evaluation, used for flag-on-flag dependencies

## Related files

| File                                                         | Purpose                                                 |
| ------------------------------------------------------------ | ------------------------------------------------------- |
| `rust/feature-flags/src/handler/evaluation.rs`               | Entry point: creates matcher and calls evaluate         |
| `rust/feature-flags/src/flags/flag_matching.rs`              | Core matching engine: `FeatureFlagMatcher`              |
| `rust/feature-flags/src/flags/flag_matching_utils.rs`        | Hash calculation, property fetching, DB queries         |
| `rust/feature-flags/src/flags/account_properties.rs`         | Account custom property fetch                           |
| `rust/feature-flags/src/properties/property_matching.rs`     | Property filter operator implementations                |
| `rust/feature-flags/src/flags/flag_models.rs`                | Data models                                             |
| `rust/feature-flags/src/flags/flag_operations.rs`            | Flag helper methods, `DependencyProvider` trait         |
| `rust/feature-flags/src/flags/flag_match_reason.rs`          | Match reason enum with priority ordering                |
| `rust/feature-flags/src/flags/property_filter.rs`            | Regex pre-compilation: `prepare_regex()` implementation |
| `rust/feature-flags/src/utils/graph_utils.rs`                | Dependency graph (pre-computed + petgraph fallback)     |
| `rust/feature-flags/src/cohorts/cohort_cache_manager.rs`     | Moka-backed cohort cache                                |
| `rust/feature-flags/src/flags/test_flag_matching.rs`         | Unit tests for flag matching                            |
| `rust/feature-flags/tests/test_flag_matching_consistency.rs` | Cross-language consistency tests                        |

## See also

- [Rust service overview](rust-service-overview.md) - Service architecture, endpoints, configuration
- [Experience continuity](experience-continuity.md) - Hash key overrides for consistent flag values
- [Database interaction patterns](database-interaction-patterns.md) - PostgreSQL connection pooling and query routing
- [HyperCache system](hypercache-system.md) - Multi-tier caching
