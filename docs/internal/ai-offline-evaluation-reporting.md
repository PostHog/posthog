# Offline evaluation result reporting

The evaluation harness in `products/posthog_ai/eval_harness/` uses Braintrust locally to execute and score cases. It never uploads results or traces to Braintrust.
Suites under `products/posthog_ai/evals/` and the product-owned `products/*/evals/` trees also publish those results to PostHog's offline experiment API when a publishing credential is configured.
The Signals pytest suites reuse the same publisher for their completed results.
The MCP agent evals reuse it too: `python -m products.mcp_analytics.evals.offline_upload` uploads a graded run under a suite key named after its scenario file.
Agent and judge trace capture remains available.
Reporting does not run the agent or scorers again.
Use `hogli evals` to run PostHog AI 2.0 suites. See the [eval harness guide](../../products/posthog_ai/eval_harness/README.md) for suite discovery and execution.

## Capture settings

`SandboxedEval` and `OneShotEval` publish completed results to PostHog when `offline_suite` and a publishing credential are configured.
`send_to_posthog` defaults to `True`; set it to `False` for local-only results. Local logs are always written.
The Braintrust engine always runs with `no_send_logs=True` internally. Suites cannot enable Braintrust uploads, and no Braintrust credential is required.
Autoevals judges use an explicit OpenAI client, including nested judges and runs without PostHog trace capture.
They require `OPENAI_API_KEY` and honor `OPENAI_BASE_URL` when set; they do not fall back to Braintrust's model proxy or API key.
Scorer models and other provider credentials are unchanged.

Offline API uploads run through the Python SDK independently of `TEST` and `OPT_OUT_CAPTURE`.
The harness's dedicated trace client captures `$ai_generation`, `$ai_span`, and `$ai_trace` events despite the harness's `TEST` database setting, and honors `OPT_OUT_CAPTURE`.
During teardown, the harness waits up to five seconds for trace shutdown before continuing infrastructure cleanup.
Pending traces may be lost if delivery does not finish before the process exits.
A sandboxed trace has one `$ai_span` per tool call, under the `$ai_generation` that made the call, with the tool's input, output, latency, and error state.
A failed call also sets `$ai_error` to its output.
The `$ai_provider` of agent generations follows `--agent-runtime`: `anthropic` for Claude and `openai` for Codex.
When the log names no model, the generations use the run's `--agent-model`.

## Result contents and scope

Published results include experiment, case, and scorer details, with input, output, and expected values when available.
Run metadata includes `agent_model`, `trials`, `git_sha`, `git_dirty`, and for sandboxed runs `agent_runtime`, `skill_delivery`, and `reasoning_effort`.

Each trial has a unique ID in engine metadata. Local logs and summaries use that ID, so repeated trials retain separate output and scores.
The harness shortens long case names in filenames to stay within 255 bytes. It keeps the complete trial ID and file extension.
Scorer traces and agent trace roots use the same ID to match each result to its own execution.
Case names stay the same across trials.
For a repeatable smoke comparison, use the [Claude and Codex command pair](../../products/posthog_ai/eval_harness/README.md#claude-and-codex-smoke-comparison).
Both commands select the same MCP case and record the model, runtime, delivery mode, and checkout.
Compare completed coverage and infrastructure errors alongside named scores and duration.
The local JSON report saved by `--results-file` includes the resolved `team_setup_concurrency` and `max_sandboxes` so you can compare throughput at the same limits.
Add `--compare` to one selected sandboxed run to execute both default models and save a combined local comparison.
Repeated `--compare-model RUNTIME:MODEL` options select explicit models. The comparison checks both configurations
before running agents, retains each model's results, and reports case or scorer selection differences.
This local comparison does not change the suite's upload or capture settings.
Trial metadata and local summaries also record phase durations in seconds.
The scoring phase includes time waiting for the experiment results, rather than scorer execution alone.
A scorer failure marks the case as an error. Statistics still include scores from other successful scorers.

## Configured offline experiment suites

Shared-harness suites are enrolled in the offline experiment publisher, including sandboxed and one-shot suites and `logs/eval_agent_observability::eval_agent_observability`.
The Logs catalog pins numeric `answer_mentions` and `call_budget` scorers and the boolean `exit_code_zero` scorer.
Braintrust remains the local execution engine for every shared-harness suite.

The [first-report scout suite](../../products/posthog_ai/eval_harness/README.md#scout-evals) records the persisted report and structured scout outcome alongside context, progress, and first-visible-report timings. Its seeded regression, matched control, and sparse-data cases separate useful report delivery from unsupported findings and justified abstention. Compare quality, the five-minute qualified-report rate, and planted-issue recall separately; sparse cases are excluded from report-quality and report-latency scores because they should not produce a report.
After scoring, the harness prepares the completed results in memory and queues delivery through the Python SDK's `AsyncOfflineEvaluations` client. It does not execute another agent run or judge call.
Set `send_to_posthog=False` to suppress this upload.

The [PostHog AI catalog](../../products/posthog_ai/evals/offline_config.py) and each product's `evals/offline_config.py` pin destination project `2`, scorer kinds, immutable version UUIDs, and component tags.
Suites select their own metrics from the catalog; sandboxed suites also include the harness-provided `exit_code_zero` metric.
The SQL suite retains its seven existing scorer versions.
The discovery-wide enrollment test checks every enrolled suite's publishing flag, stable key, scorer coverage, pinned UUIDs and ownership tags without executing agents or judges.
Provide the API key through the environment before running the suite:

| Variable                       | Purpose                                                                                                                             |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `POSTHOG_OFFLINE_EVAL_API_KEY` | Personal or project secret API key with `offline_evaluation_ingestion:write` to upload results. Add `evaluation:write` to tag them. |
| `POSTHOG_OFFLINE_EVAL_HOST`    | App origin; defaults to `https://us.posthog.com`.                                                                                   |

The publisher normalizes the cloud ingestion hosts (`us.i.posthog.com`, `eu.i.posthog.com`) and the legacy `app.posthog.com` host to their app origins.
Uploads, result links, and trace-destination checks use that same origin.

Experiments submitted with a personal API key are attributed to that user. Project secret API key submissions
have no author. Attribution is recorded on the first accepted submission and stays unchanged on retries.
The offline evaluations overview shows the author and supports filtering experiments and score trends by author,
including experiments with no author. Choose "Any author" to clear the filter.
Scorer history includes the same author control, so filters carried from the overview remain visible and can be cleared.
API requests cannot combine `created_by` with `created_by_is_null=true`.
Each scorer chart displays the loaded versions with results in the selected date range and filters as separate series,
while the summary defaults to the latest matching version. The version arrows change only the summary.
Opening a scorer's history preserves the author and date filters and selects the version shown in the summary.
The scorer list shows each scorer's creator and last editor, and can be filtered by creator.
By default, scorers are sorted by last updated, newest first.
Creating and editing scorers stays under Evaluations → Scorers, with a detail heading and a back link to the list.
Successful creation and edits return to the scorer list with the saved changes visible immediately; failed saves keep the form open with your changes.
Duplicating a scorer opens a new draft with its scoring rules, including a composite's formula and pinned input versions. Saving the copy creates a separate scorer.
The scorer editor's **Version history** opens saved scoring rules in a read-only view. Selecting an older version does not change the editor's draft. Changes to scoring rules always create a new version.

Online evals, offline experiments, datasets, and scorers have independent setup states. The Evaluations tabs
stay available when no online evaluations exist, and the offline Experiments and Datasets tabs remain visible
during dataset setup. The experiments setup links to the [offline evals guide](https://posthog.com/docs/ai-evals/offline-evals).
The offline setup preview compares prompt and model combinations with multiple scorers. Scorer setup shows how
numeric, boolean, and categorical definitions are shared by offline experiments and
[manual trace reviews](https://posthog.com/docs/ai-observability/trace-reviews). Archived scorers remain accessible
from the setup screen; filtered lists keep their filters and results table.
Dataset setup appears only when there are no active or archived datasets, so projects with only archived
datasets can still browse and restore them from the list.

Hosted datasets default to 100 per project, including archived datasets until they expire. Each dataset can hold
2,000 items, including archived items. Each item can have 40 retained versions, and all datasets in a project
share 25,000 retained item versions. Creating, editing, archiving, or restoring an item can add a version.
Retention frees slots when it deletes version rows. An item payload can contain up to 406,666 bytes of compact
UTF-8 JSON across its input, expected output, source output, and metadata. JSONL exports have a separate 250 MB limit,
so a dataset with large items can exceed the size of a single export.

Scorers have an optional **Short name** (up to 40 characters) for experiment table headers and other compact views.
These views use the full name when the short name is blank. Editing or clearing a short name updates existing
experiment displays without creating a scorer version or changing scoring rules. Versions appear in a separate badge.

### Experiment scores

An experiment scorer produces one value for a completed run. Create one under **Evaluations → Scorers** or
use **Set up experiment score** on an existing run to preview a formula with its real results.
Opening setup from a run takes you back to that experiment when you choose **Back to experiment** or **Cancel**.
Each input has a name, an item scorer and a statistic. For example, using `correct` and `grounded` as
pass rates, `0.7 * correct + 0.3 * grounded` gives correctness a 70% weight. Rates range from 0 to 1.
Other inputs include a numeric mean, the fraction of Boolean values that are true, and the fraction of
successful items with a selected category. An item composite can supply any statistic its output supports.

A suite key can have one default experiment scorer version per environment. The first successful experiment
creation pins that version. The HTTP creation endpoint accepts `experiment_scorer_version_id` to select a
specific version. Suite defaults apply automatically to SDK-created runs. When publishing a new version,
selected suites move to it and deselected suites on the previous version lose their default. Archiving a
scorer releases its suites. These changes affect future runs. Previewing a formula on a historical run leaves
its official score unchanged.

By default an input uses the version that successfully scored items in the run. If several versions contributed, the
experiment shows each version's statistic and successful item count and leaves the score unset. Choose
an exact version to use just its results, or **Combine versions** to pool the successful items across versions.
For example, 9 passes out of 10 on v3 and 1 out of 2 on v4 give 10/12 overall. If v3 scores an item
and v4 errors or skips it, only the v3 result counts. If both versions return a score for the same item,
the pooled input is unavailable. A missing input also leaves the score unset.

The SQL suite uses these existing scorers:

| Metric name                          | Scorer kind                      |
| ------------------------------------ | -------------------------------- |
| `exit_code_zero`                     | Boolean                          |
| `no_persistent_insight_save`         | Boolean                          |
| `execute_sql_called`                 | Boolean                          |
| `answer_tool_not_typed_query`        | Boolean                          |
| `querying_posthog_data_skill_loaded` | Boolean                          |
| `sql_schema_alignment`               | Numeric, minimum 0 and maximum 1 |
| `sql_result_message_alignment`       | Numeric, minimum 0 and maximum 1 |

The harness loads the repo-root `.env` automatically; shell values take precedence.
For CI, store the key as the `POSTHOG_OFFLINE_EVAL_API_KEY` [organization Actions secret](https://github.com/organizations/PostHog/settings/secrets/actions), grant access to the selected repository `PostHog/posthog`, and expose it to the eval step under the same environment variable name.
No project ID or scorer mapping environment variables are required.

```bash
export POSTHOG_OFFLINE_EVAL_API_KEY='your-secret-key'
hogli evals sql/eval_sql::eval_sql
```

Without an API key, each enrolled suite reports that offline uploads are disabled.
Keys containing whitespace are rejected before evaluation starts; remove any spaces, tabs, or pasted trailing newlines.
Invalid configuration produces a warning and skips this destination; local reporting continues.
An upload failure also warns without changing the evaluation's score gate.
The final summary shows a PostHog results link only after a successful offline upload; otherwise it shows the upload status.

### Testing uploads against local PostHog

Set `POSTHOG_OFFLINE_EVAL_HOST=http://localhost:8010` and use a personal or project secret API key created in that local instance.
HTTP is accepted only for `localhost`, `127.0.0.1`, and `::1`; other hosts require HTTPS.
The eval harness's temporary test database is separate from the development instance receiving uploads.

The suite catalogs contain production project and scorer-version IDs. To use local scorers without editing those catalogs, set
`POSTHOG_OFFLINE_EVAL_LOCAL_CONFIG=.env.local.offline-evals.json` in `.env.local`. The JSON file selects a local project and maps
each catalog scorer-version UUID to a version created in that local project:

```json
{
  "project_id": 2,
  "scorer_versions": {
    "00000000-0000-4000-8000-000000000002": "00000000-0000-4000-8000-000000000003"
  }
}
```

The UUIDs above are placeholders. Create the needed scorers under **Evaluations → Scorers**, matching each catalog metric's kind,
and use their immutable version IDs. Include every scorer used by the selected suites; a single file can cover multiple suites.
The file is gitignored by the `.env*` rule. Local configuration is accepted only with a loopback upload host.
An unreadable, invalid, or incomplete file disables the upload with an error; it never falls back to the production catalog.

Run through `hogli evals` to load `.env.local`; existing shell variables take precedence.
Every suite runs without Braintrust reporting credentials. PostHog publishing depends only on its own configuration.
Set `OPT_OUT_CAPTURE=1` to suppress ordinary SDK/trace capture while retaining explicit offline-result uploads.

### Scorer and experiment tags

Score definitions and experiment runs use the same team and component tags:

| Suites               | Tags                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------- |
| PostHog AI           | `team:surfaces`, `component:posthog-ai/<domain>` (for example `sql` or `product-analytics`) |
| Slack app            | `team:surfaces`, `component:slack-app/<area>` (for example `followup-classifier`)           |
| Conversations        | `team:conversations`, `component:conversations`                                             |
| Business Knowledge   | `team:conversations`, `component:business-knowledge`                                        |
| Data Catalog         | `team:data-modeling`, `component:data-catalog`                                              |
| Notebooks            | `team:data-tools`, `component:notebooks`                                                    |
| Feature Flags        | `team:feature-flags`, `component:feature-flags`                                             |
| Dashboards           | `team:product-analytics`, `component:dashboards`                                            |
| Signals grouping     | `team:self-driving`, `component:signals/grouping`                                           |
| Signals scout safety | `team:self-driving`, `component:signals/scout-safety`                                       |
| MCP agent evals      | `team:mcp-analytics`, `component:mcp/agent-evals`                                           |

`OfflineEvalSuite.tags` supplies the experiment tags. Delivery records the successful upload and results link once the experiment has completed, then calls the publisher's `tag()` method to update tags through the Python SDK's `experiment.set_tags(...)`. Tagging has its own five-second deadline outside the upload deadline. Tags are mutable metadata, separate from the immutable creation declaration and scorer versions.

To upload **and tag** experiments, grant the API key both `offline_evaluation_ingestion:write` and `evaluation:write`. With only ingestion access the upload succeeds and the tag update warns. Tagging failures, timeouts, and shutdown interruptions retain the successful upload status and results link and do not change the evaluation score gate.

Each prepared experiment's tag update is attempted once per publisher, including when delivery pauses and resumes. A failed or interrupted replacement is not repeated automatically, because it may already have succeeded or someone may have edited the tags afterward. Inspect the experiment's tags before manually retrying a replacement.

### Additional one-shot suites

Run these through the same harness and publishing lifecycle:

```bash
hogli evals turn_suggestions/eval_turn_suggestions::eval_turn_suggestions
hogli evals business_knowledge/eval_retrieval::eval_retrieval
hogli evals conversations/eval_support_reply::eval_support_reply
```

Turn suggestions reuse the labeled benchmark cases and the configured System One judge, once per case.
`TURN_SUGGESTIONS_EVAL_THRESHOLD` overrides the production show threshold for the run; it must be between 0 and 1.
Case metadata records the threshold and requested judge model, and outputs retain the selected offer, probability, outcome and duration.
An accepted optional offer counts as correct; an unavailable judgment reports an error.
The existing `turn_suggestions_benchmark` command remains available for multi-endpoint comparisons and threshold sweeps; those modes are not part of this suite.

Business Knowledge retrieval reuses the labeled `retrieval_eval.yaml` corpus and queries.
Each case seeds an isolated team, searches the corpus and cleans up the team.
Its boolean score checks the existing found/not-found expectation, including queries expected to return no results.
It does not score source relevance or replace the ordinary retrieval unit tests.

Support reply retains its existing behavior: mocked by default, or live when `SUPPORT_REPLY_EVAL_LIVE=1`.
Both case metadata and output identify the mode so runs can be compared within the same mode.

These suites use the existing one-shot infrastructure and credential prerequisites described in the harness guide.
The turn-suggestion judge additionally needs its existing System One configuration; selecting the suite does not configure that service.
MCP saved-report grading, semantic-layer canary commands and ReviewHog campaigns retain their separate workflows and are not enrolled by these wrappers.

### CI configuration

CI jobs running enrolled suites need `POSTHOG_OFFLINE_EVAL_API_KEY` in the environment.
Map the dedicated `ANTHROPIC_OFFLINE_EVALS_API_KEY` and `OPENAI_OFFLINE_EVALS_API_KEY` Actions secrets to `LLM_GATEWAY_ANTHROPIC_API_KEY` and `OPENAI_API_KEY` for the harness and judges.
Publishing failures remain warnings, so check the final harness upload status even when a CI job is green.
The harness sets the SDK's `run_source` to `ci` when `CI` is set, including manual Actions runs, and to `local` otherwise.

### Published results

Each case and trial becomes a separate item, with one result per configured scorer.
Boolean scores convert `0` and `1` to `false` and `true`; numeric scores retain their values.
Both `false` and numeric zero have status `ok`: this status means scoring produced a value, not that the agent passed.
A `None` score becomes `skipped`; a task error or missing scorer result becomes `error`, with no score value.
LLM judge exceptions publish an `error` outcome with code `judge_error`; the existing zero fallback remains in local aggregates.
A failed scorer does not replace successful results from other scorers on the same case.
Scorer metadata and `reason` or `rationale` explanations are retained for each trial, including skip reasons and judge errors.
The scorer recorder observes return values and exceptions only when a suite has valid offline publishing configuration and allows uploads. Other runs pass scorers directly to Braintrust.
Braintrust still owns scorer execution, return-value validation, and numeric aggregation.
The harness publishes case `trace_id` values as `application_trace_id` and recorded scorer trace IDs as `evaluator_trace_id` when the trace and offline destinations match.
Existing IDs are retained even when capture is disabled; the inspector checks that the trace exists before showing a button.
Application and dataset revisions use the commit captured at run start.

Items include available input, output, expected output, and case metadata.
The publisher excludes `raw_log` from the new API payload; the existing local logs retain it.
The SDK validates optional fields and the combined payload as fields are added. An invalid or oversized field is omitted as a whole, with its name recorded in `metadata.omitted_fields`.
Item payloads prioritize input, output, expected output, then metadata. Output fields are not pruned individually, and accepted fields are not removed to make room for omission diagnostics.
Invalid optional case keys, dataset references, or trace identifiers are omitted individually, preserving the other cases and scores in the prepared upload.

The publisher retains the prepared experiment, items, scorer versions, and result payloads in memory until delivery finishes.
The SDK owns request validation, batching, acknowledgements, and retries. Requests use a 5-second timeout and up to two retries with the same experiment and item identities, subject to the overall upload deadline.
This leaves time for create, one upload batch, and completion to each retry timed-out requests within the 60-second upload budget. Larger uploads and server-requested retry delays still share that budget; retries are not guaranteed to finish before it expires.
Failure reports retain sanitized error codes and field paths, persistence state, retry guidance, and acknowledged batch/item/result counts without including raw responses or result payloads.
Local case exports finish before delivery is queued. Up to two uploads run concurrently, with at most 32 queued or active uploads and a 60-second deadline per active upload.
After suites finish, the harness pauses unfinished uploads before synchronous infrastructure teardown, then retries the same prepared objects with fresh request and upload deadlines.
These retries retain the experiment, item, and scorer version identities, including after partial acceptance or a lost completion response.
The harness waits up to the full upload deadline (60 seconds by default) for remaining uploads after teardown, including time waiting for a delivery slot.
After an API error following successful experiment creation, the publisher makes a best-effort attempt to mark the experiment failed, limited to 5 seconds, and retains the original upload error. Accepted results remain available on failed experiments.
Pausing or cancelling delivery does not mark the experiment failed, so teardown pauses can resume the same experiment. Timeouts, interruptions, and failed cleanup can leave an experiment in the uploading state.
Timeout, cancellation, a full queue, or a rejected request produces a warning without changing the score gate.
Failed or interrupted uploads are not saved for later retry. To try publishing again, correct the configuration or connectivity problem and rerun the suite.
Existing local logs and enabled case exports remain available.

### Enrolling other suites and richer results

Both `SandboxedEval` and `OneShotEval` accept `offline_suite=OfflineEvalSuite(...)`.
Each suite declares its destination `project_id`, selects at least one metric in `scorer_kinds`, and pins the corresponding immutable version UUIDs in `scorer_versions`.
These fields belong to `OfflineEvalSuite` in code. Scorer version UUIDs must be distinct for the suite's enrolled metrics.
Catalog helpers add `exit_code_zero` for sandboxed suites. One-shot suites pass `suite_kind=SUITE_KIND` to enroll only their declared metrics.
Numeric scores can use the domain of their configured scorer version. The API validates bounds and steps; the harness does not restrict every numeric metric to `[0, 1]`.

`OfflineEvalSuite.experiment_options` accepts the SDK's `ExperimentOptions` for external dataset identifiers, `prompt_version`, model/application versions, and `run_source`.
The harness owns the experiment ID, start time, suite key, and expected counts.
Each case's `output["model"]` becomes the item's `model_version`, so one-shot suites can report the model they actually used and compare different models within one experiment.
Cases without a model, or with `model=None`, inherit the experiment's model version.
Invalid model identifiers are omitted and recorded in the item's `omitted_fields`; the case's scores still upload.
For external datasets, case metadata can supply `dataset_item_identifier` and `dataset_item_version_identifier`.
The harness publisher does not support hosted datasets. A non-null `dataset_revision_id` stops preparation with a local error before any upload request.

Ordinary scorers continue returning numeric `Score` values. A scorer can additionally return a typed `ScorerResult` through `Score.result` to publish categorical values or `not_applicable`, explicit errors, reasoning, metadata, timestamps, and evaluator trace references:

```python
from products.posthog_ai.eval_harness.engines.types import ScorerResult
from products.posthog_ai.eval_harness.scorers.contract import Score

result = Score(
    name="answer_category",
    score=None,
    result=ScorerResult(status="ok", value=["correct"], reasoning="The answer matches the reference."),
)
```

The numeric `score` still controls existing local aggregates; `result` describes the offline outcome. Configure this example's scorer kind as `categorical`.
Scorer provisioning stays separate from uploading results, so publishing requires only the ingestion scope and does not create or modify scorer definitions.

## Signals pytest suites

The suites in `products/signals/eval/` keep their pytest runner and mocked infrastructure.
They publish completed metrics through `OfflineEvalPublisher` without running the pipeline or judges again.
Run them from the repository root:

```bash
pytest products/signals/eval/eval_grouping_e2e.py products/signals/eval/eval_scout_safety.py
```

The grouping suite has 111 input signals across 48 fixture groups; scout safety has 7 cases.
Each suite execution publishes one experiment: `signals/grouping-e2e` or `signals/scout-safety`.
Grouping records separate items for pipeline stages, generated reports, and aggregate statistics, so uploaded item counts exceed the input signal count.
Scout safety records one item per case and one aggregate item.
Use `--limit N` for a subset; the run metadata records the limit and checkout revision.

Both suites target project `2` and pin immutable scorer version UUIDs in
[`offline_config.py`](../../products/signals/eval/offline_config.py).
There are 16 grouping scorers and 3 scout safety scorers, reused across inputs.
Classification checks at different stages have separate scorers.
Per-report `group_recall` and aggregate `mean_group_recall` also stay separate.
Metrics that do not apply to an item's stage publish `not_applicable`.
Numeric definitions allow ARI in `[-1, 1]` and query cosine distance in `[0, 2]`.

Set `POSTHOG_OFFLINE_EVAL_API_KEY` with `offline_evaluation_ingestion:write` and optionally
`POSTHOG_OFFLINE_EVAL_HOST`, as for the SQL suite.
Missing or invalid configuration disables offline uploads with a message; upload failures also report a message without changing the eval outcome.
Successful uploads print the experiment URL.
Scout results upload before the existing assertion against unsafe payload leaks.
Each execution has a fresh experiment ID, so repeated runs do not overwrite one another.

`--no-capture` suppresses result uploads and trace capture.
`POSTHOG_PROJECT_API_KEY` and `POSTHOG_HOST` remain the separate trace-capture settings.
Runs appear in the offline experiments UI.

## MCP agent evals

The MCP agent evals in `products/mcp_analytics/` publish through `OfflineEvalPublisher` as a separate, explicit step.
Run the agent with `run_mcp_evals`, grade the report with `grade_mcp_evals`, then upload both reports:

```bash
export POSTHOG_OFFLINE_EVAL_API_KEY='your-secret-key'
python -m products.mcp_analytics.evals.offline_upload --report run.json --graded graded.json
```

`grade_mcp_evals` never uploads. It records a SHA-256 digest of the run file it graded.
The upload refuses a run file edited since grading, or a graded report whose trials are not the run's trials in the run's order. Grade the run again in either case.
Runs of scenarios drafted from recorded usage are refused unless `--allow-recorded-scenarios` is passed.
`--server-version` sets the experiment's application version and name, so two builds served from the same origin can be told apart. It defaults to the server origin.
The command exits nonzero whenever nothing was uploaded, including when the API key is not set, and prints the experiment URL on success.

Each trial becomes one item, with one result per grader (`expected_tools`, `tool_errors`, `judge`, `jev`). These scorers target project `2` with version UUIDs pinned in `offline_upload.py`.
Items include the scenario's request, the agent's answer and its tool call inputs, but not tool results. The answer can repeat what the server returned, so leave a run out when that data may not go to project `2`.
A trial whose MCP session failed (`mcp_error`) or whose model call failed (`model_error`) runs no graders and uploads as an error, so it does not count against the server's pass rate. A grader crash uploads as a `grader_failed` scorer error.

## Postgres experiment ingestion

The project API accepts offline experiment results.
The configured public suites call this API to publish completed scorer results.

Experiments and their items, results, and payloads belong to the exact project/environment in the request path.
Scorers and hosted datasets must belong to that same environment.
Parent, child, and sibling environments do not share experiment data.
Existing stored rows retain their current ownership.

Use the base path `/api/projects/{project_id}/ai_observability/offline_experiments/`.

| Method and path                   | Purpose                                                                              |
| --------------------------------- | ------------------------------------------------------------------------------------ |
| `POST /`                          | Create an experiment with a caller-generated UUID, name, and `started_at` timestamp. |
| `POST /{experiment_id}/upload/`   | Persist one or many results and their shared items in one transaction.               |
| `POST /{experiment_id}/complete/` | Check any declared expected counts and close the experiment.                         |
| `POST /{experiment_id}/fail/`     | Close an interrupted experiment without requiring expected counts to match.          |

Programmatic callers use a personal or project secret API key with `offline_evaluation_ingestion:write`.
Project secret keys grant these operations across their project.
Project admins need viewer access to grant dataset, evaluation, or AI observability read scopes, and editor access to grant their write scopes. Rotating a key checks the admin's current access to each of those resources.
In project key settings, grant **Dataset** (`dataset:read` or `dataset:write`) for datasets and items, **Evaluation** (`evaluation:read` or `evaluation:write`) for experiment reads and corrections, and **AI observability** (`llm_analytics:read` or `llm_analytics:write`) for scorers and trace reviews. Each write scope includes the corresponding read permission. Use a personal API key with `dataset:read` to create, check, or download a dataset export. Export files are private to the requesting user.
A project key needs `dataset:write` to call the `extend_retention` action. Reading a dataset or snapshot and using a revision in an offline experiment also refresh retention as part of normal use.

Datasets, items, and scorers identify the project key that created them. Dataset item history, dataset revisions, and scorer version history identify the key that wrote each version. A trace review identifies the user or project key that last saved it. The activity log records project-key scorer changes and trace review creation, edits, and deletion. When someone takes over or deletes a review last saved by a project key, the audit entry includes that key's public ID. When a project key clears a pending queue item, the trace review activity includes the removed item's ID even if the reviewer and scores stay the same.

Personal keys and logged-in users require evaluation editor access.
They also require viewer access to the dataset when linking a revision or adding hosted items, and viewer access to the scorer definition when adding results.
Missing and inaccessible references return the same validation error.
Exact retries still acknowledge previously accepted records after reference access changes; they neither read payloads nor create new records.
The ingestion scope grants neither stored payload reads nor scorer administration.
Public project tokens used for event capture cannot authenticate these operations.

Create scorers first, using the existing scorer API or UI, and pin their version UUIDs before submitting results.
Older and archived versions remain valid references.
The API validates numeric bounds and steps, boolean values, and categorical keys against the pinned configuration.
Numeric scores use finite binary64 values; step validation allows rounding error of at most one millionth of the configured step.

For example, this upload declares one item and its boolean result:

```json
{
  "items": [
    {
      "id": "00000000-0000-4000-8000-000000000001",
      "payload": { "input": "What is 2 + 2?", "output": "4" }
    }
  ],
  "results": [
    {
      "item_id": "00000000-0000-4000-8000-000000000001",
      "scorer_version_id": "00000000-0000-4000-8000-000000000002",
      "status": "ok",
      "value": true
    }
  ]
}
```

The version UUID above is a placeholder for a pre-existing boolean scorer version.
An additional scorer result can reference the same `item_id` without repeating its item declaration or payload.
Each upload carries the complete original item declaration. Use the update endpoints below to change an accepted item.
Missing payload properties and explicitly supplied JSON nulls remain distinct.

Responses acknowledge committed writes and return stable item/result IDs, original acceptance times, and `created` flags.
Retries with the same identities and content return the original records.
Changed content returns HTTP 409; an invalid entry rejects the entire request with HTTP 400.
Validation responses include an `errors` array with a `code`, `detail`, and `attr` for each detected failure.
Field paths use zero-based request positions, such as `results.99.value` for the 100th result's score.
The top-level `code`, `detail`, and `attr` describe the first error for compatibility.
Request shape and field validation run before dataset and scorer validation; correct the reported errors and resend the batch to reach the next stage.
Within dataset and scorer validation, all entries are checked before rejecting the batch, and no new items, results, or payloads are stored.
Do not generate replacement item UUIDs when retrying a request.

Numeric scores allow a small floating-point rounding tolerance at minimum and maximum boundaries, so `7 * 0.1` is accepted with `max=0.7`.
The tolerance is capped at four floating-point units, `1e-12` absolute, `1e-12` relative to a nonzero boundary, and one millionth of the configured step when present.
Zero boundaries use a unit scale to allow small residues from subtraction.
Values outside that tolerance remain invalid, and accepted values are stored as submitted.

Optional `expected_item_count` and `expected_result_count` declarations are fixed at experiment creation.
Completion compares them with accepted unique counts, including error, skipped, and not-applicable outcomes.
A mismatch returns HTTP 409 with the expected and accepted counts and leaves the experiment uploading.
Repeated closure to the same state succeeds; changing a terminal state returns a conflict.
Closed experiments accept exact retries, but reject new items/results.

Uploads allow at most 1,000 results, 1,000 item declarations, and 5 MiB of request data.
Each item payload is limited to 1 MiB; each result payload to 256 KiB; JSON nesting to 32 levels.
Each upload must contain a result, and every declared item must be referenced by a result in that request.
Requests exceeding the body limit return HTTP 413.
Per-caller and shared project limits allow 60 requests per minute and 1,000 per hour; HTTP 429 responses include retry guidance.
The shared project limits apply across the parent project and all its child environments, regardless of which credentials each request uses.
Uploads containing new reported results also check the shared AI observability billing quota before writing items, results, payloads, or usage.
While the quota is active, these uploads return HTTP 402 with code `quota_limit_exceeded`; exact retries remain available and add no usage.

The optional `run_source` accepts `ci`, `local`, `scheduled`, or null; empty strings are invalid.
For hosted datasets, set `dataset_revision_id` to the UUID of a hosted dataset revision when you create the experiment.
Each new item in that experiment must then set `dataset_item_version_id` to the UUID of an item version that is active in that revision.
Local and external datasets do not require hosted links; they can use the `*_identifier` fields instead.

Large payloads have separate storage and 30-day deadlines anchored to first acceptance.
Retries neither extend deadlines nor restore deleted payloads.
An hourly Celery sweep deletes payload rows past their deadline and marks their owners expired in the same transaction, preserving identities, results, summaries, and usage. Payloads remain readable until the sweep removes them.

### Composite item scorers

A scorer's `calculation` is either `reported` (the default) or `composite` and cannot change after creation.
Both use the existing numeric, Boolean, or categorical output configuration. Composites are available for offline items; manual trace reviews accept reported scorers.
Create a composite with `calculation: "composite"` and a versioned `composition`:

```json
{
  "expression": "(number(correct) + number(\"good\" in relevance)) / 2",
  "inputs": [
    { "alias": "correct", "scorer_version_id": "00000000-0000-4000-8000-000000000002" },
    { "alias": "relevance", "scorer_version_id": "00000000-0000-4000-8000-000000000003" }
  ]
}
```

The example averages a Boolean input and a categorical predicate into a numeric output.
Replace these placeholder UUIDs with exact input versions in the same environment.
Input values retain their raw meaning: `number(True)` is 1 and `number(False)` is 0, irrespective of the input's passing rule.
Categorical inputs are lists of category keys; use membership tests such as `"good" in relevance`.
Categorical outputs must contain distinct keys. Literal output keys and selection counts are checked when saving. Values that depend on input results are checked during ingestion; invalid results produce `composite_formula_error` and are excluded from category rates.
A categorical formula can return a key or list of keys, such as `"good" if correct else "bad"`.
Arithmetic operations round to 12 significant digits before further operations or comparisons, so floating-point residue does not turn an average of `0.7` values into a failure at a `>= 0.7` threshold.
Numeric composites use minimum and maximum bounds but do not accept a manual-scoring increment (`step`). Existing composite versions with an increment ignore it during calculation.

Request calculation independently for each item by uploading `item_id`, `scorer_version_id`, and `calculate: true`, without a value or result metadata.
`calculate` is only for composite scorers. For reported scorers, omit it or set it to false and supply the result.
All pinned inputs must already exist for that item or be included anywhere in the same HTTP request.
Using stored inputs requires evaluation and scorer read access in addition to ingestion access, including on retries.
Ingestion-only keys must include every input result in the same upload. Previously uploaded inputs may be resubmitted with their original values and metadata.
Missing inputs reject the whole request. Non-success input statuses propagate in this precedence: `error`, `skipped`, `not_applicable`.
An input error uses `composite_input_error`. Arithmetic errors or results outside the output configuration use `composite_formula_error`; valid reported results in the batch are still saved.
Each result acknowledgment includes its stored `status` and nullable `error_code`, on both initial uploads and retries. HTTP success means the upload was accepted; check each result's status to identify calculation failures without needing result-read permission.

The server computes during ingestion and saves the result with `input_result_ids` in composition input order.
Exact retries return the stored acknowledgment, including after closure. Composite requests and retries require current access to the composite scorer and every pinned input scorer, even when all input results are included in the upload.
Reported-score retries remain available after reference-access changes. New requests require an uploading experiment.
Results and formulas are never recalculated on read. Formula/input changes create a new composite version; old results keep their original configuration.
Reading a computed result or summary requires access to its composite and all pinned source scorers.

Omitting a composite means **not requested**, reflected by `not_requested_count` rather than `missing_result_count`.
Only successful computed results enter its mean and pass rate. All accepted composite outcomes count toward experiment completion's `expected_result_count`.
Computed outcomes do not add uploaded-result billing usage; reported inputs are counted once as usual.

Formulas support arithmetic (`+`, `-`, `*`, `/`), comparisons, membership, Boolean `and`/`or`/`not`, conditional expressions, and `number`, `min`, `max`, and `abs`.
Boolean-to-number conversion is explicit. Every configured alias must appear in the expression.
Line breaks are allowed within a formula. Limits are 16 reported inputs, 1,024 expression characters, 512 syntax nodes, and 16 levels of expression nesting. The node limit accommodates generated formulas with categorical passing rules, including the parser's operator and context nodes; length and nesting limits still apply.
The interpreter supports no arbitrary code, attribute access, indexing, loops, or I/O. Nested composites are not supported.

The scorer editor shows dependent composites before source changes. Input rows show pinned and latest versions with an explicit update action.
The dependent composite list supports search and tag filters across all matches, displays up to 50 results in a scrollable area, and shows the matching count when more results are available.
The API exposes `input_scorers`, `dependent_composite_count`, and list filters `calculation` and `input_definition_id` for the same workflow.
Each input includes its pinned version's configuration so the editor can restore default formulas without using newer scoring rules.
New source versions never update composites automatically.

The editor starts new composites with a formula that follows their output type: an average for numeric outputs, all inputs passing for Boolean outputs, or a passing/failing category for categorical outputs.
Boolean and categorical inputs use their pinned version's passing rule; numeric inputs use their raw value in averages and their passing threshold in all-pass formulas.
Categorical defaults respect the minimum selection count. When required passing categories or rules are missing, or the generated expression would exceed the length limit, the user must write a formula or adjust the scoring rules.
Automatic formulas follow input changes until the user edits the expression. Manual expressions, including an empty expression, are preserved until the user chooses **Use default formula**.
Input scorer selection supports search and tag filters, and version lists load automatically.
**Validate formula** calls `POST /api/projects/{team_id}/llm_analytics/score_definitions/validate_composition/` with `kind`, `composition`, and `config`.
This read-scoped operation checks formula syntax, input access, output type, and literal categorical outputs without creating a scorer or version. API callers may omit `config` to check syntax and types only. Runtime values and output bounds remain checked when results are calculated.
The MCP tool `llma-score-definition-validate` exposes the same validation with `llm_analytics:read` scope.
It is gated by `ai-observability-composite-validation`. Enable this flag only after the backend validation route is deployed in every target environment.
MCP preserves omission of `calculate` on reported uploads so they remain compatible with the previous backend during rollout.
MCP agents can create and version composites through the scorer tools, then request per-item calculations through `llma-offline-experiment-upload` with `calculate: true`.

SDK integrations must send `calculate: true` in composite result declarations.
When chunking bulk uploads, keep composites and their inputs in the same request, or use credentials with result-read access to calculate from inputs uploaded in earlier chunks.
Receipts follow transmitted order. Retrying a failed chunk must preserve its item IDs, scorer version IDs, and request content.
This extends the ordinary-result status/value contract only for explicit composite calculation requests.

### Product usage events

The API reports these product usage events after the database transaction commits:

| Events                                                                                                               | When they fire                                                                                                                                                 |
| -------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `llma offline experiment created`                                                                                    | An experiment is first accepted.                                                                                                                               |
| `llma offline experiment results uploaded`                                                                           | A batch accepts new items or results. `created_item_count` and `created_result_count` exclude retries.                                                         |
| `llma offline experiment completed`, `llma offline experiment failed`                                                | An uploading experiment changes to the corresponding terminal state. Repeated closure emits no event.                                                          |
| `llma dataset created`, `llma dataset updated`, `llma dataset archived`, `llma dataset restored`                     | A dataset is created or changes. Updates include `changed_fields`; unchanged updates and repeated archive/restore requests emit no event.                      |
| `llma dataset item created`, `llma dataset item updated`, `llma dataset item archived`, `llma dataset item restored` | A new item version is accepted. Events include item and dataset IDs, version and dataset revision; restoration also includes the requested `source_version`.   |
| `llma dataset export requested`, `llma dataset export downloaded`                                                    | An export starts successfully or its content is served. Events include the export ID and pinned dataset revision. Each successful download request is counted. |
| `llma scorer created`, `llma scorer updated`, `llma scorer version created`                                          | A scorer is created, changed, or versioned. Archive and unarchive use `llma scorer updated` with `archived_new_value`.                                         |

Events include the acting user or service principal, project groups, and request context.
Experiment lifecycle events include dataset source, run source, status, and expected and accepted counts.
Dataset source is classified as `posthog` for hosted revisions, `external` for a supplied external source, or `unknown` when omitted; the original source string is never captured.
Dataset and experiment usage events exclude input, output, reasoning, metadata values, and resource names.
Rejected requests, unchanged item updates, and exact ingestion retries emit no success event.
Quota rejections emit `llma dataset limit reached`. Its `resource`, `current_count`, and `limit` properties
identify the count or byte limit that blocked the write. Project groups identify affected projects.
Dataset and experiment reporting failures are logged without failing successful API operations.

Frontend controls use `data-attr` for autocapture action matching.
Dataset row actions retain their existing resource-specific `data-attr` values and have stable `data-attr` values on their menu wrappers for aggregate matching.
Existing `llma` event names and attributes remain unchanged so saved actions and dashboards continue to match.

### Durable usage recording

Newly accepted reported Postgres results produce durable `OfflineEvaluationUsageLedger` entries.
Each upload transaction that inserts reported results writes one entry with a quantity equal to the number of new reported results, including error, skipped, and not-applicable outcomes. Computed composite results add no ledger quantity.
Results, payloads, and usage commit together; a ledger write failure rolls back the upload.
Retries of retained results add no usage, including retries split or regrouped into different requests.
Mixed uploads count only new results, and changed content still returns a conflict.

Each entry stores the environment's team ID, the owning organization's ID at acceptance, the experiment ID, and the same server acceptance timestamp as its new results.
These identifiers are stored independently of the product records, so deleting results, experiments, or their owners does not remove ledger entries.
Moving a project to another organization does not rewrite historical attribution.

Recording begins with newly accepted results after deployment; there is no historical backfill, compaction, or ledger cleanup.
The ledger has no editing API, admin registration, or production update/delete path.
The database enforces positive quantities and result identity uniqueness; experiment row locks serialize overlapping uploads, and database transactions include results, payloads, and the ledger write.
Independent scalar identifiers prevent product deletion cascades from deleting usage.
`editable=False`, environment scoping, and server-assigned fields are application protections, not database immutability: privileged SQL and ORM bulk updates/deletes can still change the ledger.

Retry deduplication uses retained result identities, not the batch ledger. Payload expiry preserves these identities.
While an experiment is uploading, submitting a deleted item or result again creates it anew, even when the submission is an exact retry.
Each recreated reported result counts as another usage unit. Computed composites add no usage. Once the experiment closes, it rejects uploads that would recreate deleted data.

### Updating and deleting offline evaluation data

Use these paths below `offline_experiments/{experiment_id}/` in the project's AI observability API.
They work on uploading, completed, and failed experiments.

| Path                           | PATCH                                                                                                                                                            | DELETE                                                                                                   |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `items/{item_id}/`             | Change the case key, trial, model version, or application trace ID.                                                                                              | Remove the item, its results, and their payloads.                                                        |
| `results/{result_id}/`         | Change a reported status, score value, or error code. The server recomputes requested dependent composites in the same transaction, using their pinned formulas. | Remove the result, its payload, and its dependent composites. Deleting a composite preserves its inputs. |
| `items/{item_id}/payload/`     | Set one or more top-level item payload fields.                                                                                                                   | Remove the stored item payload.                                                                          |
| `results/{result_id}/payload/` | Set one or more top-level result payload fields.                                                                                                                 | Remove the stored result payload.                                                                        |

Read the item's, result's, or payload's `revision` first. Include it in the PATCH body or the DELETE query string.
A successful PATCH returns the current revision. A successful DELETE returns HTTP 204. A stale revision returns HTTP 409.
If a reported score already has the requested status, value, and error code, its revision and score timestamp stay the same. This also preserves the timestamps of its dependent composites.
Correcting only the error code advances the result revision and preserves the score timestamp. Its dependent composites keep their scores, revisions, and timestamps.
For example, PATCH a reported result with `{"revision": 0, "status": "ok", "value": false}`.
For payload edits, use `{"revision": 0, "payload": {"output": null}}`. Omission preserves a field, while JSON null sets it to null.
An item and its payload share a revision, as do a result and its payload.
Adding, editing, or deleting a result on an existing item also advances the item revision, as does editing or deleting a result payload. If another writer makes one of these changes after you read the item, read it again before deleting it.
Recreating an item starts it at a higher revision than its deleted copy. A delayed edit or delete using the old revision returns HTTP 409.

Corrections require `evaluation:write`. Result operations and item deletion also require scorer read access. Human callers need evaluation editor access and access to the affected scorers and composite inputs.
MCP marks all four updates as destructive because they can overwrite stored data. The CLI requires `--confirm` for these updates. Deletes are available only through the direct API.
An ingestion-only key can still acknowledge an original upload after an edit. That retry returns the original outcome.
Calculating a new composite from an edited input, or retrying that calculation, requires stored-result read access.

The 30-day window starts at the owner's original acceptance time, even if its first payload arrives later. Recreating a hard-deleted item or result starts a new window for that record.
An edit cannot extend the deadline or restore a deleted or expired payload.
Only a stored payload can be deleted. If it was never provided, already deleted, or removed by retention, DELETE returns HTTP 409 (`payload_unavailable`) and preserves the revision. A first payload can still be added within the original window.
Explicit payload deletion returns a `deleted_at` timestamp on payload reads. A score can still change after its payload expires.
Changing an item's input, output, or expected output leaves its reported scores in place. Item results and result cells expose `is_stale`, which the inspector uses to identify scores that predate the change.
The API compares the item edit time with the score's latest status or value change, its reported evaluation time, or its upload time, in that order. A composite uses the oldest of its input score times.

Current summaries and scorer history reflect updates and deletes. Closed experiments retain their closure time and the counts acknowledged at closure.
Completion of an uploading experiment checks the items and results still present. Updates, recomputation, and deletion do not change billed usage.

### Usage reporting and shared AIO meter

The `organization usage report` exposes:

| Property                                 | Meaning                                                                                                |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `ai_ingested_event_count_in_period`      | Billing-eligible ingested AIO events, preserving wallet-billed gateway and sponsored-event exemptions. |
| `ai_offline_eval_metric_count_in_period` | Sum of eligible offline ledger quantities accepted in the reporting window.                            |
| `ai_event_count_in_period`               | The sum of the two components.                                                                         |

Organization reports include the same breakdown in each `teams` entry, including existing environments that have moved. A moved environment can appear under both organizations, with only the usage attributed to each.
`team_count` continues to count live billable teams; historical entries do not increase it.
The existing `ai_event_count_in_period` → `llm_events` contract remains the shared AIO meter. Reporting does not deduct the standard 100,000-unit monthly allowance or determine prices or custom allowances; billing owns those calculations.

The `llm analytics usage` event adds `ai_offline_eval_metric_count_in_period` from the same offline ledger aggregation. Its existing `ai_metric_count`, event-type analytics, traces, costs, tokens, and dimension breakdowns remain ClickHouse-derived. Billing-eligible ingested counts and combined billing totals belong to the organization usage report; analytics reporting does not run an additional billing scan.

`get_offline_evaluation_usage` performs database-side `SUM(quantity)` grouped by the stored organization and environment, with `accepted_at >= period_start AND accepted_at < period_end`.
Eligibility follows current team records, like ingested AI events: deleted teams, demo teams, and teams in internal-metrics organizations are excluded. The stored organization must also still exist and not be internal-metrics.
The ledger retains all accepted usage; reporting applies these exclusions without recording a separate eligibility field.
It uses timezone-aware UTC windows and never counts ledger rows or current results.
Scheduled daily reports and current-day quota refresh query the offline ledger with midnight-to-midnight windows, including the final microsecond of the day.
The exclusive day end applies only to the offline ledger query; shared report metadata and other usage queries retain their existing windows.
The existing acceptance-time index supports the range filter. Team and organization eligibility use SQL subqueries in the same aggregation query. Only grouped totals reach Python; there is no query per metric, team, or organization.

Celery and Temporal compose offline quantities after selecting the ingested counter source, so source switching and shadow comparisons remain about ingested events only.
Temporal queries the ledger in its aggregation activity before emitting chunks; existing query files and activity inputs need no new serialized counter.
Offline-only organizations reach the normal delivery path when they have eligible usage. Stored attribution can include an organization whose team has since moved elsewhere.
Deleted teams' usage is omitted from newly generated reports, even though its ledger entries remain. Deleted organizations are also omitted; no customer or organization is recreated.

Current-day quota refresh adds eligible offline usage to `llm_events.todays_usage` by the stored organization, using the same current-team exclusions.
It leaves the prior-period `usage` received from billing intact. Ledger failures abort before quota updates or report delivery, allowing existing retries without publishing an incomplete total.
Organizations included only through offline usage are read in bounded, buffered pages so database connection cleanup between quota batches cannot interrupt the scan.
Reports are absolute totals: rereading an unchanged window does not consume or modify ledger entries. Existing analytics dispatch claims and already-reported checks still apply.
Separately scheduled reports can observe different late-arriving data; identical windows and ledger snapshots produce matching offline metric totals.

### Deployment

Offline usage reporting uses the requested reporting window without a separate charging-start date or activation setting.
The reporting integration uses the existing ledger schema without an additional migration.
Temporal computes the offline ledger's exclusive day end inside the aggregation activity.
The shared workflow window and already serialized reports are unchanged.

## Dataset retention

Datasets expire after inactivity: 90 days for active datasets and their current revision, and 30 days for archived datasets and historical revisions. Creating a dataset starts its first retention period. Archiving or restoring a dataset restarts its period, and replacing the current revision starts a new 30-day period for that historical revision. Existing data gets a full period from the retention migration, rather than being judged by its creation date.

Opening a dataset, reading its items through the UI or API, editing it, exporting it, and using it in an offline evaluation count as use. Reading a particular snapshot refreshes that revision and its dataset; it does not refresh unrelated historical revisions. Reading item version history preserves the returned item versions. Dataset lists, revision lists, and export status polling do not refresh usage.

Usage is recorded in Postgres at most once per 12 hours per resource on read paths. Requests with a recent timestamp do not issue a usage write. Expiry includes an extra 12 hours so coalescing cannot shorten the promised inactivity period. Usage writes and cleanup lock the same dataset row; cleanup rechecks eligibility under that lock. Uploading experiments protect their referenced snapshots while snapshot use is within the 30-day history window, including the 12-hour margin. Uploads of new items or results refresh usage, as does closing an experiment. An abandoned upload cannot protect an unused snapshot indefinitely.

The hourly cleanup marks expired datasets and snapshots unavailable before deleting item versions in bounded batches. A version is removable only when no retained snapshot needs it, it is not the item's current version, and it has not been read recently. Archive markers follow the same rule so pruning cannot make an archived item reappear. Expiring a whole dataset immediately releases its name for reuse and eventually removes all its item versions, items, and revisions. Names remain unique across active and archived datasets that have not expired. Completed experiments, evaluation items, scores, scorer versions, and usage ledger rows remain; optional dataset foreign keys become null in bounded batches while their provenance identifiers remain intact. Versions and revisions are deleted only after their references have been detached. Completed evaluation reads do not keep source datasets alive.

A failed dataset cleanup rolls back its content changes but preserves its attempt timestamp, so later candidates can still be processed. The next sweep rotates past the failed dataset before retrying it. Task time limits still stop the sweep. Cleanup reports failed dataset counts and uses `completed_with_errors` when it finishes with individual failures.

Dataset and revision responses expose `expires_at` and `expiring_soon`.
The datasets UI shows a compact warning in the final seven days, with a link to [dataset data retention](https://posthog.com/docs/ai-evals/datasets#data-retention).
Expanding it shows a paginated list of accessible datasets or older revisions across the project, including archived datasets, independent of the main list's filters and page.
The latest revision is covered by its dataset and is not counted again as an older revision.
Listing this retention information does not refresh usage.
**Extend** resets the dataset's retention clock, or the selected revision's clock and its dataset's clock, without changing contents or archived status.
Explicit extensions bypass read coalescing, and have the same read access requirements as opening the resource.
Unrelated older revisions keep their own deadlines.
Dataset and revision links open in a new tab; reading their contents refreshes retention as usual, and returning to the list refreshes the warning.
Changing the main list's filters or page does not refresh the retention warning.
If a background check fails, the last known warning remains; an expanded warning offers a retry and labels its deadlines as the last known values.
Successful extensions show the expiry date returned by the server.
The deadline is the earliest cleanup eligibility time, not a promise of immediate deletion.
Entries past that deadline but not yet expired are labeled **Eligible for deletion** and can still be extended; already expired data cannot be restored this way.
Cleanup emits a `dataset retention run` event with expiry and deletion counts, duration, completion status, and whether the time budget was exhausted.

Staff can pause or resume cleanup in the **AI observability** tool of PostHog Admin (`/admin/console/tools/ai-observability/`). The `AI_OBSERVABILITY_DATASET_RETENTION_ENABLED` instance setting defaults to enabled and applies separately to each region. Disabling stops both new expiry and unfinished deletion; a running sweep checks the setting before each dataset and finishes its current dataset before stopping. Re-enabling resumes the hourly schedule. Disabling does not restore deleted content or make already expired datasets available. Successful expiry/deletion logs include the team and dataset IDs after the transaction commits, and setting changes log the staff user and old/new state.

Candidate selection skips expired revisions that are retained only for shared versions or evaluation provenance, while continuing unfinished version and reference deletion. HogQL's `system.datasets` and `system.dataset_revisions` expose `expired_at`; queries must check the dataset and requested snapshot are available. Do not filter out a version solely because its introducing revision expired: retained snapshots can still need that version. HogQL queries and listing metadata do not refresh usage.

## Resource tags

Datasets, stable scorer definitions, and offline experiments use the shared project tag vocabulary.
Tags belong to the resource, not to dataset revisions or scorer versions, and do not propagate between linked resources.
Their list and detail responses include `tags`. Dataset and scorer creation and updates accept a `tags` array.
Use `PATCH /api/projects/{project_id}/ai_observability/offline_experiments/{id}/` with `{"tags": ["quality", "production"]}` to replace experiment tags. Both key types require `evaluation:write`. Personal keys also require evaluation editor access.
Omitting `tags` preserves existing assignments, including an empty experiment PATCH body; sending `[]` clears them. Names are trimmed and lowercased, with up to 100 tags of at most 255 characters each after normalization.
Saving unchanged scorer tags preserves the update timestamp and does not emit a scorer update event.
Removing the last assignment of a tag removes it from the shared project tag vocabulary.

All three list APIs accept `tags` as a JSON-encoded array of up to 20 names and `tag_match=any` (OR, the default) or `tag_match=all` (AND).
For example, `?tags=%5B%22quality%22%2C%22production%22%5D&tag_match=all` finds resources with both tags, including resources with additional tags.
Filters apply before pagination; an empty array disables tag filtering. MCP list tools expose the same parameters, and update tools can replace tags.
Assignments use the shared generic tagged-item relation. List queries use correlated existence checks and batch tag loading, so multiple matching tags do not duplicate rows or add a query per resource.
Each save inserts normalized tag names in sorted order to prevent deadlocks when concurrent workers create the same tags.

The three tables have a Tags column before the timestamp columns, showing up to two tags with remaining tags in an overflow popover and a control to edit assignments.
Tag filters are included in the URL and remembered separately per resource type, project, and user in browser storage. Changing tags or their match mode resets table pagination.
Explicit URL filters take precedence over remembered filters, including `tags=[]` to clear them.
On the offline overview, the top-level tag selector filters both the recent experiments table and score trend charts.
Scorer history supports the same tag filters through its UI, API, and MCP tool, including comparison periods. Its tables show experiment tags without editing controls.
Experiment views share remembered tag filters, while explicit URL filters take precedence.
Opening scorer history from an experiment clears remembered tag filters so they cannot hide that experiment.

## Postgres experiment reads

The offline UI uses these APIs. The configured SQL pilot, Signals and MCP agent eval suites publish results here.

The following GET paths are relative to `/api/projects/{project_id}/ai_observability/`:

| Path                                                               | Response                                                                             |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| `offline_experiments/`                                             | Experiments, run context, lifecycle state, and counts.                               |
| `offline_experiments/{experiment_id}/`                             | One experiment, regardless of list date filters.                                     |
| `offline_experiments/{experiment_id}/items/`                       | Item metadata, payload availability, and optionally selected scorer-version results. |
| `offline_experiments/{experiment_id}/result_cells/`                | Result cells for fixed item and scorer-version identities.                           |
| `offline_experiments/{experiment_id}/items/{item_id}/`             | One item's metadata and payload availability.                                        |
| `offline_experiments/{experiment_id}/items/{item_id}/results/`     | The item's results with pinned scorer configurations.                                |
| `offline_experiments/{experiment_id}/items/{item_id}/payload/`     | Shared input, output, expected output, and item metadata.                            |
| `offline_experiments/{experiment_id}/results/{result_id}/payload/` | One result's reasoning, error details, and metadata.                                 |
| `offline_experiments/{experiment_id}/scorer_summaries/`            | Summaries grouped by exact scorer version.                                           |
| `offline_scorers/{definition_id}/history/`                         | Experiment summaries for one stable scorer definition.                               |

Reads accept logged-in sessions, personal API keys, and project secret API keys.
Experiment and item metadata, including shared item payloads, require `evaluation:read`. Human callers need evaluation viewer access.
Results, result payloads, summaries, history, and scorer filters also require scorer read access. Human callers need viewer access to the corresponding scorer definitions.
An upload-only credential cannot read stored results or payloads.
Reads allow 600 requests per minute and 6,000 per hour per caller, with shared project limits of 3,000 per minute and 30,000 per hour.
These limits are separate from ingestion so fetching individual payloads does not consume the upload budget.
The shared read budget includes child environments of the same parent project.

Experiment responses expose `accepted_item_count` separately from `visible_result_count`, `visible_scorer_definition_count`, and `visible_scorer_version_count`.
Visible counts include only authorized scorers and are marked with `result_count_scope: "authorized"`.
For keys without scorer read access, these three counts are null and `result_count_scope` is `"unavailable"`.
Declared expected counts remain caller-supplied totals, so they are not a measure of the reader's visible result coverage.
Missing and inaccessible scorer references produce the same response.

Paginated responses contain `count`, `next_cursor`, and `results`.
Use `limit` to request between 1 and 100 rows; the default is 50.
Pass `next_cursor` back as `cursor`, keeping the same filters, to continue.
Unsupported filters, duplicate query parameters, and selections over the limit return HTTP 400.
Experiment and history ordering follows execution time with stable identity tie-breakers; server receipt times remain separate fields.
Uploading experiments can change between requests, so their pages are a live view.

Experiment lists and scorer history support execution-time filters (`date_from`, `date_to`), name search (`search`), run source, lifecycle states (`statuses`), suite key, dataset source and identifiers, application/model/prompt versions, and exact scorer versions.
Experiment lists also accept `scorer_definition_id`; history uses the scorer definition in its URL and rejects that query parameter.
The date range includes `date_from` and excludes `date_to`; `statuses` accepts comma-separated `uploading`, `completed`, and `failed` values.
Use `run_source=not_specified` to select runs without a source.
Experiment lists include all lifecycle states by default; scorer history includes completed experiments unless other states are selected explicitly.
Filters use retained identifiers and continue to work after linked resources are deleted.

Item pages can include result cells for up to 20 comma-separated `scorer_version_ids`.
The page's `scorer_versions` list contains each selected, accessible version's metadata and configuration once, including versions with no results on the page.
Item result cells link to that list with `scorer_version_id`.

For a matrix with more than 20 scorer versions, fetch an item page once, then call `result_cells/` with its fixed `item_ids` and batches of `scorer_version_ids`.
Both lists are required; requests allow up to 50 distinct item UUIDs and 20 distinct scorer-version UUIDs.
The response includes scorer metadata and existing result cells, without payloads.
An absent cell is a missing result only after its batch resolves successfully.
Items must belong to the requested experiment and versions must be visible to the caller in the same environment.
Version selection preserves unscored items, which have missing cells.
Use the paginated item results endpoint to inspect additional versions; it includes full scorer metadata and configuration on each result.
List and summary endpoints do not load input/output or reasoning payloads.

## Scorer versions and summaries

Discover immutable versions through `GET /api/projects/{project_id}/llm_analytics/score_definitions/{definition_id}/versions/`.
Retrieve a specific version at the same path followed by `{version_id}/`.
These operations use the existing scorer read permissions and include historical versions without recent results.
Archived scorers remain addressable, including their versions and offline history, while default scorer selection excludes them.
Creating another version with an unchanged configuration remains supported.
Scorer configurations can optionally define which values pass:

- Boolean `true_is_failure: false` makes true pass; `true_is_failure: true` makes false pass. Omitted or null polarity defaults to true passing.
- Categorical `passing_rule` contains `categories`, a list of configured category keys. Every selected category must be included for a result to pass. Single-select rules require at least one passing category; a multi-select rule may have an empty list, making all accepted results fail. Offline results still require a nonempty selection. Omit the rule or set it to null for neutral scores.
- Numeric `passing_rule` contains `operator: "gte"` (at or above) or `operator: "lte"` (at or below), and a finite `threshold` within the scorer's configured bounds. Omit the rule or set it to null for neutral scores. Thresholds need not align with the input step.

Passing rules classify accepted scores; a failing score still has execution status `ok`.
Each immutable version keeps its own polarity and rule. Changing a scorer creates a new configuration version without reinterpreting historical offline results or saved manual review snapshots.
Numeric scorers without a passing rule remain neutral. The editor always offers a passing value for boolean scorers and persists the default polarity when saving a configuration.

For item scorers, experiment summaries and scorer history aggregate all matching results independently of item pagination or payload availability.
For experiment scorers, history returns one row per run pinned to the requested definition and version filters. Each row has a null `summary` and exposes the calculated value or its unavailable status in `experiment.experiment_score`.
Opening an experiment scorer's history from the scorer editor shows all its versions. Following the link from a run selects its pinned version.
Different scorer versions remain separate, even when their configurations match.

| Kind        | Summary                                                                                |
| ----------- | -------------------------------------------------------------------------------------- |
| Numeric     | Mean of successful values and the successful sample count.                             |
| Boolean     | True and false counts, with the true rate among successful results.                    |
| Categorical | Counts and rates per key from the pinned version, including keys with no observations. |

Boolean scorers and numeric or categorical scorers with a passing rule also return `pass_count`, `fail_count`, and `pass_rate`.
The rate divides passing results by successful results, excluding errors, skipped, not-applicable, and missing results.
Numeric pass counts evaluate each result against the threshold, independently of the mean.
Without successful results, boolean scorers and numeric or categorical scorers with a passing rule return zero pass/fail counts and a null rate. Numeric and categorical scorers without a rule return null for all three fields.

Multiple-selection category rates divide by the successful result count and can add up to more than 100%.
Error, skipped, and not-applicable outcomes are counted separately and excluded from value summaries.
No successful results produces a null mean or rate.
Missing results among observed items are reported separately and do not indicate how many entirely absent items were intended.
Each repeated trial contributes one item; summaries also expose case and trial coverage without applying per-case weighting.
Numeric increases do not imply better quality unless that meaning is established by the pinned scorer configuration. Boolean true passes by default unless the pinned version sets `true_is_failure: true`.

## Reading payload availability

### MCP access

The `llma-offline-experiment-*` and `llma-offline-scorer-history` MCP tools expose
these reads and the create/upload/complete/fail lifecycle. Lifecycle tools record externally
computed results; they do not execute evaluators. Scorer configuration remains on
the existing `llma-score-definition-*` tools, with `version-list` and `version-get`
for immutable version discovery. Version tools use the existing scorer permissions.

Read tools remain available to SQL-first consumers because their curated responses
preserve scorer access controls, immutable configs, and full-run aggregation rules.
Pagination preserves `count`, `next_cursor`, and shared `scorer_versions`. MCP list
tools default to 20 rows. Metadata reads require `evaluation:read`; score reads and
scorer filters also require `llm_analytics:read`. Ingestion uses
`offline_evaluation_ingestion:write` and does not confer read access.

The item/result `payload-get` tools use generated handlers and return the full stored
JSON object in `data`, with the API's availability metadata. Unavailable payloads
return `data: null`. These reads are not paginated; agents should inspect summaries
and item metadata first, then fetch payloads only for relevant cases. Large payloads
can consume substantial context or be truncated by the client. Payloads and other
user-authored records are wrapped as untrusted reference data.

The published `analyzing-offline-evaluations` skill describes comparable cohorts,
coverage-aware interpretation, case drill-down, and result publication. The legacy
event-backed experiment-items endpoint is not exposed by these tools.

### Availability states

Items and results expose their own `payload_state` and `payload_expires_at`.
Payload detail responses include `available` and `data`, preserving omitted properties, empty objects, and explicit JSON null values.
`not_provided` means the caller omitted the payload; `expired` means it was removed while its owner was retained.
An unavailable payload has null `data`, while durable identities, results, and summaries remain readable.

Passing the deadline makes a payload eligible for cleanup. It remains available until an hourly sweep removes it; delayed runs or a backlog can extend availability.
The sweep processes at most 20 batches of 500 candidates per payload type, alternating item and result payloads, with a three-minute work budget checked before each environment transaction. Each environment's batch commits independently; retries and overlapping runs are safe. Existing overdue payloads are included, and a backlog drains over subsequent runs.

Each run emits `offline evaluation payload retention run` using scoped capture, including empty runs and handled failures. Properties include `run_id`, `status`, `batches` (committed environment batches), `item_payloads_expired`, `result_payloads_expired`, `payloads_expired`, `budget_exhausted`, and `duration_seconds`. Counts reflect committed work, and the same properties are logged. Event delivery is best-effort; a hard-killed worker cannot emit its completion event.
The event also reports `item_payload_bytes_deleted`, `result_payload_bytes_deleted`, and their sum, `payload_bytes_deleted`.
The dataset cleanup event, `dataset retention run`, reports `payload_bytes_deleted` for removed item versions, summing their input, expected output, source output, and metadata fields.
Both measure the byte length of PostgreSQL's JSON text representation immediately before deletion and count only committed deletions.
SQL null fields contribute zero; JSON null values and empty objects include their serialized bytes.
These totals exclude indexes, row overhead, and storage compression, and do not measure disk space reclaimed by vacuum.
Byte telemetry starts when these properties are deployed; older events without the properties cannot be treated as zero-byte deletions.
Both cleanup events send aggregate run metrics to the US analytics project, retaining the deployment region in the `region` property.
The events contain no customer payloads or customer identifiers. Filter by `region` for separate US and EU monitoring.
EU history in the US project starts when centralized reporting is deployed; earlier EU events remain in the EU project.
Expired input/output is not reconstructed from linked datasets or traces, and missing links do not prevent experiment reads.
Opening those resources requires their own permissions.

## Inspecting offline results

Open **Evaluations → Offline evals**. The **Experiments** tab opens by default and shows the newest experiments and chosen score trends.
**Datasets** opens the dataset list on the same page with `tab=datasets` in the query string.
MCP-generated dataset-list links retain this tab selector.
Existing `/ai-evals/datasets` and `/llm-analytics/datasets`
links redirect there, preserving filters and pagination. Dataset creation and detail pages live at
`/ai-evals/evaluations/offline/datasets/:id`, within the Offline evals navigation. Both legacy dataset
detail routes redirect there, preserving item deep links, revisions, tabs, filters, and hashes.
The Evaluations heading and navigation stay in place on dataset creation and detail pages. Dataset items appear
directly in the detail view; **Details** opens the dataset metadata without replacing the items table.
The back arrow beside the dataset name returns to the list and preserves its filters, including after creating a dataset.
Creation and editing actions appear below the dataset form. Switching from Experiments to Datasets clears
experiment search and filters and restores the saved dataset tag selection.
When Datasets is disabled, its tab stays disabled and direct list links show an availability message.
The chevron beside **Score trends** collapses or expands the charts. It starts expanded and remembers
your choice in local storage. Charts load on the first expansion if the page opens collapsed, and
keep their data when collapsed and expanded again. Refresh or a filter change updates loaded charts.
A shared time range, run source, and upload state filter applies to both the score charts and the experiment list.
The overview starts with the last 30 days and all upload states. Uploading and failed runs can show partial score summaries.
Projects without experiments show a full setup screen with example results and a link to the offline evals guide;
a filter with no matching experiments keeps the overview available. The offline evaluations description and tabs
stay visible on both the experiments and datasets setup screens.
Datasets, suites, and traces are optional context and are not required to display an experiment.
The recent experiments table shows the name, tags, source, experiment score, upload state, author, and execution time.
The experiment score column appears when at least one listed run has an assigned scorer. Hover over or focus a score to see the item scorer versions for each formula input.
When an input uses multiple versions and the formula requires a single version, the experiment score shows “Not calculated”. Hover or focus it to see which versions were used.
Hover over an experiment name to see its item, result, and scorer counts.

**Choose scores** selects and orders item and experiment scorers above the experiment list.
Experiment scorers show the pinned result for each run. Numeric cards chart those results by version.
Boolean and categorical cards list the three most recent run outcomes. Open the scorer history to see the remaining runs.
When no scores are selected, the overview selects up to three from recent completed experiments, falling back to available scorer definitions.
These choices are stored in local storage, scoped to the user and exact project/environment, and persist in that browser.
Shared URL selections and dates take precedence for that view without replacing saved choices until the user saves a customization.
The shared date picker supports presets, custom ranges, and all time.
History pages are bounded; each overview card loads at most five pages of 100 experiment/version results. The scorer history shows how many matching points are loaded.
Overview cards show the loaded count and date span when history is incomplete, and explain that earlier experiments and scorer versions may not be shown.
Different scorer versions retain their pinned configurations and are not averaged together.
Overview charts show each loaded scorer version as a separate series. Arrows browse version summaries without changing the chart.
For item scorers, the card summary aggregates the loaded experiments in the selected period for the selected scorer version, using the same history points as the chart. When history is partial, summaries cover only those loaded experiments.
Numeric means are weighted by successful result counts; boolean and category rates pool their counts across successful results.
Boolean charts show the passing rate, with true passing by default when polarity is omitted.
Numeric charts show the mean and the configured threshold with faint passing and failing regions. On item scorer overview cards, the threshold follows the selected version and its label includes the version number. The chart retains every version's series and color.
Summaries and tooltips show actual passing and failing counts separately from numeric means. Pooled passing rates divide total passing results by total passing plus failing results.
On an experiment, the experiment score and item score summaries share one section. Scorer names open version-specific history in a new tab.
Item summaries show compact bars for rates and bounded numeric means. Each category has its own rate and the first three are visible by default.
Experiment scores with a passing rule show a green check or a red cross. Numeric mean bars are green when the mean passes and red when it fails. Hover or focus the value to read the verdict.
Percentage displays use at most two decimal places across summaries, charts, and tooltips. Numeric scores and means normally use six significant digits, retaining more precision when rounding would change their passing verdict. Numeric tooltips and threshold labels show the exact value.
On item scorer cards, the main metric appears beside the title. Categorical cards show the most frequent category and offer a popup with every category rate.
Passing and failing counts share a line with the distinct experiment count and scored item count. The item count equals passing plus failing results when a passing rule applies; otherwise it counts successful results. The experiment count includes experiments without successful scores.
Output types sit beside scorer titles, and neighboring charts use different colors from the theme palette.
Points are connected chronologically with smooth curves within each version and metric. Click a scorer title to open its history.
Hovering over an overview chart shows a shared vertical guide at the same execution time across the other score charts.
With a bounded date range, every chart uses that range, so the guide appears on each chart, including charts with different experiment dates.
With all time, the charts share a range from the earliest loaded result across the selected scorers to the common end time, including versions outside the currently displayed one.
The shared guide stays aligned on sparse charts, including charts with a single result.
Short date ranges show time-of-day labels, and short period comparisons show elapsed durations instead of rounded days.

Select 2 to 50 experiments in the experiments list and choose **Compare experiments** beside the search field to see their scores side by side.
Scroll horizontally to see more runs. The measure column stays in view, and you can search the baseline picker by experiment name.
Choose **Back to experiments** to adjust the selected runs. Comparisons with more than 20 scores show the scores in pages and keep the item counts and datasets on every page.
If a run cannot load, the comparison lists it alongside the available results. Retry failed runs or choose an available baseline to compare score changes.
Each row represents one pinned scorer version. **Shared scores only** shows the versions present in every selected run.
Runs can have different item scorers and can omit the overall experiment score.
Numeric means and boolean pass rates show the difference from the selected baseline for that version.
Categorical item scorers show each category's share. When the version defines passing categories, the row also shows the pass rate and its change in percentage points. For a multi-select result, every selected category must belong to the passing set.
Higher pass rates are better. For numeric means, the pinned passing rule determines whether an increase or decrease is better.
Hover over a score bar or focus it with the keyboard to see the pinned passing rule. Numeric bars show whether the mean meets the threshold, boolean bars show how many scored items passed, and category bars show how many scored items include that category.
Numeric item scorers without a passing rule show a neutral difference.
Overall experiment scores can also be compared when both runs produced a result from the same formula version with a passing rule. Numeric formulas show the signed score difference in the direction defined by the rule. Boolean and categorical formulas show whether the run now passes, now fails, or kept the same verdict.
The overall value shows its passing verdict separately from its change against the baseline. Distinct numeric results that round to the same label show their full precision.
These are whole-run aggregates, so check the dataset revision and coverage when the runs contain different cases or numbers of trials.
Experiment names, scorer names, and coverage counts open in a new tab so the comparison stays open.
For runs linked to a hosted dataset revision, the dataset label also opens the dataset in a new tab.
Select a scorer name for its pinned version's history, or a coverage count to inspect that scorer's items in the experiment.
The comparison URL preserves the runs, baseline, and shared-score filter.

An experiment shows whole-run scorer summaries and an item table with every observed scorer version.
Scroll horizontally to reach additional scorer columns.
Open an item or score cell for input, output, expected output, reasoning, and payload availability.
Choose **Pretty** or **Raw** to change how the inspector displays item and result payloads. The browser remembers the choice across items.
In Pretty view, select **Show more** under a shortened text value to read and copy the full string.
Boolean score cells and numeric or categorical cells with a passing rule retain their raw values or custom labels, with a success/check or danger/cross treatment based on the pinned version's rule. Execution errors use a separate warning treatment; skipped, not-applicable, missing, and numeric or categorical results without a passing rule remain neutral.
The inspector separates payload fields into collapsible labeled panels. Metadata and long text or large JSON start collapsed; each field can be expanded independently. Result details show the selected scorer and score above its reasoning.
Small application and evaluator trace buttons appear only after a background lookup confirms their IDs in the current project. The lookup batches both IDs in one AI events query, then checks only missing IDs in one shared events query using the trace reader's fallback window, without reading trace payloads. Each query has a two-second execution limit; a timeout preserves any trace IDs already found. Buttons stay hidden while checking, on failure, or when no match was found within the budget. Changing the selection or closing the inspector cancels obsolete requests; reopening or refreshing the inspector checks again. The evaluator button appears beside the selected score. Buttons open a single trace in the drawer without previous/next controls when the new trace view is enabled; closing it returns to the same item and selected result. Modified clicks open the full trace page, as do buttons when using the legacy trace view.
These larger payloads load only when the inspector requests them.
Upload completion is separate from score quality. **Mark as completed** checks declared expected counts on the server; it cannot force a mismatched upload to complete.

Manage scorer definitions and versions under **Evaluations → Scorers**.
The previous Human reviews Scorers entry and bookmarked scorer URLs redirect there.
Scorer names open the full-page editor at `/ai-evals/evaluations/scorers/{scorer_id}`; `/ai-evals/evaluations/scorers/new` creates a scorer.
The editor shows metadata, score configuration, and the passing rule in one form.
**Save** updates only the metadata when the configuration is unchanged. When the configuration changes, **Save** updates the metadata and creates a new immutable version.
Saving edits to a boolean scorer with omitted or null polarity also creates a version that explicitly records the default.
Saving a new configuration checks the version observed when editing started. A concurrent version change returns 409 without saving either the draft metadata or configuration.
The **More → Create new version** action can create an unchanged configuration version after confirmation. Save or discard a dirty draft before using this action.
The **Offline evals history** button in the editor opens a scorer's experiment timeline.
The timeline offers upload state, source, date range, comparison, and exact version filters.
The filters use compact controls. Selected and comparison period timestamps use the project timezone, matching the date range boundaries, chart labels, and coverage dates; hover a timestamp for full timezone details.
**Break down by** splits score history by Model, Prompt version, Application version, Suite, or Run source.
Model uses the item's optional `model_version`, falling back to the experiment's `model_version` when omitted or null.
For item scorers, the history `model_version` filter uses this resolved item model, with or without a breakdown. Scores and coverage include only matching items, even when the experiment's default model differs. Experiment scorer history and experiment lists use the experiment's model.
The other breakdowns use experiment fields. Item reads expose the resolved model.
Each point summarizes one experiment, scorer version, and breakdown value, with coverage and missing-result counts for that group.
Unspecified values appear as **Not specified**. Different scorer versions, categories, and comparison periods remain separate.
History pagination counts these groups when a breakdown is selected, so a page can contain multiple points from one experiment.
Coverage aggregation includes only the page's experiment/breakdown groups, including their items without results.
Pagination supports Unicode breakdown values up to the full 255-character identifier limit.
The graph and table show the current page; partial history may omit other breakdown values.
The breakdown is stored in the URL. Custom metadata breakdowns are not supported.

Its experiment table keeps names and coverage on one line, shows execution time in its own column, and opens run details with the arrow beside each name.
Compare against a previous or custom period.
Custom comparison periods ending now retain that end when their URL is shared or reloaded.
Equal-length periods can share elapsed-time axes; unequal periods keep their actual date axes.
