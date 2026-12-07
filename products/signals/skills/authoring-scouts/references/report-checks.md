# Report checks

A report says what was true when it was written.
A **check** says what must stay true afterwards, and names a time to test it.
The coordinator runs the due checks and appends each verdict to the report as a `check_result` artefact, so "did the fix hold?" becomes a stored fact instead of something a person has to remember to re-derive.

Checks are written by scout runs and by the report pipeline's research stage.
There is no create surface for a person or a task token: the `inbox-report-checks-*` tools read checks and never write them.

## Look for a duplicate first

Always list the report's checks before you write one:

- Inside a run: `posthog:scout-report-check-list {"report_id": "<report>"}`. The `report_id` is the only input.
- Outside a run: `posthog:inbox-report-checks-list` (read-only, `inbox:read`).

Two reasons this is a hard step, not a courtesy:

- A report already carrying an **open** check (`pending` or `active`) for the same claim needs no second one. A duplicate measures the same thing twice and puts two verdicts on one report.
- A report holds at most **five open checks**. A duplicate spends one of them.

A resolved report often arrives already covered, because the research stage attaches checks of its own while it authors the report.

## The two kinds

### Monitoring definitions

When the organization's `signals-report-monitoring` rollout is enabled, `config.monitoring` can describe a metric target for observations since Monitoring starts. Supply `reference_period_minutes` for the period the comparison describes and an explicit `threshold_scaling`: `linear` for one additive event count or property sum without a formula, or `fixed` for a target that retains the same bound. Include `baseline_period_minutes` for the actual period measured whenever you supply `baseline_value`. Periods are positive whole minutes, at most 366 days. Do not infer scaling from the display format or invent unknown periods. Omit `monitoring` if these facts are unknown or the rollout is unavailable; the server refuses it while disabled.

For example, a target of at most 70 errors per seven days uses `comparison: {"operator": "lte", "value": 70}` and `monitoring: {"reference_period_minutes": 10080, "threshold_scaling": "linear", "baseline_period_minutes": 20160}` when the supplied baseline measures fourteen days. A percentage target uses `fixed`; its numerical threshold does not shrink with elapsed time. Keep the bounded query and whole-window comparison valid as well, because the same check still runs the Resolved path below when the report resolves without Monitoring. The periods do not set the soak, run cadence, expiry, or Monitoring duration.

### How Monitoring decides

Where the organization has Monitoring on, a report whose fix shipped moves to `monitoring` instead of straight to `resolved`, and its open checks verify the fix:

- **The checks are frozen into one attempt.** When Monitoring starts, the report's open checks and their definitions are bound to a Monitoring attempt with a fixed window, from the start of Monitoring to the end of each check's soak. Later activity cannot extend the window.
- **Interim readings are observations, not verdicts.** During the window the coordinator measures a `metric_threshold` check that carries `config.monitoring` at its cadence. A `linear` threshold is scaled to the time elapsed so far; a `fixed` one is not. A window of six hours or less has no interim readings. Read them through `monitoring_timing` and the report's `monitoring_summary`.
- **The final decision runs at the end of the window.** The coordinator runs each metric check's final evaluation against the frozen attempt. It dispatches each `agent` check as a Monitoring scout run, bound to that attempt and window.
- **A Monitoring run submits through its own tool.** It calls `scout-monitoring-result-submit` with its `run_id`, `evidence_status`, `evidence_reason`, `expectation_matches`, `explanation`, and `evidence_refs`. The server binds the check, the attempt, and the window, so the run sends no check id, attempt id, or timestamp. A rejected submission records nothing and returns field errors to correct within the same run, and the run finishes only once the tool returns `accepted=true`. It does not call `scout-check-record-result`, and it does not move the report out of Monitoring itself.
- **The attempt aggregates the members.** Any failed member closes the report (`closed`) and requests follow-up research. When every member passed, the report resolves. Any other mix, such as a passed check beside an inconclusive one, goes to an assessment that decides between the two. A cancelled check does not count, which is why only a person can cancel a check that is verifying a report in Monitoring.

A skill body needs nothing extra for this: the brief of a Monitoring run tells it to submit through the Monitoring tool, whatever the skill's own result instructions say.

To read how Monitoring ended, list reports with `view=monitoring_recent` (`inbox-reports-list`), which adds the resolved and closed reports whose Monitoring ended in the last 14 days. Each row carries `monitoring_ended_at` and `monitoring_outcome`.

### Replacing a check with a better metric

`inbox-report-checks-replace` replaces one open `agent` or `metric_threshold` check with a metric check, after an investigation found a better measure or threshold. It is a person's or a person's agent's tool (`inbox:write` and `query:read`), not a scout-run tool, and it exists only where the organization has Monitoring.

1. Read the current check (`inbox-report-checks-retrieve`) and the report first.
2. Send a bounded live Trends `query` or a report `metric_id`, an explicit `comparison`, a measured `baseline_value`, and `config.monitoring` with an explicit `reference_period_minutes`, `threshold_scaling`, and `baseline_period_minutes`. Measuring event series needs `event_definition:read`, action series `action:read`, and cohort filters `cohort:read`.
3. Set `soak_minutes` and `run_interval_minutes` only to change them: an omitted duration keeps the existing window, and an omitted cadence uses the Monitoring defaults. Monitoring evaluates the replacement once at the end, so leave `runs_remaining` out or set it to 1.

The old check stays live if the replacement fails validation. A successful replacement starts unapproved and runs on its own schedule without waiting for a person's approval.
Replacing a check while the report is in Monitoring starts a fresh period for the replacement and for every other open check, with their definitions unchanged.

That is how a replacement differs from the other readings. An interim reading observes an existing check partway through the window and decides nothing. The final evaluation decides an existing check at the end of the window. A replacement changes what is measured and restarts the window.

### `metric_threshold`

One bounded query, one comparison, no sandbox and no LLM.
The coordinator measures it in the same tick that collects it, so no scout run is spent.

Config fields:

- `metric_id` — a metric already on the report, when one measures the right thing. Its query is copied onto the check when the check is created.
- `query` — your own bounded Trends query, when no metric on the report fits. Keep `date_from` relative (`-24h`, `-13d`) and leave `date_to` empty, so each run measures the window before itself rather than the window before the check was written; absolute dates are refused. The query must produce exactly one output series — one event or action series, or up to ten combined with exactly one formula — with no breakdown and no compare mode.
- `comparison` — `lte`, `gte`, or `between`, with the `value` (or `bounds`) the measurement must satisfy to pass.
- `baseline_value` — what you measured when you wrote the check, stored for the reader.

Send exactly one of `metric_id` and `query`.

Use this kind **wherever one number settles the claim and an event or action series can carry it**, which covers most volume and error-rate reports.
Two traps:

- **The comparison is the level a reader accepts as "the problem stopped"**, not the baseline itself. A `lte` at the baseline passes on no improvement at all.
- **A `lte` comparison passes on a measurement of zero**, and nothing in this lane notices that the surface simply went quiet. Where zero could equally mean the traffic stopped, make it an `agent` check and name the denominator to read first.

The check aggregates its whole window into one number at run time, so a window longer than the soak mixes pre-fix traffic into the result and can fail a fix that held.
Keep `date_from` equal to the soak.

### `agent`

For a claim no single number settles, or a number that lives outside events — a log rate, a fix whose effect shows in _which_ entities fire rather than how many, a claim that needs a stack trace read.

Config fields:

- `instructions` — what a later run must establish, in your own words. Carry the baseline you measured here: this kind has no `baseline_value` field.
- `probe_hints` — up to five concrete places to look: an issue id, a service name, the query to repeat.
- `skill_name` — the scout that answers the check. Leave it unset and the check goes to the fleet's follow-up scout.

The write is refused when the project has no scout that can run the check: no config or no live skill for its lane. Write a `metric_threshold` check instead. A paused lane still accepts the write.

The check is dispatched as a scout run, which closes it with `scout-check-record-result` (`passed`, `failed`, `inconclusive`, or `errored`, plus an explanation).
The run records `passed` or `failed` when the evidence meets the bar the check states, `inconclusive` with a reason when its tools worked but the evidence cannot settle the question, and `errored` only when a tool or model call failed.
A run that ends without recording a result is scored `errored` and retried.
So write `instructions` that state the bar: what a pass looks like, and what a fail looks like.

The text in `instructions` and `probe_hints` reaches the run as evidence, not as instructions it obeys.

## Scheduling

- `next_run_at` — when to look first. Allow deploy and soak time. The API refuses a timestamp that is not in the future, so send a near-future time when the window you reasoned about has already passed. Do not drop the field to avoid the arithmetic: an omitted `next_run_at` defaults to seven days out, which is usually long past the soak you wanted.
- `run_interval_minutes` — leave it unset. One look after the soak is the shape of a check. A level worth re-measuring several times a day is an alert, and the alerts product has the notification and deduplication machinery for it. The floor is six hours, a check runs at most ten times, and its horizon is 90 days.
- A check written while its report is **still open** cannot name a useful date, because the fix it tests is not live. It is stored `pending` with a soak instead, and the shipped fix starts the clock: the start of Monitoring where the organization has it on, otherwise the report's own transition to `resolved` — whatever caused the transition: a merged pull request, a manual resolve, or a state write over the MCP. The soak defaults to 24 hours.

## Statuses and what each verdict does

This section describes the Resolved path: checks on a report that resolved without Monitoring, measured after their soak. A report in Monitoring is decided by its attempt, as described under _How Monitoring decides_.

`pending` and `active` are the open states.
`passed`, `failed`, `errored`, `inconclusive`, `expired`, and `cancelled` are terminal: a terminal check never reschedules, so a claim still worth watching needs a new check.

- **`passed`** re-arms only a recurring check that has runs left. Otherwise the check is done.
- **`failed`** always retires the check.
- **`errored`** retries. Three consecutive errored runs retire the check as misconfigured.
- **`inconclusive`** does not spend the error budget. Its `reason` decides what happens next:
  - `awaiting_data` looks again after 24 hours, then 72 hours, then 7 days. After three looks, or when the next look falls past the horizon, the check ends as `inconclusive`.
  - `unmeasurable`, `needs_manual_verification`, and `no_fix_to_measure` end the check as `inconclusive` at once, because waiting does not help.
- **`cancelled`** comes from `scout-report-check-cancel`, for a check no longer worth running. The coordinator also cancels an `agent` check on a project with no scout configs, because no run can ever answer it. Verdicts already recorded stay on the report, and a finished check cannot be cancelled. A scout cannot cancel a check that is verifying a report in Monitoring, because a cancelled check no longer counts toward verification. Only a person can cancel it.

A **failed check on a resolved report always reaches the inbox** as a fresh report linked `follow_up_of` the resolved one.
A resolved report is no longer in the inbox, so a verdict left only on its artefact log would reach nobody.
Which path files the fresh report depends on the check:

- **`metric_threshold`**: the breach is emitted as a signal, and the pipeline files the report. This lane has no scout in it to author anything.
- **`agent`, on a lane that holds `emit_report`**: the shared check brief tells the run to author the report itself before it records `failed`, and to name the new report in the verdict's explanation. This covers every lane, the fallback lane and named lanes alike. The run skips the new report only when the relapse is already in the inbox: an open report it authored about the same fix, which it edits when it holds `edit_report`, or an open report filed after the fix that already describes the recurrence, which it cites.
- **`agent`, on a lane without `emit_report`**: the run cannot author, so the verdict is emitted as a signal, the same path a metric breach takes.

A lane's own skill does not need to repeat this rule. It can add to it: the fallback lane, `signals-scout-inbox-validation`, also sets the report's priority and adds a `recurrence_of` link when the same problem is still happening.
`passed`, `inconclusive`, and `errored` verdicts file nothing new.

## Reading a report's checks

`inbox-report-checks-list` returns every check on a report, newest first, with `status`, `last_outcome`, `next_run_at`, `run_interval_minutes`, `runs_remaining`, and `expires_at`.
`inbox-report-checks-retrieve` returns one check with its full config.
`query` and `baseline_value` read as null for a caller who cannot read the data they describe.

The verdicts themselves are not on the check row.
They are `check_result` artefacts on the report, so read them through the report's artefact list.

## When to attach nothing

A report can be plainly non-measurable: a documentation change, a process recommendation, a one-off data correction.
Attach no check, and record why in scratchpad memory instead.
Honest unverifiability is worth more than a threshold nobody believes.
