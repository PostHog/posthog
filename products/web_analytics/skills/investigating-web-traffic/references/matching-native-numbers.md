# Match the population before you compare numbers

## SQL against the Web analytics tools

Your SQL and the native numbers (`web-analytics-weekly-digest`, `query-web-overview`, `query-web-stats`, the Web analytics page) agree only when they count the same sessions. Before you put a SQL number next to a native one, or say that Web analytics does or does not include some traffic, match these:

- **Eligibility** — keep the web-session filter (`$pageview_count > 0 OR $screen_count > 0`).
- **Time window** — the digest covers the last `days` complete days in the project timezone, ending at the end of yesterday, and returns its bounds in `metadata.date_from` and `metadata.date_to`. Use those bounds, not a rolling `now() - INTERVAL` window.
- **Host filter** — the digest applies no host filter, so compare it with SQL that has no host filter. A host-filtered Web analytics view filters events on `$host`, not sessions on `$entry_hostname`: it counts each session that has an in-period `$pageview` or `$screen` event on that host, so a session that starts on one host and moves to another counts for both. To match that view, keep only sessions with `session_id IN (SELECT $session_id FROM events WHERE event IN ('$pageview', '$screen') AND properties.$host = '<host>' AND <the same window>)`. Use `$entry_hostname` only when the native view filters that session property.
- **Landing vs containing** — a page filter on the overview keeps sessions that contain a pageview on that path. `$entry_pathname = '<path>'` keeps sessions that landed there. Both are correct, and they are different populations.
- **Path cleaning** — `query-web-stats` and the Web analytics page apply the project's path cleaning rules when they are on. Raw `$entry_pathname` in SQL is not cleaned, so per-page rows will not line up until you group the same way.
- **Test accounts** — the native tools exclude test accounts when the project's "Filter out internal and test users" default is on (`metadata.filter_test_accounts` on the digest says which applied). SQL does not. Apply the project's test account filters, or say that your number includes test accounts.

The native overview can be served from precomputed tables. Expect a difference under about 1% from SQL even when everything above matches. That is not a bug.

If the numbers still differ, find the cause before you report either number. Split the window into all sessions and web sessions only to diagnose a changed denominator, and label each population in every number you quote (for example, "all sessions" and "web sessions"). A step that exists only in all sessions is event-only activity (a backend job, a preview environment, an SDK that sends no pageviews). It is not an acquisition change, so do not report it as a channel finding.

Example with synthetic data: session A has three custom events and no pageview, with `$channel_type = 'Direct'`. Session B has one `$pageview`, with `$channel_type = 'Direct'`. The all-sessions count is 2 and the web-sessions count is 1. The baseline and the channel score use 1, which is the number the native overview shows.

## PostHog against GA4, Plausible, Vercel, or another tool

Two analytics tools never count the same traffic, so a gap is expected. Name the causes that apply before you call either number wrong:

- **Ad blockers.** Blockers drop requests to known analytics hosts. Without a reverse proxy, PostHog usually loses more of those visitors than a first-party or server-side counter does.
- **Consent and cookieless mode.** Visitors who decline cookies are counted differently, or not at all, depending on each tool's consent setup.
- **Bots.** Each tool filters crawlers with its own list. Use `filtering-bot-traffic` to measure how much of PostHog's traffic is automated.
- **Visitors.** PostHog counts persons, and `identify` merges one person's devices and sessions. GA4 counts client IDs, and Plausible and Vercel count a daily hash, so the same person can count more than once there.
- **Sessions.** Each tool has its own session definition. In PostHog a session ends after 30 minutes of inactivity. Check the other tool's timeout and whether it splits sessions at midnight before you compare session counts.
- **Sampling, thresholds, and modelled data.** GA4 can threshold or model data in reports. PostHog's Web analytics does not sample.
- **Timezone and day boundaries.** Compare the same days in the same timezone.
- **Scope.** Check that both tools see the same hosts, the same pages, and the same test-account filtering.

Compare one day, one host, and pageviews first, because pageviews have the simplest definition in every tool. The [Web analytics FAQ](https://posthog.com/docs/web-analytics/faq) has more on why numbers differ.
