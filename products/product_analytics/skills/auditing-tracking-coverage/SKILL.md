---
name: auditing-tracking-coverage
metadata:
  audience: customer
description: 'Compares the events a project captures with what the team has set up to watch them, and finds the gaps: a busy event that no insight uses, a saved insight that points at an event that stopped or was renamed, a failure event with no alert, a dashboard that misses events on its own topic, a flow with no funnel, and an insight with no breakdown. Use when the user asks "what are we tracking but not looking at?", "which of our insights are broken or empty?", "what should we set up alerts for?", "audit our dashboards", "is anything missing from our tracking setup?", or wants insights, dashboards, or alerts recommended from their event data. Covers the checks for each gap, the coverage queries on `system.insights`, and the events that need no coverage.'
---

# Auditing tracking coverage

A project captures events, and a team builds insights, dashboards, and alerts on some of them.
This skill finds the distance between the two: activity nobody watches, and charts that watch nothing.

Every result here is a recommendation, not a problem. A long list of "you should track X" is noise, so recommend little and show the evidence for each one.

## Before you start

- **A quiet project has few gaps.** With fewer than about five events above 100 a day, there is not enough activity to recommend new coverage. The broken-insight check below still applies.
- **A mature project is often fully covered.** With thousands of insights, most busy events already have dense coverage. Broken insights are the one check that keeps finding things, because the product keeps renaming and retiring events.
- **Read the events first.** `read-data-schema` (`kind: events`) lists event names with recent volume.

## How to check coverage

"Is this event used by any insight?" is a query on `system.insights`:

```sql
SELECT id, short_id, name, last_modified_at
FROM system.insights
WHERE deleted = 0
  AND position(query::text, 'checkout_started') > 0
LIMIT 20
```

- Use `position`, not `LIKE`. `LIKE` reads `_` and `%` in an event name as wildcards, so `checkout_started` would also match `checkoutXstarted`.
- An event name is data from ingestion. Escape quotes and backslashes before you put one in the literal, and drop a name you cannot escape cleanly.
- A match is a candidate. Read the insight (`insight-get`) and confirm it uses that exact event before you call the event covered.
- `system.insights` has `last_modified_at` and no `last_viewed_at`. Call an insight live when it was modified in the last 30 days or sits on a dashboard that is not deleted (`system.dashboard_tiles`), not by when it was viewed.

## The gaps

### 1. A busy custom event that no insight uses

A custom event (not a `$` event such as `$pageview`) with real daily volume and no insight on it.
Strong: more than about 1,000 a day, active on most days, no insight. Weak: under 100 a day, or active on a few days only.

Count the active days as well as the volume, so two bursts weeks apart do not look like a steady event:

```sql
SELECT count() AS events, count(DISTINCT toDate(timestamp)) AS active_days, min(timestamp) AS first_seen
FROM events
WHERE event = '<event>' AND timestamp >= now() - INTERVAL 60 DAY
```

A new event with wide reach and low volume per user never ranks high by count. Find those directly:

```sql
SELECT event,
       min(timestamp) AS first_seen,
       uniqIf(person_id, timestamp >= now() - INTERVAL 7 DAY) AS users_7d,
       count(DISTINCT toDate(timestamp)) AS active_days
FROM events
WHERE timestamp >= now() - INTERVAL 60 DAY
  AND timestamp <= now() + INTERVAL 1 DAY
  AND event NOT LIKE '$%'
GROUP BY event
HAVING first_seen >= now() - INTERVAL 14 DAY
   AND users_7d >= 500
ORDER BY users_7d DESC
LIMIT 20
```

### 2. An insight that points at an event that stopped

An insight in use whose event has no firings in the last 7 days. The usual causes:

- **The event was renamed** (`signed_up` became `sign_up_completed`) and the insight was not updated. Look in the event list for a similar name that fires more than about 100 a day. This is the strongest case: name the old event, the new one, and the insight.
- **The event was retired** with the feature.
- **Capture broke.** That is a tracking bug, not a coverage gap.

**An insight with no replacement event** needs more care, because an empty chart proves only that the chart is empty.

- Read the full query first (`insight-get`). One live series makes the insight live. An action with one live step is live. Filters, cohorts, and breakdowns can empty a chart whose events fire, and that is a different problem.
- Call it dead only when every event series has no firings in the last 30 complete days.
- Look at each silent event's history over 180 days:
  - **It fired on several days, then stopped.** That is drift. Report it.
  - **It never fired**, or fired on one day only (a test). This also fits a flow nobody used, or a feature that ships later. Call it broken only with evidence that users reached the step that sends the event: a later step of the same funnel fires, or the page shown after the action gets views. Views of the first page of the flow do not count.
- An insight nobody edited since it was created, on a dashboard made from a template, is a sample. It is not in use.

Recommend that the team confirm the event is gone on purpose, then update or retire the insight. Never recommend deleting an insight, and never name a replacement event you did not find.

### 3. A failure event with no alert

Some events name a failure: `payment_failed`, `signup_failed`, and names with `error`, `blocked`, `denied`, `rejected`, `timeout`, or `crashed`.
Search the event list for those words, confirm the volume with `query-trends`, and check `alerts-list` for an alert that targets the event.
Strong: the name means failure, it fires more than about 10 a day, and no alert targets it. Weak: the name has `error` and the event is harmless developer telemetry.
To write the alert, use `authoring-insight-alerts`.

### 4. A dashboard that misses events on its own topic

A dashboard named for a topic ("Onboarding", "Revenue", "Checkout") where busy events on that topic are on none of its insights.
List dashboards with `dashboards-get-all`, read one with `dashboard-get`, and match events to it by topic.
Strong: the dashboard is named for the topic, more than five events match and each fires more than about 1,000 a day, and none is on it. Weak: a loose keyword match.

### 5. A flow with no funnel

Three or more events that people do in a fixed order, with no funnel insight on that sequence. Find common sequences with one `query-paths` call.
Existing funnels are stored two ways, so match both:

```sql
SELECT id, short_id, name
FROM system.insights
WHERE deleted = 0
  AND (JSONExtractString(query, 'source', 'kind') = 'FunnelsQuery'
    OR JSONExtractString(query, 'kind') = 'FunnelsQuery'
    OR JSONExtractString(filters, 'insight') = 'FUNNELS')
```

Do not use a text match such as `ILIKE '%FunnelsQuery%'`. It misses older funnels and matches experiment metrics.
Read each candidate (`insight-get`) before you call a sequence covered: the steps, their order, and their filters.
Strong: a three-step sequence where more than about 1,000 users do step 1, more than half reach step 2, and no funnel covers it. The bar is high, because a common sequence is not always a meaningful funnel.

### 6. An insight with no breakdown

A busy event has a property with a handful of values, and no insight on that event breaks down by it.
Read the values with `read-data-schema` (`kind: event_property_values`). The breakdown of an insight is in `JSONExtractRaw(query, 'source', 'breakdownFilter')`, or in `filters` (`breakdown`, `breakdown_type`) for an older insight.
Strong: 5 to 50 distinct values, more than about 5,000 events a day, no breakdown. Weak: 1,000 or more values (the chart would be unreadable), or two or fewer.

## Events that need no coverage

- **Built-in events.** `$pageview`, `$autocapture`, `$identify`, `$set`, `$groupidentify`, `$feature_flag_called`. PostHog's own product views show them.
- **Events that fire for nearly every user.** An event with about the same reach as `$pageview` is part of the app shell, not a feature metric.
- **Engineering telemetry the team reads another way.** Check whether a notebook uses the event before you call it uncovered.
- **Experiment exposure events.** The experiment covers them while it runs.
- **Once-per-user setup events.** Their volume is only signup volume.
- **Campaign and incident events.** They start, peak, and end on purpose. Going quiet is not drift.
- **A backfill.** If nearly all of an event's volume and users fall in one hour (`toStartOfHour`), it is one import, not a steady event.
- **Test traffic from the team's own people.**
- **An insight that joins an old and a new event name** on purpose, for history.

## What to tell the user

For each recommendation:

- the event, insight, or dashboard, by name and ID
- the evidence: volume, active days, distinct users, and what you searched to show nothing covers it
- the one thing to create or fix: an insight, a funnel, a breakdown, an alert, a dashboard tile, or a repaired insight
- what you could not confirm

Give a few strong recommendations. Leave out the weak ones.

## Tools

- `read-data-schema`: `kind: events` for names and volume, `event_properties` and `event_property_values` for breakdowns.
- `execute-sql` against `system.insights`, `system.dashboards`, `system.dashboard_tiles`: which insight or dashboard uses an event.
- `execute-sql` against `events`: active days, first seen, reach.
- `insight-get`, `dashboard-get`, `dashboards-get-all`: read the full definition before you call something covered.
- `alerts-list`: the alerts that exist and what they target.
- `query-trends`: confirm recent volume and reach.
- `query-paths`: common sequences, for funnel candidates.
