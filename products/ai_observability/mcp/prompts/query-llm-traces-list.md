List LLM traces to inspect AI/LLM usage across your application. Returns traces with their events, latency, token usage, costs, errors, and other metadata. Use this tool for AI observability — debugging slow generations, investigating errors, analyzing token spend, and auditing LLM behavior.

Set `detail: "summary"` for event metadata without any prompts or outputs when picking candidate traces, then read the one you pick with `query-llm-trace`. Omitting `detail` returns the retained properties in full, subject to size limits.

Use 'read-data-schema' to discover available event properties for filtering (e.g. `$ai_model`, `$ai_provider`).

Examples of use cases include:

- How much are we spending on LLM tokens per day?
- Which LLM generations are the slowest?
- Are there any traces with errors in the last 24 hours?
- What models are being used and how do their costs compare?
- Show me traces for a specific user to debug their experience.
- Are there any traces with unusually high token usage?

CRITICAL: Be minimalist. Only include filters and settings that are essential to answer the user's specific question. Default settings are usually sufficient unless the user explicitly requests customization.

# Data narrowing

## Property filters

Use property filters to narrow results. Only include property filters when they are essential to directly answer the user's question. Avoid adding them if the question can be addressed without additional segmentation and always use the minimum set of property filters needed.

IMPORTANT: Do not check if a property is set unless the user explicitly asks for it.

When using a property filter, you should:

- **Prioritize properties directly related to the context or objective of the user's query.** Common AI properties include `$ai_model`, `$ai_provider`, `$ai_trace_id`, `$ai_session_id`, `$ai_latency`, `$ai_input_tokens`, `$ai_output_tokens`, `$ai_total_cost_usd`, `$ai_is_error`, `$ai_http_status`, `$ai_span_name`.
- **Note:** `$ai_is_error` and `$ai_error` are valid filter properties but may not appear via `read-data-schema`. Use `$ai_is_error` with operator `exact` and value `["true"]` to find error traces, or use `$ai_error` with `is set` to find traces with error messages.
- **Ensure that you find both the property group and name.** Property groups should be one of the following: event, person, session, group.
- After selecting a property, **validate that the property value accurately reflects the intended criteria**.
- **Find the suitable operator for type** (e.g., `contains`, `is set`).
- If the operator requires a value, use the `read-data-schema` tool to find the property values.

Infer the property groups from the user's request. If your first guess doesn't yield any results, try to adjust the property group.

Supported operators for the String type are:

- equals (exact)
- doesn't equal (is_not)
- contains (icontains)
- doesn't contain (not_icontains)
- matches regex (regex)
- doesn't match regex (not_regex)
- is set
- is not set

Supported operators for the Numeric type are:

- equals (exact)
- doesn't equal (is_not)
- greater than (gt)
- less than (lt)
- is set
- is not set

Supported operators for the DateTime type are:

- equals (is_date_exact)
- doesn't equal (is_not for existence check)
- before (is_date_before)
- after (is_date_after)
- is set
- is not set

Supported operators for the Boolean type are:

- equals
- doesn't equal
- is set
- is not set

All operators take a single value except for `equals` and `doesn't equal` which can take one or more values (as an array).

## Time period

Put dates inside `dateRange`, as `{ "dateRange": { "date_from": "-7d", "date_to": "-1d" } }`. This tool has no top-level `date_from` or `date_to`. If you send one, the tool ignores it, lists it in `_ignoredKeys`, and returns the default window instead of the one you asked for. Do not filter by time with property filters either.

If the question doesn't mention time, use the last 7 days.

# Traces guidelines

This is a listing tool, not a visualization/insight tool. It returns a paginated list of LLM traces — it does NOT support series, breakdowns, math aggregations, or chart types.

## Response shape

Each trace in the results contains:

- `id` — unique trace ID
- `traceName` — name of the trace (if set via SDK)
- `createdAt` — timestamp of the first event in the trace
- `distinctId` — the person's distinct ID
- `aiSessionId` — session ID grouping related traces (e.g., a conversation)
- `totalLatency` — total latency in seconds
- `inputTokens` / `outputTokens` — token counts across all generations in the trace
- `inputCost` / `outputCost` / `totalCost` — costs in USD
- `inputState` / `outputState` — JSON input/output state of the trace (e.g., conversation messages), from the `$ai_trace` event
- `errorCount` — number of errors in the trace
- `isSupportTrace` — whether the trace was from a support impersonation session
- `tools` — list of tool names called during the trace
- `events` — list of direct child events (generations, metrics, feedback). Each event's `properties` contains the retained event data, returned in full by default and reduced to metadata under `detail: "summary"`, subject to response size limits. See "Event types and their properties" below.

## Event types and their properties

Each event in `events` has an `event` field indicating its type. The key properties vary by type:

- **`$ai_generation`** / **`$ai_embedding`** — an LLM or embedding API call. Properties include `$ai_input` (input prompt JSON), `$ai_output_choices` (output message JSON), `$ai_model`, `$ai_provider`, `$ai_latency`, `$ai_input_tokens`, `$ai_output_tokens`, `$ai_input_cost_usd`, `$ai_output_cost_usd`, `$ai_total_cost_usd`, `$ai_tools_called`, `$ai_is_error`, `$ai_error`.
- **`$ai_span`** — a unit of work within a trace (e.g., a retrieval step, a tool execution). Properties include `$ai_input_state`, `$ai_output_state`, `$ai_latency`, `$ai_span_name`, `$ai_parent_id`.
- **`$ai_trace`** — the root trace event. Properties include `$ai_input_state` (e.g., conversation messages sent), `$ai_output_state` (e.g., final response), `$ai_span_name`.
- **`$ai_metric`** — a named evaluation metric. Properties include `$ai_metric_name`, `$ai_metric_value`.
- **`$ai_feedback`** — user-provided feedback. Properties include `$ai_feedback_text`.

All event types share `$ai_trace_id`, `$ai_span_id`, and `$ai_parent_id` for tree structure (see below).

## Tree structure (IDs and parent-child relationships)

Events in a trace form a tree. Each event carries three IDs that define its position:

- `$ai_trace_id` — present on every event, identifies which trace it belongs to (same as the trace's `id`)
- `$ai_span_id` (or `$ai_generation_id` for generations) — the event's own unique identifier
- `$ai_parent_id` — points to the parent event's `$ai_span_id`

To reconstruct the tree:

1. Events where `$ai_parent_id` equals `$ai_trace_id` are **root-level children** of the trace
2. Other events are children of the event whose `$ai_span_id` matches their `$ai_parent_id`
3. Group events by `$ai_parent_id` and walk from root children downward

Generations (`$ai_generation`) and embeddings (`$ai_embedding`) are always leaf nodes. Spans (`$ai_span`) can have children.

**Important:** This list tool only returns **direct children** of the trace (events where `$ai_parent_id` = trace ID) plus all `$ai_metric` and `$ai_feedback` events — NOT deeply nested events. For the full event tree with all nested children, use `query-llm-trace` with the trace's `id`.

## Withheld properties

Only `$ai_*` properties PostHog's taxonomy defines, plus the ones first-party code writes without describing (`$ai_generation_id`, `$ai_cache_read_cost_usd`, `$ai_cache_creation_cost_usd`, `$ai_effort`) and `$session_id`, `$lib`, and `$lib_version`, reach you. Every other event property, and every person property, is withheld whichever `detail` you ask for, and its name is listed in `_redactedKeys` beside the bag. `$ai_base_url` and `$ai_request_url` arrive as the origin and path only, without the query string a provider key often sits in. A value that is not an `http` or `https` URL is withheld instead, because there is no endpoint to keep.

A withheld property is unchanged in PostHog: it still works as a filter here, and you can read its value in the PostHog UI or with `execute-sql`.

## Detail level

`detail` controls how much of each event you get back.

- `"full"` (default) returns every retained property in full, subject to response size limits.
- `"summary"` opts into trace and event metadata only. It carries no conversation content: prompts, outputs, span states, `$ai_error`, and `$ai_feedback_text` are left out, and their names are listed in `_summaryOmittedKeys` beside the bag. The trace and span names (`traceName`, `$ai_span_name`) do come back, and an SDK can write anything into those. Use `$ai_is_error` and `$ai_http_status` to find the failed events, then read their messages with `detail: "full"`. A summarized trace carries `_detail: { "mode": "summary" }`.

Request `detail: "summary"` when finding candidate traces from their metadata; read the one you picked with `query-llm-trace` and `detail: "full"` when you need its content.

## Response size

To protect the agent's context window, the response is bounded before it reaches you. Long string values are truncated (with a `… [truncated N chars]` marker) and oversized arrays/objects have their tail members dropped. If the combined list is still too large, trailing traces are dropped and a final `{ "_truncated": { "omittedTraces": N, ... } }` entry reports how many. When you see these markers, narrow the query (shorter date range, filters, or a smaller `limit`) or fetch a specific trace with `query-llm-trace`. The underlying data is never altered, only this response is bounded.

## Pagination

Use `limit` and `offset` for pagination. The default limit is 100. The response includes a `hasMore` field indicating whether more results are available.

## Filtering

- `filterTestAccounts` — exclude the project's internal and test users, as defined in its test account filters. See "Test accounts" below.
- `filterSupportTraces` — exclude support impersonation traces
- `personId` — filter by a specific person UUID
- `groupKey` + `groupTypeIndex` — filter by a specific group
- `randomOrder` — use random ordering instead of newest-first (useful for representative sampling)

## Data retention

AI data lives in two places with different retention:

- `events` keeps the metadata (model, provider, tokens, cost, latency, error flags, trace and span IDs) for the project's normal event retention.
- `posthog.ai_events` keeps the large content fields (`$ai_input`, `$ai_output`, `$ai_output_choices`, `$ai_tools`, `$ai_input_state`, `$ai_output_state`) for 30 days by default.

So a trace older than the content retention window still shows up with its costs and timings, but its prompts and outputs are empty. That means the content aged out, not that the call sent nothing. For trends, costs or counts over longer periods, query the metadata on `events` with `execute-sql` or `query-trends`.

## Test accounts

`filterTestAccounts` defaults to `true`, so you see real end-user traffic instead of the team's own usage.
Turn it off (`false`) when:

- The user is debugging, testing, or building their AI feature. Their own traces are usually test traffic, so the filter hides exactly the traces they want.
- The project is early, or only internal users call its AI feature yet.
- A query returns few or no traces where the user expects some. Re-run it with `filterTestAccounts: false` and tell the user that the test account filter was hiding traces.

Keep the filter on when the user asked to exclude internal or test traffic.

## The `kind` field

Leave `kind` out. The tool fills it in. If you do send it, it must be `TracesQuery` (with an "s"). `TraceQuery` belongs to `query-llm-trace` and fails here.

# Examples

## Recent traces with errors

```json
{
  "dateRange": { "date_from": "-7d" },
  "filterTestAccounts": true,
  "properties": [{ "key": "$ai_is_error", "operator": "exact", "type": "event", "value": ["true"] }],
  "limit": 50
}
```

## Traces for a specific model

```json
{
  "dateRange": { "date_from": "-7d" },
  "filterTestAccounts": true,
  "properties": [{ "key": "$ai_model", "operator": "exact", "type": "event", "value": ["gpt-4o"] }]
}
```

## Traces for a specific person

```json
{
  "dateRange": { "date_from": "-30d" },
  "personId": "01234567-89ab-cdef-0123-456789abcdef",
  "filterTestAccounts": true
}
```

## Random sample of traces (avoids recency bias)

```json
{
  "dateRange": { "date_from": "-30d" },
  "filterTestAccounts": true,
  "randomOrder": true,
  "limit": 20
}
```

# Reminders

- Ensure that any properties included are directly relevant to the context and objectives of the user's question. Avoid unnecessary or unrelated details.
- Avoid overcomplicating the response with excessive property filters. Focus on the simplest solution.
- This tool returns raw trace data — it does not aggregate or visualize. For aggregated LLM metrics over time (e.g. total token usage per day), use `query-trends` with AI events like `$ai_generation` instead.
- `filterTestAccounts` is on by default. Turn it off when the user is debugging or testing, or when results are unexpectedly empty. See "Test accounts".
- Dates go inside `dateRange`. A top-level `date_from` is ignored.
- The default time range is last 7 days. LLM trace data tends to be recent, so shorter ranges are usually appropriate.
- For deep inspection of a single trace (full event tree with all nested children and complete properties), use `query-llm-trace` with the trace's `id`.
- When the traces show a failure that keeps happening, offer to score new traces for it automatically with an online evaluation. Load the `creating-online-evaluations` skill to set one up.
