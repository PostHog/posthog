---
name: exploring-apm-traces
metadata:
  audience: customer
description: >
  Investigates distributed application performance using PostHog APM (OpenTelemetry span) data via MCP.
  Use when the user asks about service traces, slow HTTP/database spans, error spans, error-rate trends or
  spikes, latency distributions, trace IDs, or span attributes — not AI observability traces or product logs.
  Uses posthog:apm-service-health, posthog:query-apm-spans, posthog:apm-trace-get, posthog:apm-spans-sparkline,
  posthog:apm-services-list, posthog:apm-attributes-list, and posthog:apm-attribute-values-list.
---

# Exploring APM traces (OpenTelemetry spans)

PostHog captures distributed traces from OpenTelemetry. Each trace is a tree of spans representing a request's path through services.

**Disambiguation:** This skill is for **APM / OpenTelemetry traces**. Do not confuse with **AI observability traces** (agent/model `$ai_*` events) or **logs** (`posthog:query-logs`, `posthog:logs-*`).

## Governed metric first

When the question asks for SLO burn, call `posthog:metric-list` with `search` set to `slo_explicit_burn_by_operation, slo burn` before the APM tools and look for `slo_explicit_burn_by_operation`. Run an approved, non-drifted match with `posthog:data-catalog-metric-run` for the canonical headline. If the user also asks which operation drives the burn, answer the headline first, then use the aggregate and trace workflows below for a noncanonical breakdown. If no governed metric matches, say so and label the derived measure noncanonical.

## Available tools

| Tool                                   | Purpose                                           |
| -------------------------------------- | ------------------------------------------------- |
| `posthog:apm-service-health`           | Status per service against a baseline: start here |
| `posthog:query-apm-spans`              | Search and filter spans (compact list view)       |
| `posthog:apm-trace-get`                | Summarize one hex `trace_id` (or list its spans)  |
| `posthog:apm-spans-aggregate`          | Per-operation aggregates (count, p50/p95, errors) |
| `posthog:apm-spans-tree`               | Call-tree aggregates per `(parent, child)` edge   |
| `posthog:apm-spans-count`              | Scalar span count — cheap filter pre-flight       |
| `posthog:apm-spans-sparkline`          | Span counts over time (zero-filled time series)   |
| `posthog:apm-spans-duration-histogram` | Trace counts per log-scale duration bucket        |
| `posthog:apm-attribute-breakdown`      | Span counts grouped by one attribute's value      |
| `posthog:apm-services-list`            | List distinct service names                       |
| `posthog:apm-attributes-list`          | List span or resource attribute keys              |
| `posthog:apm-attribute-values-list`    | List values for a specific attribute key          |

See [references/spans-and-fields.md](./references/spans-and-fields.md) for the response schema and the `kind`/`status_code` enums.

## Workflow: debug a trace from a URL

### Step 1 — Fetch the trace

```json
posthog:apm-trace-get
{
  "trace_id": "<hex_trace_id>"
}
```

By default the response is `{ summary: {…}, results: [], _posthogUrl: "…" }`: a digest of about 3 KB, whatever the trace size. Entries name their `service` only when it differs from the root's.

- `duration_ms`, `span_count`, `service_count`, `error_count`, `root`, and `services` (spans per service)
- `top_self_time` — spans with the most self time (duration not covered by children); a parent near the top is an **uninstrumented gap**
- `critical_path` — the spans the trace's end time waits on, from the root down (`depth`), with a run of same-named siblings collapsed into one entry with a `count`; spans under 1% of the root's duration are left out and counted in `critical_path_omitted`
- `repeated_spans` — service and name pairs that occur more than once, by total time; many fast repeats are an N+1 pattern
- `errors` — error spans with the exception `message`
- `truncated` — true when the trace has more than 2000 spans and the digest covers only the first 2000. The summary is then incomplete: counts, errors, and the critical path leave out every later span. Fetch all pages as in Step 2 before you draw conclusions about the whole trace.
- The `_posthogUrl` — a deep link to this trace in the tracing UI; **always include this in your response** so the user can click through

Use the `span_id`s in the summary to say which span you mean, and pass `summaryLimit` (up to 50) for longer lists.

### Step 2 — Fetch every span only when the summary is not enough

Pass `"summary": false` to get `{ results: [span, span, …], hasMore, nextOffset }`: one page of up to 2000 spans, ordered by start time, each with `name`, `service_name`, `kind`, `status_code`, `parent_span_id`, `duration_nano`, `self_time_nano`, `is_root_span`, its `attributes` and `events`. Set `"excludeAttributes": true` unless you need the attributes. The list can be very large for fan-out request flows; when it exceeds the inline limit, Claude Code auto-persists it to a file.

**Fetch every page.** While `hasMore` is true, call again with `"offset"` set to the returned `nextOffset`. Stop only when `hasMore` is false. One page of a longer trace is not the whole trace: the tree has missing children and the error list can miss the failing span.

```json
posthog:apm-trace-get
{
  "trace_id": "<hex_trace_id>",
  "summary": false,
  "excludeAttributes": true,
  "offset": 2000
}
```

When the result is persisted to a file (traces with hundreds of spans across services), use the [parsing scripts](./scripts/) to explore it. If the trace took more than one page, merge the page files first and run the other scripts on the merged file. The merge keeps a span that appears on two pages once, and warns when the last page is missing.

**Start with the summary** to get the full picture, then drill into specifics:

```bash
# 0. Several pages: merge them, in any order, into one file
python3 scripts/merge_pages.py /path/to/page-0.json /path/to/page-2000.json > /path/to/trace.json

# 1. Overview: services, span count, slowest spans, errors
python3 scripts/print_summary.py /path/to/persisted-file.json

# 2. Indented chronological tree (DFS by parent_span_id)
python3 scripts/print_timeline.py /path/to/persisted-file.json

# 3. Drill into a specific span by name
SPAN="HTTP GET /api/users" python3 scripts/extract_span.py /path/to/persisted-file.json

# 4. Search for a keyword across span names, services, IDs
SEARCH="keyword" python3 scripts/search_spans.py /path/to/persisted-file.json

# 5. When the JSON shape looks unfamiliar
python3 scripts/show_structure.py /path/to/persisted-file.json
```

All scripts support `MAX_LEN=N` env var to control truncation (`0` = unlimited).

## Tree reconstruction (parent_span_id → span_id)

The flat span list is a tree. Each span carries:

- `trace_id` — same on every span in the trace
- `span_id` — this span's unique hex ID
- `parent_span_id` — points to the parent's `span_id` (zero-padded hex `000…000` for the root)
- `is_root_span` — convenience flag for the trace entry

To rebuild the tree:

1. Spans where `is_root_span` is true (or `parent_span_id == "00000000…"`) are **root spans**.
2. Every other span is a child of the span whose `span_id` matches its `parent_span_id`.
3. Group by `parent_span_id`, walk from each root downward.

`scripts/print_timeline.py` does this for you and prints a DFS-indented tree.

## Investigation patterns

### "How healthy are my services?" (start here)

1. `apm-service-health` scores every service in one call: requests, error rate, p50/p95/p99, the change from a baseline window, and a `status` (`silent`, `regressed`, `degraded`, `new`, `recovered`, `improved`, `ok`) with a `reason`. Rows come worst first.
2. Pick the baseline with `compare`: `previous_period` (default), `previous_day`, `previous_week`, or an explicit `baselineDateRange` next to `query`. Scope with `environment` and `serviceNames`.
3. Run the calls in `next`. They are prefilled: `apm-spans-aggregate` with `includeHealth` for the operations behind the regressed and degraded services, `apm-spans-sparkline` for when a silent service stopped, `query-apm-spans` for error spans.
4. For HTTP services, call `apm-spans-aggregate` with `groupByEndpoint: true` and `includeHealth: true` to see which routes regressed. It counts only HTTP server spans, so it returns no rows for queue consumers and workflow workers.
5. Do not build a service summary from `apm-spans-aggregate` rows or from one `apm-spans-count` call per service. Percentiles of operation rows do not add up to a service percentile.

#### Daily service health report

1. `apm-service-health` with `dateRange: {"date_from": "-24h"}`, and `compare: "previous_day"`. Follow its `next` calls to the operations behind each unhealthy service.
2. `logs-patterns-diff` for new error patterns in the services that are not `ok`.
3. `logs-alerts-list` for alerts that fired in the window.

### "Where is time going?"

1. Read `top_self_time` and `critical_path` in the `apm-trace-get` summary. The top self-time span is where wall-clock actually went; a parent there is an **uninstrumented gap** (the work happened inside it, not in any recorded child). A `critical_path` entry with a large `count`, or a big `repeated_spans` entry, is an N+1 loop.
2. With `"summary": false`, run `print_summary.py` — it surfaces the top-5 slowest spans by `duration_nano`.
3. For a noisy trace, run `print_timeline.py` and scan the indented durations — you can see whether time is dominated by one child span or fan-out across many.
4. To dig into one slow span, `SPAN="<name>" python3 scripts/extract_span.py FILE`.
5. For aggregate "which child dominates" questions use `apm-spans-tree` and read `calls_per_parent_invocation` — it separates a child that's slow per call from one that merely runs 20× per parent.

### "Where did the error happen?"

1. The summary's `errors` lists error spans with their exception message. With `"summary": false`, `print_summary.py` lists every span with `status_code == 2` (Error), with service, span name, and parent context.
2. Walk up the tree from an error span via `parent_span_id` to see what request path led there.
3. Error detail lives in each span's `attributes` map (e.g. `exception.message`, `exception.type`), which **is** returned in the trace payload — read it directly off the error span. `apm-attribute-values-list` is for discovering values across spans, not a prerequisite for reading one span's attributes.

### "Did the request hit service X?"

1. Run `print_summary.py` — it prints the set of services involved in the trace.
2. If service X is missing, the request never reached it (or instrumentation is missing — check `apm-service-health` with `serviceNames: ["X"]` to see whether X emitted spans recently, and when it stopped).

### "What's different about the bad spans?" (over-represented values)

1. Scope to the bad population: `filterGroup` with `status_code = Error`, or a `duration` threshold.
2. Discover candidate keys with `apm-attributes-list` — typical suspects: `server.address`, `http.response.status_code`, `db.system`, resource keys like `k8s.pod.name` / `service.version`.
3. Run `apm-attribute-breakdown` per candidate key on the bad set. A value owning most of the `count` is the signature.
4. Confirm over-representation: re-run without the bad-set filter (or compare `error_count / count` per row). A value at 95% of errors but 10% of traffic is the culprit; one at 95% of both is just volume.

### "When did it spike?" (trends over time)

1. `apm-spans-sparkline` with your filters → total counts per time bucket (zero-filled, ~50 adaptive buckets per window).
2. The same call with `statusCodes: [2]` → error counts per bucket.
3. Error rate per bucket = errors / total; the bucket where the ratio jumps is when the spike started.
4. Zoom in: re-run with a narrower `dateRange` around that bucket, then pull raw spans via `query-apm-spans`.

### "What does the latency distribution look like?"

1. `apm-spans-duration-histogram` → trace counts per log-scale (1-2-5 series) duration bucket of the ROOT span.
2. A second hump or a fat tail = a distinct slow population; note its `bucket_ns` range.
3. Fetch the actual slow traces with `query-apm-spans` using a `duration` filter (milliseconds, so convert `bucket_ns` by dividing by `1_000_000`) and `orderBy: "duration"`. See [Slow spans](#slow-spans).

### "Did the fan-out look right?"

1. `print_timeline.py` shows the indentation — wide trees mean parallel calls, deep trees mean sequential dependencies.
2. Look for spans of kind `Client` (3) followed by matching `Server` (2) spans on the called service — that's a synchronous downstream call.

### Searching by attribute (e.g. `http.method=POST`)

Each span carries an `attributes` map (span-level OTel attributes like `http.method`, `db.statement`) **in the payload** — so for a span you already have, just read it. **Resource** attributes (k8s labels, `service.version`) are not in the payload. To filter the whole dataset by an attribute:

1. Use `apm-attributes-list` / `apm-attribute-values-list` to discover keys and values (resource attributes especially).
2. Re-issue `query-apm-spans` with a `filterGroup` entry of type `span_attribute` or `span_resource_attribute`.

## Constructing UI links

`apm-trace-get` returns a `_posthogUrl` deep link that opens the trace in the tracing UI — **always surface this to the user** so they can verify in the PostHog UI.

`query-apm-spans` does not return `_posthogUrl`.
To link a trace found via the query tool, feed its `trace_id` to `apm-trace-get` and surface the `_posthogUrl` from that response.
Never hand-construct PostHog URLs.

## Finding traces

Use `posthog:query-apm-spans` to search and filter spans. Note this returns spans, not a tree — pass `query.traceId` or grab a `trace_id` from the results and feed it to `apm-trace-get` for the tree.

### Discover before filtering

Before constructing filters, discover what's actually in the project:

1. **Confirm services exist** — call `apm-services-list` to see which services have emitted spans.
2. **Find filterable attributes** — call `apm-attributes-list` with `attribute_type: "span"` or `"resource"`.
3. **Get actual values** — call `apm-attribute-values-list` with a key to see the real values in use.

Only then construct `query-apm-spans` filters. Custom attributes vary per project and cannot be guessed.

### By filters

```json
posthog:query-apm-spans
{
  "query": {
    "serviceNames": ["api-gateway"],
    "dateRange": {"date_from": "-1h"},
    "filterGroup": [
      {"key": "http.status_code", "operator": "gt", "type": "span_attribute", "value": "499"}
    ]
  }
}
```

### Slow spans

`duration` filter values are milliseconds, so this finds spans slower than 1 second:

```json
posthog:query-apm-spans
{
  "query": {
    "dateRange": {"date_from": "-1d"},
    "orderBy": "duration",
    "filterGroup": [
      {"key": "duration", "operator": "gt", "type": "span", "value": "1000"}
    ]
  }
}
```

### By trace ID (when known)

```json
posthog:apm-trace-get
{
  "trace_id": "0123456789abcdef0123456789abcdef"
}
```

### Common gotchas

- **Returned durations are nanoseconds, `duration` filter values are milliseconds.** In `duration_nano` and `self_time_nano`, 1 second = `1_000_000_000`. In a `query-apm-spans` `duration` filter, 1 second = `1000`; a nanosecond value there asks for spans a million times slower and usually matches nothing.
- **`status_code == 2` is Error.** `0` is Unset, `1` is OK. Use `OK` to match `{0, 1}` in the UI filter.
- **`kind`** is an integer 0–5: 0 Unspecified, 1 Internal, 2 Server, 3 Client, 4 Producer, 5 Consumer.
- **`parent_span_id` of a root span** is `"0000000000000000"` (16 zero hex chars, matching the 8-byte span ID width — _not_ the 16-byte trace ID width), not null.

## Parsing large trace results

Trace tool results are JSON. When too large to read inline, Claude Code persists them to a file.

### Persisted file format

```json
[{ "type": "text", "text": "{\"results\": [...], \"_posthogUrl\": \"...\"}" }]
```

Every script in `scripts/` unwraps this envelope before parsing.

### Trace JSON structure

```text
results (array of span dicts)
  └── each span:
        ├── uuid, trace_id, span_id, parent_span_id (hex strings)
        ├── name, kind (int 0–5), service_name
        ├── status_code (int 0–2), is_root_span (bool)
        ├── timestamp, end_time (ISO 8601)
        ├── duration_nano (int, nanoseconds)
        ├── attributes (map of span-level OTel attributes, e.g. db.statement, http.url)
        └── matched_filter (0/1 — 1 if this span matched the query-apm-spans filter, 0 if it
            only shares a trace with a match; always present, only meaningful from query-apm-spans)
```

### Available scripts

| Script                                             | Purpose                                              | Usage                                              |
| -------------------------------------------------- | ---------------------------------------------------- | -------------------------------------------------- |
| [`print_summary.py`](./scripts/print_summary.py)   | Trace metadata, services, slowest spans, errors      | `python3 scripts/print_summary.py FILE`            |
| [`print_timeline.py`](./scripts/print_timeline.py) | DFS-indented tree from `parent_span_id` walk         | `python3 scripts/print_timeline.py FILE`           |
| [`extract_span.py`](./scripts/extract_span.py)     | Full row + parent/children for spans matching a name | `SPAN="name" python3 scripts/extract_span.py FILE` |
| [`search_spans.py`](./scripts/search_spans.py)     | Find a keyword across name, service_name, IDs        | `SEARCH="kw" python3 scripts/search_spans.py FILE` |
| [`show_structure.py`](./scripts/show_structure.py) | Show JSON keys and types without values              | `python3 scripts/show_structure.py FILE`           |

## Tips

- Always set `dateRange` on `query-apm-spans` — queries without a time range are slow. Default is `-1h`; widen only when needed.
- Always include the `_posthogUrl` from `apm-trace-get` in your response so the user can click through to the trace.
- Span-level attributes **are** in the `apm-trace-get` / `query-apm-spans` payload (each span's `attributes` map). Resource attributes are not — use `apm-attributes-list` (type `resource`) and `apm-attribute-values-list` for those.
- `is_root_span` is the cheap way to find the trace entry — don't string-match `00000000…`.
- For aggregates (p95 by operation, slowest children of a span), use `apm-spans-aggregate` for a flat view or `apm-spans-tree` for parent→child edges — don't reach for SQL.
