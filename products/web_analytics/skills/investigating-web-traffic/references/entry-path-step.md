# Entry-path step

Bounce and volume per landing page, against the path's own history. Group by host plus an **ID-normalized path** — raw paths shatter one surface into dozens of single-count rows. Run two queries, because the two candidate shapes need opposite volume gates: a bounce step needs traffic now, a cliff needs traffic before.

**Bounce step** — gate on current volume, since a bounce rate over a handful of sessions is noise:

```sql
SELECT $entry_hostname AS host,
       replaceRegexpAll($entry_pathname, '[0-9]+', ':id') AS entry_path,
       uniqIf(session_id, $start_timestamp >= now() - INTERVAL 1 DAY) AS sessions_24h,
       round(avgIf($is_bounce, $start_timestamp >= now() - INTERVAL 1 DAY), 3) AS bounce_24h,
       round(avgIf($is_bounce, $start_timestamp <  now() - INTERVAL 1 DAY), 3) AS bounce_prior
FROM sessions
WHERE $start_timestamp >= now() - INTERVAL 15 DAY
  AND $start_timestamp <= now() + INTERVAL 1 DAY
  AND ($pageview_count > 0 OR $screen_count > 0)
GROUP BY host, entry_path
HAVING sessions_24h >= 100
ORDER BY sessions_24h DESC
LIMIT 30
```

A candidate is `bounce_24h` ≥ ~15 percentage points above `bounce_prior` (big paths hold their bounce rate within a point or two; a step is glaring). Either the page broke (slow, blank, erroring — cross-check the vitals pattern and median duration on those sessions) or its _inbound traffic_ changed (a new campaign or referrer dumping mismatched visitors — check the path's channel mix across the two windows before blaming the page).

**Traffic cliff** — gate on baseline volume, never on current volume. A path that fell to zero has no sessions in the last 24h, so a `sessions_24h` gate removes exactly the outage this check exists to find. A path with zero current sessions still has rows in the aligned windows, so it stays in this result with `sessions_24h = 0`:

```sql
SELECT $entry_hostname AS host,
       replaceRegexpAll($entry_pathname, '[0-9]+', ':id') AS entry_path,
       uniqIf(session_id, $start_timestamp >= now() - INTERVAL 1 DAY) AS sessions_24h,
       uniqIf(session_id, $start_timestamp >= now() - INTERVAL 8 DAY
                      AND $start_timestamp <  now() - INTERVAL 7 DAY) AS aligned_1w_ago,
       uniqIf(session_id, $start_timestamp >= now() - INTERVAL 15 DAY
                      AND $start_timestamp <  now() - INTERVAL 14 DAY) AS aligned_2w_ago
FROM sessions
WHERE ($start_timestamp >= now() - INTERVAL 1 DAY
    OR ($start_timestamp >= now() - INTERVAL 8 DAY  AND $start_timestamp < now() - INTERVAL 7 DAY)
    OR ($start_timestamp >= now() - INTERVAL 15 DAY AND $start_timestamp < now() - INTERVAL 14 DAY))
  AND $start_timestamp >= now() - INTERVAL 15 DAY
  AND $start_timestamp <= now() + INTERVAL 1 DAY
  AND ($pageview_count > 0 OR $screen_count > 0)
GROUP BY host, entry_path
HAVING least(aligned_1w_ago, aligned_2w_ago) >= 200
ORDER BY sessions_24h / least(aligned_1w_ago, aligned_2w_ago) ASC
LIMIT 30
```

A candidate is an established path whose `sessions_24h` collapsed against both aligned windows. The sort puts the deepest drops first, so a path at zero is always the first row. A removed link, a changed redirect, a de-indexed page. Find which referrer/channel stopped sending.

Regression example: `www.example.com /pricing` has 1,180 sessions one week ago, 1,240 two weeks ago, and 0 in the last 24h after a redirect change. The bounce query drops this row, because `sessions_24h` is below 100. The cliff query keeps it and ranks it first. If a run reads only the bounce query, it misses this outage — always run both.

App and marketing hosts have different bounce physics (a logged-in app session almost never bounces; a blog post bounces half the time) — never pool paths across hosts when judging a step.
