# Signal emission pipeline

Emits Signals from various sources — both external data imports (Zendesk tickets, GitHub issues, etc.) and internal products (Conversations tickets) — to surface actionable product feedback.

## How emitted signals are used

Each emitted signal is sent to the Signals workflow (`products/signals/backend/facade/api.py:emit_signal`) where its `description` is embedded for semantic search.
Signals from different sources and types are then combined into signal groups and processed into signal reports to help users find issues with their products.

This means the `description` field must be written for embedding quality:
it should capture the meaning of the record in a source-agnostic way
so that semantically similar signals group well regardless of origin.

## Architecture

### Shared pipeline

The core signal pipeline (`products/signals/backend/emission/pipeline.py`) is source-agnostic:

1. **Record fetcher** — each source defines a `record_fetcher` callable on its config
2. **Emitter** — transforms each record dict into a `SignalEmitterOutput` (or `None` to skip)
3. **Admission** — records funding on the signal's spend receipt before any billable processing; retries reuse that decision.
4. **Summarization** — optionally summarizes long descriptions via LLM
5. **Actionability filter** — optionally filters non-actionable records via LLM.
   Teams can steer this gate per source via two keys on `SignalSourceConfig.config`: `steering` (plain-language rules injected into the canonical prompt) and `default_not_actionable` (flips the "when in doubt" posture from keep to filter).
   See `steering.py` — the injection escapes braces and caps length so team text can never break the prompt's one-word output contract, and every canonical actionability prompt must keep the `When in doubt, classify as ACTIONABLE` posture line the injection anchors on.
   The gate runs before a signal exists, so it sees only the description unless the record carries the verdict elsewhere.
   A source whose verdict depends on metadata the description doesn't carry declares those `extra` keys in `actionability_context_fields`, and they arrive in a `<record_metadata>` block inside the description (see `github_issues.py`, which declares the issue author).
   A steered gate gets all of `extra` in that block instead; a source declaring nothing keeps a byte-identical prompt.
6. **Emission** — emits surviving outputs as Signals via `products/signals/backend/facade/api.py:emit_signal`

### Direct sources

Error tracking and health checks never enter the shared pipeline: they build a description themselves and call `emit_signal` directly.
`emit_signal` admits them before steering, including sources without steering text.
Billing, trial, or daily report limit refusal drops new work normally; model failures alone may fail open.
An open spend receipt means accepted work, regardless of source or billing exemption. It protects the signal through buffering and the report pass it triggers, even if a billing or daily report limit is reached meanwhile. Funding and exemption fields control accounting, not permission to continue. Finalization ends that admission. Explicit later report reruns still check current limits.
They still honor steering, through the gate in `direct_gate.py` that `emit_signal` applies to the `(source_product, source_type)` pairs in `contracts.DIRECT_STEERABLE_SOURCES`.
Two rules keep that gate predictable.
A team that wrote no steering gets no LLM call and no change in behavior.
A team that wrote steering is filtered by that text alone, because the prompt there carries no actionability criteria of its own, unlike the record-shaped prompts in `_prompts.py`.
The gate fails open on model errors, and reports a dropped signal as `signal_data_source_filtered` with `filter_reason` `steering_rejected`, the same stage event the pipeline fires.

Error tracking also has a deterministic issue filter, which runs before `emit_signal` and so before the steering gate.
The filter is a compiled property filter in the `issue_filters` key (`contracts.ISSUE_FILTERS_KEY`) of each error tracking row.
`emit_issue_lifecycle_signal` in `products/error_tracking/backend/temporal/lifecycle/side_effects.py` evaluates it with the alert filter evaluator, and the backfill evaluates it against the stored issue.
A filter that cannot be evaluated drops the signal.
A dropped signal reports itself as `signal_source_filter_dropped` with a `filter_reason`, and never fires `signal_emission_started`.

A pair listed in `DIRECT_STEERABLE_SOURCES` that the registry also serves would have every record judged twice, so the two sets must stay disjoint (`tests/test_direct_gate.py` holds that).
The roster's `steerable` flags in `products/signals/frontend/inbox/components/config/agentRosterMeta.ts` mirror the same set: a source that offers the steering form without a gate behind it stores text nothing reads.

### Registry

`products/signals/backend/emission/registry.py` maps `(source_type, schema_name)` pairs to their config.
All emitters are auto-registered at module load time.
The registry key is a plain string pair — external sources use `ExternalDataSourceType` values (e.g., `"Zendesk"`), internal sources use their own identifiers (e.g., `"conversations"`).

### Record fetchers

Each source defines how to fetch records via its `record_fetcher` on the config:

- **Data warehouse fetcher** (`fetchers/data_warehouse.py`) — queries HogQL on warehouse tables.
  Receives `table_name`, `last_synced_at` and the team's `source_config` blob via the runtime context dict.
  A source that declares `scope_field` (a HogQL expression yielding a record's scope id) and `scope_config_key` (a list of allowed ids on `SignalSourceConfig.config`) gets an `IN` clause added to its query, so a team narrows a workspace-wide warehouse sync without changing what the warehouse imports.
  An absent, empty, or malformed list means no narrowing.
  Declare the key per source in `contracts.SCOPE_CONFIG_KEYS` and read it from there, as `linear_issues.py` does for Linear team ids: the table stays out of `emission/` so the API serializer validates the same key without importing the emitters.
  A saved `hogql_filter` (`contracts.HOGQL_FILTER_KEY`) is bound to the filter catalog version it was saved against and ANDed into the same query before the limit (`source_filters.py`).
  A row with a malformed value in a field the filter uses never passes: the fetcher drops it and logs the count.
  Unlike a malformed scope list, a saved filter that cannot be read or bound raises, so emission stops rather than reading unfiltered rows.
  The emit activity calls the fetcher through `fetch_window.fetch_records`, which keeps that failed window per warehouse schema: a filtered source's failed fetch stores its window start on `SignalSourceFilterState`, and the next fetch reads from there instead of `last_synced_at`.
  The activity calls `complete_fetch` only after the pipeline succeeds, and it clears the stored window only when the processed window covered it.
  Each failure and success also stores a fingerprint of the saved filter that produced it, so the API's `filter_status` ignores results from a filter since replaced.
  A project on an open Self-driving trial reads at most `TRIAL_FIRST_SYNC_RECORD_LIMIT` records on a source's first sync, newest first unless the config sets `order_by`.
  `fetch_records` skips the records past that cap and does not store them as a window to resume, so a later sync never emits them.
  The capped fetch does not drain oldest first, also when the source has a saved filter.
  The grouped fetcher reads its trailing window again on the next sync, so the cap only delays those groups; the trial's open signal limit still bounds them.
  A tracked fetch reads oldest first, so a batch capped at `max_records` moves the stored window to its last row instead of clearing it, and the next fetch continues from there.
  A config that sets `cursor_id_field` (Linear sets `id`) breaks timestamp ties with that column, so the next fetch resumes after the exact last row; without it, rows that share the last row's timestamp past the cap can be skipped.
- **Grouped warehouse fetcher** (`fetchers/grouped_warehouse.py`) — for high-volume tables that store one row per occurrence (Datadog error spans and logs).
  The generic fetcher has no `GROUP BY`, so it would emit one signal per row.
  The grouped fetcher reads a fixed trailing window of event time (`GROUPED_WINDOW_DAYS`) and ignores `last_synced_at`.
  That value is the start time of the previous sync job, so a cursor on it would skip rows that a page-capped sync left for the next sync and rows the source indexed late.
  The window makes re-reading safe because the ledger and the weekly fingerprint deduplicate groups.
  The grouped fetcher does not read `first_sync_lookback_days`, so leave it at the model default of 7.
  It aggregates the window once, reads up to `GROUP_SCAN_LIMIT` groups from the noisiest down, drops the groups already in `SignalEmissionRecord`, and keeps the first `max_records` new groups, so set `record_processed_outputs=True` on the config.
  Its query runs as the signals ClickHouse user on the offline workload, like the generic fetcher.
  Hash the group key into `source_id` and keep the weight below 1.0, so one group cannot open a report on its own.
  Add `week_period(last_seen)` to the hashed key so a group that stays noisy, or returns after a fix, can emit at most once per ISO week, and again across a week boundary.
  The fetcher rejects `scope_field`, because a group has no single scope value.
  The generic fetcher takes an optional `order_by` on the config, so the `max_records` limit keeps the most important records.
- **Conversations fetcher** (`fetchers/conversations.py`) — queries Django ORM for Postgres tickets + comments.
  Empty tickets are marked processed at fetch time. Actual outputs use the pipeline's `record_processed_outputs`
  path, so admission refusal leaves them eligible for a later run. Snapshot keys include the last-message time;
  retries reuse the receipt and a later conversation update can emit again. The coordinator preserves the
  pre-fetch timestamp for the ledger, so messages arriving during processing remain eligible for a later snapshot.

### Data import sources (Zendesk, GitHub, Linear)

Triggered by the data import workflow:

1. **Parent workflow** (`products/warehouse_sources/backend/temporal/data_imports/external_data_job.py`) finishes importing data, then spawns the emit-signals child workflow if emission is enabled for the source.
2. **Child workflow** (`products/signals/backend/emission/emit_signals.py`) runs the activity that calls `config.record_fetcher` then the shared pipeline.

### Conversations source

Triggered by a Temporal schedule (hourly):

1. **Coordinator workflow** (`conversations_coordinator.py`) queries teams with conversations signals enabled and spawns per-team child workflows (batched, ~50 concurrent).
2. **Per-team workflow** runs the activity that fetches eligible tickets (>1 hour old, not resolved, not yet emitted) with their full message threads, then runs the shared pipeline.

### Gating

All sources are gated behind AI consent (`organization.is_ai_data_processing_approved`) and a `SignalSourceConfig` row with `enabled=True` for the matching `source_product`/`source_type`.
Users enable sources via the Inbox Sources modal.

## Adding a new source

1. **Create the emitter module** — add a file in this directory (e.g., `jira_issues.py`).
   Follow existing emitters (`zendesk_tickets.py`, `github_issues.py`, `conversations_tickets.py`) for the pattern:
   define which fields to query,
   write a pure emitter function that transforms a record dict into a signal output (or `None` if data is insufficient), define a `record_fetcher` (use `data_warehouse_record_fetcher` for warehouse sources, or write a new fetcher for other sources), optionally define an LLM actionability prompt and/or a summarization prompt with threshold, and export the final config as a module-level constant.
   **Avoid querying PII fields** (user IDs, email addresses, names, organization IDs, etc.) unless they are strictly required to locate the entity in the source system later.
   Prefer opaque record IDs and URLs over fields that identify people or organizations.
   The deliberate exception is the author of a record: `github_issues.py` carries `author_login` and `author_association`, because who filed a report is what separates a maintainer's bug report from a drive-by one on a public repo, and triage can't weigh the two without it.
   Reach for the same pair on other issue-tracker sources, and keep it to the handle and the relationship — not emails, real names, or the rest of the nested user object.
   A source that SELECTs a column carrying more identity than it keeps declares that column in `unloggable_fields`, which strips it from the record this pipeline logs when an emitter raises.
   Identity keys are also excluded from lifecycle telemetry by `_TELEMETRY_EXCLUDED_EXTRA_KEYS` in `facade/api.py`, which otherwise copies every top-level scalar on `extra` into the emission events.
2. **Register in `registry.py`** — import the config and add it inside `_register_all_emitters()`.
   For external sources, use the `ExternalDataSourceType` value as the source type.
   For internal sources, use a descriptive string identifier.
3. **Write tests in `tests/`** — emitter tests (`test_<source>.py`) covering valid records, missing/empty required fields (parameterized), and extra field extraction.
   Add a realistic mock record and pytest fixture in `tests/conftest.py`.

Run tests: `pytest products/signals/backend/emission/tests/`

## Local testing with fixtures

To exercise the full pipeline (emitter → summarization → actionability → `emit_signal`) without running a real data import or populating a warehouse table, use the `emit_signals_from_fixture` management command.
It loads sanitized fixture records from `products/signals/eval/fixtures/` and feeds them straight into `run_signal_pipeline`, bypassing `data_warehouse_record_fetcher` entirely.

```bash
# Smoke test with 1-2 records (cheap, ~1-2 LLM calls per record)
DEBUG=1 ./manage.py emit_signals_from_fixture --type zendesk --team-id 1 --limit 1
DEBUG=1 ./manage.py emit_signals_from_fixture --type github --team-id 1 --limit 2
DEBUG=1 ./manage.py emit_signals_from_fixture --type linear --team-id 1
DEBUG=1 ./manage.py emit_signals_from_fixture --type conversations --team-id 1 --limit 2

# Override the fixture path
DEBUG=1 ./manage.py emit_signals_from_fixture --type zendesk --team-id 1 --fixture path/to/custom.json
```

`--type` accepts `zendesk`, `github`, `linear`, or `conversations`
and maps to the matching auto-registered config in `registry.py`.
The command requires `DEBUG=True` and is intended for local iteration only.

Fixture runs (and `emit_signals_from_llm`) read the team's `SignalSourceConfig.config` steering keys exactly like production, so a team with `steering` or `default_not_actionable` set can filter records a plain run would keep.
For an unsteered baseline, clear those keys on the source's config row first.

## Maintaining this file

If the pipeline architecture, registry pattern, or conventions change significantly, update this AGENTS.md to reflect the new reality.
