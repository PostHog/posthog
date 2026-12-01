# Signals Report Generation

This directory contains the new agentic report-research flow for Signals.
It is exercised locally via management commands, and it is also used by the production Temporal summary flow behind a feature flag. In production, the summary workflow runs the safety judge first, then calls into this flow via a Temporal activity if the report is safe.

## What lives here

- `select_repo.py`
  Selects the most relevant GitHub repository for a set of signals.
  - If no eligible repo passes the source-visibility check: returns `None`. Missing GitHub access permits project-data research only for eligible projects; other projects suspend new research until access returns. With working GitHub, research and eligible automatic implementation can replace an agent-selected target using evidence from the project’s eligible repositories. A person’s explicit selection stays pinned.
  - If 1 eligible repo passes the source-visibility check: returns it directly (no sandbox needed).
  - If multiple eligible repos pass the source-visibility check: spawns a sandbox agent that uses `gh` CLI to explore candidates and pick the best match. Uses `PostHog/.github` as a small dummy repo for the sandbox clone, since the agent only needs `gh` CLI access (not the repo itself).
  - Output: `RepoSelectionResult(repository: str | None, reason: str)`.
  - Persisted as a `repo_selection` artefact on the report (by the caller activity, not here).
    A selection a person wrote (`created_by` set) is never replaced by an agent stage: a run that reused it unchanged writes no copy, and `_refresh_inferred_repository` leaves it alone.
  - On re-promotion, the activity reuses the previous artefact only when the team's GitHub installation still reaches it and current source-visibility rules allow it. Data-only research preserves a saved target only while the visibility rules allow it; implementation dispatch rechecks them too. Expired visibility requires refresh; a failed refresh cannot confirm privacy. Implementation dispatch also blocks a repository the installation no longer reaches. An installation whose repository cache was never synced counts as reaching it.
  - A source repository is the agent's default when eligible. Code ownership, applicable routing rules, and past corrections can override it; matching paths alone do not establish ownership. Equally plausible candidates favor the source. See `source_repository.py`.
  - Before the shortcut or agent runs, a source not confirmed public restricts destinations to itself when eligible or to confirmed-private candidates. Missing or non-boolean visibility is unconfirmed. The restricted candidates also govern result validation.
- `source_repository.py`
  The repository a report's signals were filed against. A single unambiguous GitHub issue repository supplies a selection default; issues from two repositories supply none. An unavailable source can still route to an eligible confirmed-private repository, or to any eligible repository when the source is confirmed public.
  `source_issue_urls` lists the issues a report was filed from: GitHub issue signals and `source_issue` artefacts. Research and actionability prompts exempt these issues, and their assignees, from the in-flight check, in both prompt variants. A link that another source quotes exempts nothing.
- `research.py`
  Orchestrates a multi-turn sandbox session over a report's signals.
  With `code_available=False`, the opening prompt states once that no repository is checked out. Research uses project evidence, omits code-history requirements, and converts its response to the canonical `SignalFinding` before persistence.
  Reviewer selection uses project evidence and human corrections; verification uses the shared evidence-based plan prompt, and PR-stack planning is skipped. Caller activities control production eligibility for repository-free research.
  The agent researches each signal, then produces:
  - per-signal findings
  - actionability assessment
  - priority assessment when actionable
  - final report title
  - very short factual summary
  - optional typed impact metrics (see below), when the team is opted in
  - optional charts (see below)
  - an optional task-attributed fix verification note for actionable reports

  The repository used for research is tracked separately via the `repo_selection` artefact.
  Pilot research records `research_context` there, omits code-specific instructions without a checkout, and skips ownership lookup and PR-stack planning. Read [GitHub-optional pilot](../../../../docs/internal/signals-pr-lifecycle.md#github-optional-pilot) when changing fallback or enrollment behavior.

  Startup failures cross the Tasks facade as `AgentStartupFailed`. The caller activity preserves
  their typed details in `ResearchAgentStartupFailed`; transient sandbox failures retain the extended
  `ResearchSandboxUnavailable` retry budget. Only failures classified as `requires_action` skip activity retries; a new run can succeed after the configuration or credentials are corrected.
  The summary workflow persists the terminal failure, then retries its deduplicated notice in a separate
  activity through `backend/startup_failure.py`. Recovery requires worker-attested startup success.
  Keep this lifecycle in the caller, outside the research prompt flow.

- `ownership_reviewers.py`
  Matches a finding's relevant code paths against the repository's `owners.yaml` and CODEOWNERS on the connected GitHub repository. When both name different project members, it suggests the `owners.yaml` owner first and the CODEOWNERS owner second. The artefact write path preserves human pins, exclusions, and confirmed lists during later research.

- `research_reviewers.py`
  Validates research reviewer decisions against active project members. The `signals-research-reviewer-selection` flag enables this step. Research checks each candidate against the affected behavior, using ownership, substantive work, and scoped corrections. It cites that evidence and returns up to three member UUIDs, or none when evidence is insufficient. The first pick meets the responsibility bar, and up to two more qualify on a lower bar: a concrete, current reason to want to know about the report. Research picks are the report recipients and the ordered candidates for one PR owner. The PR worker chooses the first eligible person with a linked GitHub account and assignment enabled; it never adds a candidate outside the report. Autostart independently confirms the same member through the ownership and commit resolver before applying personal thresholds. Confirmation uses current project access and a linked GitHub identity. Lookup failures retain the existing team fallback and no-runner behavior. An empty decision clears automatic suggestions and records its reason. Missing, malformed, or entirely rejected decisions retain valid existing recipients and record failure; they never invoke the legacy selector while selection is enabled. The artefact write path rechecks access and corrections before saving. Lookup failures leave report findings intact. Human corrections take precedence. Unchanged accepted content does not add reviewer rows. Telemetry records the resolution outcome and whether notification already occurred.

- `team_membership.py`
  Resolves which teams a person belongs to, so a report can be routed at a team slug rather than at a name. Provider-neutral by design (a membership is a slug, a display name, and whether the person maintains the team); the synced GitHub org roster read through the engineering_analytics facade is the only source behind it today.
  - Backs the `team` filter and the `teams` field on `scout-members-list` (`resolve_reviewers.list_project_members`).
  - The roster is a warehouse snapshot, so it can lag the live team, and the membership endpoint is off by default at the source (it needs the org Members grant). A slug with no rows therefore means "not synced here", never "no such team", and callers must keep those two apart.
  - A failed read degrades rather than raising, so a warehouse hiccup never takes down the member list beside it. It is marked `read_failed`, kept apart from a genuinely unsynced roster: a filtered call answers 503 and asks for a retry, because telling a scout to turn on a sync that is already on sends it to change a correct setting.
- `reviewer_telemetry.py`
  Emits the `signals_suggested_reviewers_resolved` product-analytics event whenever a report's suggested reviewers are persisted, recording which GitHub logins link to a PostHog user and which don't (unlinkable reviewers can't be routed or run autostart, but still count as "assigned" in reviewer metrics).
  - Called after the artefact write commits (via `transaction.on_commit` where a transaction is open), never in-transaction: the research activity (`source="pipeline"`), scout report creation and reviewer edits (`"scout"` / `"scout_edit"`), custom-agent persistence (`"custom_agent"`), the app reviewers PUT (`"user_edit"`), and the artefacts POST (`"api"`).
  - Best-effort: failures are logged and never break report generation.
  - A person's reviewer edit that removes someone records `removed_reviewer_positions`, the 1-based place each removed person held before the edit, so removal rates can be read separately for the first reviewer and the ones added on the lower bar.
  - Delivery is at-least-once (activity retries re-fire an identical payload) and reviewer edits legitimately re-fire with the new list, so consumers read report state as the latest event per `report_id`, never by counting raw events.
  - Also emits `signals_suggested_reviewers_unresolved` when the legacy resolver returns no reviewers (that path persists no empty list, so this is the only record of why): the `outcome` (`no_repository`, `no_commit_hashes`, `no_github_integration`, `github_rate_limited`, `no_commit_authors`, `only_bot_authors`, `no_candidates`) plus lookup counters from `ReviewerResolutionDiagnostics` in `resolve_reviewers.py`. Same latest-per-`report_id` read contract, which is why a re-promotion that resolves nobody stays silent when the report's previous reviewers remain its live set.
  - Two outcomes read narrower than they are: `no_github_integration` also covers an access probe that failed transiently, and `no_repository` never reaches this event (the summary workflow bails to `repo_selection_required` before research runs) — see the comment on `ReviewerResolutionOutcome`.
- `fixtures/analyze_report_funnel_research_output.json`
  Saved previous research output used by local `update` testing.
- `fixtures/insight_scene_logic_mode_property_bug.json`
  Saved research output for a single-signal, `immediately_actionable` P1 report.
  Used by the `ingest_report_json` management command to exercise the autostart path without running the sandbox research flow.

## Mental model

`run_multi_turn_research()` is the main entrypoint.

- `research` behavior:
  start from raw signals only
  research each signal as new
  produce findings + assessments + title/summary
- `update` behavior (re-promoted reports or `analyze_report update`):
  start from raw signals plus a previous `ReportResearchOutput`
  match previous findings by `signal_id`
  lightly validate old findings before reusing them
  fully research only new or stale signals
  show previous actionability, priority, title, and summary as context
  the agent confirms still-correct findings/assessments (via the `*Update` wrapper schemas) instead of regenerating them — `ReportResearchOutput` splits its findings/assessments into `old_artefacts` (confirmed unchanged, already persisted) and `new_artefacts` (produced this run), and the caller activity persists the new ones, except a decision a person holds: a person's actionability stands (the activity returns it as the run's choice, so the workflow moves the report on it), and a priority a person changed mid-run is kept; read the report's effective state via the `effective_*` accessors

When a signal matches a resolved report, or a report dismissed for a reason other than `wontfix_*`, the grouping pipeline can create a new report for the recurrence.
It writes a directed `recurrence_of` report link from the new report to its parent.
The caller activity prefers this link and supports legacy `related_to` links for resolved parents only.
The parent must be resolved or dismissed as fixed, or dismissed for a reason that leaves the issue open (not `wrong_repo`, whose successor researches another repository). The activity excludes parents whose latest safety judgment rejects their content.
It reads that judgment from the writer database to avoid replica lag.
The activity passes `resolved_report_title` and `resolved_report_summary` to a `## Previously closed report` prompt block.
The agent uses this context to assess regression, a new part of the same issue, or a separate issue.
A dismissed parent also passes its dismissal reason and note, escaped as untrusted data, and the prompt tells the agent not to reuse an analysis the dismissal rejected.

In production, the `update` path is triggered automatically when a `ready` report is re-promoted after accumulating enough new signals. The caller activity (`temporal/agentic/report.py`) reconstructs the previous `ReportResearchOutput` from stored artefacts and the report's title/summary fields, then passes it to `run_multi_turn_research()`.

This module is intentionally prompt-orchestration only.
Production persistence is handled outside `run_multi_turn_research()`, in the caller activity, so this module stays isolated from report DB writes.
Monitoring metric definitions are offered only with `signals-report-monitoring` enabled. The shared writer validates the reference period, scaling policy, and baseline period. Disabled research contexts omit stored Monitoring definitions. When metrics are enabled, the research, presentation, and verification prompts prefer supported metric checks and evidence-backed shorter windows. Read [Monitoring metric definitions](../../../../docs/internal/signals-pr-lifecycle.md#monitoring-metric-definitions) when changing this contract; execution and final outcomes ship separately.

Fix verification allows five submissions in the same session: the initial proposal and up to four corrections with the latest field-level errors. Exhausted authoring failures preserve completed research and existing checks, but cancellation still fails the run. Settlement records the authoring outcome and a visible failure note. Failed authoring blocks automatic no-check resolution until a valid plan is saved; existing applicable checks can still enter Monitoring.
Monitoring minimum sample requirements use `config.monitoring.purpose: minimum_evidence` with a fixed raw-count threshold. Missing the threshold requests assessment after the fixed soak and cannot fail the implementation.
Presentation receives the current follow-up checks as untrusted evidence. Verification can return a separate `checks_summary` with Expected impact prose aligned with the proposed goals and baselines, preserving other sections and chart markers. Settlement applies it only after successful check reconciliation. Omitted waits inherit the referenced check’s wait before generating the verification note.

### Charts

The presentation step can also author `charts` — query nodes the inbox draws on the report body, so a finding about a metric move is visible next to the sentence describing it. They are the same `SignalReport.charts` the scout channel writes (schema + bounds in `report_charts.py`), authored in the same structured response as the title/summary so the summary can place one with a `[label](chart:<id>)` markdown link. This is the pipeline counterpart of the scout `emit_report` charts path.

- **Expected on a data-shaped finding.** `_REPORT_CHARTS_GUIDANCE` tells the presentation step to attach the chart whenever the finding rests on data moving (a metric that broke, a rate that slid, a distribution that shifted), and to attach nothing when it lives in code, in a config, or in a single count. That pairs with the summary's 200-word target and 300-word ceiling: the chart carries the interval-by-interval series so the prose can state the finding and stop. Charts today correlate with longer summaries rather than shorter ones, because a run that attaches one still narrates the series underneath it, so the two rules only work together. Nothing but this guidance decides how many charts a report gets, so softening it back toward "usually the wrong call" is what returns the inbox to unillustrated walls of text.
- **A malformed chart costs the whole report.** `charts` rides in the same `ReportPresentationOutput` as the title and summary, and `MultiTurnSession._parse_and_validate` calls `model_validate` with no retry, so one bad node raises and the research run fails with nothing persisted. `_resolve_report_charts_payload` never sees it. That is why the guidance names the outer-node wrapping explicitly and tells the run to drop a doubtful chart rather than risk it. Giving a malformed chart its own degrade path would need a retry or a partial parse in the runner, which is shared with every other multi-turn caller.
- **Replace, not append.** `charts` is the report's whole set. On a re-research the previous charts are shown back as context (loaded from `SignalReport.charts` by `_load_previous_research`); the run keeps, refreshes, or drops them and the caller replaces the column with the result.
- **Persistence is atomic with the prose.** `run_agentic_report_activity` only _resolves_ the charts payload (`_resolve_report_charts_payload`) and returns it on `RunAgenticReportOutput.charts`; the column is written by the transition activity that also writes the title/summary (`mark_report_ready_activity` / `mark_report_pending_input_activity`), inside the same `transition_to` transaction. So charts and the prose they illustrate land together — a failed run or the not-actionable reset (neither writes the new prose) leaves the charts alone by construction, with no separate-transaction window. The resolver yields three outcomes: a valid non-empty set (replace the column); `None` when the run authored no charts (leave the column alone — the presentation field is optional, so an omitted key and a deliberate "drop everything" both arrive empty and are indistinguishable, and wiping user-visible charts on that ambiguity is the worse failure, so the pipeline never auto-clears to zero; a human can clear from the inbox); and `[]` when the set busts the whole-set caps (clear, so a stale set can't sit under the new summary).
- **Not safety-judged.** The pipeline's safety judge screens the input signals before research runs, so it never sees research-authored charts — the same as it never sees research-authored title/summary. Charts are agent output derived from already-screened signals, consistent with that model. (This differs from the scout emit path, where charts and prose are judged together.)

### Impact metrics

The presentation step can also author up to six typed `metrics` alongside the prose and charts. A metric separates measurement semantics (`kind`) from display (`value_format` and `unit`) and identifies one optional `primary` observation. Every metric must include a bounded PostHog `InsightVizNode` wrapping a live `TrendsQuery` whose sources are only `EventsNode` or `ActionsNode`. Its paired `value` and `value_at` are an optional cached fallback: the agent may seed them from an observed value, and a later inbox or report open replaces them. Report detail executes every metric through the standard query engine and cache, while report lists use snapshot projections only so loading the inbox never fans out into one query per report.

- **Affected people and sessions are distinct.** An `affected_users` metric uses exactly one event or action series with `math: "dau"`. An `affected_sessions` metric uses exactly one event or action series with `math: "unique_session"`. Neither kind uses formulas, group math, breakdowns, or compare mode. Never sum interval buckets.
- **One bounded live measurement.** Every metric has a live query built only from event or action sources, rejects breakdown and compare mode, and must produce exactly one output series. Without a formula that means exactly one source. A conversion or rate may combine at most ten event/action sources through exactly one formula output. The longitudinal result is capped at 1,000 estimated interval points, including the current partial bucket.
- **Keep observations and follow-up checks distinct.** `_resolve_report_metrics_payload` checks whole-set observation rules (count, total query characters, duplicate ids, one primary, one affected-users). The ready or pending-input transition stores goal-free observations and omits queries whose filters the report access policy cannot inspect, including HogQL property filters. The verification turn writes executable goals as `SignalReportCheck` rows. On re-research it reviews open checks; unchanged checks retain their schedule and approval, while revised checks start unapproved. Approval is feedback and never gates a run.
- **Consumers own the display.** Authored Trends display is not the report presentation contract. Consumers derive `BoldNumber` for the first output series' whole-window `aggregated_value` and `ActionsBar` for longitudinal buckets. Every metric runs through both derived shapes and the normal query cache. The inbox does not maintain a separate time-series table.
- **Snapshots are optional fallbacks.** `value` and `value_at` travel together, preserve zero as measured data, and never replace the live query. `value_at` is stored in UTC, whatever offset the author wrote; a measurement time still ahead of the server clock drops the snapshot and keeps the metric, so an unusable timestamp never costs the report. Opening the inbox list or a report refreshes the stale snapshots on screen through the query cache without changing report ordering; there is no background job. Snapshot-only or queryless rows are legacy or malformed and are always redacted.
- **Independent opt-in.** Metrics use the organization-level `signals-report-metrics` flag (`report_content_gates.py`, on in DEBUG). Charts do not require a feature flag. When off, pipeline metric guidance and schema fields are removed and the caller preserves existing metrics. Every writer reads the flag, including the scout report channel, which drops a supplied set before the safety judge. Scout-authored metrics are safety-judged with the rest of the report.
- **Replace, clear, or preserve as a set.** Metrics are the report's whole typed set. A valid non-empty pipeline result replaces them, an explicit or invalid enabled result clears them, and a disabled run returns `None` to preserve them. Scout edits use the same tri-state contract: omission preserves, `[]` clears, and a non-empty list replaces.
- **Persistence is atomic with prose.** The agentic activity returns the resolved metric payload on `RunAgenticReportOutput.metrics`; the ready or pending-input transition writes it in the same transaction as title and summary. There is no partially updated report state.
- **Design for more than user counts.** `kind`, `role`, format, unit, caption, and optional comparison support conversion, errors, latency, revenue, sessions, and occurrence metrics without overloading an affected-user field. `percentage` means percentage points while `percentage_scaled` means a 0–1 ratio, matching the two standard Trends axis formats. The schema still enforces at most one primary metric and at most one affected-users metric.

Which kind fits which report:

| The report is about                                                                                                                                               | Kind                            | Query shape                                                                          |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------- | ------------------------------------------------------------------------------------ |
| Something a person experiences: a captured exception with person context, a dead click, a rage click, a failed request on a surface, a pageview on a broken URL   | `affected_users`                | one series, `math: dau`                                                              |
| Noise nobody was hurt by, or a backend failure with no person on the event: a Temporal, Celery, or job exception, or a volume counter such as tool calls per week | `occurrences`                   | total count                                                                          |
| A flow that fails, or a flow that stalls                                                                                                                          | `error_rate`, `conversion_rate` | two event or action series and one formula such as `B / A`, with `percentage_scaled` |
| A latency, an amount of money, or another measurement an event or action query produces                                                                           | `duration`, `revenue`, `custom` | one series, formatted for the kind                                                   |

A figure with no event or action query behind it, such as a database statistic, a build duration read from another tool, or a number quoted from an external source, stays in the report prose, because every metric carries a live query. A weak number is worse than none: one support ticket, a one-off migration crash, a rate over a handful of attempts, or a count with no person context is a metric to leave out.

**Use an inclusive default window.** A metric defaults to `dateRange.date_from: "-13d"` with `interval: "day"`. This gives 14 inclusive daily buckets, including today. The inbox strip keeps at most the trailing 14 buckets. A longer window makes the whole-window value cover more time than the strip, so the caption says why it is needed. Do not author comparisons until the server can keep equal adjacent windows live.

**Title the observation, and caption only what the tile cannot show.** `title` says what was observed and for whom in one line a reader can act on (`Users who hit "Not found" opening a shared chat link`), not a label (`Users affected`). A tile prints the figure with its unit, title, and query window. The primary metric also names its query with a link that opens it as a new insight. `caption` stays empty unless it carries a fact the reader cannot see there.

**`unit` is one word.** A non-currency unit is one lowercase word, such as `users`, `sessions`, `failure`, `ms`, or `s`. A `%` unit is redundant. Revenue uses an uppercase ISO currency code such as `USD`.

The caller activity passes `has_business_knowledge=True` when the team's business knowledge has at least one READY source (via `products.business_knowledge.backend.logic.is_available_for_team`). When true, the research prompt includes a `## Business knowledge` block that instructs the agent to search the team's curated knowledge base via MCP tools.

### Tags

The presentation step can also return `tags`, the report's whole slug tag set. The prompt shows the report's current tags and the team's most-used report tags (`report_tags.team_tag_vocabulary`, a query that reads only the team's newest 500 reports), so a run reuses a tag before it invents a near duplicate.

- **A bad tag never fails the run.** `ReportPresentationOutput` coerces `tags` through `report_tags.coerce_report_tags`: it drops each tag that does not normalize and keeps the first `SignalReport.MAX_TAGS`, with a warning. A value that is not a list reads as omitted.
- **Each pass replaces the whole set, atomically with the prose.** The ready and pending-input transitions write `tags` with the title and summary. `None` (an omitted field, the no-repo branch, or an older workflow history) keeps the stored set.

### Suggested prompts

The presentation step can also return up to three `suggested_prompts`, the follow-ups the inbox offers above the report's Ask AI box. The authoring guidance is `report_prompts.suggested_prompts_guidance`, shared with the scout report tools. The prompt shows the report's stored prompts, including ones a scout wrote, so a run can keep the ones that still fit.

- **Judged with the report text before they are stored.** The pipeline judges input signals before research runs, so research-written text and prompts need their own pass. A reader's click sends a prompt to an agent run that reads the report. `_judge_research_output` normalizes the set, checks its bounds, and sends it with the title and summary as one signal through `report_safety_judge.judge_suggested_prompts`. A safe verdict covers both.
- **Unsafe text fails the report, and unsafe prompts only drop.** When the prompt verdict is unsafe or missing, `judge_report_prose` judges the text alone. Unsafe text, a refusal, or a judge error sets `unsafe_prose_explanation`, and the summary workflow fails the report with `research_safety_judge_rejected`. Otherwise the run stores `[]` and logs why.
- **Never raises.** A raise would make Temporal retry the activity and repeat the whole research.
- **Each pass replaces the whole set, atomically with the prose.** The run always returns a list, because stored prompts describe the summary the run replaces. The no-repo branch keeps the prose, so it keeps the prompts.

### Fleet steering

The caller activity also passes `steering_section`, resolved by `report_steering.load_research_steering`. `build_initial_research_prompt` renders it verbatim under the research protocol, and renders nothing when it is empty, so a team with no notes pays no tokens for a heading.

Why this stage needs it: dismissing, discussing, or rating an inbox report leaves the person's text as a scout note, and until this landed only scheduled scout runs read those. Research is the stage that produces the findings, actionability, priority, and title, so a reviewer's "this is expected, it's the approval flow" shaped the scout and not the judgment it was actually about.

The research variant pastes only the `pipeline:report-research` audience. For every other note it renders a nudge to search `scout-notes-list` with `text`, once per entity the report names, so the run finds older feedback on similar reports that a newest-first page would drop. Every origin is reachable that way. See the `report_steering` module docstring for the reasoning. The section itself carries the untrusted-input rule, says that a note counts only when it speaks to the same behavior, entity, or area the signals describe, and asks the run to name the note in the explanation of any assessment it changed, so a reviewer can see their feedback land.

`signals_research_steering_attached` fires once per run with `notes_attached`, `dismissal_notes_attached`, `pipeline_notes_attached`, `scratchpad_available`, `memory_protocol`, and `nudge_rendered`. Join it to `signal_report_completed` on `report_id` to read whether steering moved the outcome; there is deliberately no self-reported "steering applied" artefact, because the agent's own claim is weaker evidence than that join.

### Research memory

The same section asks the run to write back what it verified, so the next report over the same entities starts from that judgment instead of re-deriving it.
Findings and assessments die with the run; the scratchpad is the one channel that is entity-keyed, searchable, and shared with the scouts.

It renders only when the run's token carries `signal_scratchpad_internal:write`.
`load_research_steering` takes `memory_writable`, and the caller activity derives it from `oauth.grants_scratchpad_write(RESEARCH_MCP_SCOPES)`, the same constant it mints the token with, so the instruction cannot outlive the scope behind it. That is the implementation side's arrangement too.
Entries are attributed to `pipeline:report-research` through `SignalScratchpad.created_by_identity`, resolved server-side from the sandbox token's task (`pipeline_identity.py`) rather than from anything the agent claims.

What the protocol asks for: entity-keyed judgments (`noise:`, `already_addressed:`, `pattern:`), operational learnings under `pattern:research:<topic>`, and a record of which steering notes were absorbed.
What it forbids: writing anything unverified, restating the report, quoting note or signal text, blind-overwriting a key on a shared keyspace, and omitting `expires_at`.
The report id is interpolated into the section rather than asked for, because the research prompt names one only on a re-research and a first run would otherwise omit or invent it.
The read pointer normally waits until the team's scratchpad holds an entry; under the write posture it ships anyway, because a writer has to read a key before it overwrites it.
`load_research_steering` renders the pointer when the memory protocol renders or the scratchpad holds a live entry. The implementation nudge carries its own search step instead.

Per-run counts of entries read and written are not on the steering event: the calls happen inside the sandbox over MCP, so they are only visible to the pipeline as tool-call telemetry, not as a value the activity holds.

Both stages write, under one gate and three shared rules: describe never quote, search the key then condense, always set `expires_at`. The autostarted implementation run holds `signals_implementation` and keys its entries on a repository (see "Fleet memory the implementation run writes back" in `products/signals/ARCHITECTURE.md`); this stage holds `signals_research` and keys its entries on the entities a report names. Keep the two prompt sections consistent when either changes.

## Local debug commands

These commands are debug-only local-dev tools.
They are not production entrypoints.

### `analyze_report`

File: `../management/commands/analyze_report.py`

Local dev tool (DEBUG only). Runs the agentic research/update flow against synthetic signals.
Will be reworked into an eval harness — keeping it now preserves coverage of the multi-turn research path while the eval infrastructure is built.

- `python manage.py analyze_report research`
  Fresh research run from the hardcoded synthetic signals.
- `python manage.py analyze_report update`
  Loads `fixtures/analyze_report_funnel_research_output.json` as previous report research, appends one extra synthetic signal, and tests the re-research path.

Use this command when changing prompt logic in `research.py`.

### `select_repo`

File: `../management/commands/select_repo.py`

Local dev tool (DEBUG only). Tests repo selection in isolation against synthetic JS SDK signals.
Will be reworked into an eval harness — keeping it now preserves coverage of the sandbox-based repo selection path.

- `python manage.py select_repo`
  Uses the team's actual GitHub integrations to list candidate repos.
- `python manage.py select_repo --repos PostHog/posthog PostHog/posthog-js PostHog/posthog-python`
  Bypasses integrations and uses an explicit candidate list.

Use this command when changing prompt logic in `select_repo.py`.

### `parse_sandbox_log`

File: `../management/commands/parse_sandbox_log.py`

Local dev/testing tool (DEBUG only). Extracts key events from verbose sandbox logs without consuming the full stream — useful for both human inspection and agentic use (e.g., agents reviewing sandbox runs without reading raw S3 log streams).

Renders a concise timeline of: prompts, tool calls, tool outputs, agent messages, and optional thought chunks.

## When editing this flow

- Keep the roles separate:
  summary/title describe what the report is about;
  actionability/priority explain what to do and how urgent it is.
- If you change the output shape of `ReportResearchOutput`,
  update `fixtures/analyze_report_funnel_research_output.json` and
  `fixtures/insight_scene_logic_mode_property_bug.json` too.
- Keep persistence out of `run_multi_turn_research()`.
  If production needs new report artefacts or state transitions, do that in the caller activity/workflow.
- If you change how local debug commands exercise this flow,
  update this file and `../management/AGENTS.md`.
- **If you change any command or the flow, update this file to match**

Fix verification may revise only the Expected impact section of the presentation summary; validation preserves all other sections and chart links.
With Monitoring enabled, verification guidance and proposed-check notes use the entire fixed window from the recorded Monitoring start through the soak deadline. PR completion uses the latest implementation PR merge timestamp; manual entry uses the time Monitoring starts.
Read [Verification plans](../../../../docs/internal/signals-pr-lifecycle.md#verification-plans) when changing these timing instructions.

Read [research access and recovery](../../../../docs/internal/signals-pr-lifecycle.md#github-optional-research-access) when changing GitHub prerequisites or publication. The shared server policy governs all run origins; billing remains separate.
