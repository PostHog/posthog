# Autoresearch

Agent-driven predictive modeling.
A user names a **target event**, a **population**, and a **horizon** ("who will download a file in the next 30 days?").
An agent then searches for the best model for that question, and once it finds one, the product scores the population on a cadence and writes the result back into PostHog as `autoresearch_prediction` events.

The framing is Karpathy's `autoresearch` prompt pattern: an agent edits one thing, runs a fixed eval, keeps the change if a single metric improved, reverts otherwise, and loops until a stop rule fires.
Here the "one thing" is a feature set plus a model spec, the fixed eval is holdout AUC on a labeled training population, and the loop runs inside a Tasks sandbox.

This directory holds the data model, the access gate, and the backend packages that have landed so far; each package has its own `AGENTS.md`.
The frontend lands in later pieces of the split tracked in [#88464](https://github.com/PostHog/posthog/pull/88464).

## Data model in one pass

```text
AutoresearchPipeline          the standing question (target, population, horizon, cadence)
 ├─ AutoresearchTrainingRun   one attempt to find a better model
 │   └─ AutoresearchIteration one experiment inside that attempt (kept / discarded)
 ├─ AutoresearchModel         a trained model, role = champion | challenger | archived
 ├─ AutoresearchRun           one execution of inference, validation, or person property cleanup
 └─ AutoresearchSuggestion    a human- or agent-authored hypothesis for the next run to explore
```

`AutoresearchModel.artifact_prefix` points at the model's artifact bundle in object storage.
When it is empty the model carries only `model_recipe`, which the in-process scoring path reads.

Every model carries its own `team` foreign key and sits on `TeamScopedRootMixin`, so reads outside a team scope raise rather than crossing tenants.
Read through `Model.objects.for_team(team_id)` or inside a `team_scope(team_id)` block.
The five pipeline-owned models inherit `PipelineScopedModel`, whose `save()` derives `team` from the parent pipeline unconditionally (an explicit mismatched value is overwritten) and rejects related rows that belong to another pipeline, so a create only has to pass `pipeline`.

Every AUC and confidence column (`success_auc`, `holdout_score`, `realized_score`, `best_holdout_score`, `train_score`, `agent_confidence`) is NULL until measured and otherwise held to `[0, 1]` by a CHECK constraint.
A writer that produces a raw score has to normalize it before it saves.
The counters carry CHECK constraints too: `iteration_budget` is at least 1, `iteration_count`, `rows_scored` and `iteration_budget_remaining` are at least 0, and `trained_on_start` is no later than `trained_on_end`.

## Feature flag and access

Gated by the `autoresearch` feature flag (`backend/access.py`).
Rollout is configured on the flag, and code only asks whether it is on.

Autoresearch owns the gate on a training launch: `training_refusal()` in `backend/access.py`.
`/train` and the sweep's kickoff both call it, so a run starts only in an active organization that has approved AI data processing, and for a user with the `autoresearch` flag, then within the per-project limits in `backend/limits.py`.
Scoring and validation run a trained model's saved code and call no model provider, so the sweep gates them with `access_refusal()`, which skips the AI data processing check.
The run is a Tasks sandbox, but the PostHog Desktop entitlement and usage rules do not apply to it: the training task profile bills no compute (`backend/task_profiles.py`).

## Training schedule

Training never ends, but exploration comes first.
The daily sweep starts research runs on scoring days until a run fails to promote a better model or 5 research runs have run, then one run every `research_interval_days` after the latest run (`backend/training/schedule.py`).
Repeated failed research runs back the schedule off: from the second failed run in a row, each failure doubles the gap to the next scheduled run (one day in explore, `research_interval_days` in maintain), up to `FAILED_RUN_BACKOFF_MAX_DAYS` (28).
A completed run of any kind, a manual run included, ends the backoff. Rescue runs that fail do not count, and the backoff never refuses a manual run.
The pipeline API returns `research_backoff_failed_runs` next to `next_research_at`, so a person can see why the next run is late.
The pipeline's `research_mode` comes before the explore and maintain phases (`backend/training/research_mode.py`).
`search` follows the phases. `refresh` starts a `refresh` run of one iteration, which only refits the champion, every `research_interval_days`, or every `verdict_next_run_in_days` of the applied verdict when that is longer, up to `REFRESH_MAX_INTERVAL_DAYS` (28).
`waiting_for_outcomes` and `needs_attention` start no scheduled run. Scoring, validation and rescue runs do not read the mode.
Completion sets the mode from the agent's verdict only when the backend's evidence supports it, and only for a run the sweep started. A manual or external run's verdict is advice only.
A person can set `search`, `refresh` or `needs_attention` through the pipeline update, and no verdict or backend check changes a person's mode. A person's `search` hands the mode back to verdicts.
The kickoff moves the pipeline back to `search` from `waiting_for_outcomes` when the champion has `OUTCOMES_MIN_VALIDATED_DATES` (3) validated dates, from `refresh` on a queued user suggestion or after `REFRESH_MAX_DAYS_WITHOUT_SEARCH` (90) days with no search run, and from `needs_attention` after `NEEDS_ATTENTION_MAX_DAYS` (30) days.
The pipeline API returns the mode with its source (`agent`, `backend` or `person`), reason and change time.
Each run takes `iterations_per_run` iterations, and records why it started in `kickoff_reason`.
Per-project limits in `backend/limits.py` bound every sandbox run, however it starts (sweep, UI, API or MCP).
A project starts at most `max_training_runs_per_day` sandbox runs (default 3) in a rolling window of 22 hours (`TRAINING_RUN_WINDOW`), across all its pipelines, and no run gets more than `max_iterations_per_run` iterations (default 10).
The window is shorter than a day, so the runs one daily sweep starts do not hold slots in the next sweep.
When the sweep has more due pipelines than free slots, a pipeline with no champion goes first, then a champion that cannot score, then the longest wait (see `backend/temporal/AGENTS.md`).
Runs that `open_training_run()` opens for an external agent do not count against the daily limit, because the caller's own agent does the work.
A project has at most `max_live_pipelines` live pipelines (default 3).
Live means `bootstrapping`, `running` or `converged`; `draft`, `paused` and `archived` do not count.
A draft with an open training run counts too, because its promotion makes it live with no check.
The facade refuses a pipeline going live at the limit with `LivePipelineCapReached` (a 400): starting a draft's first run, opening an external run on a draft, and resuming a paused pipeline.
Pipelines already over the limit keep running and training.
A project spends at most `max_training_spend_usd_per_month` US dollars (default 100) on sandbox training in a UTC calendar month.
The spend is the token cost plus the compute cost of the project's sandbox training runs created this month, across all its pipelines, a run in progress included, read through `get_task_runs_spend` in the Tasks billing facade.
It finds the runs in Tasks by the `autoresearch` origin (`origin_run_ids_since`), not from the training run rows, so deleting a model does not take its runs out of the month. External agent runs have no task, so they do not count.
A run whose token cost is not recorded yet counts as 0, and `limits.py` logs `autoresearch_training_spend_unrecorded` with how many such runs the month has.
At or above the budget, `start_training` raises `TrainingBudgetReached` (a 429 with code `training_budget_reached`) and the sweep's kickoff reports `team_monthly_budget`, rescue runs included.
A run in progress is never stopped, and scoring and validation do not depend on the budget, so live models keep scoring.
All four limits resolve from the `autoresearch-limits` flag payload: the project's `team_configs["<team_id>"]` entry, then `default_team_config`, then the code constants.
Edit the payload to change a limit without a deploy.
A project can also store its own `max_training_spend_usd_per_month` in `AutoresearchProjectSettings` (one row per project).
The payload value stays the ceiling: the effective budget is the lower of the two, so a project can lower its cap and never raise it past what staff allow.
A missing row or a null cap means the project has made no choice, and `0` stops training as it does in the payload.
A person sets or clears the cap with `PATCH` on the `limits` action.
A cap above the ceiling is refused with a 400 that names the ceiling, a body that names another limit is refused, and every request from a sandbox is refused.
Each change writes an `AutoresearchProjectSettings` row to the activity log (`backend/activity_logging.py`).
`check_training_budget` stays the only place the budget is enforced.
`autoresearch-limits` holds only the payload and must stay 100% on.
The read uses a synthetic distinct id, so a flag with release conditions on people serves no payload and every project silently gets the code constants.
Until the payload moves, a read that gets no payload from `autoresearch-limits` falls back to the `autoresearch` payload.
When neither flag serves a payload on PostHog Cloud, `limits.py` logs `autoresearch_limits_payload_missing`.
The pipeline viewset's `limits` action reports each limit with the project's current usage, for the Setup tab and the training budget card on the model list (where a person changes the cap), the layer each limit came from (`project`, `default` or `code`, or `project_setting` for a training spend cap the project stored), and the training spend ceiling.
Each run also records the runtime adapter, model and reasoning effort it was dispatched with (see `backend/training/AGENTS.md`).
`iteration_budget` and `iteration_budget_remaining` are deprecated: nothing scheduled reads them.

## Invariants that cross package boundaries

These are the ones that have actually broken things.

- **Everything is keyed on `person_id`, one row per person.**
  Agent-authored `feature_sql` must be a read-only `SELECT` keyed on `person_id`, and the label and population queries key on it too.
  The feature SQL exposes that key under the column name `distinct_id` (`a.person_id AS distinct_id`), which is what the training join and the materialized parquet read; the name is historical, the value is always the person id.
  A mismatch here does not raise, it silently produces all-zero labels and a degenerate model.
  **A uniform score distribution is an identifier mismatch until proven otherwise, not a bad model.**
- **The agent proposes, the backend disposes.**
  Iterations are recorded by the agent, but champion selection happens server-side.
  Never let agent output pick the champion directly.
- **Autoresearch trains on identified users only.**
  On demo-style datasets that are largely anonymous, raw event counts wildly overstate how much training data exists.
