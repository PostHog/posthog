# MCP agent-struggles query cookbook

## Contents

- [Conventions](#conventions)
- [0. Coverage probe](#0-coverage-probe)
- [1. Stratified sample](#1-stratified-sample)
- [2. Conversation transcripts](#2-conversation-transcripts)
- [3. Goal vocabulary](#3-goal-vocabulary)
- [4. Goal groups, rates and intervals](#4-goal-groups-rates-and-intervals)
- [5. Evidence conversations for one goal](#5-evidence-conversations-for-one-goal)
- [6. Post-fix rate for a check](#6-post-fix-rate-for-a-check)

## Conventions

- Run every query with `execute-sql`. Use them verbatim and change only the marked placeholders.
- Match `event = '$mcp_tool_call'` only, and keep `properties.$mcp_source = 'posthog_mcp_analytics'`, which selects SDK-instrumented calls.
- A conversation is one `$session_id`. Use the bare column, never `properties.$session_id`.
- Test a property's presence with `isNotNull(...)`, never with `!= ''`.
- Queries 3 to 6 read this scout's own `$scout_structured_output` records. Each filters on `skill_name`, the metrics version and the record kind. Only `uniform` verdicts enter a rate, and verdicts with `struggle_capability_missing` stay out of every rate.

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

## 1. Stratified sample

One row per sampled conversation, from conversations that started 48 to 24 hours ago, so consecutive daily runs tile the days and every sampled conversation has finished.
The 40 rows with the lowest hash are the `uniform` stratum. Up to 20 more rows are the `flagged` stratum: conversations outside the uniform slice that a code proxy flags.
The proxies are error-then-retry on the same tool, one tool called 4 or more times, a last call that errored, and 5 or more discovery calls before the first other call.
They only decide which conversations to oversample, so a proxy that misfires never biases a rate.
Conversations already judged in the last 9 days are excluded, so a rerun or a drifting schedule never judges one twice.

```sql
SELECT conversation, if(uniform_rank <= 40, 'uniform', 'flagged') AS stratum, user_hash, calls, errors,
    ends_on_error, error_then_retry, max_calls_one_tool, discovery_before_first_call, population, flagged_population
FROM (
    SELECT *, row_number() OVER (PARTITION BY flagged AND uniform_rank > 40 ORDER BY h) AS flagged_rank
    FROM (
        SELECT *, row_number() OVER (ORDER BY h) AS uniform_rank,
            count() OVER () AS population, countIf(flagged) OVER () AS flagged_population
        FROM (
            SELECT
                conversation,
                cityHash64(conversation) AS h,
                toString(cityHash64(any(user))) AS user_hash,
                count() AS calls,
                countIf(err) AS errors,
                argMax(err, ts) AS ends_on_error,
                countIf(ts > tool_first_err_at) > 0 AS error_then_retry,
                max(tool_calls) AS max_calls_one_tool,
                countIf(disc AND (isNull(first_real_at) OR ts < first_real_at)) AS discovery_before_first_call,
                ends_on_error OR error_then_retry OR max_calls_one_tool >= 4 OR discovery_before_first_call >= 5 AS flagged,
                min(ts) AS started_at
            FROM (
                SELECT
                    $session_id AS conversation,
                    distinct_id AS user,
                    timestamp AS ts,
                    toBool(properties.$mcp_is_error) AS err,
                    (properties.$mcp_tool_name = 'exec' AND toString(properties.$mcp_exec_verb) != 'call')
                        OR match(lower(toString(properties.$mcp_tool_name)), '(^|[-_.])(list|search|find|describe|schema|info|help|docs|discover)([-_.]|$)') AS disc,
                    min(if(disc, NULL, timestamp)) OVER (PARTITION BY $session_id) AS first_real_at,
                    min(if(err, timestamp, NULL)) OVER (PARTITION BY $session_id, coalesce(nullIf(toString(properties.$mcp_exec_tool_call_name), ''), if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call', nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL), toString(properties.$mcp_tool_name))) AS tool_first_err_at,
                    count() OVER (PARTITION BY $session_id, coalesce(nullIf(toString(properties.$mcp_exec_tool_call_name), ''), if(properties.$mcp_tool_name = 'exec' AND properties.$mcp_exec_verb = 'call', nullIf(nullIf(toString(properties.$mcp_exec_target_tool), ''), 'unrecognized'), NULL), toString(properties.$mcp_tool_name))) AS tool_calls
                FROM events
                WHERE event = '$mcp_tool_call'
                    AND properties.$mcp_source = 'posthog_mcp_analytics'
                    AND $session_id != ''
                    AND timestamp >= now() - INTERVAL 72 HOUR
                    AND $session_id NOT IN (
                        SELECT toString(properties.subject) FROM events
                        WHERE event = '$scout_structured_output'
                            AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
                            AND properties.output_struggle_record_kind = 'conversation_verdict'
                            AND timestamp >= now() - INTERVAL 9 DAY
                    )
            )
            GROUP BY conversation
            HAVING started_at >= now() - INTERVAL 48 HOUR AND started_at < now() - INTERVAL 24 HOUR
        )
    )
)
WHERE uniform_rank <= 40 OR (flagged AND flagged_rank <= 20)
ORDER BY stratum DESC, h
```

`population` and `flagged_population` are the same on every row and go into the baseline record.

## 2. Conversation transcripts

Run it in batches of 20 ids from query 1.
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
        AND timestamp >= now() - INTERVAL 72 HOUR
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

One row per goal key over the last 7 days of uniform verdicts, this run's included.
It computes the struggle rate, the 95% Wilson interval and the project baseline, so no run does that arithmetic by hand.
`p` is struggled over judged; the interval is `(p + z²/2n ± z·sqrt(p(1-p)/n + z²/4n²)) / (1 + z²/n)` with `z = 1.96`.

```sql
SELECT goal_key, goal, judged, struggled, users,
    round(100.0 * p, 1) AS struggle_rate_pct,
    round(100.0 * (p + 1.9208 / judged - 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_low_pct,
    round(100.0 * (p + 1.9208 / judged + 1.96 * sqrt(p * (1 - p) / judged + 0.9604 / (judged * judged))) / (1 + 3.8416 / judged), 1) AS wilson_high_pct,
    baseline_pct, this_run, tool_error, orientation, wrong_tool, data_not_there, permissions
FROM (
    SELECT
        toString(properties.output_struggle_goal_key) AS goal_key,
        argMax(toString(properties.output_struggle_goal), timestamp) AS goal,
        countIf(toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS judged,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed')) AS struggled,
        struggled / judged AS p,
        uniqIf(toString(properties.output_struggle_user_hash), toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')) AS users,
        countIf(properties.run_id = '<this run id>') AS this_run,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'tool_error') AS tool_error,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'orientation') AS orientation,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'wrong_tool') AS wrong_tool,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'data_not_there') AS data_not_there,
        countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed') AND properties.output_struggle_friction = 'permissions') AS permissions,
        (
            SELECT round(100.0 * countIf(toString(properties.output_struggle_outcome) IN ('partial', 'failed'))
                / nullIf(countIf(toString(properties.output_struggle_outcome) IN ('achieved', 'partial', 'failed')), 0), 1)
            FROM events
            WHERE event = '$scout_structured_output'
                AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
                AND properties.output_struggle_metrics_version = '1'
                AND properties.output_struggle_record_kind = 'conversation_verdict'
                AND properties.output_struggle_stratum = 'uniform'
                AND NOT toBool(properties.output_struggle_capability_missing)
                AND timestamp >= now() - INTERVAL 7 DAY
        ) AS baseline_pct
    FROM events
    WHERE event = '$scout_structured_output'
        AND properties.skill_name = 'signals-scout-mcp-agent-struggles'
        AND properties.output_struggle_metrics_version = '1'
        AND properties.output_struggle_record_kind = 'conversation_verdict'
        AND properties.output_struggle_stratum = 'uniform'
        AND NOT toBool(properties.output_struggle_capability_missing)
        AND timestamp >= now() - INTERVAL 7 DAY
    GROUP BY goal_key
    HAVING judged > 0
)
ORDER BY wilson_low_pct DESC
LIMIT 100
```

The friction columns count struggled conversations only. Sum `this_run` over the rows to confirm this run's verdicts have landed.
The baseline record takes `judged` and `struggled` summed over all rows, `baseline_pct` as its rate, and the row count as `struggle_goal_groups`.

## 5. Evidence conversations for one goal

Struggled conversations from either stratum, newest first. Cite up to five as evidence.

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
    AND properties.output_struggle_goal_key = '<goal key>'
    AND toString(properties.output_struggle_outcome) IN ('partial', 'failed')
    AND timestamp >= now() - INTERVAL 7 DAY
ORDER BY timestamp DESC
LIMIT 20
```

## 6. Post-fix rate for a check

The same rate as query 4 for one goal, over uniform verdicts recorded after a date.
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
        AND properties.output_struggle_stratum = 'uniform'
        AND NOT toBool(properties.output_struggle_capability_missing)
        AND properties.output_struggle_goal_key = '<goal key>'
        AND timestamp >= toDateTime('<fix date>')
)
```
