# Find broken links (404s)

PostHog has no built-in 404 event. Each team sends its own, so find the project's event name first:

```sql
SELECT event, count() AS c_7d
FROM events
WHERE timestamp >= now() - INTERVAL 7 DAY
  AND timestamp <= now() + INTERVAL 1 DAY
  AND (event ILIKE '%404%' OR event ILIKE '%not%found%' OR event ILIKE '%error_page%')
GROUP BY event ORDER BY c_7d DESC
LIMIT 10
```

Read the names before you use one. A match such as "feature flag not found" is not a page event.
If no event matches, tell the user that the project does not capture 404s, and that a custom event on the not-found page would make them visible.
With an event, name the path and the referrer that feed it:

```sql
SELECT substring(replaceRegexpAll(replaceRegexpAll(properties.$pathname, '[0-9]+', ':id'), '[^0-9A-Za-z/_:.-]', ''), 1, 200) AS path,
       substring(replaceRegexpAll(coalesce(properties.$referring_domain, ''), '[^0-9A-Za-z.:$-]', ''), 1, 100) AS ref,
       count() AS hits_24h,
       count(DISTINCT person_id) AS persons_24h
FROM events
WHERE event = '<the-404-event>'
  AND timestamp >= now() - INTERVAL 1 DAY
  AND timestamp <= now() + INTERVAL 1 DAY
GROUP BY path, ref ORDER BY hits_24h DESC
LIMIT 20
```

One path that dominates is one broken link or redirect, and the referrer says who links to it.
A referrer on the site's own host means the site links to its own dead page, which is the easiest version to fix.
To judge a spike, compare the event's 24-hour count with the same 24 hours 7 and 14 days back. A step of about three times on a baseline of about 100 a day or more is worth reporting.
