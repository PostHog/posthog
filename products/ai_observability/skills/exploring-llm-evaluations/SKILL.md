---
name: exploring-llm-evaluations
metadata:
  audience: customer
description: >
  Investigate AI observability evaluations — `hog` (deterministic code-based),
  `llm_judge` (LLM-prompt-based), and `sentiment` (user-message sentiment).
  Find existing evaluations, inspect their configuration, run them against
  specific generations, query individual results, and set up scheduled reports
  on an evaluation.
  Use when the user asks to debug why an evaluation is failing, why an evaluation
  shows no results or stopped running, whether an evaluation would have caught
  a past failure, surface common failure modes, compare results across filters,
  dry-run a Hog evaluator, prototype a new LLM-judge prompt, inspect sentiment
  classifications, or manage the evaluation lifecycle.
---

# Exploring AI observability evaluations

For stored offline experiment comparisons, scorer history, or externally computed
result uploads, use `analyzing-offline-evaluations`. Offline experiments use pinned
scorer configurations and separate result APIs from the online evaluations below.

PostHog evaluations score AI traffic. The evaluation's `target` sets the unit:
`generation` scores each matching `$ai_generation`, `trace` scores the whole trace once
it settles, and `session` scores the whole `$ai_session_id` session once it settles.
Every target is triggered by a matching `$ai_generation`, so a project that sends no
generations never runs an evaluation. Each evaluation is one of three types:

- **`hog`** — deterministic Hog code that returns a boolean, numeric score, or categories (and optionally N/A).
  Best for objective rule-based checks: format validation (JSON parses, schema matches),
  length limits, keyword presence/absence, regex patterns, structural assertions, latency
  thresholds, cost guards. Cheap, fast, reproducible — no LLM call per run. Prefer this
  when the criterion can be expressed as code.
- **`llm_judge`** — an LLM scores generations against a prompt you write. Best for
  subjective or fuzzy checks: tone, helpfulness, hallucination detection, off-topic
  drift, instruction-following. Costs an LLM call per run, requires AI data
  processing approval at the org level, and runs on the team's own provider key
  (BYOK). Without a usable key, a judge can be saved paused but cannot be enabled.
  `evaluation_config.judge_method` picks `llm` (a chat completion) or `decision` (a
  typed decision call that returns a probability; only some models support it).
- **`sentiment`** — classifies sentiment from user messages on each matching
  generation. Returns a sentiment label and score, not a pass/fail verdict.

Results from all types land in ClickHouse as `$ai_evaluation` events. Boolean
evaluations (`llm_judge` and `hog`) set `$ai_evaluation_result`; sentiment
evaluations set `$ai_sentiment_*` properties instead.
Both `hog` and `llm_judge` also support `output_type: "numeric"`.
Numeric runs store their raw score in `$ai_evaluation_numeric_result`, with optional `$ai_evaluation_numeric_result_min` and `$ai_evaluation_numeric_result_max`.
They never set `$ai_evaluation_result`.
Use `output_config.passing_rule` to interpret scores: `gte` means at least the threshold and `lte` means at most.
Changing the rule reinterprets historical scores. Saved reports retain the rule and metrics used when generated.
Without a passing rule, inspect score means and distributions; pass rates and reports are unavailable.

Both runtimes also support `output_type: "categorical"` when categorical evaluations are enabled for the project.
Read `output_config.options` for the configured `{key, label}` pairs and `selection_mode` for `single` or `multiple`.
Results store keys as a list in `$ai_evaluation_categorical_result`; single selection requires exactly one key, while multiple selection accepts `[]`.
Hog can also return a single key string in single mode.
Use `output_config.passing_rule.categories` to grade results: a nonempty result passes only when every returned key is a passing category.
A nonempty rule fails `[]`; an empty rule passes only `[]` and is allowed only in multiple mode.
Without a rule, inspect category frequencies instead of pass rates; new reports are unavailable.
Rule edits reclassify historical results, while saved reports retain their rule snapshot.

This skill covers the full lifecycle: list/inspect/manage evaluation configs, run
them on specific generations, query individual results, and configure evaluation
reports that summarize recent runs on a schedule.

## Tools

| Tool                                      | Purpose                                                        |
| ----------------------------------------- | -------------------------------------------------------------- |
| `posthog:llma-evaluation-list`            | List/search evaluation configs (filter by name, enabled flag)  |
| `posthog:llma-evaluation-get`             | Get a single evaluation config by UUID                         |
| `posthog:llma-evaluation-create`          | Create a new `llm_judge`, `hog`, or `sentiment` evaluation     |
| `posthog:llma-evaluation-update`          | Update an existing evaluation (name, prompt, enabled, …)       |
| `posthog:llma-evaluation-delete`          | Soft-delete an evaluation                                      |
| `posthog:llma-evaluation-run`             | Record a real result for one `$ai_generation` (costs a run)    |
| `posthog:llma-evaluation-test-hog`        | Dry-run Hog source on recent or chosen units (no save)         |
| `posthog:llma-evaluation-test-judge`      | Dry-run an LLM judge on up to 3 units (no save, no results)    |
| `posthog:llma-evaluation-report-list`     | List the report configs attached to an evaluation              |
| `posthog:llma-evaluation-report-create`   | Schedule an AI report on an evaluation (email or Slack)        |
| `posthog:llma-evaluation-report-run-list` | Past report runs, including the report content that was sent   |
| `posthog:execute-sql`                     | Ad-hoc HogQL over `$ai_evaluation` events                      |
| `posthog:query-llm-trace`                 | Drill into the underlying generation that an evaluation scored |

All `llma-evaluation-*` tools are defined in `products/ai_observability/mcp/tools.yaml`.

## Event schema

Every run of an evaluation emits an `$ai_evaluation` event. Key properties:

| Property                            | Meaning                                                                          |
| ----------------------------------- | -------------------------------------------------------------------------------- |
| `$ai_evaluation_id`                 | UUID of the evaluation config                                                    |
| `$ai_evaluation_name`               | Human-readable name                                                              |
| `$ai_target_type`                   | What was scored: `generation_uuid`, `trace_id`, or `session_id`                  |
| `$ai_target_id`                     | ID of the scored unit: the generation UUID, the trace ID, or the session ID      |
| `$ai_target_event_id`               | UUID of the `$ai_generation` event being scored (generation targets only)        |
| `$ai_trace_id`                      | Parent trace ID (for jumping to the trace UI)                                    |
| `$ai_evaluation_result_type`        | Result kind: `boolean`, `numeric`, `categorical`, or `sentiment`                 |
| `$ai_evaluation_numeric_result`     | Raw numeric score. Use the passing rule to map it to pass or fail                |
| `$ai_evaluation_categorical_result` | List of category keys. Use the passing rule to map it to pass or fail            |
| `$ai_evaluation_result`             | Raw boolean result. Use the evaluation's output config to map it to pass or fail |
| `$ai_evaluation_reasoning`          | Free-text explanation (set by the LLM judge or Hog code)                         |
| `$ai_evaluation_applicable`         | `false` when the evaluator decided the generation is N/A                         |
| `$ai_evaluation_skipped`            | `true` when no result was graded because the run could not be evaluated          |
| `$ai_sentiment_label`               | For sentiment evaluations: `positive`, `neutral`, or `negative`                  |
| `$ai_sentiment_score`               | Confidence score for the winning sentiment label                                 |

Check `$ai_evaluation_skipped` first: skipped runs are excluded from pass rates and are distinct from N/A.
Otherwise, `$ai_evaluation_applicable = false` means N/A regardless of the result value.
For evaluations that don't support N/A, this property may be `null` — treat null as "applicable".
For boolean evaluations, `output_config.true_is_failure: false` maps `true` to pass and `false` to fail.
Set it to `true` for detector-style evaluations where `true` means the evaluator found a problem.

### The fail predicate

Events store the raw result, not pass or fail. PostHog applies the evaluation's current `output_type` and
`output_config` when it reads them. Build `<fail predicate>` from the config that `llma-evaluation-get`
returns, and use it wherever the queries below filter for fails:

| Evaluation                                       | `<fail predicate>`                                                    |
| ------------------------------------------------ | --------------------------------------------------------------------- |
| `boolean`, `true_is_failure` false or unset      | `properties.$ai_evaluation_result = 'false'`                          |
| `boolean`, `true_is_failure: true` (detector)    | `properties.$ai_evaluation_result = 'true'`                           |
| `numeric`, `passing_rule` `gte` threshold `T`    | `toFloat(properties.$ai_evaluation_numeric_result) < T`               |
| `numeric`, `passing_rule` `lte` threshold `T`    | `toFloat(properties.$ai_evaluation_numeric_result) > T`               |
| `categorical`, `passing_rule.categories` `[a,b]` | `NOT (notEmpty(<cats>) AND hasAll(['a', 'b'], <cats>))`               |
| `categorical`, `passing_rule.categories` `[]`    | `notEmpty(<cats>)`                                                    |
| `numeric` or `categorical` with no passing rule  | None. Read the score or categories directly, there is no pass or fail |

`<cats>` is `JSONExtract(ifNull(properties.$ai_evaluation_categorical_result, '[]'), 'Array(String)')`.
Always add `(isNull(properties.$ai_evaluation_skipped) OR properties.$ai_evaluation_skipped != 'true')`, because a skipped run can still store
`result = false`. Compare these properties to the strings `'true'` and `'false'`: a project without Boolean
property definitions reads them as strings, and a comparison to a bare `true` or `false` then fails.

## Evaluation status: is it running at all?

Every evaluation config has a `status`. `llma-evaluation-list` and `llma-evaluation-get` return it
with `status_reason` and `status_reason_detail`. Read it before you read any results.

| `status` | Meaning                                                                                                                        |
| -------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `active` | Scores new matching traffic.                                                                                                   |
| `paused` | Scores nothing. Someone saved it disabled or turned it off. `status_reason` is empty.                                          |
| `error`  | PostHog turned it off after a run failed in a way only the user can fix. `status_reason` says why. Scores nothing until fixed. |

| `status_reason`                                              | What the user does next                                                                                                             |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `provider_key_required`                                      | A project admin adds a key in Settings > AI observability > Bring your own key (BYOK), then re-enables it.                          |
| `provider_key_deleted`                                       | Attach a working key to the evaluation, or make one the project's active key, then re-enable.                                       |
| `provider_key_invalid`                                       | Re-validate or replace the key in the same settings page, then re-enable.                                                           |
| `provider_key_quota_exceeded`, `provider_key_rate_limited`   | Add credits or raise the limit with the provider, re-validate the key, then re-enable.                                              |
| `provider_key_permission_denied`                             | Give the key access to the model, or pick a model it can use (`llma-evaluation-judge-models`). Re-validate the key, then re-enable. |
| `model_not_found`, `model_not_supported`, `no_default_model` | Pick a model the key can use (`llma-evaluation-judge-models`), then re-enable.                                                      |
| `hog_error`                                                  | Fix the Hog source (`llma-evaluation-test-hog`), then re-enable.                                                                    |

When a run turns an evaluation off, PostHog emails subscribed members who can view it, but the user may
have missed that email. For key problems, `model_not_found` and `no_default_model`, re-enabling with
`llma-evaluation-update` and `enabled: true` is rejected until the cause is fixed. Nothing checks a Hog fix
on re-enable, so test it with `llma-evaluation-test-hog` first. After a fix, offer a backfill
(`llma-evaluation-backfill-estimate`) to cover the gap.

## Workflow: an evaluation shows no results

Work through these in order and stop at the first one that explains it. Tell the user what you found and
the one next step, not the whole checklist.

1. **Status.** `llma-evaluation-get`. If `paused` or `error`, that is the answer: use the tables above.
   For a paused `llm_judge`, check `llma-evaluation-config-get` and `llma-provider-key-list` first. If the
   team has no `ok` key, the judge cannot be enabled until an admin adds one. Say so plainly.
2. **Generations.** Every target is triggered by a `$ai_generation` event. If the project has none, no
   evaluation can run. Point the user at instrumentation instead.
3. **Conditions.** Mirror each condition in SQL and count matching `$ai_generation` events over the last
   7 days. Zero matches means the conditions never fire. An empty `conditions` list also never fires.
4. **Sampling.** A low `rollout_percentage` on low traffic can mean zero runs for days.
5. **Target requirements.** A `trace` target needs `$ai_trace_id` on the generation and waits for its settle
   time. A `session` target needs both `$ai_trace_id` and `$ai_session_id` (not `$session_id`) and waits until the session goes quiet.
6. **Skipped runs.** Runs can exist but be skipped. Check `$ai_evaluation_skipped` and
   `$ai_evaluation_skip_reason` on recent `$ai_evaluation` events.
7. **Past data.** An evaluation only scores data that arrives after it is enabled. To score older data,
   use a backfill.

## Workflow: investigate why an evaluation is failing

Works the same way for `llm_judge` and `hog` evaluations — the differences
only matter when you eventually go to fix the evaluator (edit the prompt vs. edit
the Hog source). Sentiment evaluations should be inspected by sentiment label and
score rather than pass/fail filters.
The queries below take the evaluation's `<fail predicate>` from the table above.

### Step 1 — Find the evaluation

```json
posthog:llma-evaluation-list
{ "search": "hallucination", "enabled": true }
```

Look at the returned `id`, `name`, `evaluation_type`, and either:

- `evaluation_config.prompt` for an `llm_judge`
- `evaluation_config.source` for a `hog` evaluator

The Hog source is the ground truth for why a hog evaluator passes or fails — read it
before assuming the failure is in the generation.

### Step 2 — Break down pass, fail, and N/A

```sql
posthog:execute-sql
SELECT
    countIf(properties.$ai_evaluation_applicable = 'false') AS na_count,
    countIf((isNull(properties.$ai_evaluation_applicable) OR properties.$ai_evaluation_applicable != 'false') AND NOT (<fail predicate>)) AS pass_count,
    countIf((isNull(properties.$ai_evaluation_applicable) OR properties.$ai_evaluation_applicable != 'false') AND (<fail predicate>)) AS fail_count
FROM events
WHERE event = '$ai_evaluation'
    AND properties.$ai_evaluation_id = '<evaluation_uuid>'
    AND (isNull(properties.$ai_evaluation_skipped) OR properties.$ai_evaluation_skipped != 'true')
    AND timestamp >= now() - INTERVAL 7 DAY
```

If the evaluation already has report configs, `llma-evaluation-report-list` and
`llma-evaluation-report-run-list` give you the AI-written reports from earlier
periods, which is a fast way to see how the picture has moved.

### Step 3 — Read the failing runs

The reasoning text is where the pattern shows up. Pull the recent fails and read
them:

```sql
posthog:execute-sql
SELECT
    properties.$ai_target_event_id AS generation_id,
    properties.$ai_trace_id AS trace_id,
    properties.$ai_evaluation_reasoning AS reasoning,
    timestamp
FROM events
WHERE event = '$ai_evaluation'
    AND properties.$ai_evaluation_id = '<evaluation_uuid>'
    AND (<fail predicate>)
    AND (isNull(properties.$ai_evaluation_applicable) OR properties.$ai_evaluation_applicable != 'false')
    AND (isNull(properties.$ai_evaluation_skipped) OR properties.$ai_evaluation_skipped != 'true')
    AND timestamp >= now() - INTERVAL 7 DAY
ORDER BY timestamp DESC
LIMIT 25
```

The N/A guard (`IS NULL OR != false`) is important — it matches the same logic the
backend uses to bucket runs.

### Step 4 — Drill into example failing runs

Take the most representative rows from Step 3 and pull the underlying trace:

```json
posthog:query-llm-trace
{ "traceId": "<trace_id>", "dateRange": {"date_from": "-30d"} }
```

(If you only have a generation ID, query for it via `execute-sql` first to find the
parent trace ID.)

## Workflow: check a past failure against an evaluation

Use this when the user points at a trace that went wrong and asks whether an evaluation would have caught it, or how it would score it.
Try the check that records nothing first. Spend money only after the user agrees.

1. **Get the IDs.** Take the trace ID from the user, or find it with `query-llm-traces-list`.
   For a `generation` target, use the `$ai_generation` UUIDs in that trace.
2. **Test without recording anything**, when the trace is from the last 7 days.
   Pass the evaluation's own config, `target`, `output_type` and `output_config`, with the IDs in `sample_ids`.
   - Hog: `llma-evaluation-test-hog`. It costs nothing.
   - LLM judge: `llma-evaluation-test-judge`, up to 3 units. Each unit is one model call on the team's provider key. PostHog records and bills nothing.

   Report each unit's `outcome` (pass, fail, na or error) and its reasoning.

3. **Record a real result** only when the user wants the verdict on the trace, or the trace is older than 7 days.
   Each unit costs one evaluation run, plus a model call for a judge, and counts toward the evaluation's pass rate.
   Tell the user that, and wait for a yes.
   - `generation` target: `llma-evaluation-run` once per generation. It also runs a paused evaluation. Pass `timestamp`, and `distinct_id` if you have it, for a fast lookup.
   - `trace` or `session` target: a one-trace backfill, which needs the evaluation enabled. Call `llma-evaluation-backfill-estimate` with a condition on `$ai_trace_id` (or `$ai_session_id`), a window that contains it, and `rerun_existing: true`. Show the count, then call `llma-evaluation-backfill-create` with the returned window.
4. **If the evaluation missed the failure**, change the prompt or code and repeat step 2 before you save or enable it.

```json
posthog:llma-evaluation-test-judge
{
  "evaluation_type": "llm_judge",
  "evaluation_config": { "prompt": "<the evaluation's prompt>" },
  "model_configuration": { "provider": "openai", "model": "<the evaluation's model>" },
  "output_type": "boolean",
  "output_config": { "allows_na": true },
  "target": "trace",
  "sample_ids": ["<failing_trace_id>"]
}
```

## Workflow: build and test a new evaluator

### Hog evaluator (deterministic, code-based)

Reach for this first when the criterion is rule-based — it's cheaper, faster, and
reproducible. Prototype with `llma-evaluation-test-hog` (no save):

```json
posthog:llma-evaluation-test-hog
{
  "source": "return event.properties.$ai_output_choices[1].content contains 'sorry';",
  "sample_count": 5,
  "allows_na": false
}
```

The handler returns raw boolean, numeric, or categorical results for the sampled units.
For numeric or categorical previews, send the saved `output_type` and `output_config`, including `allows_na: true` if null is allowed. Iterate on the source until it behaves as expected, then promote it via
`llma-evaluation-create`:

```json
posthog:llma-evaluation-create
{
  "name": "Output is valid JSON",
  "description": "Fails when the assistant message can't be parsed as JSON",
  "evaluation_type": "hog",
  "evaluation_config": {
    "source": "let raw := event.properties.$ai_output_choices[1].content; try { jsonParseStr(raw); return true; } catch { return false; }"
  },
  "output_type": "boolean",
  "enabled": true
}
```

Hog evaluators have full access to the event and its properties — common patterns
include schema validation, length/token limits, regex matches, and tool-call shape
checks. Because they're deterministic, results are reproducible across reruns and
trivially diff-able.

### LLM-judge evaluator (subjective, prompt-based)

Use this when the criterion is fuzzy and a code rule would be brittle (tone, factuality,
helpfulness, on-topic-ness). Prototype the prompt with `llma-evaluation-test-judge` before you save anything.
Pass a few known-good and known-bad units in `sample_ids`, or leave them out to judge the latest matching units.
It saves nothing and records no results.
Refine the prompt until the verdicts match what you expect, then create the evaluator:

```json
posthog:llma-evaluation-create
{
  "name": "Response stays on-topic",
  "description": "LLM judge — fails if the assistant changes topic from the user's question",
  "evaluation_type": "llm_judge",
  "evaluation_config": {
    "prompt": "You are evaluating whether the assistant's reply stays on-topic relative to the user's most recent question. Return true if it does, false if the assistant changed the subject. Return N/A if the user did not actually ask a question."
  },
  "output_type": "boolean",
  "output_config": { "allows_na": true },
  "model_configuration": {
    "provider": "openai",
    "model": "gpt-6-luna"
  },
  "enabled": false
}
```

LLM judges require organisation AI data processing approval. Hog evaluators do not.

## Workflow: manage the evaluation lifecycle

| Action                     | Tool                                                                                                                  |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Add a Hog evaluator        | `llma-evaluation-create` with `evaluation_type: "hog"` and `evaluation_config.source`                                 |
| Add an LLM-judge evaluator | `llma-evaluation-create` with `evaluation_type: "llm_judge"`, `evaluation_config.prompt`, and a `model_configuration` |
| Tweak the source or prompt | `llma-evaluation-update` (edits `evaluation_config.source` for Hog, `evaluation_config.prompt` for LLM judge)         |
| Toggle N/A handling        | `llma-evaluation-update` with `output_config.allows_na`                                                               |
| Set failure polarity       | `llma-evaluation-update` with `output_config.true_is_failure`                                                         |
| Disable temporarily        | `llma-evaluation-update` with `enabled: false`                                                                        |
| Re-enable after an error   | Fix what `status_reason` names, then `llma-evaluation-update` with `enabled: true` (see Evaluation status)            |
| Remove                     | `llma-evaluation-delete` (soft-delete via PATCH `{deleted: true}`)                                                    |

`llm_judge` evaluations require AI data processing approval at the org level
(`is_ai_data_processing_approved`) and one of the team's own provider keys. Hog
evaluations need neither — they run as plain code on the ingestion pipeline.

## When to use Hog vs LLM judge

Reach for **Hog** by default. Switch to LLM judge only when the criterion can't be
expressed as code.

| Use Hog when…                                         | Use LLM judge when…                                     |
| ----------------------------------------------------- | ------------------------------------------------------- |
| The check is structural (JSON parses, schema matches) | The check is about meaning (on-topic, helpful, factual) |
| You need a deterministic, reproducible result         | A small amount of judgement variability is acceptable   |
| The criterion is cheap to compute                     | The criterion requires reading and understanding text   |
| You can't get AI data processing approval             | You have approval and the criterion is genuinely fuzzy  |
| You need to enforce a hard limit (length, cost, etc.) | You need to rate a quality dimension                    |
| You want sub-millisecond evaluation                   | A few hundred milliseconds + LLM cost are acceptable    |

A common pattern is to **layer them**: a Hog evaluator gates obvious format/length
violations cheaply, and an LLM-judge evaluator only fires on the generations that pass
the Hog gate (via `conditions`).

## Investigation patterns

Diagnosis works the same way regardless of whether the evaluator is `hog` or
`llm_judge` — you read the resulting `$ai_evaluation` events, not the evaluator itself.
The fix path differs (edit Hog source vs. edit prompt) but the diagnosis is
identical.

### "Why is evaluation X suddenly failing more?"

1. `llma-evaluation-list` — confirm the evaluation is still enabled and unchanged
   (compare `evaluation_config.source` or `evaluation_config.prompt` to the version you
   expect)
2. Read the recent failing runs and their reasoning (Step 3 above) and group them
   into the dominant failure patterns
3. SQL count of fails per day to confirm the regression window:

   ```sql
   SELECT toDate(timestamp) AS day, count() AS fails
   FROM events
   WHERE event = '$ai_evaluation'
       AND properties.$ai_evaluation_id = '<uuid>'
       AND (<fail predicate>)
       AND (isNull(properties.$ai_evaluation_applicable) OR properties.$ai_evaluation_applicable != 'false')
       AND (isNull(properties.$ai_evaluation_skipped) OR properties.$ai_evaluation_skipped != 'true')
       AND timestamp >= now() - INTERVAL 30 DAY
   GROUP BY day
   ORDER BY day
   ```

4. Drill into a representative trace per pattern via `query-llm-trace`

### "Are passes and fails caused by the same root content?"

1. Pull two samples with the Step 3 query, once with `<fail predicate>` and once with
   `NOT (<fail predicate>)`
2. If the passing and failing runs describe similar content:
   - For an `llm_judge`: the prompt or rubric is probably ambiguous — reword
     `evaluation_config.prompt` and use `llma-evaluation-update`
   - For a `hog` evaluator: the rule is probably under- or over-matching — read the
     source via `llma-evaluation-get`, narrow the predicate, and retest with
     `llma-evaluation-test-hog` before pushing the fix via `llma-evaluation-update`

### "Did a Hog evaluator regression after a code change?"

Hog evaluators are reproducible — if the source hasn't changed, identical inputs should
yield identical outputs. When fail rates jump for a Hog evaluator:

1. `llma-evaluation-get` — note the current source and `updated_at`
2. Spot-check the latest failing runs with the SQL query from Step 4 above
3. Re-run the source against those exact generations using `llma-evaluation-test-hog` with a
   modified `conditions` filter that targets them
4. If the test results match the live results, the change is in the _generations_, not
   the evaluator (a model upgrade, prompt change upstream, etc.) — investigate the
   producer
5. If they diverge, the evaluator was edited; check git history of the source field via
   the activity log

### "What kinds of generations does this evaluator skip as N/A?"

```sql
posthog:execute-sql
SELECT
    properties.$ai_target_event_id AS generation_id,
    properties.$ai_trace_id AS trace_id,
    properties.$ai_evaluation_reasoning AS reasoning,
    timestamp
FROM events
WHERE event = '$ai_evaluation'
    AND properties.$ai_evaluation_id = '<evaluation_uuid>'
    AND properties.$ai_evaluation_applicable = 'false'
    AND timestamp >= now() - INTERVAL 7 DAY
ORDER BY timestamp DESC
LIMIT 25
```

Read the reasoning on those runs to see whether the N/A logic is doing the right
thing. If a run looks like something that should have been scored:

- For an `llm_judge`: the applicability instruction in the prompt is too broad — narrow
  it
- For a `hog` evaluator with `output_config.allows_na: true`: the source is returning
  `null` (or whatever the N/A signal is) too eagerly — tighten the precondition

### "Score this single generation right now"

Preview it with `llma-evaluation-test-judge` or `llma-evaluation-test-hog`, with the unit in `sample_ids`. That records nothing.
`llma-evaluation-run` records a real result that costs a run, so confirm with the user first.
See "Workflow: check a past failure against an evaluation".

## Constructing UI links

- **Evaluations list**: `https://app.posthog.com/ai-evals/evaluations`
- **Single evaluation**: `https://app.posthog.com/ai-evals/evaluations/<evaluation_id>`
- **Underlying generation/trace**: see the `exploring-llm-traces` skill's URL conventions

Always surface the relevant link so the user can verify in the UI.

## Tips

- Evaluation reports are configured per evaluation with `llma-evaluation-report-create`:
  `frequency: "scheduled"` with an `rrule` for a daily or weekly cadence, or
  `frequency: "every_n"` with a `trigger_threshold` to fire once that many new results
  have accumulated, at most once per `cooldown_minutes` (default 1440, so a busy evaluation
  gets one report a day). Delivery goes to email or Slack via `delivery_targets`
- `llma-evaluation-report-generate` runs a configured report immediately instead of
  waiting for the next trigger; `llma-evaluation-report-run-list` returns past runs with
  the report content they delivered
- For rich filtering not supported by `llma-evaluation-list` (e.g. by author or model
  configuration), fall back to `execute-sql` against the `evaluations` Postgres table or
  the `$ai_evaluation` ClickHouse events
- When showing failure patterns to the user, always include 1-2 example trace links so
  they can validate the pattern visually
- `llma-evaluation-*` tools use `evaluation:read` for read tools and `evaluation:write` for
  mutating tools, except `llma-evaluation-config-get` and `llma-evaluation-judge-models`,
  which use `llm_analytics:read`
- Hog evaluators are reproducible — if you suspect a regression, `llma-evaluation-test-hog`
  with the suspect source against the failing generations is the fastest way to bisect
  whether the change is in the evaluator or in the producer of the generations
- LLM-judge evaluators are non-deterministic across reruns; expect 1-5% noise even with
  a fixed prompt and model. If you're chasing a small regression in fail rate, prefer
  Hog or pin a deterministic provider/seed in the `model_configuration`

## Related skills

- **`creating-online-evaluations`** — author a new evaluation from scratch
- **`exploring-ai-failures`** — ground the next evaluation in observed failure modes
