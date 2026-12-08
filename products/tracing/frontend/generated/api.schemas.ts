/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface TeamTracingConfigApi {
    /**
     * Span or resource attribute keys whose values should match a person's distinct_id — a span links to a person when any of these attributes holds one of their distinct IDs. Defaults to ['posthogDistinctId'], the key the posthog-js / posthog-react-native SDKs attach to the OTel signals they emit. Add keys only if your pipeline emits the person identifier under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    tracing_distinct_id_attribute_keys: string[]
    /**
     * Ordered list of span or resource attribute keys whose values hold the PostHog session ID. Detection checks keys in order, then falls back to common session ID attribute conventions; the first key with a value wins. Defaults to ['sessionId'], the key the posthog-js / posthog-react-native SDKs attach to the OTel signals they emit. Add keys only if your pipeline emits the session ID under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    tracing_session_id_attribute_keys: string[]
    /** How long spans are kept before they are deleted, in days. Applied at ingest, so a change only affects spans received after it. Can be changed at most once per 24 hours. Span retention rules override this period for the spans they match. */
    retention_days?: number
    /** @nullable */
    readonly retention_last_updated: string | null
}

export interface PatchedTeamTracingConfigApi {
    /**
     * Span or resource attribute keys whose values should match a person's distinct_id — a span links to a person when any of these attributes holds one of their distinct IDs. Defaults to ['posthogDistinctId'], the key the posthog-js / posthog-react-native SDKs attach to the OTel signals they emit. Add keys only if your pipeline emits the person identifier under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    tracing_distinct_id_attribute_keys?: string[]
    /**
     * Ordered list of span or resource attribute keys whose values hold the PostHog session ID. Detection checks keys in order, then falls back to common session ID attribute conventions; the first key with a value wins. Defaults to ['sessionId'], the key the posthog-js / posthog-react-native SDKs attach to the OTel signals they emit. Add keys only if your pipeline emits the session ID under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    tracing_session_id_attribute_keys?: string[]
    /** How long spans are kept before they are deleted, in days. Applied at ingest, so a change only affects spans received after it. Can be changed at most once per 24 hours. Span retention rules override this period for the spans they match. */
    retention_days?: number
    /** @nullable */
    readonly retention_last_updated?: string | null
}

export interface TracesRetentionRuleApi {
    /** Unique identifier for this retention rule. */
    readonly id: string
    /**
     * User-visible label for this rule.
     * @maxLength 255
     */
    name: string
    /** When false, the rule is ignored by ingestion and listing UIs that show active rules only. */
    enabled?: boolean
    /**
     * Lower numbers are evaluated first; the first matching rule wins. Omit to append after existing rules.
     * @minimum 0
     * @nullable
     */
    priority?: number | null
    /** Retention rule JSON. Required keys: `retention_days` (integer — how long matching logs are kept; must be a tier the organization is entitled to, same as the team-wide Logs retention setting) and `filter_group` (PropertyGroupFilter shape — an AND/OR tree of property predicates evaluated per record to decide which logs this rule matches). Example: `{"retention_days":30,"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api"}]}]}}`. Logs matching no enabled rule keep the environment's default retention. */
    config: unknown
    /** Incremented on each update for worker cache coherency. */
    readonly version: number
    readonly created_by: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedTracesRetentionRuleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TracesRetentionRuleApi[]
}

export interface PatchedTracesRetentionRuleApi {
    /** Unique identifier for this retention rule. */
    readonly id?: string
    /**
     * User-visible label for this rule.
     * @maxLength 255
     */
    name?: string
    /** When false, the rule is ignored by ingestion and listing UIs that show active rules only. */
    enabled?: boolean
    /**
     * Lower numbers are evaluated first; the first matching rule wins. Omit to append after existing rules.
     * @minimum 0
     * @nullable
     */
    priority?: number | null
    /** Retention rule JSON. Required keys: `retention_days` (integer — how long matching logs are kept; must be a tier the organization is entitled to, same as the team-wide Logs retention setting) and `filter_group` (PropertyGroupFilter shape — an AND/OR tree of property predicates evaluated per record to decide which logs this rule matches). Example: `{"retention_days":30,"filter_group":{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api"}]}]}}`. Logs matching no enabled rule keep the environment's default retention. */
    config?: unknown
    /** Incremented on each update for worker cache coherency. */
    readonly version?: number
    readonly created_by?: number
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
}

export interface LogsRetentionRuleReorderApi {
    /** Rule IDs in the desired evaluation order (first element is highest priority / lowest order index). */
    ordered_ids: string[]
}

export interface LogsRetentionRuleSuggestNameApi {
    /** Retention tier the rule would assign, in days. */
    retention_days: number
    /** PropertyGroupFilter tree the rule would match on. */
    filter_group: unknown
}

export interface LogsRetentionRuleNameSuggestionApi {
    /** Suggested rule name. Empty when no suggestion could be generated — clients hide the hint. */
    name: string
}

export interface _TracingDateRangeApi {
    /**
     * Start of the date range. Accepts ISO 8601 timestamps or relative formats: -1h, -6h, -1d, -7d, etc.
     * @nullable
     */
    date_from?: string | null
    /**
     * End of the date range. Same format as date_from. Omit or null for "now".
     * @nullable
     */
    date_to?: string | null
}

export interface _CompareFilterApi {
    /** When true, also fetch results for a comparison window and return them under `compare`. */
    compare?: boolean
    /**
     * Relative date offset for the comparison window (e.g. '-1h', '-1d', '-7d'). Defaults to the immediately previous period of equal length.
     * @nullable
     */
    compare_to?: string | null
}

/**
 * * `span` - span
 * * `span_attribute` - span_attribute
 * * `span_resource_attribute` - span_resource_attribute
 */
export type SpanPropertyTypeEnumApi = (typeof SpanPropertyTypeEnumApi)[keyof typeof SpanPropertyTypeEnumApi]

export const SpanPropertyTypeEnumApi = {
    Span: 'span',
    SpanAttribute: 'span_attribute',
    SpanResourceAttribute: 'span_resource_attribute',
} as const

/**
 * * `exact` - exact
 * * `is_not` - is_not
 * * `icontains` - icontains
 * * `not_icontains` - not_icontains
 * * `starts_with` - starts_with
 * * `not_starts_with` - not_starts_with
 * * `ends_with` - ends_with
 * * `not_ends_with` - not_ends_with
 * * `regex` - regex
 * * `not_regex` - not_regex
 * * `gt` - gt
 * * `lt` - lt
 * * `is_set` - is_set
 * * `is_not_set` - is_not_set
 */
export type _SpanPropertyFilterOperatorEnumApi =
    (typeof _SpanPropertyFilterOperatorEnumApi)[keyof typeof _SpanPropertyFilterOperatorEnumApi]

export const _SpanPropertyFilterOperatorEnumApi = {
    Exact: 'exact',
    IsNot: 'is_not',
    Icontains: 'icontains',
    NotIcontains: 'not_icontains',
    StartsWith: 'starts_with',
    NotStartsWith: 'not_starts_with',
    EndsWith: 'ends_with',
    NotEndsWith: 'not_ends_with',
    Regex: 'regex',
    NotRegex: 'not_regex',
    Gt: 'gt',
    Lt: 'lt',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
} as const

export interface _SpanPropertyFilterApi {
    /** Attribute key. For type "span", use built-in fields (trace_id, span_id, duration, name, kind, status_code, is_root_span). For "span_attribute"/"span_resource_attribute", use the attribute key (e.g. "http.method"). */
    key: string
    /** "span" filters built-in span fields. "span_attribute" filters span-level attributes. "span_resource_attribute" filters resource-level attributes.
     *
     * * `span` - span
     * * `span_attribute` - span_attribute
     * * `span_resource_attribute` - span_resource_attribute */
    type: SpanPropertyTypeEnumApi
    /** Comparison operator.
     *
     * * `exact` - exact
     * * `is_not` - is_not
     * * `icontains` - icontains
     * * `not_icontains` - not_icontains
     * * `starts_with` - starts_with
     * * `not_starts_with` - not_starts_with
     * * `ends_with` - ends_with
     * * `not_ends_with` - not_ends_with
     * * `regex` - regex
     * * `not_regex` - not_regex
     * * `gt` - gt
     * * `lt` - lt
     * * `is_set` - is_set
     * * `is_not_set` - is_not_set */
    operator: _SpanPropertyFilterOperatorEnumApi
    /** Value to compare against. String, number, or array of strings. Omit for is_set/is_not_set operators. */
    value?: unknown
}

export interface _TracingAggregationQueryBodyApi {
    /** Date range for the primary window. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Optional comparison-window configuration. When omitted, only the primary window is returned. */
    compareFilter?: _CompareFilterApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Property filters applied to spans in both windows. */
    filterGroup?: _SpanPropertyFilterApi[]
    /**
     * Max rows to return, ordered by total_duration_nano DESC. Defaults to 100; hard max 5000. Keep this small to bound the response size — a high value on high-cardinality span names (e.g. untemplated URL paths) returns a very large payload. Prefer narrowing with `serviceNames`/`filterGroup` over raising the limit.
     * @minimum 1
     * @maximum 5000
     */
    limit?: number
    /**
     * Row offset for pagination. Combine with `limit` and the `next_offset` returned in the response to page through results beyond the first page.
     * @minimum 0
     */
    offset?: number
    /** Also return the sessions and people behind each operation. Off by default because it reads the span and resource attribute maps, which the rest of the aggregation never touches. */
    includeImpact?: boolean
    /** Group HTTP server spans by `METHOD route` (from `http.route`) in place of the span name, so raw paths like `/users/1` and `/users/2` fold into one row. Spans without a route keep their span name. Spans that are not HTTP server spans are left out. */
    groupByEndpoint?: boolean
    /** Also return `health_status` and `health_reason` per row, comparing each row with the same row in the comparison window, or in the previous period when `compareFilter` is off. Uses the same statuses and thresholds as the service health check. Costs a second window query. */
    includeHealth?: boolean
}

export interface _TracingAggregationRequestApi {
    /** The span aggregation query to execute. */
    query: _TracingAggregationQueryBodyApi
}

/**
 * * `silent` - Silent
 * * `regressed` - Regressed
 * * `degraded` - Degraded
 * * `new` - New
 * * `recovered` - Recovered
 * * `improved` - Improved
 * * `ok` - Ok
 */
export type ServiceHealthStatusEnumApi = (typeof ServiceHealthStatusEnumApi)[keyof typeof ServiceHealthStatusEnumApi]

export const ServiceHealthStatusEnumApi = {
    Silent: 'silent',
    Regressed: 'regressed',
    Degraded: 'degraded',
    New: 'new',
    Recovered: 'recovered',
    Improved: 'improved',
    Ok: 'ok',
} as const

export interface _AggregatedSpanRowApi {
    /** Service that emitted the spans in this group. */
    service_name: string
    /** Span name (operation) for this group. */
    name: string
    /** Number of spans matched in this group. */
    count: number
    /** Sum of span durations in nanoseconds. */
    total_duration_nano: number
    /** Average span duration in nanoseconds. */
    avg_duration_nano: number
    /** Median span duration in nanoseconds. */
    p50_duration_nano: number
    /** 95th percentile span duration in nanoseconds. */
    p95_duration_nano: number
    /** 99th percentile span duration in nanoseconds. */
    p99_duration_nano: number
    /** 99.9th percentile span duration in nanoseconds. */
    p999_duration_nano: number
    /** Spans with OTel status code Error (status_code = 2). */
    error_count: number
    /**
     * Estimated unique session IDs across this group's spans (HyperLogLog, about 1-2% error). Null unless the query set `includeImpact`.
     * @nullable
     */
    sessions: number | null
    /**
     * Estimated unique person distinct IDs across this group's spans (HyperLogLog, about 1-2% error). Null unless the query set `includeImpact`.
     * @nullable
     */
    users: number | null
    /**
     * How many of this group's spans carry a session ID under the team's configured or conventional attribute keys. Null unless the query set `includeImpact`.
     * @nullable
     */
    spans_with_session_id: number | null
    /**
     * How many of this group's spans carry a person distinct ID under the team's configured or conventional attribute keys. Null unless the query set `includeImpact`.
     * @nullable
     */
    spans_with_distinct_id: number | null
    /** How this group compares with its baseline: regressed (error rate or p95 jumped), degraded (high error rate), new (no spans in the baseline), recovered, improved, or ok. Null unless the query set `includeHealth`.
     *
     * * `silent` - Silent
     * * `regressed` - Regressed
     * * `degraded` - Degraded
     * * `new` - New
     * * `recovered` - Recovered
     * * `improved` - Improved
     * * `ok` - Ok */
    health_status: ServiceHealthStatusEnumApi | null
    /**
     * Short reason for `health_status`, such as `error rate 0.2% → 4.1%`. Empty when the status is ok.
     * @nullable
     */
    health_reason: string | null
}

export interface _TracingAggregationResponseApi {
    /** One row per (service_name, name) group, ordered by total_duration_nano descending. */
    results: _AggregatedSpanRowApi[]
    /**
     * Rows for the comparison window when compareFilter.compare is true, else null.
     * @nullable
     */
    compare: _AggregatedSpanRowApi[] | null
    /** True when more rows exist beyond this page — page further with `next_offset`, or narrow the query. */
    has_more: boolean
    /**
     * Offset to request the next page, or null when this is the last page.
     * @nullable
     */
    next_offset: number | null
}

/**
 * * `count` - count
 * * `error_count` - error_count
 */
export type _TracingAttributeBreakdownQueryBodyOrderByEnumApi =
    (typeof _TracingAttributeBreakdownQueryBodyOrderByEnumApi)[keyof typeof _TracingAttributeBreakdownQueryBodyOrderByEnumApi]

export const _TracingAttributeBreakdownQueryBodyOrderByEnumApi = {
    Count: 'count',
    ErrorCount: 'error_count',
} as const

export interface _TracingAttributeBreakdownQueryBodyApi {
    /** Attribute key to group by (e.g. "server.address", "http.response.status_code"). Discover keys with apm-attributes-list. For the "span" breakdown type, must be one of the allowlisted top-level columns: "service_name", "status_code". */
    breakdownKey: string
    /** Where the key lives: "span" for allowlisted top-level span columns, "span_attribute" for span-level attributes, "span_resource_attribute" for resource-level attributes.
     *
     * * `span` - span
     * * `span_attribute` - span_attribute
     * * `span_resource_attribute` - span_resource_attribute */
    breakdownType: SpanPropertyTypeEnumApi
    /** Drop filters targeting the breakdown key itself (including serviceNames for a service_name breakdown), so a facet's value list stays complete while one of its values is selected. */
    excludeBreakdownFilter?: boolean
    /** Type-ahead filter over the breakdown field's own values (case-insensitive substring match). An empty string means no filter. Lets a facet's value search reach past the row limit. */
    facetSearch?: string
    /** Order rows by span count or error count, descending. Defaults to count.
     *
     * * `count` - count
     * * `error_count` - error_count */
    orderBy?: _TracingAttributeBreakdownQueryBodyOrderByEnumApi
    /** Date range for the primary window. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Optional comparison-window configuration. When omitted, only the primary window is returned. */
    compareFilter?: _CompareFilterApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Property filters scoping the spans the breakdown runs over (e.g. only error spans). */
    filterGroup?: _SpanPropertyFilterApi[]
}

export interface _TracingAttributeBreakdownRequestApi {
    /** The attribute breakdown query to execute. */
    query: _TracingAttributeBreakdownQueryBodyApi
}

export interface _TracingAttributeBreakdownRowApi {
    /** The attribute's value for this group. Spans without the attribute group under ''. */
    value: string
    /** Number of matching spans with this value. */
    count: number
    /** Number of matching error spans (status_code = 2). */
    error_count: number
    /** Median span duration in nanoseconds. */
    p50_duration_nano: number
    /** 95th percentile span duration in nanoseconds. */
    p95_duration_nano: number
}

export interface _TracingAttributeBreakdownResponseApi {
    /** One row per distinct attribute value, ordered by the requested column descending. */
    results: _TracingAttributeBreakdownRowApi[]
    /**
     * Rows for the comparison window when compareFilter.compare is true, else null.
     * @nullable
     */
    compare: _TracingAttributeBreakdownRowApi[] | null
}

/**
 * * `key` - key
 * * `value` - value
 */
export type MatchedOnEnumApi = (typeof MatchedOnEnumApi)[keyof typeof MatchedOnEnumApi]

export const MatchedOnEnumApi = {
    Key: 'key',
    Value: 'value',
} as const

export interface _TracingAttributeEntryApi {
    /** Attribute key name. */
    name: string
    /** Property filter type: "span_attribute" or "span_resource_attribute". Use this as the `type` field when filtering. */
    propertyFilterType: string
    /** How the search query matched this row: "key" if the attribute key matched, "value" if a value matched.
     *
     * * `key` - key
     * * `value` - value */
    matchedOn: MatchedOnEnumApi
    /**
     * Sample matching value — only set when matchedOn is "value".
     * @nullable
     */
    matchedValue?: string | null
}

export interface _TracingAttributesResponseApi {
    /** Available attribute keys matching the filters. */
    results: _TracingAttributeEntryApi[]
    /** Total attribute keys matched (lower bound when searching values). */
    count: number
}

/**
 * Property filters for the count. Either a flat list of filters or a nested filter group.
 */
export type _TracingCountBodyApiFilterGroup =
    | _SpanPropertyFilterApi[]
    | {
          /** How the inner groups combine. */
          type: 'AND' | 'OR'
          /** The inner filter groups. */
          values: {
              /** How the filters in this group combine. */
              type: 'AND' | 'OR'
              /** The property filters in this group. */
              values: _SpanPropertyFilterApi[]
          }[]
      }

export interface _TracingCountBodyApi {
    /** Date range for the count. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Filter by OTel span status codes (0 Unset, 1 OK, 2 Error) — not HTTP status codes. Use [2] to select error spans. */
    statusCodes?: number[]
    /** Property filters for the count. Either a flat list of filters or a nested filter group. */
    filterGroup?: _TracingCountBodyApiFilterGroup
}

export interface _TracingCountRequestApi {
    /** The span count query to execute. */
    query: _TracingCountBodyApi
}

export interface _TracingCountResponseApi {
    /** Number of spans matching the filters. */
    count: number
    /** Number of distinct traces whose root span matches the filters — the trace count shown in the Traces view. */
    traceCount: number
}

export interface _TracingDurationHistogramQueryBodyApi {
    /** Date range for the query. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Filter by OTel span status codes (0 Unset, 1 OK, 2 Error) — not HTTP status codes. Use [2] to select error spans. */
    statusCodes?: number[]
    /** Property filters for the query. */
    filterGroup?: _SpanPropertyFilterApi[]
    /** When true (default), bucket root-span durations only — a distribution of traces. When false, bucket every matching span — used with a span name filter for operation-scoped distributions. */
    rootSpans?: boolean
}

export interface _TracingDurationHistogramRequestApi {
    /** The duration-histogram query to execute. */
    query: _TracingDurationHistogramQueryBodyApi
}

export interface _TracingDurationHistogramRowApi {
    /** Lower bound of the duration bucket in nanoseconds. */
    bucket_ns: number
    /** Service the count belongs to. */
    service: string
    /** Spans in this bucket for this service. */
    count: number
}

export interface _TracingDurationHistogramResponseApi {
    /** One row per duration bucket and service. */
    results: _TracingDurationHistogramRowApi[]
}

export interface _TracingErrorCountsRequestApi {
    /**
     * Hex trace IDs to count exceptions for, matched against the exception's `$trace_id` property. Case insensitive. At most 200 per request.
     * @maxItems 200
     */
    traceIds?: string[]
    /**
     * Hex span IDs to count exceptions for, matched against the exception's `$span_id` property. Only counted within the requested traces, so `traceIds` is required alongside. At most 200 per request.
     * @maxItems 200
     */
    spanIds?: string[]
    /**
     * Session IDs to count exceptions for. The fallback for exceptions that carry no trace ID. At most 200 per request.
     * @maxItems 200
     */
    sessionIds?: string[]
    /** Start of the window the exceptions must fall in. ISO 8601. */
    dateFrom: string
    /** End of the window the exceptions must fall in. ISO 8601. */
    dateTo: string
}

export interface _TracingTraceErrorCountApi {
    /** Exception events in the window that error tracking linked to an issue. */
    exceptions: number
    /** The trace the exceptions belong to, lowercase hex. */
    trace_id: string
}

export interface _TracingSpanErrorCountApi {
    /** Exception events in the window that error tracking linked to an issue. */
    exceptions: number
    /** The span the exceptions belong to, lowercase hex. */
    span_id: string
}

export interface _TracingSessionErrorCountApi {
    /** Exception events in the window that error tracking linked to an issue. */
    exceptions: number
    /** The session the exceptions belong to. */
    session_id: string
}

export interface _TracingErrorCountsResponseApi {
    /** One entry per requested trace that had exceptions. Traces with none are omitted. */
    traceResults: _TracingTraceErrorCountApi[]
    /** One entry per requested span that had exceptions. Spans with none are omitted. */
    spanResults: _TracingSpanErrorCountApi[]
    /** One entry per requested session that had exceptions. Sessions with none are omitted. */
    sessionResults: _TracingSessionErrorCountApi[]
}

export interface _HasSpansResponseApi {
    /** Whether the team has ingested any tracing spans yet. Used to gate the onboarding empty state. */
    hasSpans: boolean
}

export interface _TracingImpactRequestApi {
    /** The impact query to execute. Takes the same filters as the count query. */
    query: _TracingCountBodyApi
}

export interface _TracingImpactTopValueApi {
    /** The session ID or person distinct ID. */
    value: string
    /** Approximate number of matching spans that carry this value (topK estimate). */
    count: number
}

export interface _TracingImpactResponseApi {
    /** Number of spans matching the filters. */
    total: number
    /** How many of the matching spans carry a session ID under the team's configured or conventional attribute keys. */
    spansWithSessionId: number
    /** Estimated number of unique session IDs across the matching spans (HyperLogLog, about 1-2% error). */
    sessions: number
    /** How many of the matching spans carry a person distinct ID under the team's configured or conventional attribute keys. */
    spansWithDistinctId: number
    /** Estimated number of unique distinct IDs across the matching spans (HyperLogLog, about 1-2% error). */
    users: number
    /** Top session IDs on the matching spans, ordered by span count descending (topK, at most 5). */
    topSessions: _TracingImpactTopValueApi[]
    /** Top person distinct IDs on the matching spans, ordered by span count descending (topK, at most 5). */
    topUsers: _TracingImpactTopValueApi[]
}

export interface _TracingLatencyHeatmapRequestApi {
    /** The latency-heatmap query to execute. */
    query: _TracingDurationHistogramQueryBodyApi
}

export interface _TracingLatencyHeatmapCellApi {
    /** ISO 8601 UTC start of the time bucket. */
    time: string
    /** Lower edge of the 1-2-5 series duration bucket in nanoseconds (1ms, 2ms, 5ms, 10ms, ...). 0 on the sentinel row that enumerates a time bucket with no matching spans. */
    bucket_ns: number
    /** Traces in this cell, bucketed by root-span duration (the default, rootSpans=true). When rootSpans is false, every matching span is counted instead. 0 only on sentinel rows. */
    count: number
}

export interface _TracingLatencyHeatmapResponseApi {
    /** Sparse heatmap cells ordered by time then duration bucket. Every time bucket in the window appears in at least one row, so the full x axis can be derived from the response. */
    results: _TracingLatencyHeatmapCellApi[]
}

export interface _TracingTimeseriesQueryBodyApi {
    /** Date range for the query. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Filter by OTel span status codes (0 Unset, 1 OK, 2 Error) — not HTTP status codes. Use [2] to select error spans. */
    statusCodes?: number[]
    /** Property filters for the query. */
    filterGroup?: _SpanPropertyFilterApi[]
}

export interface _TracingLatencyPercentilesRequestApi {
    /** The latency percentiles query to execute. */
    query: _TracingTimeseriesQueryBodyApi
}

export interface _TracingLatencyPercentilesRowApi {
    /** ISO 8601 UTC start of the time bucket. */
    time: string
    /** Spans the percentiles cover in this bucket: server and consumer spans, or root spans when the matching spans in the window hold neither. 0 for a bucket with no such spans. */
    count: number
    /**
     * Median duration in nanoseconds. Null when count is 0.
     * @nullable
     */
    p50_ns: number | null
    /**
     * 95th percentile duration in nanoseconds. Null when count is 0.
     * @nullable
     */
    p95_ns: number | null
    /**
     * 99th percentile duration in nanoseconds. Null when count is 0.
     * @nullable
     */
    p99_ns: number | null
}

export interface _TracingLatencyPercentilesResponseApi {
    /** One row per time bucket in the window, ordered by time, on the sparkline's time axis. */
    results: _TracingLatencyPercentilesRowApi[]
}

/**
 * * `timestamp` - timestamp
 * * `duration` - duration
 */
export type _TracingQueryBodyOrderByEnumApi =
    (typeof _TracingQueryBodyOrderByEnumApi)[keyof typeof _TracingQueryBodyOrderByEnumApi]

export const _TracingQueryBodyOrderByEnumApi = {
    Timestamp: 'timestamp',
    Duration: 'duration',
} as const

/**
 * * `ASC` - ASC
 * * `DESC` - DESC
 */
export type OrderDirectionEnumApi = (typeof OrderDirectionEnumApi)[keyof typeof OrderDirectionEnumApi]

export const OrderDirectionEnumApi = {
    Asc: 'ASC',
    Desc: 'DESC',
} as const

export interface _TracingQueryBodyApi {
    /** Date range for the query. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Filter by OTel span status codes (0 Unset, 1 OK, 2 Error) — not HTTP status codes. Use [2] to select error spans. */
    statusCodes?: number[]
    /** Column to order by. Defaults to timestamp. Ordering by timestamp paginates via the keyset cursor ('after'); ordering by duration paginates via 'offset'.
     *
     * * `timestamp` - timestamp
     * * `duration` - duration */
    orderBy?: _TracingQueryBodyOrderByEnumApi
    /** Order direction. Defaults to DESC (e.g. timestamp+DESC = newest first, duration+DESC = slowest first).
     *
     * * `ASC` - ASC
     * * `DESC` - DESC */
    orderDirection?: OrderDirectionEnumApi
    /** Property filters for the query. */
    filterGroup?: _SpanPropertyFilterApi[]
    /** Filter to a specific trace ID (hex string). */
    traceId?: string
    /** Max results (1-1000). Defaults to 100. */
    limit?: number
    /** Keyset pagination cursor from a previous timestamp-ordered response. */
    after?: string
    /**
     * Pagination offset, used when ordering by a column (e.g. duration). Defaults to 0.
     * @minimum 0
     */
    offset?: number
    /** Filter to root spans only. Defaults to true. */
    rootSpans?: boolean
    /** Return the matching spans themselves, one row per span (root and child), instead of collapsing to traces. Use this to search by a child-span attribute (e.g. code.filepath) without the whole-trace grouping. Distinct from rootSpans. Defaults to false. */
    flatSpans?: boolean
    /** Number of child spans to prefetch per trace (1-100). */
    prefetchSpans?: number
    /** Omit the per-span attributes and resource attributes maps from results to keep payloads compact. Defaults to false. */
    excludeAttributes?: boolean
    /** Include each span's OpenTelemetry events, such as recorded exceptions. The events are large, so keep `limit` small. Ignored when `excludeAttributes` is true. Defaults to false. */
    includeEvents?: boolean
}

export interface _TracingQueryRequestApi {
    /** The tracing spans query to execute. */
    query: _TracingQueryBodyApi
}

/**
 * Event attributes. Keys are whatever the instrumentation set.
 */
export type _SpanEventApiAttributes = { [key: string]: string }

export interface _SpanEventApi {
    /** Event name, for example `exception`. */
    name: string
    /**
     * When the event occurred. Null when the SDK did not set a time.
     * @nullable
     */
    timestamp: string | null
    /** Event attributes. Keys are whatever the instrumentation set. */
    attributes: _SpanEventApiAttributes
}

/**
 * Span attributes. Keys are whatever the instrumentation set.
 */
export type _SpanApiAttributes = { [key: string]: string }

/**
 * Resource attributes of the emitting service. Keys are whatever the instrumentation set.
 */
export type _SpanApiResourceAttributes = { [key: string]: string }

/**
 * One span row as the query and trace actions return it.
 *
 * The runner assembles these from HogQL result columns by position, so the key set is fixed even
 * though the values come from a query. `trace_start` and `trace_duration` are the sort keys the
 * trace list orders on, carried in the row rather than recomputed by the caller.
 */
export interface _SpanApi {
    /** Span's own UUID. */
    uuid: string
    /** Trace this span belongs to. */
    trace_id: string
    /** Span's ID within the trace. */
    span_id: string
    /** Parent span's ID. Empty for a root span. */
    parent_span_id: string
    /** Span name, which is the operation it represents. */
    name: string
    /** OpenTelemetry span kind. */
    kind: number
    /** Service that emitted the span. */
    service_name: string
    /** OpenTelemetry status code: 0 unset, 1 ok, 2 error. */
    status_code: number
    /** When the span started. */
    timestamp: string
    /** When the span ended. */
    end_time: string
    /** Span duration in nanoseconds. */
    duration_nano: number
    /** Whether the span has no parent in the trace. */
    is_root_span: boolean
    /** 1 when this span matched the request's filters, 0 when it is included as context. The query selects it as an expression, so it arrives as a number rather than a boolean. */
    matched_filter: number
    /** Start of the whole trace, for ordering traces by recency. */
    trace_start: string
    /** Duration of the whole trace in nanoseconds. Falls back to this span's duration. */
    trace_duration: number
    /** Span attributes. Keys are whatever the instrumentation set. */
    attributes: _SpanApiAttributes
    /** Resource attributes of the emitting service. Keys are whatever the instrumentation set. */
    resource_attributes: _SpanApiResourceAttributes
    /** OpenTelemetry span events, earliest first. The trace action returns them, and list queries only with `includeEvents`. Omitted when `excludeAttributes` is true. */
    events?: _SpanEventApi[]
}

export interface _TracingQueryResponseApi {
    /** Matching spans, ordered by the requested column. */
    results: _SpanApi[]
    /** Whether a further page exists. */
    hasMore: boolean
    /**
     * Cursor for the next page, or null on the last page. Pass it back as the query's `after`. Always null when ordering by duration, which pages by offset instead.
     * @nullable
     */
    nextCursor: string | null
}

export interface _TracingServiceNameApi {
    /** Service name. */
    name: string
}

export interface _TracingServiceNamesResponseApi {
    /** Services that emitted spans in the window. */
    results: _TracingServiceNameApi[]
}

export interface _ServiceHealthDateRangeApi {
    /**
     * Relative (-30m, -6h, -7d) or ISO 8601.
     * @nullable
     */
    date_from?: string | null
    /**
     * Same format. Omit or null for "now".
     * @nullable
     */
    date_to?: string | null
}

/**
 * * `none` - None
 * * `previous_period` - Previous Period
 * * `previous_day` - Previous Day
 * * `previous_week` - Previous Week
 */
export type ServiceHealthBaselineEnumApi =
    (typeof ServiceHealthBaselineEnumApi)[keyof typeof ServiceHealthBaselineEnumApi]

export const ServiceHealthBaselineEnumApi = {
    None: 'none',
    PreviousPeriod: 'previous_period',
    PreviousDay: 'previous_day',
    PreviousWeek: 'previous_week',
} as const

/**
 * * `entry` - Entry
 * * `all` - All
 */
export type ServiceHealthSpanScopeEnumApi =
    (typeof ServiceHealthSpanScopeEnumApi)[keyof typeof ServiceHealthSpanScopeEnumApi]

export const ServiceHealthSpanScopeEnumApi = {
    Entry: 'entry',
    All: 'all',
} as const

/**
 * * `status` - Status
 * * `error_rate` - Error Rate
 * * `p95` - P95
 * * `throughput` - Throughput
 * * `error_count` - Error Count
 */
export type ServiceHealthOrderByEnumApi = (typeof ServiceHealthOrderByEnumApi)[keyof typeof ServiceHealthOrderByEnumApi]

export const ServiceHealthOrderByEnumApi = {
    Status: 'status',
    ErrorRate: 'error_rate',
    P95: 'p95',
    Throughput: 'throughput',
    ErrorCount: 'error_count',
} as const

export interface _ServiceHealthQueryApi {
    /** The window to score. Defaults to the last hour. */
    dateRange?: _ServiceHealthDateRangeApi
    /** The baseline. previous_period (default) is the same length just before the window. previous_day and previous_week shift the window back 1 or 7 days. none skips it. baselineDateRange overrides it.
     *
     * * `none` - None
     * * `previous_period` - Previous Period
     * * `previous_day` - Previous Day
     * * `previous_week` - Previous Week */
    compare?: ServiceHealthBaselineEnumApi
    /**
     * Only this environment, matched without case on deployment.environment.name, then deployment.environment, then env.
     * @nullable
     */
    environment?: string | null
    /**
     * Only these services.
     * @maxItems 100
     */
    serviceNames?: string[]
    /** entry (default) counts root, server and consumer spans, one per request. all counts every span.
     *
     * * `entry` - Entry
     * * `all` - All */
    spanScope?: ServiceHealthSpanScopeEnumApi
    /** status (default) puts silent, regressed and degraded first. The others sort high to low.
     *
     * * `status` - Status
     * * `error_rate` - Error Rate
     * * `p95` - P95
     * * `throughput` - Throughput
     * * `error_count` - Error Count */
    orderBy?: ServiceHealthOrderByEnumApi
    /**
     * Max service rows, 1-200.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
}

export interface ServiceHealthRequestApi {
    /** The service health query. Every field is optional. */
    query: _ServiceHealthQueryApi
    /** An explicit baseline window. Overrides query.compare. */
    baselineDateRange?: _ServiceHealthDateRangeApi
}

export interface _ServiceHealthTimeRangeApi {
    /** Start, ISO 8601 UTC, inclusive. */
    date_from: string
    /** End, ISO 8601 UTC, exclusive. */
    date_to: string
}

export interface _ServiceHealthWindowApi {
    /** The scored window. Reuse it as dateRange in follow-up calls. */
    current: _ServiceHealthTimeRangeApi
    /** The baseline window. Null when compare is none. */
    baseline: _ServiceHealthTimeRangeApi | null
    /** Always UTC. */
    timezone: string
}

export interface _ServiceHealthSummaryApi {
    /** Services scored, before the limit. */
    services: number
    /** Requests over all scored services. */
    requests: number
    /** Services per status. */
    ok: number
    /** Services per status. */
    degraded: number
    /** Services per status. */
    regressed: number
    /** Services per status. */
    silent: number
    /** Services per status. */
    new: number
    /** Services per status. */
    recovered: number
    /** Services per status. */
    improved: number
}

export interface _ServiceHealthRowApi {
    /** Service name. */
    service: string
    /** silent: spans stopped. regressed: error rate or p95 worse than the baseline. degraded: error rate 5% or more. new: no spans in the baseline. recovered, improved: the reverse of regressed.
     *
     * * `silent` - Silent
     * * `regressed` - Regressed
     * * `degraded` - Degraded
     * * `new` - New
     * * `recovered` - Recovered
     * * `improved` - Improved
     * * `ok` - Ok */
    status: ServiceHealthStatusEnumApi
    /** Why the service has this status. Empty for ok. */
    reason: string
    /** Spans in the window, in the chosen spanScope. */
    requests: number
    /** Requests per minute. */
    throughput_per_min: number
    /** Requests with OTel status Error. */
    error_count: number
    /**
     * Error share of requests, percent.
     * @nullable
     */
    error_rate_pct: number | null
    /**
     * Change from the baseline, points.
     * @nullable
     */
    error_rate_delta_pp: number | null
    /**
     * Median duration, ms.
     * @nullable
     */
    p50_ms: number | null
    /**
     * 95th percentile duration, ms.
     * @nullable
     */
    p95_ms: number | null
    /**
     * p95 change from the baseline, percent.
     * @nullable
     */
    p95_change_pct: number | null
    /**
     * 99th percentile duration, ms.
     * @nullable
     */
    p99_ms: number | null
    /**
     * Baseline requests. Null without one.
     * @nullable
     */
    baseline_requests: number | null
    /**
     * Last span, ISO 8601 UTC.
     * @nullable
     */
    last_seen: string | null
}

/**
 * The prefilled query argument.
 */
export type _ServiceHealthNextCallApiQuery = { [key: string]: unknown }

export interface _ServiceHealthNextCallApi {
    /** The tool to call next. */
    tool: string
    /** What the call answers. */
    why: string
    /** The prefilled query argument. */
    query: _ServiceHealthNextCallApiQuery
}

export interface ServiceHealthResponseApi {
    /** The absolute UTC windows the server used. */
    window: _ServiceHealthWindowApi
    /** Counts over all scored services. */
    summary: _ServiceHealthSummaryApi
    /** One row per service, in orderBy order. */
    services: _ServiceHealthRowApi[]
    /** Prefilled follow-up calls. */
    next: _ServiceHealthNextCallApi[]
    /** True when more services matched than limit. */
    truncated: boolean
    /** Caveats about this result. */
    notes: string[]
}

export interface _TracingSparklineQueryBodyApi {
    /** Date range for the query. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Filter by OTel span status codes (0 Unset, 1 OK, 2 Error) — not HTTP status codes. Use [2] to select error spans. */
    statusCodes?: number[]
    /** Property filters for the query. */
    filterGroup?: _SpanPropertyFilterApi[]
    /** When true, count only root spans (one per trace) so the bars reflect the Traces view. When false (default), count every matching span — the Spans view's volume. */
    rootSpans?: boolean
}

export interface _TracingSparklineRequestApi {
    /** The sparkline query to execute. */
    query: _TracingSparklineQueryBodyApi
}

export interface _TracingSparklineRowApi {
    /** Start of the time bucket. */
    time: string
    /** Service the count belongs to. */
    service: string
    /** Spans in this bucket for this service. */
    count: number
}

export interface _TracingSparklineResponseApi {
    /** One row per time bucket and service, ordered by time. */
    results: _TracingSparklineRowApi[]
}

export interface _StoredTraceResponseApi {
    /**
     * The id as lowercase hex when the team stores a span of this trace, in any time range. Null when the id is not an OpenTelemetry trace id, as 32 hex characters or a hyphenated UUID, or no span is stored.
     * @nullable
     */
    traceId: string | null
}

export interface _SymbolStatsSymbolApi {
    /**
     * Opaque identifier (e.g. the function name) echoed back on the matching result row.
     * @nullable
     */
    name?: string | null
    /**
     * First line of the symbol's range, inclusive.
     * @minimum 1
     */
    startLine: number
    /**
     * Last line of the symbol's range, inclusive.
     * @minimum 1
     */
    endLine: number
}

export interface _SymbolStatsQueryBodyApi {
    /** Repo-relative path of the source file to aggregate (e.g. 'src/flags/flag_matching.rs'). Matched as a path suffix against the recorded OTel code.file.path / code.filepath, so a recorded path carrying an extra crate/workspace prefix still matches. Separators are normalized. */
    filePath: string
    /** Current period to aggregate over; the prior equal-length window is the comparison. Defaults to last 24h. */
    dateRange?: _TracingDateRangeApi
    /** Optional symbol (function) line ranges, supplied by the client from its own AST/LSP. When given, each span is attributed to the smallest enclosing range (one row per symbol). When omitted (or an empty list), spans are aggregated per source line (one row per line); pass a single whole-file range for a file-level total. */
    symbols?: _SymbolStatsSymbolApi[]
}

export interface _SymbolStatsRequestApi {
    /** The symbol-stats per-symbol aggregation query to execute. */
    query: _SymbolStatsQueryBodyApi
}

export interface _SymbolStatsPeriodApi {
    /** Number of spans attributed to this symbol in the period. */
    count: number
    /** Spans whose OTel status is Error (status_code = 2). */
    error_count: number
    /** Total wall-clock span duration in the period, in nanoseconds (additive across spans). */
    sum_duration_nano: number
    /** Median wall-clock span duration, in nanoseconds. */
    p50_duration_nano: number
    /** 95th-percentile wall-clock span duration, in nanoseconds. */
    p95_duration_nano: number
    /** 99th-percentile wall-clock span duration, in nanoseconds. */
    p99_duration_nano: number
    /** Spans in the period carrying an active/busy time attribute. 0 means busy_* are not meaningful. */
    busy_count: number
    /** Median active (busy) time, in nanoseconds. Excludes awaiting children. */
    p50_busy_nano: number
    /** 95th-percentile active (busy) time, in nanoseconds. */
    p95_busy_nano: number
    /** 99th-percentile active (busy) time, in nanoseconds. */
    p99_busy_nano: number
}

export interface _SymbolStatsRowApi {
    /** Number of spans attributed to this symbol in the period. */
    count: number
    /** Spans whose OTel status is Error (status_code = 2). */
    error_count: number
    /** Total wall-clock span duration in the period, in nanoseconds (additive across spans). */
    sum_duration_nano: number
    /** Median wall-clock span duration, in nanoseconds. */
    p50_duration_nano: number
    /** 95th-percentile wall-clock span duration, in nanoseconds. */
    p95_duration_nano: number
    /** 99th-percentile wall-clock span duration, in nanoseconds. */
    p99_duration_nano: number
    /** Spans in the period carrying an active/busy time attribute. 0 means busy_* are not meaningful. */
    busy_count: number
    /** Median active (busy) time, in nanoseconds. Excludes awaiting children. */
    p50_busy_nano: number
    /** 95th-percentile active (busy) time, in nanoseconds. */
    p95_busy_nano: number
    /** 99th-percentile active (busy) time, in nanoseconds. */
    p99_busy_nano: number
    /** Bucket anchor: the source line (line mode) or the symbol's startLine (symbol mode). */
    line: number
    /**
     * Echoed name from the requested symbol (symbol mode only).
     * @nullable
     */
    name?: string | null
    /**
     * endLine of the matched symbol's range (symbol mode only).
     * @nullable
     */
    end_line?: number | null
    /** The same metrics over the immediately-preceding equal-length period. */
    previous: _SymbolStatsPeriodApi
    /**
     * Percentage change in count vs the previous period (180 = +180%). Null when there is no baseline (previous count 0). Use `previous.count` — not a null here — to detect a new symbol.
     * @nullable
     */
    count_pct_change: number | null
    /**
     * Percentage change in p95 duration vs the previous period (180 = +180%). Null when the previous p95 is 0 (no comparable baseline), which can occur even when previous.count > 0 — do not read null as 'new symbol'.
     * @nullable
     */
    p95_duration_pct_change: number | null
}

/**
 * * `line` - line
 * * `symbol` - symbol
 */
export type GranularityEnumApi = (typeof GranularityEnumApi)[keyof typeof GranularityEnumApi]

export const GranularityEnumApi = {
    Line: 'line',
    Symbol: 'symbol',
} as const

export interface _SymbolStatsResponseApi {
    /** One row per bucket, ordered by line ascending. */
    results: _SymbolStatsRowApi[]
    /** Bucketing applied: 'line' when no symbols were supplied, 'symbol' otherwise.
     *
     * * `line` - line
     * * `symbol` - symbol */
    granularity: GranularityEnumApi
}

export interface _TracingTraceRequestApi {
    /** Date range for the query. Omit it to search all retained spans for this trace. */
    dateRange?: _TracingDateRangeApi
    /** Omit the per-span attributes, resource attributes and events from results to keep payloads compact. Defaults to false. */
    excludeAttributes?: boolean
    /**
     * Pagination offset into the trace's spans (ordered by start time ascending). Each page returns up to 2000 spans; pass the response's `nextOffset` to load the next page. Defaults to 0.
     * @minimum 0
     */
    offset?: number
    /** Return a compact digest of the trace in `summary` instead of every span (`results` comes back empty): duration, root span, span/service/error counts, the top spans by self time, the critical path from the root, span names that repeat (N+1 queries), and error spans with their message. Covers the first 2000 spans; `summary.truncated` is true when the trace has more. Ignores `offset` and `excludeAttributes`. */
    summary?: boolean
    /**
     * With `summary`, how many entries each summary list keeps (1-50). Defaults to 10.
     * @minimum 1
     * @maximum 50
     */
    summaryLimit?: number
}

/**
 * Span attributes. Keys are whatever the instrumentation set.
 */
export type _TraceSpanApiAttributes = { [key: string]: string }

/**
 * Resource attributes of the emitting service. Keys are whatever the instrumentation set.
 */
export type _TraceSpanApiResourceAttributes = { [key: string]: string }

/**
 * A span in a single trace. The trace action adds self time, which the list does not return.
 */
export interface _TraceSpanApi {
    /** Span's own UUID. */
    uuid: string
    /** Trace this span belongs to. */
    trace_id: string
    /** Span's ID within the trace. */
    span_id: string
    /** Parent span's ID. Empty for a root span. */
    parent_span_id: string
    /** Span name, which is the operation it represents. */
    name: string
    /** OpenTelemetry span kind. */
    kind: number
    /** Service that emitted the span. */
    service_name: string
    /** OpenTelemetry status code: 0 unset, 1 ok, 2 error. */
    status_code: number
    /** When the span started. */
    timestamp: string
    /** When the span ended. */
    end_time: string
    /** Span duration in nanoseconds. */
    duration_nano: number
    /** Whether the span has no parent in the trace. */
    is_root_span: boolean
    /** 1 when this span matched the request's filters, 0 when it is included as context. The query selects it as an expression, so it arrives as a number rather than a boolean. */
    matched_filter: number
    /** Start of the whole trace, for ordering traces by recency. */
    trace_start: string
    /** Duration of the whole trace in nanoseconds. Falls back to this span's duration. */
    trace_duration: number
    /** Span attributes. Keys are whatever the instrumentation set. */
    attributes: _TraceSpanApiAttributes
    /** Resource attributes of the emitting service. Keys are whatever the instrumentation set. */
    resource_attributes: _TraceSpanApiResourceAttributes
    /** OpenTelemetry span events, earliest first. The trace action returns them, and list queries only with `includeEvents`. Omitted when `excludeAttributes` is true. */
    events?: _SpanEventApi[]
    /** Span duration minus the time spent in its children, in nanoseconds. */
    self_time_nano: number
}

export interface _TraceSummarySpanApi {
    /** Span's ID within the trace. */
    span_id?: string
    /** Span name, truncated to 120 characters. */
    name: string
    /** Service that emitted the span. Omitted when it is the root span's service. */
    service?: string
    /** Span duration in milliseconds. */
    duration_ms: number
    /** Duration not covered by child spans, in milliseconds. */
    self_ms: number
    /** Present and true when the span has error status. */
    error?: boolean
}

export interface _TraceSummaryPathEntryApi {
    /** Span's ID within the trace. */
    span_id?: string
    /** Span name, truncated to 120 characters. */
    name: string
    /** Service that emitted the span. Omitted when it is the root span's service. */
    service?: string
    /** Span duration in milliseconds. */
    duration_ms: number
    /** Duration not covered by child spans, in milliseconds. */
    self_ms: number
    /** Present and true when the span has error status. */
    error?: boolean
    /** Nesting depth below the root, which is 0. */
    depth: number
    /** Present when consecutive same-named siblings were collapsed into this entry; durations are summed. */
    count?: number
}

export interface _TraceSummaryRepeatedApi {
    /** Span name, truncated to 120 characters. */
    name: string
    /** Service that emitted the spans. Omitted when it is the root span's service. */
    service?: string
    /** How many spans in the trace have this service and name. */
    count: number
    /** Summed duration of those spans, in milliseconds. */
    total_ms: number
    /** Longest of those spans, in milliseconds. */
    max_ms: number
}

export interface _TraceSummaryErrorApi {
    /** Span's ID within the trace. */
    span_id?: string
    /** Span name, truncated to 120 characters. */
    name: string
    /** Service that emitted the span. Omitted when it is the root span's service. */
    service?: string
    /** Span duration in milliseconds. */
    duration_ms: number
    /** Duration not covered by child spans, in milliseconds. */
    self_ms: number
    /** Present and true when the span has error status. */
    error?: boolean
    /**
     * The exception message, or the error attribute the span carries. Null when the span records none.
     * @nullable
     */
    message: string | null
}

/**
 * Span count per service, largest first (top 10).
 */
export type _TraceSummaryApiServices = { [key: string]: number }

export interface _TraceSummaryApi {
    /** The trace ID. */
    trace_id?: string
    /** When the earliest span started (ISO 8601). */
    start?: string
    /** First span start to last span end, in milliseconds. */
    duration_ms?: number
    /** Spans summarized. */
    span_count: number
    /** Distinct services in the trace. */
    service_count?: number
    /** Spans with error status. */
    error_count?: number
    /** True when the trace has more spans than were summarized, so counts are lower bounds. */
    truncated: boolean
    /** The trace's root span. */
    root?: _TraceSummarySpanApi
    /** Span count per service, largest first (top 10). */
    services?: _TraceSummaryApiServices
    /** Spans with the most self time, largest first. Self time on a parent is uninstrumented work. */
    top_self_time?: _TraceSummarySpanApi[]
    /** The spans the trace's end time waits on, in start order, walking back from the root's end. Spans that ran in parallel and finished earlier are left out. */
    critical_path?: _TraceSummaryPathEntryApi[]
    /** Spans on the critical path left out because each took under 1% of the root's duration. */
    critical_path_omitted?: number
    /** True when the critical path was cut at summaryLimit entries (at most 20). */
    critical_path_truncated?: boolean
    /** Service and name pairs that occur more than once, by total duration. Many fast repeats point at an N+1 pattern. */
    repeated_spans?: _TraceSummaryRepeatedApi[]
    /** Error spans, earliest first. */
    errors?: _TraceSummaryErrorApi[]
}

export interface _TracingTraceResponseApi {
    /** Spans in the trace, earliest first. Empty when `summary` is requested. */
    results: _TraceSpanApi[]
    /** The trace digest, present when `summary` is true. */
    summary?: _TraceSummaryApi
    /** Whether a further page of spans exists. */
    hasMore: boolean
    /**
     * Offset for the next page, or null on the last page.
     * @nullable
     */
    nextOffset: number | null
}

export interface _TracingTraceAiEventApi {
    /** Event UUID. */
    uuid: string
    /** The LLM analytics event kind: `$ai_generation`, `$ai_span` or `$ai_embedding`. */
    event: string
    /** When the call started. Add `latency_seconds` for when it finished. Normalized across OpenTelemetry-sourced events, which are stamped at the start, and SDK-sourced events, which are stamped at the finish. */
    started_at: string
    /** The `$ai_trace_id` of the event, which opens it in LLM analytics. */
    ai_trace_id: string
    /**
     * The `$ai_span_id` of the event.
     * @nullable
     */
    ai_span_id: string | null
    /**
     * The `$ai_parent_id` of the event. For OpenTelemetry-sourced events this is the parent span's id.
     * @nullable
     */
    ai_parent_id: string | null
    /**
     * The `$ai_span_name`, set on `$ai_span` events.
     * @nullable
     */
    span_name: string | null
    /**
     * How long the call took, in seconds.
     * @nullable
     */
    latency_seconds: number | null
    /**
     * The model the call used.
     * @nullable
     */
    model: string | null
    /**
     * The provider the call went to.
     * @nullable
     */
    provider: string | null
    /**
     * Prompt tokens.
     * @nullable
     */
    input_tokens: number | null
    /**
     * Completion tokens.
     * @nullable
     */
    output_tokens: number | null
    /**
     * Total cost of the call, in USD.
     * @nullable
     */
    total_cost_usd: number | null
    /** Whether the call failed. */
    is_error: boolean
}

export interface _TracingTraceAiEventsResponseApi {
    /** AI events in the trace, earliest start first, up to `limit` of them. */
    results: _TracingTraceAiEventApi[]
    /** The most AI events the lookup returns for one trace. */
    limit: number
    /** Whether the trace has more AI events than `results` holds. The full list is in AI observability under the events' `ai_trace_id`. */
    has_more: boolean
}

export interface _TracingTreeQueryBodyApi {
    /** Span name to scope the matched trace set. Required because the (trace_id, parent_span_id) self-join is unsafe without bounding the matched traces. */
    spanName: string
    /** Service name that scopes the returned tree. Applied to the spans CTE so the call-tree only contains spans from this service, even when matched traces span multiple services. */
    serviceName: string
    /** Date range for the primary window. Defaults to last hour. */
    dateRange?: _TracingDateRangeApi
    /** Optional comparison-window configuration. When omitted, only the primary window is returned. */
    compareFilter?: _CompareFilterApi
    /** Filter by service names. */
    serviceNames?: string[]
    /**
     * Only include spans whose session id equals this value, read from any of the project's session id attribute keys on span or resource attributes. An empty value matches no spans, and null means no session scope.
     * @maxLength 200
     * @nullable
     */
    sessionId?: string | null
    /** Additional property filters applied to spans in both windows. */
    filterGroup?: _SpanPropertyFilterApi[]
}

export interface _TracingTreeRequestApi {
    /** The span call-tree aggregation query to execute. */
    query: _TracingTreeQueryBodyApi
}

/**
 * One node of the aggregated call tree. Mirrors `SpanTreeNode` in posthog.schema.
 */
export interface _SpanTreeNodeApi {
    /** Span name for this node. */
    name: string
    /** Service that emitted the spans. */
    service_name: string
    /** Parent node's span name. The literal `<ROOT>` for a root node, which is how a client finds the roots. */
    parent_name: string
    /** Parent node's service. Empty string at the root. */
    parent_service: string
    /** Spans aggregated into this node. */
    count: number
    /** How many of them reported an error status. */
    error_count: number
    /** Sum of durations in nanoseconds. */
    total_duration_nano: number
    /** Mean duration in nanoseconds. */
    avg_duration_nano: number
    /** Median duration in nanoseconds. */
    p50_duration_nano: number
    /** 95th percentile duration in nanoseconds. */
    p95_duration_nano: number
    /** 99th percentile duration in nanoseconds. */
    p99_duration_nano: number
    /** 99.9th percentile duration in nanoseconds. */
    p999_duration_nano: number
    /** Mean nanoseconds from the parent's start to this node's start. Zero at the root. */
    avg_start_offset_nano: number
    /**
     * Mean calls per parent invocation. Null at the root.
     * @nullable
     */
    calls_per_parent_invocation: number | null
}

export interface _TracingTreeResponseApi {
    /** Call tree nodes for the requested window. */
    results: _SpanTreeNodeApi[]
    /**
     * Nodes for the comparison window when compareFilter.compare is true. Null when no comparison was requested, and an empty list when one was requested and matched no spans.
     * @nullable
     */
    compare: _SpanTreeNodeApi[] | null
}

/**
 * * `human` - Human
 * * `service_account` - Service account
 */
export type UserTypeEnumApi = (typeof UserTypeEnumApi)[keyof typeof UserTypeEnumApi]

export const UserTypeEnumApi = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

/**
 * * `engineering` - Engineering
 * * `data` - Data
 * * `product` - Product Management
 * * `founder` - Founder
 * * `leadership` - Leadership
 * * `marketing` - Marketing
 * * `sales` - Sales / Success
 * * `student` - Student
 * * `other` - Other
 */
export type RoleAtOrganizationEnumApi = (typeof RoleAtOrganizationEnumApi)[keyof typeof RoleAtOrganizationEnumApi]

export const RoleAtOrganizationEnumApi = {
    Engineering: 'engineering',
    Data: 'data',
    Product: 'product',
    Founder: 'founder',
    Leadership: 'leadership',
    Marketing: 'marketing',
    Sales: 'sales',
    Student: 'student',
    Other: 'other',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

/**
 * @nullable
 */
export type UserBasicApiHedgehogConfig = { [key: string]: unknown } | null

export interface UserBasicApi {
    readonly id: number
    readonly uuid: string
    /**
     * @maxLength 200
     * @nullable
     */
    distinct_id?: string | null
    /** Whether this user is a human or a service account.
     *
     * * `human` - Human
     * * `service_account` - Service account */
    readonly type: UserTypeEnumApi
    /** @maxLength 150 */
    first_name?: string
    /** @maxLength 150 */
    last_name?: string
    /** @maxLength 254 */
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    readonly hedgehog_config: UserBasicApiHedgehogConfig
    role_at_organization?: RoleAtOrganizationEnumApi | BlankEnumApi | null
}

/**
 * Saved tracing filters — a subset of the frontend TracingFilters shape. May contain dateRange, serviceNames, filterGroup, orderBy, orderDirection, and viewMode.
 */
export type TracingViewApiFilters = { [key: string]: unknown }

export interface TracingViewApi {
    readonly id: string
    readonly short_id: string
    /**
     * Human-readable name shown in the saved views list.
     * @maxLength 400
     */
    name: string
    /** Saved tracing filters — a subset of the frontend TracingFilters shape. May contain dateRange, serviceNames, filterGroup, orderBy, orderDirection, and viewMode. */
    filters?: TracingViewApiFilters
    /** Whether the view is pinned for quick access. */
    pinned?: boolean
    readonly created_at: string
    /** User who created the view. */
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedTracingViewListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TracingViewApi[]
}

/**
 * Saved tracing filters — a subset of the frontend TracingFilters shape. May contain dateRange, serviceNames, filterGroup, orderBy, orderDirection, and viewMode.
 */
export type PatchedTracingViewApiFilters = { [key: string]: unknown }

export interface PatchedTracingViewApi {
    readonly id?: string
    readonly short_id?: string
    /**
     * Human-readable name shown in the saved views list.
     * @maxLength 400
     */
    name?: string
    /** Saved tracing filters — a subset of the frontend TracingFilters shape. May contain dateRange, serviceNames, filterGroup, orderBy, orderDirection, and viewMode. */
    filters?: PatchedTracingViewApiFilters
    /** Whether the view is pinned for quick access. */
    pinned?: boolean
    readonly created_at?: string
    /** User who created the view. */
    readonly created_by?: UserBasicApi | null
    /** @nullable */
    readonly updated_at?: string | null
}

export type TracingRetentionRulesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TracingRetentionRulesReorderCreateParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TracingSpansAttributesRetrieveParams = {
    /**
     * Type of attributes: "span_attribute" for span-level attributes, "span_resource_attribute" for resource-level attributes.
     *
     * * `span_attribute` - span_attribute
     * * `span_resource_attribute` - span_resource_attribute
     * @minLength 1
     */
    attribute_type?: TracingSpansAttributesRetrieveAttributeType
    /**
     * JSON-encoded date range object, e.g. {"date_from": "-1h"}. Malformed JSON returns 400. Or pass date_from and date_to.
     * @minLength 1
     */
    dateRange?: string
    /**
     * Range start: -1h, -7d or ISO 8601. Defaults to -1h.
     * @minLength 1
     */
    date_from?: string
    /**
     * Range end, same format. Omit for "now".
     * @minLength 1
     */
    date_to?: string
    /**
     * Max results (default: 100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Pagination offset (default: 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Search filter for attribute names.
     */
    search?: string
    /**
     * When true, the search query also matches attribute values (not just keys), so a value such as a trace_id finds the key holding it.
     */
    search_values?: boolean
}

export type TracingSpansAttributesRetrieveAttributeType =
    (typeof TracingSpansAttributesRetrieveAttributeType)[keyof typeof TracingSpansAttributesRetrieveAttributeType]

export const TracingSpansAttributesRetrieveAttributeType = {
    SpanAttribute: 'span_attribute',
    SpanResourceAttribute: 'span_resource_attribute',
} as const

export type TracingSpansServiceNamesRetrieveParams = {
    /**
     * JSON-encoded date range object, e.g. {"date_from": "-1h"}. Malformed JSON returns 400. Or pass date_from and date_to.
     * @minLength 1
     */
    dateRange?: string
    /**
     * Range start: -1h, -7d or ISO 8601. Defaults to -1h.
     * @minLength 1
     */
    date_from?: string
    /**
     * Range end, same format. Omit for "now".
     * @minLength 1
     */
    date_to?: string
    /**
     * Search filter for service names.
     * @minLength 1
     */
    search?: string
}

export type TracingSpansStoredTraceRetrieveParams = {
    /**
     * A trace id from another product, such as an `$ai_trace_id`. Any string is accepted.
     * @minLength 1
     * @maxLength 255
     */
    trace_id: string
}

export type TracingSpansValuesRetrieveParams = {
    /**
     * Type of attribute: "span" for built-in span fields (e.g. name), "span_attribute" for span-level attributes, "span_resource_attribute" for resource-level attributes.
     *
     * * `span` - span
     * * `span_attribute` - span_attribute
     * * `span_resource_attribute` - span_resource_attribute
     * @minLength 1
     */
    attribute_type?: TracingSpansValuesRetrieveAttributeType
    /**
     * JSON-encoded date range object, e.g. {"date_from": "-1h"}. Malformed JSON returns 400. Or pass date_from and date_to.
     * @minLength 1
     */
    dateRange?: string
    /**
     * Range start: -1h, -7d or ISO 8601. Defaults to -1h.
     * @minLength 1
     */
    date_from?: string
    /**
     * Range end, same format. Omit for "now".
     * @minLength 1
     */
    date_to?: string
    /**
     * The attribute key to get values for.
     * @minLength 1
     */
    key: string
    /**
     * Max results (default: 100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Pagination offset (default: 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Search filter for attribute values.
     */
    value?: string
}

export type TracingSpansValuesRetrieveAttributeType =
    (typeof TracingSpansValuesRetrieveAttributeType)[keyof typeof TracingSpansValuesRetrieveAttributeType]

export const TracingSpansValuesRetrieveAttributeType = {
    Span: 'span',
    SpanAttribute: 'span_attribute',
    SpanResourceAttribute: 'span_resource_attribute',
} as const

export type TracingViewsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}
