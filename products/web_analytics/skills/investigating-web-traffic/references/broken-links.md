# Broken-path watch (404s)

PostHog has no native 404 event — teams instrument their own. Discover the project's convention:

```sql
SELECT event, count() AS c_7d
FROM events
WHERE timestamp >= now() - INTERVAL 7 DAY
  AND timestamp <= now() + INTERVAL 1 DAY
  AND (event ILIKE '%404%' OR event ILIKE '%not%found%' OR event ILIKE '%error_page%')
GROUP BY event ORDER BY c_7d DESC
LIMIT 10
```

Read the names before you use one: a match such as "feature flag not found" or `notification_found` is not a page event.

No matching event → tell the user the project does not capture 404s, and that a custom event on the not-found page would make them visible. With an event and a baseline (≥ ~100/day), watch for volume stepping ≥ ~3× above both aligned windows, then make it actionable by naming the feeder:

```sql
SELECT replaceRegexpAll(properties.$pathname, '[0-9]+', ':id') AS path,
       properties.$referring_domain AS ref,
       count() AS hits_24h, count(DISTINCT person_id) AS persons_24h
FROM events
WHERE event = '<the-404-event>'
  AND timestamp >= now() - INTERVAL 1 DAY
  AND timestamp <= now() + INTERVAL 1 DAY
GROUP BY path, ref ORDER BY hits_24h DESC
LIMIT 20
```

One path dominating = one broken link or redirect (the referrer column says whose); an internal referrer means the site is linking to its own dead page — the sharpest, most fixable version of this finding.
