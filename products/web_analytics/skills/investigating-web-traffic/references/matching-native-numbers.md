# Match the Web analytics numbers

SQL and the native tools agree only when they count the same sessions. Before you put a SQL number next to a number from `web-analytics-weekly-digest`, `query-web-overview`, or the Web analytics page, match all four:

- **Eligibility.** Keep the web session filter (`$pageview_count > 0 OR $screen_count > 0`).
- **Time window.** The digest covers complete days in the project timezone and returns its bounds in `metadata.date_from` and `metadata.date_to`. Use those bounds, not a rolling `now() - INTERVAL` window.
- **Host filter.** The digest applies none. A Web analytics view filtered to a host filters events on `$host`, not sessions on `$entry_hostname`, so a session that visits two hosts counts for both. To match that view, keep sessions with `session_id IN (SELECT $session_id FROM events WHERE event IN ('$pageview', '$screen') AND properties.$host = '<host>' AND <the same window>)`.
- **Test accounts.** The native tools exclude test accounts when the project default is on (`metadata.filter_test_accounts` says which applied). Apply the project's test account filters in SQL, or say that your number includes test accounts.

If the numbers still differ, find the cause before you report either one.
Count all sessions and web sessions for the window, and label which population each number uses.
A step that exists only in all sessions is event-only activity, such as a backend job or an SDK that sends no pageviews. It is not a change in acquisition.
