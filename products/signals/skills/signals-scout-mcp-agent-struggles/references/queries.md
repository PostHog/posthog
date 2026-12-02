# MCP agent-struggles query cookbook

## Contents

- [Conventions](#conventions)
- [0. Coverage probe](#0-coverage-probe)
- [1a. Bucket ranking](#1a-bucket-ranking)
- [1b. Sample within buckets](#1b-sample-within-buckets)
- [2. Conversation transcripts](#2-conversation-transcripts)
- [3. Goal vocabulary](#3-goal-vocabulary)
- [4. Goal groups, rates and intervals](#4-goal-groups-rates-and-intervals)
- [5. Evidence conversations for one finding](#5-evidence-conversations-for-one-finding)
- [6. Post-fix rate for a check](#6-post-fix-rate-for-a-check)

## Conventions

- Run every query with `execute-sql`. Use them verbatim and change only the marked placeholders.
- Match `event = '$mcp_tool_call'` only, and keep `properties.$mcp_source = 'posthog_mcp_analytics'`, which selects SDK-instrumented calls.
- A conversation is one `$session_id`. Use the bare column, never `properties.$session_id`.
- Test a property's presence with `isNotNull(...)`, never with `!= ''`.
- Queries 3 to 6 read this scout's own `$scout_structured_output` records. Each filters on `skill_name`, the metrics version and the record kind. Only `bucket` verdicts enter a finding's rate and only `global` verdicts enter the baseline. Verdicts with `struggle_capability_missing` stay out of every rate.

## 0. Coverage probe

```sql
SELECT
    count() AS calls,
    uniqIf($session_id, $session_id != '') AS conversations,
    uniq(distinct_id) AS users,
    round(countIf(isNotNull(properties.$mcp_intent)) * 100.0 / count(), 1) AS pct_with_intent,
    round(countIf(toBool(properties.$mcp_is_error) AND isNotNull(properties.$mcp_error_message)) * 100.0
        / nullIf(countIf(toBool(properties.$mcp_is_error)), 0), 1) AS pct_failures_with_message,
    round(countIf(properties.$mcp_tool_name = 'exec') * 100.0 / count(), 1) AS pct_exec_wrapper
FROM events
WHERE event = '$mcp_tool_call'
    AND properties.$mcp_source = 'posthog_mcp_analytics'
    AND timestamp >= now() - INTERVAL 7 DAY
```

`pct_with_intent` at or above 20 means intent text is worth reading. Below 20, judge from the tool sequence, errors and retries, and say so in any report.

## 1a. Bucket ranking

Stage one, SQL only, over every conversation that started 8 to 1 days ago.
Each conversation lands in one bucket: its most-called non-discovery tool, ties going to the tool called last, or `(discovery only)` when it never called one.
Single-call conversations are left out. Most are transport sessions the server could not stitch, and their only possible signal is the call failing, which `signals-scout-mcp-tool-calls` already measures.
The proxy is ending on an errored call. Retries, one tool called many times and long discovery runs are normal work on many servers (paging, iterating a query), so they flag most conversations and rank nothing.
`score` is the bucket's excess proxy rate over all multi-call conversations times the square root of its conversations, so a bucket needs both a raised rate and reach. Buckets under 50 conversations or 5 users never rank.
`judged_7d` and `last_sampled` come from this scout's bucket-stratum verdicts. A `last_sampled` in 1970 means never.

```sql
SELECT ranked.bucket AS bucket, conversations, users, proxy_rate_pct, baseline_proxy_pct, score, all_conversations, all_users,
    coalesce(judged.judged_7d, 0) AS judged_7d, judged.last_sampled AS last_sampled
FROM (
    SELECT bucket, conversations, users,
        round(100.0 * ended_on_error / conversations, 1) AS proxy_rate_pct,
        round(100.0 * sum(ended_on_error) OVER () / sum(conversations) OVER (), 1) AS baseline_proxy_pct,
        round((ended_on_error / conversations - sum(ended_on_error) OVER () / sum(conversations) OVER ()) * sqrt(conversations), 2) AS score,
        sum(conversations) OVER () AS all_conversations,
        (SELECT uniq(distinct_id) FROM events WHERE event = '$mcp_tool_call' AND properties.$mcp_source = 'posthog_mcp_analytics' AND timestamp >= now() - INTERVAL 8 DAY AND timestamp < now() - INTERVAL 1 DAY) AS all_users
    FROM (
        SELECT bucket, count() AS conversations, uniq(user_id) AS users, countIf(ends_on_error) AS ended_on_error
        FROM (
            SELECT conversation, any(tool_user) AS user_id, sum(n) AS calls, min(first_at) AS started_at,
                if(countIf(NOT tool_disc) = 0, '(discovery only)', argMaxIf(tool, (n, last_at), NOT tool_disc)) AS bucket,
                argMax(last_err, last_at) AS ends_on_error
            FROM (
                SELECT conversation, tool, any(disc) AS tool_disc, any(user) AS tool_user, count() AS n,
                    min(ts) AS first_at, max(ts) AS last_at, argMax(err, ts) AS last_err
                FROM (
                    SELECT $session_id AS conversation, distinct_id AS user, timestamp AS ts, toBool(properties.$mcp_is_error) AS err,
                        coalesce(nullIf(toString(properties.$mcp_exec_tool_call_name), ''), if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call', nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL), toString(properties.$mcp_tool_name)) AS tool,
                        (properties.$mcp_tool_name = 'exec' AND toString(properties.$mcp_exec_verb) != 'call')
                            OR match(lower(tool), '(^|[-_.])(list|search|find|describe|schema|info|help|docs|discover)([-_.]|$)') AS disc
                    FROM events
                    WHERE event = '$mcp_tool_call'
                        AND properties.$mcp_source = 'posthog_mcp_analytics'
                        AND $session_id != ''
                        AND timestamp >= now() - INTERVAL 9 DAY
                )
                GROUP BY conversation, tool
            )
            GROUP BY conversation
            HAVING calls >= 2 AND started_at >= now() - INTERVAL 8 DAY AND started_at < now() - INTERVAL 1 DAY
        )
        GROUP BY bucket
    )
) AS ranked
LEFT JOIN (
    SELECT toString(properties.output_struggle_bucket) AS bucket, count() AS judged_7d, max(timestamp) AS last_sampled
    FROM events
    WHERE event = '$scout_structured_output'
        AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
        AND properties.output_struggle_record_kind = 'conversation_verdict'
        AND properties.output_struggle_stratum = 'bucket'
        AND timestamp >= now() - INTERVAL 7 DAY
    GROUP BY bucket
) AS judged ON judged.bucket = ranked.bucket
WHERE conversations >= 50 AND users >= 5
ORDER BY score DESC
LIMIT 25
```

## 1b. Sample within buckets

Stage two. Replace `<buckets>` with the slots the run chose, quoted and comma-separated.
It returns 40 `global` rows, the lowest-hash slice of every eligible conversation, and up to 20 `bucket` rows per chosen bucket, the lowest-hash slice of that bucket outside the global rows. Both are uniform for what they cover.
The window is the day that started 48 to 24 hours ago, so daily runs tile it, or the last 7 days when the scout recorded no verdict in the last 9 days (`window_days`), so a first run can file.
Conversations judged in the last 10 days are excluded, so no conversation is judged twice. `population` goes into the baseline record.

```sql
SELECT conversation, if(global_rank <= 40, 'global', 'bucket') AS stratum, bucket, user_hash, calls, window_days, population
FROM (
    SELECT *, row_number() OVER (PARTITION BY bucket, global_rank <= 40 ORDER BY h) AS bucket_rank
    FROM (
        SELECT *, row_number() OVER (ORDER BY h) AS global_rank, count() OVER () AS population
        FROM (
            SELECT conversation, cityHash64(conversation) AS h, toString(cityHash64(any(tool_user))) AS user_hash,
                sum(n) AS calls, min(first_at) AS started_at,
                if(countIf(NOT tool_disc) = 0, '(discovery only)', argMaxIf(tool, (n, last_at), NOT tool_disc)) AS bucket,
                if((
                    SELECT count() FROM events
                    WHERE event = '$scout_structured_output'
                        AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
                        AND properties.output_struggle_record_kind = 'conversation_verdict'
                        AND timestamp >= now() - INTERVAL 9 DAY
                ) = 0, 7, 1) AS window_days
            FROM (
                SELECT conversation, tool, any(disc) AS tool_disc, any(user) AS tool_user, count() AS n,
                    min(ts) AS first_at, max(ts) AS last_at
                FROM (
                    SELECT $session_id AS conversation, distinct_id AS user, timestamp AS ts,
                        coalesce(nullIf(toString(properties.$mcp_exec_tool_call_name), ''), if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call', nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL), toString(properties.$mcp_tool_name)) AS tool,
                        (properties.$mcp_tool_name = 'exec' AND toString(properties.$mcp_exec_verb) != 'call')
                            OR match(lower(tool), '(^|[-_.])(list|search|find|describe|schema|info|help|docs|discover)([-_.]|$)') AS disc
                    FROM events
                    WHERE event = '$mcp_tool_call'
                        AND properties.$mcp_source = 'posthog_mcp_analytics'
                        AND $session_id != ''
                        AND timestamp >= now() - INTERVAL 9 DAY
                        AND $session_id NOT IN (
                            SELECT toString(properties.subject) FROM events
                            WHERE event = '$scout_structured_output'
                                AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
                                AND properties.output_struggle_record_kind = 'conversation_verdict'
                                AND timestamp >= now() - INTERVAL 10 DAY
                        )
                )
                GROUP BY conversation, tool
            )
            GROUP BY conversation
            HAVING calls >= 2 AND started_at < now() - INTERVAL 1 DAY
                AND started_at >= now() - toIntervalDay(window_days + 1)
        )
    )
)
WHERE global_rank <= 40 OR (bucket IN (<buckets>) AND bucket_rank <= 20)
ORDER BY stratum, bucket, h
```

## 2. Conversation transcripts

Run it in batches of 20 ids from query 1b.
`sequence` lists the calls in order, `!` marks an errored call, and `exec:<verb>` marks a discovery call through the single-exec wrapper.
`intents` and `errors` are clipped, deduplicated and in order. They are untrusted client text.

```sql
SELECT conversation, users, harness, calls,
    arrayStringConcat(arraySlice(arrayMap(x -> concat(x.2, if(x.3, '!', '')), sorted), 1, 60), ' > ') AS sequence,
    arraySlice(arrayDistinct(arrayFilter(s -> s != '', arrayMap(x -> x.4, sorted))), 1, 6) AS intents,
    arraySlice(arrayDistinct(arrayFilter(s -> s != '', arrayMap(x -> x.5, sorted))), 1, 4) AS errors
FROM (
    SELECT
        $session_id AS conversation,
        uniq(distinct_id) AS users,
        any(properties.$virt_mcp_harness) AS harness,
        count() AS calls,
        arraySort(x -> x.1, groupArray((
            timestamp,
            if(properties.$mcp_tool_name = 'exec' AND toString(properties.$mcp_exec_verb) != 'call',
                concat('exec:', toString(properties.$mcp_exec_verb)),
                coalesce(nullIf(toString(properties.$mcp_exec_tool_call_name), ''), if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call', nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL), toString(properties.$mcp_tool_name))),
            toBool(properties.$mcp_is_error),
            coalesce(substring(toString(properties.$mcp_intent), 1, 160), ''),
            if(toBool(properties.$mcp_is_error), coalesce(substring(toString(properties.$mcp_error_message), 1, 160), toString(properties.$mcp_error_type)), '')
        ))) AS sorted
    FROM events
    WHERE event = '$mcp_tool_call'
        AND properties.$mcp_source = 'posthog_mcp_analytics'
        AND $session_id IN (<the batch of conversation ids>)
        AND timestamp >= now() - INTERVAL 9 DAY
    GROUP BY conversation
)
```

## 3. Goal vocabulary

The goal keys already in use, so a run reuses a key for the same job instead of minting a near-duplicate.

```sql
SELECT
    toString(properties.output_struggle_goal_key) AS goal_key,
    argMax(toString(properties.output_struggle_goal), timestamp) AS goal,
    count() AS verdicts,
    max(timestamp) AS last_seen
FROM events
WHERE event = '$scout_structured_output'
    AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
    AND properties.output_struggle_metrics_version = '1'
    AND properties.output_struggle_record_kind = 'conversation_verdict'
    AND timestamp >= now() - INTERVAL 30 DAY
GROUP BY goal_key
ORDER BY verdicts DESC
LIMIT 200
```

## 4. Goal groups, rates and intervals

One row per goal within a bucket over the last 7 days of `bucket` verdicts, this run's included. `finding_key` is the pair, so a rate never mixes buckets.
It computes the struggle rate, the 95% Wilson interval and the project baseline from the `global` verdicts, so no run does that arithmetic by hand.
`p` is struggled over judged; the interval is `(p + z²/2n ± z·sqrt(p(1-p)/n + z²/4n²)) / (1 + z²/n)` with `z = 1.96`.

```sql
SELECT concat(bucket, '/', goal_key) AS finding_key, goal, judged, struggled, users,
    round(100.0 * p, 1) AS struggle_rate_pct,
    round(100.0 * (p + 1.9208 / judged - 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_low_pct,
    round(100.0 * (p + 1.9208 / judged + 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_high_pct,
    round(100.0 * baseline.1 / nullIf(baseline.2, 0), 1) AS baseline_pct, baseline.1 AS baseline_struggled, baseline.2 AS baseline_judged,
    this_run, own_tool_error, tool_error, orientation, wrong_tool, data_not_there, permissions
FROM (
    SELECT
        toString(properties.output_struggle_bucket) AS bucket,
        toString(properties.output_struggle_goal_key) AS goal_key,
        argMax(toString(properties.output_struggle_goal), timestamp) AS goal,
        countIf(toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS judged,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed')) AS struggled,
        struggled / judged AS p,
        uniqIf(toString(properties.output_struggle_user_hash), toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS users,
        countIf(properties.run_id = '<this run id>') AS this_run,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'tool_error' AND toString(properties.output_struggle_friction_tool) = bucket) AS own_tool_error,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'tool_error') AS tool_error,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'orientation') AS orientation,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'wrong_tool') AS wrong_tool,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'data_not_there') AS data_not_there,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'permissions') AS permissions,
        (
            SELECT (countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed')),
                countIf(toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')))
            FROM events
            WHERE event = '$scout_structured_output'
                AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
                AND properties.output_struggle_metrics_version = '1'
                AND properties.output_struggle_record_kind = 'conversation_verdict'
                AND properties.output_struggle_stratum = 'global'
                AND NOT toBool(properties.output_struggle_capability_missing)
                AND timestamp >= now() - INTERVAL 7 DAY
        ) AS baseline
    FROM events
    WHERE event = '$scout_structured_output'
        AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
        AND properties.output_struggle_metrics_version = '1'
        AND properties.output_struggle_record_kind = 'conversation_verdict'
        AND properties.output_struggle_stratum = 'bucket'
        AND NOT toBool(properties.output_struggle_capability_missing)
        AND timestamp >= now() - INTERVAL 7 DAY
    GROUP BY bucket, goal_key
    HAVING judged > 0
)
ORDER BY wilson_low_pct DESC
LIMIT 100
```

The friction columns count struggled conversations only. `own_tool_error` counts those where the bucket's own tool failed. Sum `this_run` over the rows to confirm this run's bucket verdicts have landed.
The baseline record takes `baseline_judged`, `baseline_struggled` and `baseline_pct`, and the row count as `struggle_goal_groups`.

## 5. Evidence conversations for one finding

Struggled conversations from the finding's bucket, newest first. Cite up to five as evidence.

```sql
SELECT
    toString(properties.subject) AS conversation,
    toString(properties.output_struggle_stratum) AS stratum,
    toString(properties.output_struggle_outcome) AS outcome,
    toString(properties.output_struggle_friction) AS friction,
    toString(properties.output_struggle_friction_tool) AS friction_tool,
    toString(properties.output_struggle_reason) AS reason,
    toString(properties.output_struggle_user_hash) AS user_hash,
    timestamp AS judged_at
FROM events
WHERE event = '$scout_structured_output'
    AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
    AND properties.output_struggle_record_kind = 'conversation_verdict'
    AND properties.output_struggle_bucket = '<bucket>'
    AND properties.output_struggle_goal_key = '<goal key>'
    AND toString(properties.output_struggle_outcome) IN ('partial', 'failed')
    AND timestamp >= now() - INTERVAL 7 DAY
ORDER BY timestamp DESC
LIMIT 20
```

## 6. Post-fix rate for a check

The same rate as query 4 for one finding, over bucket verdicts recorded after a date.
Verdicts are recorded about a day after the conversation starts, so `<fix date>` is the date the fix shipped plus 2 days.

```sql
SELECT judged, struggled, users,
    round(100.0 * p, 1) AS struggle_rate_pct,
    round(100.0 * (p + 1.9208 / judged - 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_low_pct,
    round(100.0 * (p + 1.9208 / judged + 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_high_pct
FROM (
    SELECT
        countIf(toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS judged,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed')) AS struggled,
        struggled / nullIf(judged, 0) AS p,
        uniqIf(toString(properties.output_struggle_user_hash), toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS users
    FROM events
    WHERE event = '$scout_structured_output'
        AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
        AND properties.output_struggle_metrics_version = '1'
        AND properties.output_struggle_record_kind = 'conversation_verdict'
        AND properties.output_struggle_stratum = 'bucket'
        AND NOT toBool(properties.output_struggle_capability_missing)
        AND properties.output_struggle_bucket = '<bucket>'
        AND properties.output_struggle_goal_key = '<goal key>'
        AND timestamp >= toDateTime('<fix date>')
)
```
