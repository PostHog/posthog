# Score a channel against its own noise

Use this to judge whether one channel's move is outside its normal variation, rather than against a fixed percentage.
It scores the last 24 hours against the same 24 hours one to four weeks back. For another period, keep the shape: the same window length, each aligned window starting a whole number of weeks earlier.

Pull four seasonality-aligned windows (the same 24h, 7/14/21/28 days back), take their median as the baseline and their median absolute deviation (MAD) as the channel's demonstrated wobble, and score the last 24h as a robust z.
A small or naturally spiky channel has a large MAD, so it only scores high on a move it cannot produce by chance. A large stable channel scores high on a 20% step that a fixed 40% threshold would miss.
The `sqrt(baseline)` term is a Poisson floor, so a flat four-week history (MAD 0) cannot fabricate significance.

One query scores every channel. It reads one day per subquery, which keeps it inside the memory limit on a high-traffic project:

```sql
SELECT channel,
       sumIf(sessions, weeks_back = 0) AS sessions_24h,
       arraySort([sumIf(sessions, weeks_back = 1), sumIf(sessions, weeks_back = 2),
                  sumIf(sessions, weeks_back = 3), sumIf(sessions, weeks_back = 4)]) AS aligned,
       (aligned[2] + aligned[3]) / 2 AS baseline,
       arraySort(arrayMap(v -> abs(v - (aligned[2] + aligned[3]) / 2), aligned)) AS deviations,
       (deviations[2] + deviations[3]) / 2 AS mad,
       round((sessions_24h - baseline) / greatest(1.4826 * mad, sqrt(baseline)), 1) AS z
FROM (
    SELECT $channel_type AS channel, 0 AS weeks_back, uniq(session_id) AS sessions
    FROM sessions
    WHERE $start_timestamp >= now() - INTERVAL 1 DAY AND $start_timestamp <= now() + INTERVAL 1 DAY
      AND ($pageview_count > 0 OR $screen_count > 0)
    GROUP BY channel
    UNION ALL
    SELECT $channel_type AS channel, 1 AS weeks_back, uniq(session_id) AS sessions
    FROM sessions
    WHERE $start_timestamp >= now() - INTERVAL 8 DAY AND $start_timestamp < now() - INTERVAL 7 DAY
      AND ($pageview_count > 0 OR $screen_count > 0)
    GROUP BY channel
    UNION ALL
    SELECT $channel_type AS channel, 2 AS weeks_back, uniq(session_id) AS sessions
    FROM sessions
    WHERE $start_timestamp >= now() - INTERVAL 15 DAY AND $start_timestamp < now() - INTERVAL 14 DAY
      AND ($pageview_count > 0 OR $screen_count > 0)
    GROUP BY channel
    UNION ALL
    SELECT $channel_type AS channel, 3 AS weeks_back, uniq(session_id) AS sessions
    FROM sessions
    WHERE $start_timestamp >= now() - INTERVAL 22 DAY AND $start_timestamp < now() - INTERVAL 21 DAY
      AND ($pageview_count > 0 OR $screen_count > 0)
    GROUP BY channel
    UNION ALL
    SELECT $channel_type AS channel, 4 AS weeks_back, uniq(session_id) AS sessions
    FROM sessions
    WHERE $start_timestamp >= now() - INTERVAL 29 DAY AND $start_timestamp < now() - INTERVAL 28 DAY
      AND ($pageview_count > 0 OR $screen_count > 0)
    GROUP BY channel
)
GROUP BY channel
HAVING baseline >= 10
ORDER BY abs(z) DESC
LIMIT 25
```

Keep one subquery per window. One query over the whole 29-day range with a `uniqIf` per window reads the same windows, but it can run out of memory on a high-traffic project.
If a query still exceeds memory on a very high-volume project, scope it to the site's own hosts (`$entry_hostname IN (...)`), then fall back to three windows (7/14/21 days back). Three windows still score, but the baseline is thinner, so treat a borderline `|z|` with caution.

## Reading the score

A channel is outside its own noise when `|z| ≥ ~3.5` and it also moved ≥ ~15% and ≥ ~30 sessions against its baseline, while the site total holds (within ~15% of its own aligned sum).

- **A move inside the channel's own noise** (`|z|` < ~3.5, or < ~30 sessions / < ~15% against baseline) is variance the channel has produced before. A Display channel doing 18-then-279 sessions on alternate days carries that swing in its MAD and never scores.
- **Same-weekday alignment absorbs weekly rhythm.** A Tuesday send-day spike is scored against four prior Tuesdays, and a channel that spikes every week carries that spike in its MAD, so a recurring campaign cadence does not score.
- **An unstable baseline** (four aligned windows that disagree widely, MAD comparable to the baseline itself) makes any step against it untrustworthy. The z-score already encodes this, so do not override a low z by comparing two windows by eye.
