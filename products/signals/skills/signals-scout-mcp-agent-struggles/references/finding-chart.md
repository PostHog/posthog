# Charting one finding's rate

Every run records a `finding` record for each live finding, so a finding's struggle rate is a daily series.
Nothing here is part of a run. It is for whoever watches whether a fix held.

Each record is a rolling 7-day rate, so take the latest record of each day rather than summing them.
Plot the interval next to the rate: a rate that falls while its interval still clears the baseline has not recovered.

```sql
SELECT
    toStartOfDay(timestamp) AS day,
    argMax(toFloat(properties.output_struggle_rate_pct), timestamp) AS struggle_rate_pct,
    argMax(toFloat(properties.output_struggle_wilson_low_pct), timestamp) AS wilson_low_pct,
    argMax(toFloat(properties.output_struggle_wilson_high_pct), timestamp) AS wilson_high_pct,
    argMax(toFloat(properties.output_struggle_baseline_pct), timestamp) AS baseline_pct,
    argMax(toInt(properties.output_struggle_judged), timestamp) AS judged
FROM events
WHERE event = '$scout_structured_output'
    AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
    AND properties.output_struggle_metrics_version = '1'
    AND properties.output_struggle_record_kind = 'finding'
    AND properties.output_struggle_finding_key = '<finding key>'
    AND timestamp >= now() - INTERVAL 90 DAY
GROUP BY day
ORDER BY day
```

Drop the `finding_key` filter and add `properties.output_struggle_finding_key` to the select and the `GROUP BY` to see every finding at once.
For the project baseline alone, filter `output_struggle_record_kind = 'baseline'` and read `output_struggle_rate_pct`.
