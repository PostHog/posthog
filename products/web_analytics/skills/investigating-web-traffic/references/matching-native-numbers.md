# Match the population before you compare with the native digest

Your SQL and `web-analytics-weekly-digest` agree only when they count the same sessions. Before you put a SQL number next to a digest number, or say that Web analytics does or does not include some traffic, match all four of these:

- **Eligibility** — keep the web-session filter (`$pageview_count > 0 OR $screen_count > 0`).
- **Time window** — the digest starts at the start of a day in the project timezone (`-{days}d`) and runs to now. Use the period bounds that the digest returns, not a rolling `now() - INTERVAL` window.
- **Host filter** — the digest applies no host filter, so compare it with SQL that has no host filter. A host-filtered Web analytics view filters events on `$host`, not sessions on `$entry_hostname`: it counts each session that has an in-period `$pageview` or `$screen` event on that host, so a session that starts on one host and moves to another counts for both. To match that view, keep only sessions with `session_id IN (SELECT $session_id FROM events WHERE event IN ('$pageview', '$screen') AND properties.$host = '<host>' AND <the same window>)`. Use `$entry_hostname` only when the native view filters that session property.
- **Test accounts** — the digest excludes test accounts. Read the project's test-account filters and apply them, or say in the report that your number includes test accounts.

If the numbers still differ, find the cause before you report either number. Split the window into all sessions and web sessions only to diagnose a changed denominator, and label each population in every number you quote (for example, "all sessions" and "web sessions"). A step that exists only in all sessions is event-only activity (a backend job, a preview environment, an SDK that sends no pageviews). It is not an acquisition change, so do not report it as a channel finding.

Example with synthetic data: session A has three custom events and no pageview, with `$channel_type = 'Direct'`. Session B has one `$pageview`, with `$channel_type = 'Direct'`. The all-sessions count is 2 and the web-sessions count is 1. The baseline and the channel score use 1, which is the number the native overview shows.
