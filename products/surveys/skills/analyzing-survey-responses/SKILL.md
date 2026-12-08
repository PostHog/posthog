---
name: analyzing-survey-responses
metadata:
  audience: customer
description: 'Reads and analyzes the responses to PostHog surveys: what respondents say in open-text answers, how an NPS / CSAT / rating score moves over time, and whether a survey''s response rate or dismiss rate changed. Use when the user asks "what are people saying in this survey?", "summarize the feedback", "what are the common themes?", "did our NPS drop?", "who are the detractors?", "why did responses fall off?", "is this survey being dismissed too much?", or wants survey results compared across iterations. Covers the response tools, the two response property key schemes, counting one submission once, sample sizes for a score trend, what shown / dismissed / sent mean for each survey type, and targeting changes that resize the audience.'
---

# Analyzing survey responses

This skill has two halves and they're equally important:

1. **Anomaly watch** on active surveys — score regressions (NPS / CSAT / rating drops), response-volume drops, abandonment spikes (`survey dismissed` rising as share of `survey shown`), and targeting drift (impressions far above or below baseline).
2. **Theme aggregation** on open-text responses — cluster what respondents are actually saying. The single most useful result is to surface "five different users in the last week complained about the same checkout step" before the team notices.

Surveys are direct user voice. A theme that clears the bar is high-impact even when the response count is small (5–10 converging responses can outweigh a 1000-event analytics signal). Conversely, NPS drift on a noisy survey is easy to over-call — small samples wobble a lot.

Surveys are personal data; the panic radius for a wrong "users hate feature X" finding is high.

For a survey that does not show or does not record responses, use `debugging-surveys`. To create one, use `creating-surveys`.

## Find the survey

Orient on surveys. Order matters — busy projects can have 100+ active surveys, and `surveys-get-all` is **never the right cold-start move** there. Each row carries the survey's full questions and creator metadata. It leaves out the full feature flag objects, appearance, hosted-form content and `iteration_start_dates`, which `survey-get` returns. Listing the lot blows the token budget before you've made a single decision.

Right order:

1. `surveys-global-stats` (last 30d) — cheap project-wide check: are surveys converting at all? If `survey sent` total is zero, there are no recent responses. For a survey whose responses are older, widen the window or go straight to that survey.
2. **Rank candidates by recent activity, not by config.** Use `execute-sql` to find the top survey ids by `survey sent` volume in the last 30d:

   ```sql
   SELECT
       JSONExtractString(properties, '$survey_id') AS survey_id,
       count() AS sent_count,
       max(timestamp) AS last_sent
   FROM events
   WHERE event = 'survey sent'
     AND timestamp > now() - INTERVAL 30 DAY
   GROUP BY survey_id
   ORDER BY sent_count DESC
   LIMIT 20
   ```

3. `survey-get {id}` on the top 5–10 ids only — full config when you actually need to read questions / targeting / iteration / type. Never `surveys-get-all` on a project where step 2 returns more than ~20 distinct ids.
4. `survey-stats {id}` per candidate for `shown` / `dismissed` / `sent` counts.

Use `surveys-get-all {"limit": 5}` only as a last resort when discovering a survey by name, and prefer `surveys-get-all {"search": "..."}` over a blind page walk.

## Read responses with the native tools first

- `surveys-responses-list {"id": "<survey id>", "since": "<date>"}` — one row per response, with each answer next to its question text. Pass `since` (and `until`) so a long-running survey is not read from its first day. Filter with `question_id`, and `score_lte` for a rating question (`score_lte: 6` on an NPS question lists the detractors).
- `surveys-summarize-responses-create` — an LLM summary of the themes for one question (`question_id`), or of the whole survey when you pass no question.
- Use `execute-sql` for what the tools cannot return: a score per day, a count per answer, a comparison across iterations.

### Profile shape — what's loud today?

| Pattern                                                                                         | What it usually means                                                          |
| ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `survey-stats` shows `dismissed / shown` ratio sharply above the trailing baseline              | Targeting / fatigue regression — the survey is wearing out                     |
| `survey-stats` shows `sent / shown` (response rate) cratering on a previously-converting survey | Question changed, UX regression, or audience shift                             |
| Open-text responses cluster around a single recent product change                               | Highest-value finding — qualitative confirmation of a user impact              |
| Rating score drops materially against the survey's own trailing baseline                        | Report-worthy if the drop clears the tiered bar (see Score regression section) |
| Survey running > 90 days with steadily declining responses                                      | Stale survey — recommendation to retire / refresh, not an anomaly              |
| `survey shown` count diverges sharply from prior baseline (up or down)                          | Targeting drift — feature flag / cohort condition changed upstream             |
| Recent activity-log entries near the inflection point of a score drop                           | Connect the qualitative to a deploy — file with timing as evidence             |

### Explore

Patterns to watch — starting points, not a checklist.

#### Score regression on an NPS / CSAT / rating survey

Surveys with rating questions (NPS 0–10, CSAT 1–5, single rating) are the cleanest quantitative signal. For each rating-style active survey, pull the last 30 days of `survey sent` events and compute the score trend.

**Two mechanical traps make response SQL non-obvious — read [`references/response-querying.md`](references/response-querying.md) before writing any.** Answers land under two property key schemes (id-based `$survey_response_<question_id>` and legacy index-based `$survey_response` / `$survey_response_<n>`) that must be coalesced — querying the id-based key alone reads as "no responses" on legacy surveys — and newer clients can emit multiple `survey sent` events per submission, so every count needs the `$survey_submission_id` dedupe. The reference has the copy-ready rating-trend SQL with both handled.

What counts as "enough responses" depends on the survey's normal volume. Flagship NPS surveys can hit 100+/week; a feature-specific widget survey running at 15–25 responses/month is also normal. Use a tiered bar:

- **High-volume surveys** (baseline ≥ 30 responses/week): require ≥ 30 in the recent week, score drop ≥ 10% of scale (1 point NPS, 0.5 CSAT), holds across the most recent 7 days vs the prior trailing 21 days.
- **Low-volume surveys** (baseline 5–30/week): require ≥ 8 in the recent 14 days, score drop ≥ 15% of scale, comparing against the survey's own trailing 60-day baseline rather than week-over-week. Smaller samples need a larger effect to outrun noise.
- **Very low-volume surveys** (< 5/week): rating trends are too noisy to act on. Treat as theme-aggregation only.

In all tiers, anchor on the survey's own trailing baseline before any global rule of thumb. A widget survey with a 6.0 trailing average that drops to 5.2 on N=12 is more interesting than a popover at NPS 32 → 31 on N=400 — and the job is to spot the meaningful one.

#### Response-rate cratering

`survey-stats` returns `shown` and `sent` counts. A survey that converted at 8% last month and 0.5% this week is broken — usually because the question wording changed, the target audience changed, or the survey is being shown in a different context (a flag flipped, a page was redesigned). Pair the stats with `survey-get` to check the `updated_at` and questions; if the survey config was edited near the inflection, that's the cause. If not, suspect upstream.

Disqualifier: a survey at the end of its scheduled window naturally tails off. Check `schedule.end_date` before treating low recent response rate as a regression.

#### Abandonment spike (dismissed / shown ratio)

`survey shown` events are impressions; `survey dismissed` are explicit close-outs; `survey sent` are completions. Their meaning **depends on the survey's `type`**, so read `type` from `survey-get` before interpreting any ratio:

- **`popover`** — `survey shown` fires when the popover auto-renders. A high dismiss rate is genuine signal: users are seeing it and immediately killing it.
- **`widget`** — `survey shown` only fires when the user clicks the widget trigger. A high dismiss rate means users opened the widget and changed their mind, not that the team is spamming them. Baseline dismiss rates are naturally higher (50–70% is common; the Logs Feedback widget on PostHog itself runs at 64% with healthy NPS) and shouldn't be flagged as fatigue.
- **`api`** — `survey shown` fires from SDK calls. Semantics depend on the integrating product; check `survey-get` to see how it's wired before interpreting trends.

If the dismiss rate jumps sharply on a `popover` survey (e.g. baseline 30%, recent 70%), users are seeing it and immediately killing it. Common causes: the survey now appears at a worse moment in the user journey, or fatigue from displaying too often.

For `widget` and `api` surveys, treat dismiss-rate shifts as low signal unless they're paired with a response-volume drop — that's when something upstream of the click changed.

```sql
SELECT
    toDate(timestamp) AS day,
    countIf(event = 'survey shown') AS shown,
    countIf(event = 'survey dismissed') AS dismissed,
    countIf(event = 'survey sent') AS sent,
    dismissed / nullIf(shown, 0) AS dismiss_rate
FROM events
WHERE event IN ('survey shown', 'survey dismissed', 'survey sent')
  AND JSONExtractString(properties, '$survey_id') = '<survey_id>'
  AND timestamp > now() - INTERVAL 30 DAY
GROUP BY day
ORDER BY day
```

A dismiss rate can be structurally high (e.g. an exit-intent survey naturally has high dismiss). That is not a regression.

#### Recurring theme in open-text responses

This is the highest-value pattern — and the one with the highest false-positive risk. For each survey with at least one open-text question, pull recent responses (the open-text pull SQL — key coalesce and submission dedupe included — is in [`references/response-querying.md`](references/response-querying.md)) and look for clustering.

Read the responses. Look for:

- **Convergence on a noun phrase or feature name** — five users mentioning "checkout", "the new editor", "API key page" within 14 days is a real theme.
- **Sentiment polarity** — separate complaints from praise from feature requests. Don't combine them into a single "users said things" finding.
- **Specificity** — "it's slow" is too generic; "the dashboard list page is slow when I have > 10 dashboards" is concrete. The latter is report-worthy.

Theme is report-worthy when:

- ≥ 5 distinct respondents converge on the same theme within 14 days, OR
- ≥ 3 distinct respondents converge AND the theme matches a recent activity-log entry (deploy, flag flip, new feature) within the same window — strong qualitative confirmation of an impact.

When you report a theme, quote 2–3 representative responses verbatim (no PII; truncate at sentence level if a response is long). Name the theme as a concrete claim ("Users report the dashboard list is slow with > 10 dashboards"), not a vague summary ("Users have feedback about dashboards").

Don't report a theme when:

- Responses are mostly NPS rating-only with no text — there's no theme to find.
- Themes are evenly split (some users complaining, others praising the same feature) — the signal cancels itself.
- The team already saw the same theme and acted on it.

#### Targeting drift

`survey shown` count diverging sharply from baseline (up 5x or down 5x) usually means an upstream targeting condition changed. Four sources to check via `survey-get`:

- **`linked_flag_id`** — survey shows only when this flag evaluates true. A flag rollout change directly resizes the audience.
- **`targeting_flag_id`** — user-configured cohort / property targeting. Same effect; also subject to cohort recomputation lag.
- **`linked_insight_id`** — survey gates on viewing a specific insight. If the insight is deleted or its query is broken, the survey goes dead. Cross-check with `insight-get`.
- **`conditions`** — URL pattern, event-trigger, or `repeatedActivation` — config changes here directly resize the trigger surface.

If the upstream changed near the inflection, flag it as targeting drift, not a survey regression. (Note: the auto-managed `internal_targeting_flag` is a separate construct that suppresses already-responded / already-dismissed users — not a targeting source the team controls, and changes to it are usually expected.)

Worth raising when the survey is load-bearing (e.g. NPS the team reports on publicly), so the team knows the sample frame changed.

#### Stale or abandoned surveys

A survey created > 90 days ago with steadily declining response volume and no `updated_at` activity is probably forgotten. A recommendation, not an anomaly: suggest the team retire it, refresh the question, or rotate the audience.

#### Theme correlated with recent change

When a theme emerges, cross-check `advanced-activity-logs-list` for the period around the inflection. If a deploy / flag flip / feature change in the same week matches the theme content, the finding lands much harder ("4 users complained about checkout slowness on $date; deploy of `checkout-rewrite-v2` flag rolled to 100% on $date-1"). Timing is hint, not proof — say "matches" rather than "caused by".

#### Theme drift across survey iterations

Recurring surveys (`schedule: recurring`, `iteration_count > 1`, `iteration_frequency_days > 0`) cycle iterations every N days, and each iteration's responses are tagged with `$survey_iteration`. Comparing themes across iterations on the same survey is itself a signal:

- Theme volume rising in iteration N+1 vs N on the same survey = the issue is growing, not new.
- New theme appearing in iteration N+1 that wasn't in earlier iterations = recent product change introduced something.
- Score baseline shifting between iterations = sustainable change in user perception, more interesting than within-iteration noise.

Filter open-text and rating queries by `$survey_iteration` to compare cleanly:

```sql
AND JSONExtractString(properties, '$survey_iteration') = '<n>'
```

When reporting on a recurring survey, name the iteration explicitly ("iteration 3 of `nps-q1-2026`, last 14d") so the team reads it against the right baseline.

## What is not a finding

- **Survey at the end of its scheduled window** — natural tail-off in responses; not a regression. Check `schedule.end_date` before flagging.
- **NPS / CSAT drift on < 30 responses in the recent window** — sample too small to trust.
- **Themes evenly split between positive and negative** — they cancel each other; no single direction to surface.
- **One-off rant or off-topic response** — a single user typing "AAAA" or quoting song lyrics isn't signal. Themes need ≥ 3 distinct respondents.
- **Internal test / placeholder responses** — `TEST`, `TEST FEEDBACK DELETE!`, `qwe`, `asdf`, single-character submissions, repeated submissions from the survey author or the host org's own users. These are endemic on real projects and will skew theme counts if you don't strip them. A `WHERE length(response) > 5 AND lower(response) NOT IN ('test', 'qwe', 'asdf')` guard plus an `email NOT LIKE '%@<host_org_domain>%'` person-property filter catches most of it.
- **Survey paused or in draft** — not user-facing right now; check `archived` / status / `start_date` before treating zero responses as a regression.
- **PII or sensitive content in responses** — never put verbatim PII in an answer. Quote the themed claim, not the raw text, if responses contain personal data.

## What to tell the user

The natural fits are a single validated theme (≥ 5 converging respondents, with 2–3 verbatim quotes — no PII) or one survey's score / response-rate / abandonment regression that clears the tiered bar, with concrete survey ids, question ids, response counts, and score deltas (sample-size matters more here than other domains — a finding on 10 responses needs to be tighter than one on 200).

## Tools

- `surveys-global-stats` — project-wide aggregate. **Start here** every cold start; cheap sanity check on overall survey health before any per-survey work.
- `survey-stats` — per-survey response statistics: `shown` / `dismissed` / `sent` counts, unique respondents, conversion rates, timing. Date-filterable.
- `survey-get` — full survey config for a candidate: questions (with ids and types), `type` (popover / widget / api — affects how `survey shown` semantics read), targeting (`linked_flag_id` / `targeting_flag_id` / `linked_insight_id` / `conditions`), schedule (`start_date`, `end_date`), iteration config, `updated_at`. Read this before drawing conclusions about score changes — question wording changes invalidate trend comparisons.
- `surveys-get-all` — last-resort discovery. Each row carries the survey's full questions and busy projects have 100+ active surveys; calling this with a large `limit` will blow your token budget. Prefer `surveys-global-stats` + an `execute-sql` ranking query (see "Get oriented" above) to find the candidate set, then `survey-get` per id. Use `surveys-get-all {"search": "..."}` if you need to resolve a name from a memory entry.
- `execute-sql` against `events` — for raw response analysis (rating trends, theme aggregation). The property reference, the dual response-key coalesce, and the `$survey_submission_id` dedupe SQL are all in [`references/response-querying.md`](references/response-querying.md).
- `read-data-schema event_property_values` — sample response values to confirm property keys exist and have the shape you expect before running heavy aggregations.
- `query-trends` — confirm `survey shown` / `survey sent` volume trends with weekly comparisons. Cheaper than a full SQL aggregation when you just need the shape.
- `advanced-activity-logs-list` — correlate themes / score drops with recent product changes.
- `surveys-responses-list` / `surveys-summarize-responses-create` — the responses themselves, and a theme summary. See "Read responses with the native tools first".
