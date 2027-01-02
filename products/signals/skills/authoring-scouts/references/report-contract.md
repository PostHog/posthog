# The report channel: `emit_report` / `edit_report`

A report-producing scout's output is the **report channel**: it does its research, then authors (or edits) a full inbox `SignalReport` directly, 1:1.
This reference is the contract for that channel: the tools, their fields, when to author vs. edit, and the two behaviors to design around (it isn't idempotent, and the pipeline may later rewrite what you authored).

The channel is granted via the skill's frontmatter `allowed_tools`: **every report-producing scout lists both `emit_report` and `edit_report` there**; see [Granting the tools](#granting-the-tools).
A scout with a product-specific output omits both tools. See [Scouts with a product-specific output](#scouts-with-a-product-specific-output).

> **Tool names vs. opt-in strings.** The callable MCP tools are
> **`scout-emit-report`** and **`scout-edit-report`** — those are the names you
> invoke. The bare `emit_report` / `edit_report` (underscored) used throughout this doc and below
> are the **opt-in strings** you list under `allowed_tools`; they are not callable tool names. And
> like every `scout-*` tool, **both report tools require the current `run_id`** (the run
> you're executing in) on every call — omitting it fails validation.

## Contents

- [Author vs. edit](#author-vs-edit)
- [`emit_report` — author a full report](#emit_report--author-a-full-report)
  - [Repairs and quality hints](#repairs-and-quality-hints)
  - [Measuring impact](#measuring-impact)
    - [Choosing the kind](#choosing-the-kind)
    - [Keeping the query live and bounded](#keeping-the-query-live-and-bounded)
    - [Keeping semantics separate from formatting](#keeping-semantics-separate-from-formatting)
    - [Titling and captioning](#titling-and-captioning)
    - [Snapshots are optional cached fallbacks, not estimates](#snapshots-are-optional-cached-fallbacks-not-estimates)
    - [A reader may see the tile without its data](#a-reader-may-see-the-tile-without-its-data)
    - [Caps, and what an edit does](#caps-and-what-an-edit-does)
  - [Attaching charts](#attaching-charts)
  - [Suggesting follow-up prompts](#suggesting-follow-up-prompts)
  - [Tagging the report](#tagging-the-report)
  - [Linking the source issues](#linking-the-source-issues)
  - [Opening a draft PR (autostart)](#opening-a-draft-pr-autostart)
- [Choosing `suggested_reviewers` — how a report gets assigned to a human](#choosing-suggested_reviewers--how-a-report-gets-assigned-to-a-human)
- [`edit_report` — update an existing report](#edit_report--update-an-existing-report)
  - [Changing the work decisions](#changing-the-work-decisions)
  - [Linking a fix that already exists](#linking-a-fix-that-already-exists)
  - [Merging duplicates](#merging-duplicates)
  - [Changing a plan's steps](#changing-a-plans-steps)
  - [Replacing the report's pull request](#replacing-the-reports-pull-request)
  - [Re-confirming a report you already filed](#re-confirming-a-report-you-already-filed)
- [Finding "the report I made last time"](#finding-the-report-i-made-last-time)
- [Dedup: the retry is covered, the near-duplicate is not](#dedup-the-retry-is-covered-the-near-duplicate-is-not)
- [The pipeline may rewrite what you authored (accepted)](#the-pipeline-may-rewrite-what-you-authored-accepted)
- [Granting the tools](#granting-the-tools)
  - [Scouts with a product-specific output](#scouts-with-a-product-specific-output)

## Author vs. edit

| You have…                                                                                                       | Use                                                                                                             |
| --------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| A finished, well-formed finding no existing report covers — file it **1:1** with full control of title/summary. | `emit_report`                                                                                                   |
| New information about a report that already exists (one you authored last run, or a pipeline report).           | `edit_report`                                                                                                   |
| An observation you can't yet stand behind as a standalone report.                                               | Neither — write a scratchpad entry and keep investigating (see [`dedupe-and-memory.md`](dedupe-and-memory.md)). |

The report bar is high: author only when you'd stand behind the report as a standalone inbox item a human will act on.
A weak or partial observation belongs in the scratchpad, where a future run (with more evidence) can pick it up — not in the inbox.

## `emit_report` — author a full report

Judges the report for safety, then persists it at the judged status.

| Field                       | Type                              | Notes                                                                                                                                                                                                                                                                                                                                          |
| --------------------------- | --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `run_id`                    | string, required                  | The current run's id — the run you're executing in, same as every `scout-*` tool.                                                                                                                                                                                                                                                              |
| `title`                     | string, required, ≤300, non-empty | The inbox headline. One specific, quantified line.                                                                                                                                                                                                                                                                                             |
| `summary`                   | string, required                  | The report body prose — one tight passage a busy human can act on: a **quantified hook** (what's happening, with numbers), the **pattern** that makes it signal rather than noise, the suspected-cause **hypothesis**, and the **recommendation**. Cite entities inline as markdown links so the reader pivots straight to source (see below). |
| `evidence`                  | list, required, 1–50              | Each `{description, source_id}`. Becomes a bound signal row backing the report. `source_id` is the citable entity id. Hard cap of **50** — summarize/trim before calling; a longer list fails validation before the report is judged or persisted.                                                                                             |
| `actionability_explanation` | string, required                  | One sentence justifying the actionability call below.                                                                                                                                                                                                                                                                                          |
| `actionability`             | enum, required                    | `immediately_actionable` / `requires_human_input` / `not_actionable`. You make this call — the channel does not re-research it. See _Choosing actionability_ below.                                                                                                                                                                            |
| `already_addressed`         | bool, default `false`             | Set when the underlying issue is already handled and you're filing for the record.                                                                                                                                                                                                                                                             |
| `metrics`                   | list, ≤6, optional                | Typed impact measurements the inbox shows as tiles. The report's full set. Each `{metric_id, title, kind, query, role?, value?, value_at?, series?, value_format?, unit?, caption?}`. See _Measuring impact_ below.                                                                                                                            |
| `charts`                    | list, ≤20, optional               | Queries the inbox draws on the report — the report's full set, replacing any it already had. Each `{chart_id, title, query, caption?, size?}`. See _Attaching charts_ below.                                                                                                                                                                   |
| `suggested_prompts`         | list, ≤3, optional                | Follow-up prompts the inbox offers above the report's `Ask AI` box (questions to ask, or next-step actions to request), each ≤200 characters and all distinct. See _Suggesting follow-up prompts_ below.                                                                                                                                       |
| `tags`                      | list, ≤10, optional               | Lowercase kebab-case slugs naming the report's _category_ (`cost-spike`, `tracking-gap`), not the entity. See _Tagging the report_ below.                                                                                                                                                                                                      |
| `source_issues`             | list, ≤5, optional                | The GitHub issues the report is about, each `{"url": "https://github.com/<owner>/<repo>/issues/<number>"}`. See _Linking the source issues_ below.                                                                                                                                                                                             |

**Cite each entity as a link, not a bare id.** In `summary` and in `evidence` descriptions, write
the entity you name as a markdown link: reuse the url the returning tool attached (`_posthogUrl`
and friends), else build one with `generate-app-url`, and keep the bare id when neither reaches
the entity itself. Two spots stay plain text, because the inbox renders them as text: `title`, and
the summary's first line, which the inbox lifts out as the card headline. The harness prompt
(_Linking what you reference_) carries the full rule.

**Section labels are where a Slack thread splits.** A destination with "Post reports as a thread" on posts a short lead in the channel and each later section as a reply.
A heading (`## Evidence`) and a bold label on a line of its own (`**Evidence**`) both mark a section, so write the outline you want the reader to get and either form works.
Leave a blank line above each label, since a label the line above runs onto is part of that paragraph rather than a new section.

**Status is decided for you, from safety × actionability:**

| Safety judge | `actionability`          | Resulting status | Surfaces in inbox? |
| ------------ | ------------------------ | ---------------- | ------------------ |
| safe         | `immediately_actionable` | `READY`          | yes                |
| safe         | `requires_human_input`   | `PENDING_INPUT`  | yes                |
| safe         | `not_actionable`         | `SUPPRESSED`     | no                 |
| unsafe       | (any)                    | `SUPPRESSED`     | no                 |

**Choosing actionability.** The harness prompt carries the full criteria; the call comes down to what a person would have to supply.

1. `immediately_actionable` — a coding agent could take concrete, useful action right now: a bug fix, an experiment reaction, a flag cleanup, a UX fix, or a deep investigation with a clear jumping-off point.
   An unknown root cause does not disqualify a report. When you name the evidence, the code surface, or a failure path someone can reproduce, the investigation is the action.
2. `requires_human_input` — a code change is plausible, but a person must first make a call only a person can make: a product decision, a trade-off between valid approaches, business context that is not in the data or the code.
   Name that decision in `actionability_explanation`. If you cannot name it, the report is not waiting on a human.
3. `not_actionable` — no answer would lead to code work.

In doubt between the first two, pick `immediately_actionable`; in doubt between the last two, pick `not_actionable`.
It is not a free hedge: autostart only considers an immediately-actionable report, so parking one costs it the draft PR a person then has to start by hand.

The result tells you what happened: `report_id` (always set when a report was persisted — **even when suppressed**, so you can edit or dedup against it), `report_status` (the birth status — `ready` / `pending_input` / `suppressed` — the field is named `report_status` in the response, not `status`), `emitted` (true only when it actually surfaced — `READY` / `PENDING_INPUT`), `safety_explanation`, `skipped_reason` (set only when the call created no report: a preflight gate stopped it — the AI-data-processing / source-enabled gates that govern every scout write — or an open report already names one of its `source_issues`), and `quality_hints` (see _Repairs and quality hints_ below).

### Repairs and quality hints

`emit_report` and `edit_report` check the title, summary, and suggested prompts before anything else, and return each match in `quality_hints` (`check_id`, `severity`, `field`, `message`).

- A `repair` hint means the stored text differs from what you sent. The tool fixed a summary escaped one level too many (literal `\n` with no real line break, or only escaped backticks), or left out a suggested prompt past its bounds. A left-out prompt is dropped whole, never cut, and the rest of the report is still stored.
- A `hint` means the text was stored as sent, for example a title written like a pull request title. Correct it with `edit_report` when the hint applies.

So a hint is not a failure. Read `quality_hints` before you decide that a write went wrong, and read the stored report with `inbox-reports-retrieve` before a follow-up edit, because the stored text is what the edit replaces.
A refused call returns no `quality_hints`: its error names the problem, including any prompt the repair left out, and nothing was written.
An `edit_report` result also carries `warnings`, one per request field the edit did not apply, with the reason. The rest of that edit landed.

### Measuring impact

`metrics` carries the typed measurements that tell a reader what the observation changes, and how many people it reaches.
A consumer draws each one as a tile: the figure with its unit, the title, the window the query covers, and a small trend strip.
Use one `primary` metric for the key observation, and `supporting` metrics for the facts around it.

The Inbox shows live metrics on report rows and in report detail when `signals-report-metrics` is enabled.
The server checks this organization-level flag on each scout write that supplies a non-empty metric list.
The flag is independent of `signals-report-charts`.

When the flag is off or its check fails:

- `emit_report(metrics=[...])` stores the report without the supplied metrics.
- `edit_report(metrics=[...])` ignores the supplied metrics and preserves the report's existing set.
- `edit_report(metrics=[])` still clears the set. Omitting `metrics` preserves it.

The server drops gated metrics before the safety judge.
Keep the report useful without metrics, and do not retry a write to bypass the flag.
Local development with `DEBUG=True` enables the metric write path without a flag check.

**Omit a metric you cannot measure honestly.**
A weak number is worse than none.
One support ticket and a single migration crash tell the reader nothing.
Nor does a rate over a handful of attempts, or a count with no person context.

| Field          | Type                | Notes                                                                                                                                                                         |
| -------------- | ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `metric_id`    | string, required    | Your own slug (lowercase letters, numbers, `_`, `-`, starting with a letter or number), ≤100 characters. Unique within the report, and the key a later edit updates it under. |
| `title`        | string, required    | What was observed, and for whom, in one line: `Users who hit "Not found" opening a shared chat link`, not a label such as `Users affected`. ≤200 characters.                  |
| `kind`         | enum, required      | What the value measures. See _Choosing the kind_ below.                                                                                                                       |
| `query`        | object, required    | The bounded live query behind the figure. See _Keeping the query live and bounded_ below.                                                                                     |
| `role`         | enum, default       | `primary` for the report's key observation, else `supporting` (the default). At most one `primary` per report.                                                                |
| `value`        | number, optional    | A snapshot you measured in this run. Optional cached fallback only. Pair it with `value_at`.                                                                                  |
| `value_at`     | timestamp, optional | When you measured `value`. ISO-8601 with a timezone, and not in the future.                                                                                                   |
| `series`       | list, optional      | Trailing per-bucket values from the same run, oldest first, ≤14 points. Part of the snapshot, so it needs `value` and `value_at`.                                             |
| `value_format` | enum, default       | How to print the figure: `count`, `percentage`, `percentage_scaled`, `duration`, `currency`, or `number` (the default).                                                       |
| `unit`         | string, optional    | Short suffix that completes the figure, ≤40 characters. See _Keeping semantics separate from formatting_ below.                                                               |
| `caption`      | string, optional    | Only what the tile cannot show, ≤500 characters. See below.                                                                                                                   |
| `comparison`   | object, optional    | Legacy. Leave it unset.                                                                                                                                                       |

A primary affected-users metric and a supporting rate, as they arrive in `metrics`:

```json
[
  {
    "metric_id": "people-hitting-not-found",
    "title": "Users who hit \"Not found\" opening a shared chat link",
    "kind": "affected_users",
    "role": "primary",
    "value": 412,
    "value_at": "2026-06-18T09:00:00Z",
    "value_format": "count",
    "unit": "users",
    "series": [38, 41, 55, 60, 49, 52, 58, 61, 57, 63, 66, 71, 68, 74],
    "query": {
      "kind": "InsightVizNode",
      "source": {
        "kind": "TrendsQuery",
        "dateRange": { "date_from": "-13d" },
        "interval": "day",
        "series": [
          {
            "kind": "EventsNode",
            "event": "shared_link_failed",
            "math": "dau",
            "properties": [{ "type": "event", "key": "reason", "operator": "exact", "value": ["not_found"] }]
          }
        ]
      }
    }
  },
  {
    "metric_id": "shared-link-failure-rate",
    "title": "Shared chat links that fail to open",
    "kind": "error_rate",
    "value_format": "percentage_scaled",
    "unit": "failure",
    "caption": "Production traffic only.",
    "query": {
      "kind": "InsightVizNode",
      "source": {
        "kind": "TrendsQuery",
        "dateRange": { "date_from": "-13d" },
        "interval": "day",
        "series": [
          {
            "kind": "EventsNode",
            "event": "shared_link_opened",
            "math": "total",
            "properties": [{ "type": "event", "key": "environment", "operator": "exact", "value": ["production"] }]
          },
          {
            "kind": "EventsNode",
            "event": "shared_link_failed",
            "math": "total",
            "properties": [{ "type": "event", "key": "environment", "operator": "exact", "value": ["production"] }]
          }
        ],
        "trendsFilter": { "formula": "B / A", "aggregationAxisFormat": "percentage_scaled" }
      }
    }
  }
]
```

#### Choosing the kind

Choose by what the reader will ask, not by what the source makes easy.

| Kind                | Use it for                                                                                                                                                                                                        | Query shape                                                                                                                                                 |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `affected_users`    | Anything a person experiences: a captured exception with person context, a dead click, a rage click, a failed request on a surface, a broken URL.                                                                 | Exactly one series, `math: "dau"`. `value_format: "count"`.                                                                                                 |
| `affected_sessions` | A source that establishes sessions but not people.                                                                                                                                                                | Exactly one series, `math: "unique_session"`. `value_format: "count"`.                                                                                      |
| `occurrences`       | Noise, and backend failures: a report asking the team to stop reporting something as an error, a Temporal, Celery, or job exception with no person on the event, or a volume counter such as tool calls per week. | Total count. `value_format: "count"`.                                                                                                                       |
| `error_rate`        | A flow that fails.                                                                                                                                                                                                | Two series plus one formula such as `B / A`, with percentage formatting.                                                                                    |
| `conversion_rate`   | A flow that stalls.                                                                                                                                                                                               | Same shape as `error_rate`.                                                                                                                                 |
| `duration`          | A source that measures time.                                                                                                                                                                                      | A numeric property aggregation such as `avg` or `p95` with `math_property`. `value_format: "duration"`, `unit` of `ms` or `s`, and a non-negative snapshot. |
| `revenue`           | A source that measures money.                                                                                                                                                                                     | A `sum` over the amount property with `math_property`. `value_format: "currency"`, `unit` of an uppercase three-letter ISO code such as `USD`.              |
| `custom`            | A measurement that no kind above covers.                                                                                                                                                                          | Still needs a live event or action query.                                                                                                                   |

**A figure with no event or action query behind it stays in the prose.**
A database statistic, a build time read from another tool, or a number quoted from an external source has no query, so it cannot be a metric.

**A noise report where nobody was hurt takes `occurrences`, never `affected_users`.**

**The server checks the aggregation for `affected_users` and `affected_sessions` only.**
A plain event count formatted as `duration` or `revenue` passes validation and then prints a count beside a time or currency unit, so pick the aggregation from the row above rather than relying on the refusal.

**An `affected_users` metric means distinct PostHog people**, not sessions, events, requests, traces, groups, or the report's signal count.
`affected_sessions` means distinct sessions.
Group math and a formula are refused on both, because the total comes from the series math alone.

#### Keeping the query live and bounded

The query is the source of truth; it runs again every time a reader opens the report.
So attach a query you ran successfully in this session, the same rule the charts carry.

- **One `InsightVizNode` wrapping one `TrendsQuery`.** Any other node kind is refused at write time.
- **Event and action series only.** Every source series must be an `EventsNode` with a non-empty `event`, or an `ActionsNode` with a positive integer `id`. This is what lets the server check a reader's access without an unbounded query fan-out.
- **A relative window that advances with time.** `dateRange.date_from` must be relative (`-13d`, `-30d`), at most 366 days, and `date_to` must be empty. Default to `date_from: "-13d"` with `interval: "day"`, which gives 14 inclusive daily buckets including today. `interval` accepts `second` through `year`.
- **At most 1,000 estimated longitudinal points**, counting the current partial bucket. One hourly series over roughly six weeks fits.
- **Exactly one output series.** Without a formula that means exactly one source series. A rate may combine up to 10 source series with exactly one formula. A breakdown and compare mode are both refused, because either can multiply the output at run time.
- **Keep the filters that reproduce the observation**, so the figure measures the thing the report describes.

**Consumers own the display.** The report derives two shapes from the stored query: `BoldNumber` for the whole-window `aggregated_value`, and `ActionsBar` for the longitudinal buckets.
The display you author does not control how the report draws the metric.
Run the total-value shape when you measure a snapshot, because a bar or line response gives no whole-window total.
Never sum distinct-user buckets, since one person can appear in several.

#### Keeping semantics separate from formatting

`kind` says what the metric measures. `value_format` says how to print it.

- A non-currency `unit` is one lowercase word that completes the figure, because the report prints it next to the number: `users`, `sessions`, `events`, `runs`, `calls`.
- For a rate, name what the share means: `failure` for an error rate, `conversion` for a conversion rate. `%` is redundant and is dropped.
- Use `percentage` for percentage points (`34` means 34%) and `percentage_scaled` for 0–1 ratios (`0.34` means 34%).
- **A percentage query must set `aggregationAxisFormat` to exactly the same value as `value_format`.** A missing or numeric axis format is invalid.

#### Titling and captioning

The tile prints the figure, the unit, the title, and the window together, so never state one fact twice across them.

Leave `caption` empty unless it carries something the reader needs and cannot see:

- a filter that narrows the count (`Production only, excluding internal users`),
- why a longer window was needed,
- a caveat on the data (`Person context is missing on about a third of these events`).

A caption that restates the title, the unit, or the window is noise.
The strip shows at most the trailing 14 buckets, so a window longer than 14 days needs the caption that explains it.

#### Snapshots are optional cached fallbacks, not estimates

A snapshot keeps an inbox list read cheap.
It never replaces the required live query.

- Send a snapshot only for a value you measured in this run. Zero is a real measurement; null means unavailable.
- A `count` snapshot and series must be non-negative whole numbers. A rate snapshot must sit inside its format's range (0–100 for `percentage`, 0–1 for `percentage_scaled`).
- **Never author a snapshot-only or queryless row.** Those shapes are legacy or malformed, and the server always redacts them.
- **Leave `comparison` unset.** The server does not yet keep an adjacent comparison window live, so an authored comparison is stored and never shown.

A refresh replaces `value`, `value_at`, and `series`, records each bucket's label in `series_buckets`, and clears `comparison`.
It runs only when a client posts to the report's `refresh_metrics` endpoint; reading a report does not refresh anything on its own.
Listing reports never executes a metric query: a row carries the metric metadata and any readable cached snapshot, but no query definition.

#### A reader may see the tile without its data

A metric snapshot is measured without a requesting user, while a report read is authorized as the viewer.
When the server cannot prove the two are equivalent, the metric stays in the response with its data-bearing fields redacted.

- **A cohort reference, including a nested one, hides the metric from every reader.** There is no cohort object access policy to prove access against, so this is an intentional safety limit rather than a display bug. Keep a cohort filter out of a metric query.
- A reader can also lose the query, the snapshot, or both for access reasons you cannot see while authoring: a property restriction, a missing token scope, an action they cannot read, or an unfamiliar filter shape.

So a metric is not a way to deliver a number to a reader who could not run the query themselves.
Keep the figure the report's argument depends on in the `summary` prose, where every reader gets it.

#### Caps, and what an edit does

At most one `affected_users` metric, and 60,000 characters of query JSON across the report.
Prefer the few measurements that change the decision.

**`metrics` on an edit is the report's whole set, not an addition**, exactly like `charts`.
Omit the field to keep the metrics the report has, send the complete replacement list to change them, or send `metrics: []` to clear them.
Re-send a `metric_id` with a newer query or snapshot to replace that metric.
Read the report first (`inbox-reports-retrieve` returns its metrics) when you mean to add one.
**A metric that comes back with a null `query` is redacted, not empty.** You cannot re-send it, because the write shape requires a query, and leaving it out deletes that tile. Omit `metrics` altogether on such a report, and leave the change to a reader who can see every row.

When the flag permits a metric write, every metric title, caption, snapshot, and query goes before the safety judge, the same as the report prose.

### Attaching charts

`charts` puts the data next to the claim, so a reader sees the move instead of taking the number on trust.
Worth it when the _shape_ is the point — a trend that broke, a distribution that shifted, a funnel step that collapsed.
A chart restating one number the summary already gives is noise; just write the number.

| Field      | Type             | Notes                                                                                                                                                                                                  |
| ---------- | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `chart_id` | string, required | Your own slug (lowercase letters, numbers, `_`, `-`). How the summary points at the chart, and the key a later edit refreshes it under. Unique within the report.                                      |
| `title`    | string, required | Heading above the chart.                                                                                                                                                                               |
| `query`    | object, required | An `InsightVizNode`, `DataVisualizationNode` (a `HogQLQuery` source, plus `display` and `chartSettings` for a graph), or `SavedInsightNode` (by `shortId`). Any other `kind` is refused at write time. |
| `caption`  | string, optional | One line on what to look at.                                                                                                                                                                           |
| `size`     | enum, optional   | `small` / `medium` / `large`. Leave it out unless the default looks wrong — the inbox sizes a chart from its query (a big single number gets a short box, a retention grid a tall scrolling one).      |

A trends chart and a graph built from SQL, as they arrive in `charts`:

```json
[
  {
    "chart_id": "exceptions-daily",
    "title": "Exceptions per day",
    "caption": "The step up starts on 18 June.",
    "query": {
      "kind": "InsightVizNode",
      "source": {
        "kind": "TrendsQuery",
        "dateRange": { "date_from": "2026-06-01", "date_to": "2026-07-02" },
        "interval": "day",
        "series": [{ "kind": "EventsNode", "event": "$exception", "math": "total" }],
        "trendsFilter": { "display": "ActionsLineGraph" }
      }
    }
  },
  {
    "chart_id": "exceptions-by-type",
    "title": "People affected, by exception type",
    "query": {
      "kind": "DataVisualizationNode",
      "source": {
        "kind": "HogQLQuery",
        "query": "SELECT exception_type, uniq(distinct_id) AS people FROM ... GROUP BY exception_type ORDER BY people DESC"
      },
      "display": "ActionsBar",
      "chartSettings": { "xAxis": { "column": "exception_type" }, "yAxis": [{ "column": "people" }] }
    }
  },
  {
    "chart_id": "exceptions-by-type-daily",
    "title": "Exceptions per day, by type",
    "query": {
      "kind": "DataVisualizationNode",
      "source": {
        "kind": "HogQLQuery",
        "query": "SELECT toDate(timestamp) AS day, exception_type, count() AS occurrences FROM ... GROUP BY day, exception_type ORDER BY day"
      },
      "display": "ActionsLineGraph",
      "chartSettings": {
        "xAxis": { "column": "day" },
        "yAxis": [{ "column": "occurrences" }],
        "seriesBreakdownColumn": "exception_type",
        "showLegend": true
      }
    }
  }
]
```

**A graph from SQL needs its axes named.** Setting `display` without `chartSettings` draws an empty box; `chartSettings.xAxis.column` and `chartSettings.yAxis[].column` say which columns of the result are which.
Omit `display` altogether and the node renders the result table, which reads better than a chart for a handful of rows.

**A graph from SQL needs one row per x-axis value.** The x axis is built from the result rows in the order they arrive, so a query that also groups by a second dimension puts several rows at the same x position and the line zigzags instead of trending.
Either aggregate the query down to one row per x value, or name the second dimension in `chartSettings.seriesBreakdownColumn`, which pivots those rows into one series per value of that column.
For a time series per segment, an `InsightVizNode` wrapping a `TrendsQuery` with a `breakdownFilter` is usually cleaner than SQL.

**Only the node's `kind` and its serialized size are checked on write.** A well-formed node of an allowed kind carrying a broken query is stored without complaint, then fails to draw when a reader opens the report, and nothing reports that back to the scout.
So a scout should attach a query it has already run in the same session, or point at an insight that already exists via `SavedInsightNode`, rather than composing a node from memory.
This is the single most useful thing to reinforce in a scout body that leans on charts.

**A chart query must not carry anything executable.** HogVM `bytecode` (what conditional formatting compiles to), a nested `HogQuery`, and `sendRawQuery` are each refused with a 400 wherever they sit in the node, because a chart renders data rather than running code in the reader's session.
A nested `SuggestedQuestionsQuery` is refused the same way, for cost rather than execution: its runner calls an LLM, so a chart carrying one buys a completion every time a reader opens the report.
A query over a warehouse connection is fine as long as it goes through HogQL: keep `connectionId`, drop `sendRawQuery`.
So a direct-warehouse query you ran with the raw-SQL bypass has to be rewritten before it can be attached.

**Placement comes from the summary.** A markdown link with a `chart:` target — `[Daily signups](chart:signups-drop)` — draws the chart at that point in the body; a chart you never reference still renders, after the prose.
Reference each chart once: a repeated reference reads as pointing back at the chart, not as asking for a second copy of it.
Two references in one paragraph sit side by side, so put a pair you want compared in a paragraph of their own.
A reference inside a code span, a table cell, or a heading has no room to draw — its chart falls to the end of the report instead.

**The summary has to read without the charts.** A report can also be delivered to Slack, where each reference degrades to the plain label it was given and the charts follow the prose as images rather than sitting inline.
Only `InsightVizNode` and `SavedInsightNode` charts render there, at most three per report with referenced charts first; a `DataVisualizationNode` chart shows only in the inbox.
"Signups fell 60% over the week" survives that; "the chart below shows the drop" leaves a Slack reader with nothing.

**Pin the window** to absolute dates wherever the node supports it, so a reader opening the report days later sees the data you wrote about rather than whatever a relative range resolves to then. This holds for charts alone. A metric and a follow-up check measure the period before each run, so each one needs a relative `dateRange.date_from` and an empty `date_to`. An absolute window is refused there.

**`charts` on an edit is the report's whole set, not an addition.**
It replaces what the report had, the way `summary` replaces the summary — so send every chart you want kept, and re-send an id under a newer window to refresh that chart.
Leave `charts` out entirely and the report keeps the ones it has; read the report first (`inbox-reports-retrieve` returns its `charts`) when you mean to add to them.
Send `charts: []` to take every chart down, for when the finding has moved on and the old chart would now mislead.
Cap is **20 charts per report** (and a combined query-size budget), which is far more than most reports should use. Each chart runs its query when the report is opened, so attach the ones that carry the argument rather than everything you looked at: three charts a reader studies beat a dozen they scroll past.

### Suggesting follow-up prompts

`suggested_prompts` are prompts the inbox offers above the report's `Ask AI` box: follow-up questions, and next-step actions the reader can send as a request.
Clicking one sends it at once to an agent run that gets the report as context. The reader cannot edit it first, so write each prompt as the exact request to send.
You did the research and know which threads you left open and what should happen next, so this hands the reader that knowledge instead of leaving them to invent a prompt from an empty box.

Optional, and worth it only when you can name a prompt worth an agent run.
Write none rather than pad to the cap — a report with no suggestions looks exactly as it did before.

**Ask what your research left open, not what it already answered.**
A question the summary answers spends an agent run restating the report.
Good ones widen the finding (who else is affected, since when, what changed), test a hypothesis you could not, or ask for the next step you did not have the standing to take.

**Offer the action your report recommends, so acting on it is one click.**
The prompt reaches an agent run that can investigate, carry out the report's recommendation, and work the report itself — its work log and its state — so a good action prompt names the concrete work: "Create the alert the report recommends, then mark this report resolved".
Fold in "mark this report resolved" only when the action completes in place — an action that lands as a pull request must not resolve the report, because a caller resolve closes the report's open PR and the merge resolves the report on its own.
Suggest only actions your report's own recommendation makes concrete; leave anything a human should weigh first (deleting data, changing a flag serving live traffic) as a question instead.

**Write each prompt as the reader would send it, in their words** — a question they would ask or a request they would make — and make each one stand alone: the prompt reaches an agent that gets the report as context but not your run, so it can't point at "the above" or "the second chart".

**`suggested_prompts` on an edit is the report's whole set, not an addition.**
It replaces what the report had, the way `summary` replaces the summary, so re-send every prompt you want kept.
Leave the field out and the report keeps the ones it has; send `suggested_prompts: []` to take them down.
Rewriting `summary` on an edit does not clear them for you, so send the new set (or `[]`) in the same call.
The research pipeline does clear them when it rewrites a report it re-researches, since the prompts were written against the prose it replaces.

Cap is **3 prompts per report**, each **≤200 characters**. A prompt past either bound, or a repeat, is left out and named in `quality_hints`, and the rest of the report is stored.

### Tagging the report

`tags` groups the report with related ones, so a person can filter the inbox by category.
Attach one to three lowercase kebab-case slugs that name the _category_ (`cost-spike`, `tracking-gap`, `silent-failure`), never the specific entity. The cap is 10.
Reuse a tag the project's reports already carry before you coin one: the run prompt lists them, most used first. Near-miss formats are normalized to slugs, and an empty or overlong tag is refused.

**`tags` on an edit is the report's whole set, not an addition**, like `charts`.
Omit the field to keep the report's tags, send the complete list to change them, or send `tags: []` to remove them. Read the report first when you mean to add one.

These are **report tags**, on the inbox report. They are not the **config tags** on the scout itself (`tags` on `scout-config-update`), which group the scouts in the roster and never reach a report.

### Linking the source issues

When the finding came from an issue tracker, pass the issue in `source_issues`: up to five `{"url": ...}` objects per call, each a GitHub issue URL (`https://github.com/<owner>/<repo>/issues/<number>`). Pull request URLs and other trackers are refused.
The link does three things:

- **It keeps the issue on one report.** A GitHub issue signal for the same issue joins this report instead of opening a second one.
- **It can comment on the issue.** When the project turned on GitHub issue comments and its GitHub source syncs that repository's issues, the issue gets one comment linking the report. The comment is public, so name only issues the report is about.
- **It can add a reviewer.** The tool reads each new issue's author from GitHub, and an author who is a member of the organization, with that GitHub account linked, joins `suggested_reviewers` after your own picks, within the reviewer cap. Bots, outsiders, and a failed GitHub read add no one and never fail the write. Keep choosing reviewers yourself as below; the issue author is extra evidence, not a replacement for routing.

**An issue already on an open report is refused.** `emit_report` creates nothing and returns `skipped_reason: "source_issue_already_reported"` with that report's `report_id`.
Edit that report with `edit_report`. Do not retry the emit as a new report.
A separate report about the same issue is accepted only when its `links` carry a `{kind, report_id}` entry to the open report of kind `follow_up_of`, `part_of`, `depends_on`, or `recurrence_of`. A `duplicate_of` link is not an exception.

On `edit_report`, `source_issues` is additive: new issues join the ones the report names, an issue it already names is skipped, and only a newly added issue gets a comment. `source_issues_appended` in the response counts the new ones.

### Suggesting a product to turn on

When a report would have had better evidence from a product the project does not use, record a `source_suggestion` artefact on it.
After `emit_report` or `edit_report` returns the report id, call `inbox-report-artefacts-create` with `artefact_type: "source_suggestion"` and `content: {"product": ..., "reason": ...}`.
The tool needs the `inbox:write` scope. If the session does not have it, continue without the suggestion.
`product` is one of `logs`, `session_replay`, `error_tracking`, or `llm_analytics`.
The inbox shows the suggestion under the report's evidence with a link to that product, and hides it once the project uses the product.

Suggest a product only for a gap you hit this run: a question it would have answered that you could not answer.
Confirm first that the project does not use it, from a `not-in-use:` memory or a probe that came back empty.
`reason` is one sentence of at most 300 characters about what the product would have shown for this report, not a generic pitch.
A report shows one suggestion, and a newer one replaces the older one.

### Opening a draft PR (autostart)

A surfaced, immediately-actionable report can open a draft PR automatically — the same autostart path the pipeline uses.
It's opt-in per report via three more `emit_report` fields; supply them only when the report is a concrete, fixable issue you'd want a PR for:

| Field                  | Type        | Notes                                                                                                                                                                       |
| ---------------------- | ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `repository`           | string      | `"owner/repo"` targets that repo; **omitting it** records no repository for autostart; the `NO_REPO` sentinel opts out. See _Choosing a repository_ below.                  |
| `priority`             | `P0`-`P4`   | Required for a PR. Pair with `priority_explanation`.                                                                                                                        |
| `priority_explanation` | string      | Required when `priority` is set.                                                                                                                                            |
| `suggested_reviewers`  | list of obj | Reviewers to consider, each `{github_login?, user_uuid?}` (at least one per entry; see the section below). A PR opens only if at least one clears their autonomy threshold. |

**Choosing a repository.** The repository is your decision, like the reviewers and the priority. Nothing selects one for you.
Before you emit a report, decide where a fix would land and pass it as `owner/repo`, also on a `requires_human_input` report — a repository does not open a PR by itself, it is what lets autostart or a person open one.
Use the evidence you already hold: the `gh` CLI when the run has it (`gh api /installation/repositories` lists the repositories you can reach), a pinned checkout, and the `repository` on comparable reports.
A report that must open a draft PR on its own must name a repository.
Omit the field when you cannot tell. The report still surfaces, and a person picks the repository when they open a PR.
Keep `NO_REPO` for the rare report where nothing under version control could change, such as a staffing finding or a data question with no artifact.
A skill body, a config file, and a doc all live in a repository, so "not code" is not the test.

A report with no `repository` gets a repo target only when its own text links exactly one repository the team has connected on GitHub, so someone reading it can click Create PR.
That inferred target is for a person to act on — it never opens a PR by itself, and rewriting the report's title or summary to link a different connected repository moves it.
Adding a qualifying reviewer later is a person asking for the PR, so the report can open a draft one from then on.
Autostart itself still no-ops unless the report is `immediately_actionable`, has a repo + priority, and a reviewer qualifies — so these fields are safe to omit for an informational report.

## Choosing `suggested_reviewers` — how a report gets assigned to a human

`suggested_reviewers` is **not just a PR gate** — it is the **primary way a report gets routed to the right person internally**.
The inbox orders by `is_suggested_reviewer`, so a reviewer's own reports float to the top of _their_ inbox; a report with the right reviewer reaches that human even when **no PR** is involved.
**Set it whenever you can name a plausible owner — including on informational `requires_human_input` reports**, not only PR-bound ones.
A report with no reviewer just sits in the shared inbox hoping someone grabs it.

Each entry identifies one reviewer by **`github_login`**, **`user_uuid`**, or both:

- **`github_login`** — a **bare, lowercase GitHub login** (e.g. `octocat`, not `@OctoCat`).
  Internal assignment matches it against each user's linked GitHub login by exact, lowercased comparison, so a mis-cased handle, an `@`-prefix, a display name, a CODEOWNERS **team** slug, or an email won't set `is_suggested_reviewer` for anyone (autostart's PR-selection path is more lenient, but the assignment path is not).
- **`user_uuid`** — a **PostHog user UUID**.
  The server resolves it to that org member. It wins if you also pass a `github_login`.
  Use this whenever your evidence already names a PostHog user. It works without a linked GitHub account.
  A `user_uuid` that is not an org member of this team is rejected, so it never silently drops.

So you have two routes to a reviewer.
If you already hold a PostHog user UUID, prefer passing it as `user_uuid` — it's the most reliable.
Otherwise resolve a `github_login`, cheapest source first:

1. **Scratchpad cache.** A `reviewer:<domain>:<area>` entry you (or a sibling run) recorded before — reuse it.
   Fastest path, and the reason the caching step at the end of this list exists.
2. **Inbox precedent.** `inbox-reports-search` for a similar/related report on the same surface (or `inbox-reports-list` with a `search` filter where the search tool is not available), then `inbox-reports-retrieve` / `inbox-report-artefacts-list` to see who comparable reports were routed to.
   Reuse that reviewer for the same area — the safest general recipe, available to every scout.
3. **CODEOWNERS / git** (only if the scout has a repo checkout).
   Check `.github/CODEOWNERS` for the owning path. Use `git blame` on the affected lines or `git log -S'<symbol-or-literal>' -- <file>` to find who introduced the behavior, then inspect substantive changes to the file when no exact author remains active.
   Neither hands you a reviewer directly: CODEOWNERS entries are often **team** slugs (`@your-org/team-name`) and `git log` gives a name + email. A reviewer is always an individual, so resolve either to people with `scout-members-list` before you write it.
4. **`activity-summary-search`** — member activity search, where the project has it (a 404 means it does not). It finds members whose activity summary matches the object, topic, or product, including people who read the work without editing it, such as product managers, which `git` and the activity log cannot show.
   Start broad with the object and the topic, then narrow with `object_type` / `object_id`, `product`, `mode`, or `active_since_days`. For a code report, use `mode: "building"` or the matching `product` and ask for at least 10 results, so people doing operational work with similar words do not crowd out the builders.
   A result is a lead, not an owner: check it against the behavior the report describes before you route on it. Broad activity alone is not ownership. When someone qualifies because they open the affected object often, say exactly that in the reviewer `reason` ("opens this dashboard most days") and do not call them the owner. Ownership rules and human reviewer corrections outrank this search.
5. **`scout-members-list`** — the in-run roster lookup, for the cold-start case where the cheaper paths above don't resolve an owner, and the way a team slug becomes reviewers.
   It returns this project's members, each with `user_uuid`, email, name, a resolved `github_login`, and the `teams` they're on. Pass `search=` to narrow by name or email. Match the owner and route with `user_uuid`.
   The org-scoped `org-members-list` / `org-member-get-github-login` tools are **not available in a scout run** — a scoped-team token can't reach the org-nested endpoint, so don't build a scout's reviewer recipe around them.

**Resolving a team slug to reviewers.** Call `scout-members-list` with `team=<slug>` (bare slug, no `@your-org/` prefix, case-insensitive). It returns the members of that team with its maintainers first, so:

- Check the rows against the affected behavior. Roster order and maintainer status alone do not establish ownership.
- Route up to **three** supported reviewers. Put the person most responsible first; an additional reviewer needs a concrete, current reason to want to know, such as recent substantive work in the affected area. If no exact owner is known, route the team member with the strongest relevant activity as a best match, plus any member with comparable evidence; use maintainer status only as a tie-breaker.
- Route each with `user_uuid`, the same as any other reviewer.

Two things the roster can't tell you, which change what you should do rather than what you should report:

- **A slug with no rows means "not synced here", not "no such team".** The GitHub `teams` and `team_members` schemas are off by default and need the organization Members permission, so coverage is partial on most projects. The tool returns an error saying which case it hit. Fall back to matching the owner by name or email, and don't write a report claiming the team doesn't exist.
- **The roster is a snapshot, so it can lag the live team.** Someone who joined or left since the last sync is wrong here. Treat a surprising result as stale data, and cross-check against a recent author or an inbox precedent before routing on it alone.

**For a code report, use a best match when exact ownership is unknown.** Prefer a project member who authored a substantive change to the affected file. If none qualifies, use the member of the team that owns the path or product with the strongest relevant activity. When two or three members have comparable evidence, name each of them, strongest first. Start each reason with `Best match:` and name the signal. Leave `suggested_reviewers` empty only when no relevant signal exists or human corrections exclude every candidate.
For a report without code evidence, route to the most plausible owner from the affected entity, the skill body, or a human correction.
**Never guess a handle**: a wrong login mis-assigns the report (or silently fails to assign), which is worse than leaving it open.
And remember `edit_report` can set reviewers on a report later — so a report that surfaced routed to no one isn't stuck; once you resolve an owner, edit it in (which also re-runs autostart).

**Cache for next time.** After you confidently tie an area to an owner, write a `reviewer:<domain>:<area>` scratchpad entry with the bare lowercase login so the next run — and sibling scouts — route faster.
The fleet's reviewer map should compound over time.

## `edit_report` — update an existing report

Rewrite `title`/`summary`, append evidence or a note, set `suggested_reviewers`, correct the `repository`, change the work decisions (`actionability`, `priority`), replace `metrics` / `charts` / `suggested_prompts` / `tags`, add `source_issues`, and/or link the `pull_requests` that fix a report that already exists.
Pass `run_id` (the current run) and `report_id`, plus at least one of `title`, `summary`, `append_note`, `append_evidence`, `suggested_reviewers`, `repository`, `actionability`, `priority`, `metrics`, `charts`, `suggested_prompts`, `tags`, `source_issues`, `pull_requests`.
An edit that supplies content (`title`, `summary`, `metrics`, `charts`, `suggested_prompts`, `append_note`, `append_evidence`, or a reviewer `reason`) passes the same safety judge as `emit_report`; an unsafe edit is rejected whole and the report keeps what it had.

`edit_report` can target **any** of the team's inbox reports — not just ones a scout authored.
That makes it the right tool when a later run learns something about a report the pipeline (or another scout) created.
Rules of good behavior:

- Use **`append_evidence`** for a new observation that a reader can check.
  It takes the same `{description, source_id}` items as `emit_report`, and each one lands in the report's evidence rail as a bound signal, so the report's `signal_count` and `total_weight` grow with it.
- Use **`append_note`** for commentary — a reading of the report that adds nothing to check, such as the owning team already knowing, or a deploy having fixed it.
  Send both in one call when an observation needs a reading alongside it.
- **A recovery is a note, not evidence.** `signal_count` and `total_weight` only grow, and both feed the inbox ranking, so evidence that an issue is over would rank the report as stronger.
- **At the cap, the note is the channel that still lands.** Emit plus every append share the report's **50** evidence rows, and the grouping pipeline can raise the count too, so a long-lived report can fill up. An append past the cap is rejected and the report keeps what it had.
- Prefer these additive fields over rewriting `title`/`summary` on a report you didn't author.
  A note is additive and audit-friendly (it carries your scout as the author); a rewrite silently overwrites a human- or pipeline-authored headline.
- **Don't fight an in-flight pipeline.** A report the summary/research workflow is mid-run on can have its fields overwritten under you.
  If a report is actively being worked, append a note rather than rewriting.
- **Take the questions down when you replace the prose they answer.** Rewriting `summary` leaves the report's `suggested_prompts` in place, and they were written against the summary you just replaced — send a fresh set in the same call, or `[]` to clear them.
- **Use `suggested_reviewers` to rescue an unrouted report.** Setting reviewers (same `{github_login?, user_uuid?}` shape as `emit_report`) replaces the report's reviewer list and re-runs autostart — so a report that surfaced routed to no one can be assigned to an owner you resolved later, and a now-actionable report with a repo + priority can open a draft PR.
  An empty list is a no-op (it never clears existing reviewers).
- **Use `repository` to fix a report that points at the wrong codebase.** Pass `owner/repo` to replace the target, or the `NO_REPO` sentinel when nothing under version control can change. Omit the field to keep the current target.
  Correct the report in place instead of filing a duplicate. The change re-runs autostart, so a report that had no repository can now open a draft PR.

### Changing the work decisions

`edit_report` can replace the two decisions that control autostart.
Each decision is a set of paired fields, and you send the full set together:

| Decision      | Fields to send together                                               |
| ------------- | --------------------------------------------------------------------- |
| Actionability | `actionability`, `actionability_explanation`, and `already_addressed` |
| Priority      | `priority` (`P0`–`P4`) and `priority_explanation`                     |

- An explanation is 2–3 sentences of evidence. The edit fails when you set a decision without its explanation.
- `already_addressed` is part of the actionability decision, so it needs `actionability` and `actionability_explanation` in the same call. When you omit it, the decision records `false`.
- A decision change re-runs autostart. It does not change the report's inbox status.
  `immediately_actionable` with a priority can open a draft PR. `requires_human_input` and `not_actionable` stop autostart from opening one.
- `decision_fields_set` in the response names the decisions the edit replaced. It is empty when you re-send the decisions the report already holds.

**Mark in-flight work so that autostart does not compete with it.**
When a fix has landed, or a PR for the issue is already open, set `already_addressed: true` with the current `actionability` and an explanation that names the fix.
Autostart then does not open a second, competing implementation.
Do this instead of a note alone: a note records the fix for a reader, but autostart does not read it.

### Linking a fix that already exists

When a person or another agent already opened a pull request that fixes the report's cause, link it with `pull_requests` on `edit_report`: up to five GitHub pull request URLs (`https://github.com/<owner>/<repo>/pull/<number>`) per call.
A linked pull request is the report's implementation, so the report resolves on its own once every linked pull request is closed or merged and at least one merged.

- **Verify the diff first.** Link only a pull request whose change targets this report's cause. A related pull request is a note, not a link.
- **The link claims nothing.** It does not claim the report, and it does not touch the pull request: no labels, reviewers, or ready-for-review.
- **The link is additive.** A pull request the report already links is skipped, and `pull_requests_linked` in the response counts the new ones.
- **The edit refuses** a pull request outside the report's decided repository (name `repository` in the same edit when the report has none), one GitHub cannot read, and one closed without merging.
- An open pull request linked to a resolved report reopens it.

Also set `already_addressed: true` (see above) when the link means autostart should not open its own pull request.

### Merging duplicates

When two or more _live_ reports describe the same issue (one root cause, one fix), fold them into one with `inbox-reports-merge` instead of editing each.
The tool needs `inbox:write`, and the merge cannot be undone: a merged report keeps its URL but is never restored.

1. **Confirm they are duplicates.** Reports that are only related stay apart: name the other report in an `append_note`, or record a `related_to` artefact with `inbox-report-artefacts-create`.
2. **Leave a person's work alone.** Do not merge when a person holds a claim on either report, or when a source report has an open pull request. Append a note on the survivor that names the twin, and let the person decide.
3. **Pick the survivor.** Prefer the older report, and the one with an implementation pull request or an active claim. Call `inbox-reports-merge` with the survivor's `id`, the duplicates in `source_report_ids`, and a one-line `reason`.
   The sources' signals, work log, pull requests, task runs, and checks move onto the survivor, and each source is archived with a "duplicate of" link back.
   The call returns 409 and writes nothing when the survivor is resolved, when a source is still being researched, or when a source holds more signals than one merge can move.
4. **Rewrite the survivor.** A merge does not combine titles or summaries. `inbox-reports-retrieve` the survivor, then rewrite its `title` / `summary` to cover both with `edit_report`.
5. **Repoint memory.** Every `report:` scratchpad entry that named a merged report now points at the survivor.

### Changing a plan's steps

A plan is a report that leads other reports, its steps, and it resolves only when every step is resolved or archived. Where the plan tools are available, they change a plan:

- `inbox-reports-plan-steps-add` adds an existing report as the last step, and starts a plan when the report has no steps yet. A report is a step of one plan only.
- `inbox-reports-plan-steps-remove` takes a step out of the plan. The step report itself keeps its status, pull requests, and claim.
- `inbox-reports-plan-step-dependencies-update` replaces the set of steps one step builds on (`depends_on`). Send the full set; an empty list means it builds on none.

Read the plan with `inbox-reports-retrieve` first: `plan.steps` lists the steps in order.
Membership and dependencies are separate: adding a step does not say what it builds on, and changing `depends_on` does not add or remove a step.
A link that would make a loop is refused.

### Replacing the report's pull request

A report that autostarted has an open draft PR built from the summary as it read at the time.
When your rewrite changes what the fix should be, set `supersedes_implementation: true` alongside the `title` / `summary` you are changing.
This records a replacement decision for a ready report. Autostart checks policy and eligibility before starting a replacement from your new summary. Technical failures retry automatically; a policy block waits for a new edit or research trigger. The existing PR stays open until the replacement succeeds with a verified open PR.

Set it only when the fix itself changed: a different root cause, a different file or layer, a materially wider or narrower scope.
More evidence for the same fix is not a reason — the open PR already implements it, and replacing it throws away review someone may already have done.
An `append_note` is the right move there instead.

Two things bound it, and the response tells you which one applied:

- It is only honored alongside a rewrite that actually changed the title or summary. Restating the text the report already holds is not a revision, and neither is a note or a reviewer change. `is_content_revision` in the response says whether yours counted.
- Only the first four content revisions can request replacements. `content_revision_count` counts every title or summary rewrite, including ones that did not request replacement. Past four your rewrite still lands, but it cannot request a replacement. `supersedes_implementation` in the response is `true` only when the decision was recorded.

### Re-confirming a report you already filed

Appending a note that says the finding still holds is worth doing, and it is not a revision — it leaves `content_revision_count` alone.
Free-form `append_note` text always remains in the work log, including recovery details and observations beyond the evidence cap. Set `corroboration_only: true` only for a confirmation with no new information. A report keeps its first four confirmations as separate entries and counts later confirmations; the web and desktop inboxes show the collapsed count.
The call still succeeds, and `corroboration_collapsed` in the response tells you it happened.

A replacement request that cannot bind verified predecessor PRs, or whose report changes during verification, fails without saving the edit. Retry the same edit to resolve the context again.

## Finding "the report I made last time"

There is no scout-specific report search — use the **vanilla inbox tools** the scout already has.
Before authoring, search the team's existing reports so you reconcile against one instead of filing a duplicate:

- `inbox-reports-search` — find reports by the entity, error, or topic, best match first. It merges keyword matches on the title and summary with matches on meaning, so a report that words the same issue differently still turns up, and it covers every status, dismissed reports included. Pass `include_unlisted=true`, see below. Where the project does not have it (a 404), fall back to `inbox-reports-list` with `search`, which matches exact text only.
- `inbox-reports-list` — browse by a filter rather than a topic: `status`, `source_product`, `scout`, or your own `task_id`. Pass `ordering=-updated_at` for newest-updated first.
- `inbox-reports-retrieve` — fetch a single report by id (use the `report_id` you stashed in the scratchpad last run).

**Pass `include_unlisted=true` when you deduplicate or audit.** A scout whose config sets `output_destinations.inbox` to `false` keeps the reports it authors out of the shared inbox lists, and both tools leave those reports out by default, your own included. Fetching a report by id always works.

## Dedup: the retry is covered, the near-duplicate is not

`emit_report` carries an emit key, so resending a call that timed out returns the report the first one authored (`idempotent_replay` true) rather than a twin.
The key is the `idempotency_key` you pass, or the report's own content when you pass none, and it is scoped to your run.
Pass one when a retry might reword the report, since a reworded report is a different content key.

That barrier covers the transport failure and nothing else.
A report on a topic an earlier run already filed is a fresh emission with a fresh key, so the cross-run dedup is still two-sided and the scout owns it:

1. **Before authoring**, `inbox-reports-search` for a prior report on the same topic, with a `query` naming the entity or topic and `include_unlisted=true`.
   Search again in other words before you decide nothing matches: the response holds at most 25 results and no pages, and a `semantic_available: false` result matched keywords only.
   The search covers the last 30 days by default, so pass an earlier `created_after` before you conclude no older report covers the issue.
   Read the closest matches in full with `inbox-reports-retrieve`, and read each one's `status`, `dismissal_reason`, and `dismissal_note`: a person may already have dismissed the same finding, and the note says why.
   Found a live one?
   `edit_report` it instead of authoring a new one. Found two live reports about the same issue? Merge them (see _Merging duplicates_).
2. **After authoring**, write a `report:<domain>:<entity>` scratchpad entry recording the `report_id` so the next run finds it (via `inbox-reports-retrieve`) without a title-search guess.
   (This is the report-channel member of the scratchpad key-prefix vocabulary — see [`dedupe-and-memory.md`](dedupe-and-memory.md).)

`edit_report` has no such barrier: **never retry an `edit_report` call that may have succeeded**, since a transport error after the write commits, retried, appends a second note.
If you're unsure whether an edit landed, `inbox-reports-retrieve` to check before retrying.

## The pipeline may rewrite what you authored (accepted)

An authored report is a first-class `SignalReport` that coexists with pipeline reports.
When future signals consolidate around the same topic, the pipeline may **re-promote and re-research the report, overwriting your authored `title`/`summary`**.
This is accepted behavior, not a bug — there is no pin.
Don't author a report assuming your exact prose is immutable; author the finding, and let the inbox stay the source of truth for how it's currently framed.
Your durable record of "I filed this" is the `report:` scratchpad entry and the `report_id`, not the title text.

## Granting the tools

In the scout's `SKILL.md` frontmatter, list the report tools under `allowed_tools`:

```yaml
allowed_tools:
  - emit_report
  - edit_report
```

**Every report-producing scout needs this.** A report-producing scout that omits it falls back to a deprecated legacy channel (weak `emit-signal` findings a pipeline consolidated) and can't write reports at all.
Don't author a new report-producing scout without the opt-in. If you find an existing report-producing scout missing it, add it and rework the scout's Decide section onto this contract.
The canonical fleet runs on this channel; `signals-scout-anomaly-detection`'s `references/report-contract.md` keeps a worked, surface-specific shape (its notebook write-up + embedded-chart recipe).
Add a short body section telling the scout what's report-shaped for its surface.
Keep it lean — the field-level detail lives here (and in the harness prompt), not in the body.

**Rollout posture:** for a chatty or high-stakes new scout, start in **dry-run** (`emit=false` on its `SignalScoutConfig`) so it runs and logs what it _would_ author without writing to the inbox.
Inspect via `scout-runs-retrieve`, calibrate, then flip `emit=true`.
The channel files a full inbox item on the first hit, so the cautious loop is worth it when in doubt.

### Scouts with a product-specific output

Some scouts write their output to a product surface, not to the inbox.
Such a scout omits both `emit_report` and `edit_report`, and it does not call `emit_signal`.

`signals-scout-workflows` is the example.
It files suggestions through the workflows suggestions API, and the suggestion on the workflow page is its output.
Its frontmatter description and its "Why this scout files no reports" section state that this is deliberate.
A report on a workflow change could autostart a code PR for a change that is only PostHog configuration.

Before you add the report tools to a scout that does not have them, read its description and output section.
If the scout states a product-specific output, keep it off the report channel.

To create such a scout per team, do not use `scout-create`, because it always grants both report tools.
Make both calls below on the parent project, not on a child environment.
`skill-create` stores the skill in the active environment, but `scout-config-create` looks for the skill in the parent project.
From a child environment, registration fails, or it registers a different skill with the same name from the parent project.
If the active context is a child environment, select the parent project with `switch-project` first.
Some MCP contexts do not expose `switch-project`, for example a connection with a filtered tool set.
In such a context, connect to the parent project directly.
If you cannot, do not use this path from that context.
Create the skill with `skill-create` and leave `allowed_tools` empty.
Then register it with `scout-config-create`, and set its schedule, `enabled`, and `emit` on that call.
Also set `write_scopes` on that call to the scope that writes the product output, for example `["hog_flow_proposal:write"]` for workflow suggestions.
Without that grant, the scout cannot write its output.
A dry run (`emit: false`) never holds the grant, so the scout writes no output in a dry run.
Give the skill a name without the `signals-scout-` prefix.
The coordinator auto-registers an enabled config for a prefixed skill that has no config, so a prefixed scout can run on the defaults before your `scout-config-create` call.
