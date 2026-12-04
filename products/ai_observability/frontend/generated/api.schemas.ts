/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface _SummaryApi {
    /** Inclusive UTC start of the spend window resolved from the request. */
    date_from: string
    /** Exclusive UTC end of the spend window resolved from the request. */
    date_to: string
    /** The `ai_product` filter applied to tool / model / trace breakdowns — echoes the request `product`. */
    product: string
    /** Total LLM cost in USD across every `ai_product` for the user — independent of the `product` filter. */
    total_cost_usd: number
    /** Raw LLM cost in USD for products eligible for AI or Desktop credit billing, independent of the product filter and breakdown limit. Excludes credit markup and does not represent an invoiced amount. */
    billable_cost_usd: number
    /** Total $ai_generation + $ai_embedding events captured across every product. */
    event_count: number
    /** Total cost in USD for the product filter. Matches the cost summed across `by_tool` / `by_model` for the scoped slice. */
    scoped_cost_usd: number
    /** Total $ai_generation + $ai_embedding events for the scoped slice. */
    scoped_event_count: number
}

export interface _ProductBreakdownRowApi {
    /**
     * Value of the `ai_product` property on the event (e.g. `posthog_code`, `background_agents`). Null when unset.
     * @nullable
     */
    product: string | null
    /** Number of $ai_generation + $ai_embedding events for this product. */
    event_count: number
    /** Total cost in USD for this product over the lookback window. */
    cost_usd: number
    /** Whether this product is eligible for PostHog AI or Desktop credit billing, independent of event-level billing rules. */
    billable: boolean
}

export interface _ProductBreakdownApi {
    /** Rows of spend by product, ordered by cost descending. */
    items: _ProductBreakdownRowApi[]
    /** True when more rows exist beyond the requested `limit`. Re-request with a larger `limit` to retrieve them. */
    truncated: boolean
}

export interface _ToolBreakdownRowApi {
    /**
     * Individual tool name from `$ai_tools_called` (split on `,` since multi-tool generations store a comma-separated list). Null = pure text response with no tool call.
     * @nullable
     */
    tool: string | null
    /** Number of $ai_generation events whose tool list includes this tool. */
    generation_count: number
    /** Sum of `$ai_total_cost_usd` for generations whose tool list includes this tool. Multi-tool generations contribute their full cost to every tool they invoked, so this sum can exceed `summary.scoped_cost_usd`. Prefer `share_of_scoped` for headline percentages — it's computed per row and doesn't require the totals to reconcile. */
    cost_usd: number
    /** This tool's share of `summary.scoped_cost_usd`, expressed as a float in `[0, 1]`. Independent per row, so co-occurring tools can each show a substantial share — the headline number to present (e.g. `'Bash drove 47% of your spend'`). */
    share_of_scoped: number
    /** Average `$ai_input_tokens` across these generations — high values signal context bloat per call. */
    avg_input_tokens: number
}

export interface _ToolBreakdownApi {
    /** Rows of spend by tool, ordered by cost descending. */
    items: _ToolBreakdownRowApi[]
    /** True when more rows exist beyond the requested `limit`. Re-request with a larger `limit` to retrieve them. */
    truncated: boolean
}

export interface _ModelBreakdownRowApi {
    /**
     * Value of the `$ai_model` property.
     * @nullable
     */
    model: string | null
    /** Number of $ai_generation + $ai_embedding events. */
    generation_count: number
    /** Total cost in USD for this model. */
    cost_usd: number
    /** Sum of `$ai_input_tokens` for this model. */
    input_tokens: number
    /** Sum of `$ai_output_tokens` for this model. */
    output_tokens: number
}

export interface _ModelBreakdownApi {
    /** Rows of spend by model, ordered by cost descending. */
    items: _ModelBreakdownRowApi[]
    /** True when more rows exist beyond the requested `limit`. Re-request with a larger `limit` to retrieve them. */
    truncated: boolean
}

export interface _DayBreakdownRowApi {
    /** UTC calendar day the events fall on (`toDate(timestamp)`). */
    day: string
    /** Number of $ai_generation + $ai_embedding events on this day for the scoped product. */
    event_count: number
    /** Total cost in USD on this day for the scoped product. */
    cost_usd: number
    /** Sum of `$ai_input_tokens` on this day for the scoped product. */
    input_tokens: number
    /** Sum of `$ai_output_tokens` on this day for the scoped product. */
    output_tokens: number
}

export interface _DayBreakdownApi {
    /** One row per UTC day that has events, ordered by day ascending. Days with no events are omitted — zero-fill client-side when rendering a continuous series. */
    items: _DayBreakdownRowApi[]
    /** Effectively always false: `by_day` ignores `limit` because truncating a time series by cost would be meaningless, and the 90-day window cap already bounds the series length. */
    truncated: boolean
}

export interface _DayModelBreakdownRowApi {
    /** UTC calendar day the events fall on (`toDate(timestamp)`). */
    day: string
    /**
     * Model name for one of the highest-cost models in the selected window. Null is the aggregate of all remaining models, including events without a model.
     * @nullable
     */
    model: string | null
    /** Total cost in USD for this model on this day. */
    cost_usd: number
    /** Sum of `$ai_input_tokens` for this model on this day. */
    input_tokens: number
    /** Sum of `$ai_output_tokens` for this model on this day. */
    output_tokens: number
    /** Number of $ai_generation + $ai_embedding events for this model on this day. */
    generation_count: number
}

export interface _BucketBreakdownRowApi {
    /** UTC start of the time bucket the events fall in (`toStartOfInterval(timestamp, ...)`). */
    bucket_start: string
    /** Number of $ai_generation + $ai_embedding events in this bucket for the scoped product. */
    event_count: number
    /** Total cost in USD in this bucket (sum of `$ai_total_cost_usd`). Authoritative: the component columns below can sum to less than this when the cost breakdown was unavailable for some events; render any remainder as uncategorized rather than assuming the components reconcile. */
    cost_usd: number
    /** Cost of uncached (full-price) input tokens in USD, derived per event as `$ai_input_cost_usd` minus the cache read/write costs (the stored input cost includes them), clamped at zero. The four component columns are disjoint: they sum to `cost_usd` when the full breakdown is present, so they can be stacked without double counting cache costs. */
    input_cost_usd: number
    /** Cost of output tokens in USD (sum of `$ai_output_cost_usd`). */
    output_cost_usd: number
    /** Cost of prompt-cache reads in USD (sum of `$ai_cache_read_cost_usd`). */
    cache_read_cost_usd: number
    /** Cost of prompt-cache writes in USD (sum of `$ai_cache_creation_cost_usd`). A spike here with near-zero cache reads is the signature of a cold session being revived: the full conversation context is re-written to the cache at the cache-write rate instead of being read back cheaply. */
    cache_creation_cost_usd: number
    /** Sum of `$ai_input_tokens` in this bucket. Whether cached tokens are included follows the provider's reporting (`$ai_cache_reporting_exclusive`): Anthropic-style events exclude them, OpenAI-style events include them, so don't stack this with the cache token sums. */
    input_tokens: number
    /** Sum of `$ai_output_tokens` in this bucket. */
    output_tokens: number
    /** Sum of `$ai_cache_read_input_tokens` (prompt tokens served from cache) in this bucket. */
    cache_read_input_tokens: number
    /** Sum of `$ai_cache_creation_input_tokens` (prompt tokens written to cache) in this bucket. */
    cache_creation_input_tokens: number
}

export interface _BucketBreakdownApi {
    /** One row per UTC time bucket that has events, ordered by bucket start ascending. Buckets with no events are omitted; zero-fill client-side when rendering a continuous series. */
    items: _BucketBreakdownRowApi[]
    /** Bucket size in minutes the series was computed at; echoes the request `bucket_minutes`. */
    bucket_minutes: number
    /** Effectively always false: `by_bucket` ignores `limit` because truncating a time series by cost would be meaningless, and the 600-bucket window cap already bounds the series length. */
    truncated: boolean
}

export interface _TopTraceRowApi {
    /**
     * `$ai_trace_id` of the session — opaque string scoped to the originating product. Format is not stable: most are UUIDs but some SDK wrappers emit JSON-shaped strings like `{"device_id":"...","session_id":"..."}`. Callers should treat this as an opaque identifier (URL-encode before linking to a trace view).
     * @nullable
     */
    trace_id: string | null
    /** Number of $ai_generation events in this trace. */
    generation_count: number
    /** Total cost in USD for this trace. */
    cost_usd: number
    /**
     * Timestamp of the earliest event in this trace.
     * @nullable
     */
    started_at: string | null
}

export interface _TopTracesApi {
    /** Rows of top traces by cost, ordered by cost descending. */
    items: _TopTraceRowApi[]
    /** True when more rows exist beyond the requested `limit`. Re-request with a larger `limit` to retrieve them. */
    truncated: boolean
}

/**
 * Structured personal LLM spend analysis for the requesting user.
 */
export interface PersonalSpendAnalysisResponseApi {
    /** High-level totals for the lookback window. */
    summary: _SummaryApi
    /** Spend grouped by the `ai_product` property — always across all products, never filtered. */
    by_product: _ProductBreakdownApi
    /** Spend grouped by tool. Scoped to `product` when set. */
    by_tool: _ToolBreakdownApi
    /** Spend grouped by `$ai_model`. Scoped to `product` when set. */
    by_model: _ModelBreakdownApi
    /** Spend grouped by UTC day, ordered ascending. Scoped to `product`. Not subject to `limit`. */
    by_day: _DayBreakdownApi
    /** Daily model spend for the scoped product, ordered by day and cost. Includes the six highest-cost models in the selected window plus a null-model row for the remaining models. */
    by_day_model: _DayModelBreakdownRowApi[]
    /** Spend grouped by UTC time bucket with per-bucket cost/token components, ordered ascending. Scoped to `product`. Only present when the request set `bucket_minutes`. */
    by_bucket?: _BucketBreakdownApi
    /** Deprecated — always returns `{items: [], truncated: false}`. Trace IDs are opaque strings that aren't actionable in the UI. Kept in the response shape so existing consumers don't crash; remove your rendering of this field and we'll drop it from the response entirely in a follow-up. */
    top_traces: _TopTracesApi
}

/**
 * DRF's default error envelope — `{ "detail": str }` — typed for the OpenAPI schema.
 */
export interface _ErrorResponseApi {
    /** Human-readable error description from DRF. */
    detail: string
}

export type LatestClusterRunStatusApi = (typeof LatestClusterRunStatusApi)[keyof typeof LatestClusterRunStatusApi]

export const LatestClusterRunStatusApi = {
    NotSetUp: 'not_set_up',
    NoRun: 'no_run',
    Ok: 'ok',
} as const

export interface TopClusterApi {
    /** The cluster's id within its run. */
    id: number
    /** The cluster's title, written when the run labelled its clusters. */
    title: string
    /** How many items the run placed in the cluster. */
    size: number
    /** The cluster's size over the items the run analysed, from 0 to 1. Outliers count among the items analysed, so the shares of a run's clusters can add up to less than 1. Zero when the run analysed no items. */
    share: number
}

export interface ClusterRunSummaryApi {
    /** The run's id, as the clusters page reads it. */
    id: string
    /** The name of the clustering job the run belongs to. */
    jobName: string
    /** When the run finished and recorded its clusters. */
    ranAt: string
    /** The start of the time window the run analysed. */
    windowStart: string
    /** The end of the time window the run analysed. */
    windowEnd: string
    /** The length of the time window the run analysed, in whole days, at least 1. */
    windowDays: number
    /** How many items the run analysed, outliers included. */
    itemsAnalysed: number
    /** The run's 4 largest clusters, largest first, without outliers. Fewer when the run found fewer. */
    clusters: TopClusterApi[]
}

export interface LatestClusterRunApi {
    /** `not_set_up` when no scheduled run can come: clustering is off, the organization has not approved AI data processing, or the project has no enabled traces job. `no_run` when scheduled runs can come and none has landed in the last 90 days. `ok` when a run is shown. */
    status: LatestClusterRunStatusApi
    /** The newest scheduled run of one enabled traces job: the default traces job when it has a run, else the oldest enabled traces job that has one. Null unless the status is `ok`. */
    run: ClusterRunSummaryApi | null
}

export type ClusteringAnalysisLevelEnumApi =
    (typeof ClusteringAnalysisLevelEnumApi)[keyof typeof ClusteringAnalysisLevelEnumApi]

export const ClusteringAnalysisLevelEnumApi = {
    Trace: 'trace',
    Generation: 'generation',
} as const

export type ClusterTrendGroupApiStatus =
    | (typeof ClusterTrendGroupApiStatus)[keyof typeof ClusterTrendGroupApiStatus]
    | null

export const ClusterTrendGroupApiStatus = {
    New: 'New',
    Returning: 'Returning',
    Continuing: 'Continuing',
    Disappeared: 'Disappeared',
} as const

export interface ClusterTrendGroupApi {
    id: string
    title: string
    description: string
    firstSeen: string
    count: number
    /** Representative item IDs from this day. */
    examples: string[]
    /** Percentage of the day's full sample in this group, including unassigned items in the denominator. */
    share: number
    /** Share on the previous clustered day for this job and scope. */
    previousShare: number | null
    /** Difference from the previous share in percentage points. */
    change: number | null
    status: ClusterTrendGroupApiStatus
}

export interface ClusterTrendDayApi {
    jobId: string
    jobName: string
    analysisLevel: ClusteringAnalysisLevelEnumApi
    runId: string
    day: string
    sampled: number
    unassigned: number
    clustered: boolean
    previousDay: string | null
    groups: ClusterTrendGroupApi[]
}

export interface ClusterTrendHistoryApi {
    days: ClusterTrendDayApi[]
}

export type TraceMetricChangeToneApi = (typeof TraceMetricChangeToneApi)[keyof typeof TraceMetricChangeToneApi]

export const TraceMetricChangeToneApi = {
    Good: 'good',
    Bad: 'bad',
    Neutral: 'neutral',
} as const

export type ErrorTrendApi = (typeof ErrorTrendApi)[keyof typeof ErrorTrendApi]

export const ErrorTrendApi = {
    Increasing: 'increasing',
    Decreasing: 'decreasing',
    Steady: 'steady',
} as const

export interface ErrorListItemApi {
    /** The error's id, to read it on its own or ask when it was first seen. */
    key: string
    /** The normalized error message every occurrence in the group shares. */
    message: string
    /** How many events raised the error in the date range. */
    occurrences: number
    /** How far occurrences moved from the period of the same length before the date range, such as `+40%` or `was 0`. Null when the range has no previous period. */
    changeLabel: string | null
    /** `bad` when the error is increasing, `good` when it is decreasing, `neutral` otherwise. */
    changeTone: TraceMetricChangeToneApi
    /** `increasing` or `decreasing` when occurrences moved past the trend thresholds against the previous period, `steady` otherwise. */
    trend: ErrorTrendApi
    /** How many traces raised the error in the date range. */
    traces: number
    /** How many identified people have an event in the traces that count for the error, as the person scope of the traces list finds them. */
    users: number
    /** Up to three models that raised the error most often. */
    models: string[]
    /** The latest occurrence in the date range. */
    lastSeen: string
    /** The occurrences in each bucket of `bucketStarts`. */
    series: number[]
}

export interface ErrorListCountsApi {
    /** How many errors the selection holds, ignoring the view. */
    total: number
    /** How many of them are increasing. */
    increasing: number
    /** How many of them are decreasing. */
    decreasing: number
    /** The most occurrences of any one error in the selection, ignoring the view, so every page can scale its rows against the same largest error. 0 when the selection holds none. */
    maxOccurrences: number
}

export type ErrorOrderApi = (typeof ErrorOrderApi)[keyof typeof ErrorOrderApi]

export const ErrorOrderApi = {
    Occurrences: 'occurrences',
    Change: 'change',
    Traces: 'traces',
    Users: 'users',
    LastSeen: 'last_seen',
} as const

export interface ErrorListApi {
    /** How many errors the view holds. */
    count: number
    /** The URL of the next page, or null on the last one. */
    next: string | null
    /** The URL of the previous page, or null on the first one. */
    previous: string | null
    /** A page of errors. */
    results: ErrorListItemApi[]
    /** How many errors the selection holds, and how many of them are increasing or decreasing. */
    counts: ErrorListCountsApi
    /** The start of each hour or day of the date range in the project's time zone, oldest first. */
    bucketStarts: string[]
    /** Whether the last bucket ends after the date range or after now, so its counts cover only part of it. */
    lastBucketPartial: boolean
    /** Whether the project captured no error from 30 days before the date range to its end. Sent on the first page only, and false on the others. */
    nothingCaptured: boolean
    /** The order the errors are sorted by: the one the request asked for, or occurrences when it asked for none. */
    order: ErrorOrderApi
}

export interface TraceMetricsRangeTooLongApi {
    /** What went wrong, for a person. */
    detail: string
    /** A stable code to branch on. */
    code: 'range_too_long'
}

export interface ErrorGroupDetailApi {
    /** The error as the errors list shows it. */
    item: ErrorListItemApi
    /** The start of each hour or day of the date range in the project's time zone, oldest first. */
    bucketStarts: string[]
    /** Whether the last bucket ends after the date range or after now, so its counts cover only part of it. */
    lastBucketPartial: boolean
    /** The occurrences in each bucket of the period of the same length before the date range, one per bucket of `bucketStarts` in the same position. When the period's bounds give it a bucket more, its last bucket is left out. Empty when the range has no previous period. */
    previousSeries: number[]
}

export interface ErrorFirstSeenRequestApi {
    /**
     * Up to 100 error keys, as the errors list hands them out.
     * @minItems 1
     * @maxItems 100
     * @items.maxLength 65536
     */
    keys: string[]
}

export interface ErrorFirstSeenApi {
    /** The error's id, as requested. */
    key: string
    /** The time of the error's earliest occurrence from the checked date to the end of the range, whatever day it falls on. Null when it has none there. */
    firstSeen: string | null
    /** Whether the error is new to the range: it occurred in the range and not in the 30 days before it. */
    isNew: boolean
}

export interface ErrorFirstSeenListApi {
    /** One item per requested key, once each, in the order first requested. */
    items: ErrorFirstSeenApi[]
    /** The lookback bound: the date 30 days before the range starts. Nothing before it was read, so an error first seen on it may have occurred earlier. */
    checkedFrom: string
}

export interface ErrorNewCountApi {
    /** How many errors of the selection are new to the range: they occurred in the range and not in the 30 days before it. */
    count: number
}

/**
 * * `sessions` - sessions
 * * `tool_calls` - tool_calls
 * * `user_identity` - user_identity
 * * `trace_structure` - trace_structure
 */
export type AIObservabilityInstrumentationCheckEnumApi =
    (typeof AIObservabilityInstrumentationCheckEnumApi)[keyof typeof AIObservabilityInstrumentationCheckEnumApi]

export const AIObservabilityInstrumentationCheckEnumApi = {
    Sessions: 'sessions',
    ToolCalls: 'tool_calls',
    UserIdentity: 'user_identity',
    TraceStructure: 'trace_structure',
} as const

/**
 * * `ok` - ok
 * * `warning` - warning
 * * `pending` - pending
 * * `dismissed` - dismissed
 */
export type InstrumentationCheckStatusEnumApi =
    (typeof InstrumentationCheckStatusEnumApi)[keyof typeof InstrumentationCheckStatusEnumApi]

export const InstrumentationCheckStatusEnumApi = {
    Ok: 'ok',
    Warning: 'warning',
    Pending: 'pending',
    Dismissed: 'dismissed',
} as const

/**
 * Counts this check was graded from, over the same window. Which counts appear depends on the check.
 */
export type InstrumentationCheckApiStats = { [key: string]: number }

export interface InstrumentationCheckApi {
    /** Identifier of the check. Stable across statuses, so a surface can key its own copy off it.
     *
     * * `sessions` - sessions
     * * `tool_calls` - tool_calls
     * * `user_identity` - user_identity
     * * `trace_structure` - trace_structure */
    key: AIObservabilityInstrumentationCheckEnumApi
    /** How the check graded: 'ok' when the instrumentation is present, 'warning' when it is absent, 'pending' when the project has too little traffic to judge, and 'dismissed' when someone on the team marked the check as not applicable.
     *
     * * `ok` - ok
     * * `warning` - warning
     * * `pending` - pending
     * * `dismissed` - dismissed */
    status: InstrumentationCheckStatusEnumApi
    /** Short label for the check, the same for every status. */
    title: string
    /** Sentence explaining what the counts mean and, for a warning, what to send. A dismissed check keeps the sentence its counts earned. */
    detail: string
    /** Documentation page covering how to send the missing instrumentation. */
    docs_url: string
    /** Counts this check was graded from, over the same window. Which counts appear depends on the check. */
    stats: InstrumentationCheckApiStats
}

export interface InstrumentationChecklistApi {
    /** Length in days of the event window the checks were graded over. */
    window_days: number
    /** Every check, graded. Checks are always all returned, including the ones that pass. */
    checks: InstrumentationCheckApi[]
    /**
     * Ready-made prompt to give a coding agent, listing every check graded 'warning' with its docs link. Null when no check warns.
     * @nullable
     */
    agent_prompt: string | null
    /** How many checks need no work: those graded 'ok' plus those dismissed. */
    passing: number
    /** How many checks were graded, the number `passing` is out of. */
    total: number
}

export interface InstrumentationCheckActionApi {
    /** Key of the check to dismiss or restore.
     *
     * * `sessions` - sessions
     * * `tool_calls` - tool_calls
     * * `user_identity` - user_identity
     * * `trace_structure` - trace_structure */
    check: AIObservabilityInstrumentationCheckEnumApi
}

/**
 * * `ok` - Ok
 * * `mixed_versions` - Mixed Versions
 * * `missing_input` - Missing Input
 * * `no_successful_items` - No Successful Items
 * * `unavailable_statistic` - Unavailable Statistic
 * * `overlapping_items` - Overlapping Items
 * * `formula_error` - Formula Error
 * * `pending` - Pending
 * * `failed` - Failed
 */
export type ExperimentScoreStatusEnumApi =
    (typeof ExperimentScoreStatusEnumApi)[keyof typeof ExperimentScoreStatusEnumApi]

export const ExperimentScoreStatusEnumApi = {
    Ok: 'ok',
    MixedVersions: 'mixed_versions',
    MissingInput: 'missing_input',
    NoSuccessfulItems: 'no_successful_items',
    UnavailableStatistic: 'unavailable_statistic',
    OverlappingItems: 'overlapping_items',
    FormulaError: 'formula_error',
    Pending: 'pending',
    Failed: 'failed',
} as const

/**
 * * `categorical` - categorical
 * * `numeric` - numeric
 * * `boolean` - boolean
 */
export type ScoreDefinitionKindEnumApi = (typeof ScoreDefinitionKindEnumApi)[keyof typeof ScoreDefinitionKindEnumApi]

export const ScoreDefinitionKindEnumApi = {
    Categorical: 'categorical',
    Numeric: 'numeric',
    Boolean: 'boolean',
} as const

export interface CategoricalScoreOptionApi {
    /**
     * Stable option key. Use lowercase letters, numbers, underscores, or hyphens.
     * @maxLength 128
     */
    key: string
    /**
     * Human-readable option label.
     * @maxLength 256
     */
    label: string
}

/**
 * * `single` - single
 * * `multiple` - multiple
 */
export type SelectionModeEnumApi = (typeof SelectionModeEnumApi)[keyof typeof SelectionModeEnumApi]

export const SelectionModeEnumApi = {
    Single: 'single',
    Multiple: 'multiple',
} as const

export interface CategoricalScorePassingRuleApi {
    /**
     * Passing category keys. Every returned category must be included. An empty list makes all accepted offline results fail.
     * @items.maxLength 128
     */
    categories: string[]
}

export interface CategoricalScoreDefinitionConfigApi {
    /** Ordered categorical options available to the scorer. */
    options: CategoricalScoreOptionApi[]
    /** Whether reviewers can select one option or multiple options. Defaults to `single`.
     *
     * * `single` - single
     * * `multiple` - multiple */
    selection_mode?: SelectionModeEnumApi
    /**
     * Optional minimum number of options that can be selected when `selection_mode` is `multiple`.
     * @minimum 1
     * @nullable
     */
    min_selections?: number | null
    /**
     * Optional maximum number of options that can be selected when `selection_mode` is `multiple`.
     * @minimum 1
     * @nullable
     */
    max_selections?: number | null
    /** Optional passing categories. Omit or set null for neutral scores. Each scorer version keeps its own rule. */
    passing_rule?: CategoricalScorePassingRuleApi | null
}

/**
 * * `gte` - At or above
 * * `lte` - At or below
 */
export type NumericScorePassingRuleSerializerOperatorEnumApi =
    (typeof NumericScorePassingRuleSerializerOperatorEnumApi)[keyof typeof NumericScorePassingRuleSerializerOperatorEnumApi]

export const NumericScorePassingRuleSerializerOperatorEnumApi = {
    Gte: 'gte',
    Lte: 'lte',
} as const

export interface NumericScorePassingRuleApi {
    /** Pass at or above (gte), or at or below (lte), the threshold.
     *
     * * `gte` - At or above
     * * `lte` - At or below */
    operator: NumericScorePassingRuleSerializerOperatorEnumApi
    /** Finite passing threshold within any configured score bounds. */
    threshold: number
}

export interface NumericScoreDefinitionConfigApi {
    /**
     * Optional inclusive minimum score.
     * @nullable
     */
    min?: number | null
    /**
     * Optional inclusive maximum score.
     * @nullable
     */
    max?: number | null
    /**
     * Optional increment step for numeric input, for example 1 or 0.5.
     * @nullable
     */
    step?: number | null
    /** Optional passing rule. Omit or set null for neutral scores. Each scorer version keeps its own rule. */
    passing_rule?: NumericScorePassingRuleApi | null
}

export interface BooleanScoreDefinitionConfigApi {
    /**
     * Whether true means failure. False, omitted, or null means true passes in offline evaluations.
     * @nullable
     */
    true_is_failure?: boolean | null
    /** Optional label for a true value. */
    true_label?: string
    /** Optional label for a false value. */
    false_label?: string
}

export type ScoreDefinitionConfigApi =
    | CategoricalScoreDefinitionConfigApi
    | NumericScoreDefinitionConfigApi
    | BooleanScoreDefinitionConfigApi

/**
 * * `pass_rate` - pass_rate
 * * `mean` - mean
 * * `true_rate` - true_rate
 * * `category_rate` - category_rate
 */
export type ExperimentScoreStatisticEnumApi =
    (typeof ExperimentScoreStatisticEnumApi)[keyof typeof ExperimentScoreStatisticEnumApi]

export const ExperimentScoreStatisticEnumApi = {
    PassRate: 'pass_rate',
    Mean: 'mean',
    TrueRate: 'true_rate',
    CategoryRate: 'category_rate',
} as const

/**
 * * `run` - run
 * * `exact` - exact
 * * `combine` - combine
 */
export type ExperimentScoreVersionPolicyEnumApi =
    (typeof ExperimentScoreVersionPolicyEnumApi)[keyof typeof ExperimentScoreVersionPolicyEnumApi]

export const ExperimentScoreVersionPolicyEnumApi = {
    Run: 'run',
    Exact: 'exact',
    Combine: 'combine',
} as const

export interface ExperimentScoreSourceApi {
    version_id: string
    version: number
    successful_items: number
    /** @nullable */
    value: number | null
}

export interface ExperimentScoreInputApi {
    alias: string
    statistic: ExperimentScoreStatisticEnumApi
    version_policy: ExperimentScoreVersionPolicyEnumApi
    status: ExperimentScoreStatusEnumApi
    /** @nullable */
    value: number | null
    sources: ExperimentScoreSourceApi[]
}

export interface ExperimentScoreApi {
    status: ExperimentScoreStatusEnumApi
    kind: ScoreDefinitionKindEnumApi
    /** Output configuration used to interpret the result. */
    config: ScoreDefinitionConfigApi
    /**
     * Passing verdict, or null without a value or passing rule.
     * @nullable
     */
    passed: boolean | null
    value: number | boolean | string[] | null
    inputs: ExperimentScoreInputApi[]
    /** Definition of the experiment scorer pinned to this run. */
    definition_id: string
    scorer_version_id: string
    version: number
    name: string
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
 * * `ci` - CI
 * * `local` - Local
 * * `scheduled` - Scheduled
 */
export type OfflineExperimentRunSourceEnumApi =
    (typeof OfflineExperimentRunSourceEnumApi)[keyof typeof OfflineExperimentRunSourceEnumApi]

export const OfflineExperimentRunSourceEnumApi = {
    Ci: 'ci',
    Local: 'local',
    Scheduled: 'scheduled',
} as const

/**
 * * `uploading` - Uploading
 * * `completed` - Completed
 * * `failed` - Failed
 */
export type OfflineExperimentStatusEnumApi =
    (typeof OfflineExperimentStatusEnumApi)[keyof typeof OfflineExperimentStatusEnumApi]

export const OfflineExperimentStatusEnumApi = {
    Uploading: 'uploading',
    Completed: 'completed',
    Failed: 'failed',
} as const

export interface OfflineExperimentReadApi {
    /**
     * Whether this suite has a visible default for future runs. Checked on experiment detail.
     * @nullable
     */
    suite_has_score?: boolean | null
    /** Overall score from the run's pinned experiment formula, when visible. */
    experiment_score?: ExperimentScoreApi | null
    /**
     * Most recent item, result, or payload change.
     * @nullable
     */
    updated_at?: string | null
    /**
     * Number of items when the experiment closed.
     * @nullable
     */
    closed_item_count?: number | null
    /** User who submitted the experiment, or null for service credentials. */
    readonly created_by: UserBasicApi | null
    /** Project tag names assigned to this experiment. */
    tags: string[]
    /** Stable experiment UUID. */
    id: string
    /** Experiment name. */
    name: string
    /** Execution source.
     *
     * * `ci` - CI
     * * `local` - Local
     * * `scheduled` - Scheduled */
    run_source: OfflineExperimentRunSourceEnumApi | null
    /** Upload lifecycle state.
     *
     * * `uploading` - Uploading
     * * `completed` - Completed
     * * `failed` - Failed */
    status: OfflineExperimentStatusEnumApi
    /** Caller-supplied execution time. */
    started_at: string
    /** First server acceptance time. */
    created_at: string
    /**
     * Server closure time, or null while uploading.
     * @nullable
     */
    finished_at: string | null
    /**
     * Declared expected items, when supplied.
     * @nullable
     */
    expected_item_count: number | null
    /**
     * Declared expected results across all scorers.
     * @nullable
     */
    expected_result_count: number | null
    /** Observed items, including items without a selected scorer result. */
    accepted_item_count: number
    /**
     * Results visible to this caller; unavailable without scorer-read scope.
     * @nullable
     */
    visible_result_count: number | null
    /**
     * Distinct visible scorer definitions.
     * @nullable
     */
    visible_scorer_definition_count: number | null
    /**
     * Distinct visible scorer versions.
     * @nullable
     */
    visible_scorer_version_count: number | null
    /** authorized for visible-result counts, or unavailable without scorer-read scope. */
    result_count_scope: string
    /**
     * Durable suite identifier.
     * @nullable
     */
    suite_key: string | null
    /**
     * Dataset provider or source.
     * @nullable
     */
    dataset_source: string | null
    /**
     * Durable dataset identifier.
     * @nullable
     */
    dataset_identifier: string | null
    /**
     * Durable dataset revision identifier.
     * @nullable
     */
    dataset_revision_identifier: string | null
    /**
     * Optional hosted revision navigation reference.
     * @nullable
     */
    dataset_revision_id: string | null
    /**
     * Application revision under evaluation.
     * @nullable
     */
    application_version: string | null
    /**
     * Model revision under evaluation.
     * @nullable
     */
    model_version: string | null
    /**
     * Prompt revision under evaluation.
     * @nullable
     */
    prompt_version: string | null
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface OfflineExperimentPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total authorized rows matching the filters, independent of this page. */
    count: number
    /**
     * Continuation cursor, or null after the final page.
     * @nullable
     */
    next_cursor: string | null
    /** Experiment page. */
    results: OfflineExperimentReadApi[]
}

export interface OfflineEvaluationValidationErrorApi {
    /** Stable validation error code. */
    code: string
    /** Explanation of the invalid value. */
    detail: string
    /**
     * Invalid field path, with dot-separated fields and zero-based batch indexes.
     * @nullable
     */
    attr: string | null
}

export interface OfflineEvaluationErrorApi {
    /** Error category for standard API errors. */
    type?: string
    /** Stable error code. */
    code: string
    /** Explanation of the rejected request. */
    detail: string
    /**
     * Invalid field, including batch entry index.
     * @nullable
     */
    attr?: string | null
    /**
     * Declared item count.
     * @nullable
     */
    expected_item_count?: number | null
    /**
     * Declared result count.
     * @nullable
     */
    expected_result_count?: number | null
    /** Accepted items at failed completion. */
    accepted_item_count?: number
    /** Accepted results at failed completion. */
    accepted_result_count?: number
    /** All validation errors found in the request. */
    errors?: OfflineEvaluationValidationErrorApi[]
}

export interface ExperimentSubmissionApi {
    /** Caller-generated experiment UUID. Reuse it for exact retries. */
    id: string
    /**
     * Display name for this experiment execution.
     * @maxLength 400
     */
    name: string
    /** Execution start time in ISO 8601 format, supplied by the caller. */
    started_at: string
    /** Where the execution started: ci, local, or scheduled. Omit or use null when unknown.
     *
     * * `ci` - CI
     * * `local` - Local
     * * `scheduled` - Scheduled */
    run_source?: OfflineExperimentRunSourceEnumApi | null
    /**
     * Expected number of distinct items. Completion must match this count when supplied.
     * @minimum 0
     * @maximum 2147483647
     * @nullable
     */
    expected_item_count?: number | null
    /**
     * Expected number of distinct item/scorer-version results, including non-success statuses.
     * @minimum 0
     * @maximum 2147483647
     * @nullable
     */
    expected_result_count?: number | null
    /**
     * Stable identifier for comparing executions of the same evaluation suite.
     * @maxLength 255
     * @nullable
     */
    suite_key?: string | null
    /**
     * Exact experiment scorer version. Omit to use the suite default.
     * @nullable
     */
    experiment_scorer_version_id?: string | null
    /**
     * Source of an external dataset. Hosted dataset provenance is derived from its revision.
     * @maxLength 255
     * @nullable
     */
    dataset_source?: string | null
    /**
     * Stable identifier for the external dataset.
     * @maxLength 255
     * @nullable
     */
    dataset_identifier?: string | null
    /**
     * Pinned revision identifier of the external dataset.
     * @maxLength 255
     * @nullable
     */
    dataset_revision_identifier?: string | null
    /**
     * UUID of a hosted dataset revision in this project.
     * @nullable
     */
    dataset_revision_id?: string | null
    /**
     * Version of the application under evaluation.
     * @maxLength 255
     * @nullable
     */
    application_version?: string | null
    /**
     * Version of the model under evaluation.
     * @maxLength 255
     * @nullable
     */
    model_version?: string | null
    /**
     * Version of the prompt under evaluation.
     * @maxLength 255
     * @nullable
     */
    prompt_version?: string | null
}

export interface ExperimentReceiptApi {
    /** Stable experiment UUID supplied at creation. */
    id: string
    /** Current upload lifecycle state.
     *
     * * `uploading` - Uploading
     * * `completed` - Completed
     * * `failed` - Failed */
    status: OfflineExperimentStatusEnumApi
    /** Whether this request created the experiment. */
    created: boolean
    /** Caller-supplied execution start time. */
    started_at: string
    /** Time the experiment was first accepted. */
    created_at: string
    /**
     * Server closure time; null while uploading.
     * @nullable
     */
    finished_at: string | null
    /**
     * Declared item count, when supplied.
     * @nullable
     */
    expected_item_count: number | null
    /**
     * Declared result count, when supplied.
     * @nullable
     */
    expected_result_count: number | null
    /** Number of unique accepted items. */
    accepted_item_count: number
    /** Number of unique accepted results across all statuses. */
    accepted_result_count: number
}

export interface PatchedOfflineExperimentMetadataApi {
    /**
     * Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
}

/**
 * * `not_provided` - Not provided
 * * `available` - Available
 * * `expired` - Expired
 * * `deleted` - Deleted
 */
export type PayloadStateEnumApi = (typeof PayloadStateEnumApi)[keyof typeof PayloadStateEnumApi]

export const PayloadStateEnumApi = {
    NotProvided: 'not_provided',
    Available: 'available',
    Expired: 'expired',
    Deleted: 'deleted',
} as const

/**
 * * `ok` - OK
 * * `error` - Error
 * * `skipped` - Skipped
 * * `not_applicable` - Not applicable
 */
export type OfflineEvaluationResultStatusEnumApi =
    (typeof OfflineEvaluationResultStatusEnumApi)[keyof typeof OfflineEvaluationResultStatusEnumApi]

export const OfflineEvaluationResultStatusEnumApi = {
    Ok: 'ok',
    Error: 'error',
    Skipped: 'skipped',
    NotApplicable: 'not_applicable',
} as const

export interface OfflineResultCellApi {
    /** Whether the item's input, output, or expected output changed after this score. */
    is_stale: boolean
    /** Current revision for updates and deletes. */
    revision?: number
    /**
     * Time of the latest score update. For composites, the oldest input score time.
     * @nullable
     */
    score_updated_at?: string | null
    /**
     * Input result UUIDs for a computed score, in formula input order. Null for reported scores.
     * @nullable
     */
    input_result_ids: string[] | null
    /** Stable result UUID. */
    id: string
    /** Item evaluated by this result. */
    item_id: string
    /** Evaluation outcome.
     *
     * * `ok` - OK
     * * `error` - Error
     * * `skipped` - Skipped
     * * `not_applicable` - Not applicable */
    status: OfflineEvaluationResultStatusEnumApi
    /** Typed score for ok outcomes; null for other outcomes. */
    value: number | boolean | string[] | null
    /**
     * Optional evaluator error code.
     * @nullable
     */
    error_code: string | null
    /**
     * Optional evaluator trace navigation reference.
     * @nullable
     */
    evaluator_trace_id: string | null
    /**
     * Caller-supplied evaluation time.
     * @nullable
     */
    evaluated_at: string | null
    /** Original server acceptance time. */
    accepted_at: string
    /** Result payload storage state.
     *
     * * `not_provided` - Not provided
     * * `available` - Available
     * * `expired` - Expired
     * * `deleted` - Deleted */
    payload_state: PayloadStateEnumApi
    /**
     * Payload expires 30 days after first acceptance; deletion runs hourly.
     * @nullable
     */
    payload_expires_at: string | null
    /** Exact scorer-version UUID in the item page's scorer_versions list. */
    scorer_version_id: string
}

export interface OfflineItemReadApi {
    /** Current revision for updates and deletes. */
    revision?: number
    /**
     * Last change to the input, output, or expected output.
     * @nullable
     */
    content_updated_at?: string | null
    /**
     * Model used for the item, falling back to the experiment's model.
     * @nullable
     */
    model_version?: string | null
    /** Stable item UUID. */
    id: string
    /** Owning experiment UUID. */
    experiment_id: string
    /**
     * Optional stable case identifier.
     * @nullable
     */
    case_key: string | null
    /**
     * Optional trial identifier within a case.
     * @nullable
     */
    trial: string | null
    /**
     * Durable dataset item identifier.
     * @nullable
     */
    dataset_item_identifier: string | null
    /**
     * Durable dataset item-version identifier.
     * @nullable
     */
    dataset_item_version_identifier: string | null
    /**
     * Optional hosted item-version navigation reference.
     * @nullable
     */
    dataset_item_version_id: string | null
    /**
     * Optional application trace navigation reference.
     * @nullable
     */
    application_trace_id: string | null
    /** Original server acceptance time. */
    accepted_at: string
    /** Item payload storage state.
     *
     * * `not_provided` - Not provided
     * * `available` - Available
     * * `expired` - Expired
     * * `deleted` - Deleted */
    payload_state: PayloadStateEnumApi
    /**
     * Payload expires 30 days after first acceptance; deletion runs hourly.
     * @nullable
     */
    payload_expires_at: string | null
    /** Cells for explicitly selected scorer versions; empty when none selected. */
    results: OfflineResultCellApi[]
}

/**
 * * `reported` - Reported
 * * `composite` - Composite
 */
export type ScoreDefinitionCalculationEnumApi =
    (typeof ScoreDefinitionCalculationEnumApi)[keyof typeof ScoreDefinitionCalculationEnumApi]

export const ScoreDefinitionCalculationEnumApi = {
    Reported: 'reported',
    Composite: 'composite',
} as const

export interface CompositeInputApi {
    /**
     * Input name used in the formula. Start with a lowercase letter; use letters, digits, and underscores.
     * @maxLength 32
     * @pattern ^[a-z][a-z0-9_]{0,31}$
     */
    alias: string
    /** Version of the input item scorer. Experiment formulas use its definition to find the run's results unless the version policy is exact. */
    scorer_version_id: string
    statistic?: ExperimentScoreStatisticEnumApi
    version_policy?: ExperimentScoreVersionPolicyEnumApi
    /** @maxLength 128 */
    category?: string
}

export interface CompositeConfigApi {
    /**
     * Formula using the declared input aliases. Supports +, -, *, /, comparisons, and/or/not, conditional expressions, and number(), min(), max(), abs(). Boolean inputs are raw values: number(True) is 1 and number(False) is 0, regardless of passing rules. Categorical inputs are lists of keys: use "good" in relevance. Examples: (2 * precision + recall) / 3; safe and correct; "good" if correct else "bad". Every input alias must appear. Line breaks are allowed. Arithmetic results use 12 significant digits. Up to 1,024 characters and 16 input scorers.
     * @maxLength 1024
     */
    expression: string
    /** Named inputs. Item formulas use reported results from exact versions. Experiment formulas use statistics from item scorers. */
    inputs: CompositeInputApi[]
}

export interface OfflineScorerVersionReadApi {
    /** Reported or computed from other item scores.
     *
     * * `reported` - Reported
     * * `composite` - Composite */
    calculation: ScoreDefinitionCalculationEnumApi
    /** Immutable formula and exact input versions for a composite. */
    composition: CompositeConfigApi | null
    /** Exact immutable scorer-version UUID. */
    id: string
    /** Stable scorer definition UUID. */
    definition_id: string
    /** Version number within the definition. */
    version: number
    /** Scorer value kind.
     *
     * * `categorical` - categorical
     * * `numeric` - numeric
     * * `boolean` - boolean */
    kind: ScoreDefinitionKindEnumApi
    /** Current scorer display name. */
    name: string
    /** Current compact label. Blank uses the full name. */
    short_name: string
    /** Current scorer description. */
    description: string
    /** Whether the scorer is archived. */
    archived: boolean
    /** Pinned immutable configuration used to interpret these results. */
    config: ScoreDefinitionConfigApi
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface OfflineItemPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total authorized rows matching the filters, independent of this page. */
    count: number
    /**
     * Continuation cursor, or null after the final page.
     * @nullable
     */
    next_cursor: string | null
    /** Item page. */
    results: OfflineItemReadApi[]
    /** Selected scorer versions, each returned once, including versions with no results. */
    scorer_versions: OfflineScorerVersionReadApi[]
}

export interface PatchedOfflineItemUpdateApi {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
    /**
     * Case identifier.
     * @maxLength 255
     * @nullable
     */
    case_key?: string | null
    /**
     * Trial identifier.
     * @maxLength 255
     * @nullable
     */
    trial?: string | null
    /**
     * Model used for this item.
     * @maxLength 255
     * @nullable
     */
    model_version?: string | null
    /**
     * Trace for this item's application execution.
     * @maxLength 255
     * @nullable
     */
    application_trace_id?: string | null
}

export interface OfflineRevisionApi {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
}

export type OfflineExperimentItemPayloadInputApiInput =
    | { [key: string]: unknown }
    | unknown[]
    | string
    | number
    | boolean
    | null

export type OfflineExperimentItemPayloadInputApiOutput =
    | { [key: string]: unknown }
    | unknown[]
    | string
    | number
    | boolean
    | null

export type OfflineExperimentItemPayloadInputApiExpectedOutput =
    | { [key: string]: unknown }
    | unknown[]
    | string
    | number
    | boolean
    | null

/**
 * @nullable
 */
export type OfflineExperimentItemPayloadInputApiMetadata = { [key: string]: unknown } | null

export interface OfflineExperimentItemPayloadInputApi {
    input?: OfflineExperimentItemPayloadInputApiInput
    output?: OfflineExperimentItemPayloadInputApiOutput
    expected_output?: OfflineExperimentItemPayloadInputApiExpectedOutput
    /** @nullable */
    metadata?: OfflineExperimentItemPayloadInputApiMetadata
}

export interface OfflineItemPayloadReadApi {
    /** Current revision of the payload owner. */
    revision?: number
    /**
     * Time of explicit payload deletion.
     * @nullable
     */
    deleted_at?: string | null
    /** Owning item UUID. */
    id: string
    /** Durable payload storage state.
     *
     * * `not_provided` - Not provided
     * * `available` - Available
     * * `expired` - Expired
     * * `deleted` - Deleted */
    payload_state: PayloadStateEnumApi
    /**
     * Payload retention deadline.
     * @nullable
     */
    payload_expires_at: string | null
    /** Whether the stored payload is currently available. */
    available: boolean
    /** Stored item payload, preserving omitted properties and JSON null; null if unavailable. */
    data: OfflineExperimentItemPayloadInputApi | null
}

export interface PatchedOfflineItemPayloadUpdateApi {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
    /** Top-level fields to update. Omitted fields keep their current values. */
    payload: OfflineExperimentItemPayloadInputApi
}

export interface OfflineResultReadApi {
    /** Whether the item's input, output, or expected output changed after this score. */
    is_stale: boolean
    /** Current revision for updates and deletes. */
    revision?: number
    /**
     * Time of the latest score update. For composites, the oldest input score time.
     * @nullable
     */
    score_updated_at?: string | null
    /**
     * Input result UUIDs for a computed score, in formula input order. Null for reported scores.
     * @nullable
     */
    input_result_ids: string[] | null
    /** Stable result UUID. */
    id: string
    /** Item evaluated by this result. */
    item_id: string
    /** Evaluation outcome.
     *
     * * `ok` - OK
     * * `error` - Error
     * * `skipped` - Skipped
     * * `not_applicable` - Not applicable */
    status: OfflineEvaluationResultStatusEnumApi
    /** Typed score for ok outcomes; null for other outcomes. */
    value: number | boolean | string[] | null
    /**
     * Optional evaluator error code.
     * @nullable
     */
    error_code: string | null
    /**
     * Optional evaluator trace navigation reference.
     * @nullable
     */
    evaluator_trace_id: string | null
    /**
     * Caller-supplied evaluation time.
     * @nullable
     */
    evaluated_at: string | null
    /** Original server acceptance time. */
    accepted_at: string
    /** Result payload storage state.
     *
     * * `not_provided` - Not provided
     * * `available` - Available
     * * `expired` - Expired
     * * `deleted` - Deleted */
    payload_state: PayloadStateEnumApi
    /**
     * Payload expires 30 days after first acceptance; deletion runs hourly.
     * @nullable
     */
    payload_expires_at: string | null
    /** Pinned scorer version. */
    scorer: OfflineScorerVersionReadApi
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface OfflineResultPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total authorized rows matching the filters, independent of this page. */
    count: number
    /**
     * Continuation cursor, or null after the final page.
     * @nullable
     */
    next_cursor: string | null
    /** Result page. */
    results: OfflineResultReadApi[]
}

export interface OfflineResultCellsApi {
    /** Selected authorized versions, including versions with no results for these items. */
    scorer_versions: OfflineScorerVersionReadApi[]
    /** Submitted results for the exact selected items and versions; at most 1,000 cells. */
    results: OfflineResultCellApi[]
}

export interface PatchedOfflineResultUpdateApi {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
    /** Execution status for this reported result.
     *
     * * `ok` - OK
     * * `error` - Error
     * * `skipped` - Skipped
     * * `not_applicable` - Not applicable */
    status?: OfflineEvaluationResultStatusEnumApi
    /** Score for a successful result, validated against the pinned version. */
    value?: number | boolean | string[] | null
    /**
     * Error code for a failed execution.
     * @maxLength 128
     * @nullable
     */
    error_code?: string | null
}

/**
 * @nullable
 */
export type OfflineEvaluationResultPayloadInputApiMetadata = { [key: string]: unknown } | null

export interface OfflineEvaluationResultPayloadInputApi {
    /** @nullable */
    reasoning?: string | null
    /** @nullable */
    error_message?: string | null
    /** @nullable */
    metadata?: OfflineEvaluationResultPayloadInputApiMetadata
}

export interface OfflineResultPayloadReadApi {
    /** Current revision of the payload owner. */
    revision?: number
    /**
     * Time of explicit payload deletion.
     * @nullable
     */
    deleted_at?: string | null
    /** Owning result UUID. */
    id: string
    /** Durable payload storage state.
     *
     * * `not_provided` - Not provided
     * * `available` - Available
     * * `expired` - Expired
     * * `deleted` - Deleted */
    payload_state: PayloadStateEnumApi
    /**
     * Payload retention deadline.
     * @nullable
     */
    payload_expires_at: string | null
    /** Whether the stored payload is currently available. */
    available: boolean
    /** Stored reasoning/error payload; null if unavailable. */
    data: OfflineEvaluationResultPayloadInputApi | null
}

export interface PatchedOfflineResultPayloadUpdateApi {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
    /** Top-level fields to update. Omitted fields keep their current values. */
    payload: OfflineEvaluationResultPayloadInputApi
}

/**
 * * `item` - Item
 * * `experiment` - Experiment
 */
export type ScoreDefinitionScopeEnumApi = (typeof ScoreDefinitionScopeEnumApi)[keyof typeof ScoreDefinitionScopeEnumApi]

export const ScoreDefinitionScopeEnumApi = {
    Item: 'item',
    Experiment: 'experiment',
} as const

export interface CompositeValidationApi {
    scope?: ScoreDefinitionScopeEnumApi
    /** Expected formula output kind.
     *
     * * `categorical` - categorical
     * * `numeric` - numeric
     * * `boolean` - boolean */
    kind: ScoreDefinitionKindEnumApi
    /** Formula and pinned input versions to validate without saving. */
    composition: CompositeConfigApi
    /** Output configuration to check literal categories and composite scoring rules. */
    config?: ScoreDefinitionConfigApi
}

export interface ExperimentScorePreviewApi {
    status: ExperimentScoreStatusEnumApi
    kind: ScoreDefinitionKindEnumApi
    /** Output configuration used to interpret the result. */
    config: ScoreDefinitionConfigApi
    /**
     * Passing verdict, or null without a value or passing rule.
     * @nullable
     */
    passed: boolean | null
    value: number | boolean | string[] | null
    inputs: ExperimentScoreInputApi[]
}

export interface OfflineStatusCountsApi {
    /** Successful results. */
    ok: number
    /** Evaluator errors. */
    error: number
    /** Skipped evaluations. */
    skipped: number
    /** Not-applicable evaluations. */
    not_applicable: number
}

export interface OfflineCategorySummaryApi {
    /** Category key from the pinned configuration. */
    key: string
    /** Successful results selecting this category. */
    count: number
    /**
     * Selection count divided by successful result count; null with no successes.
     * @nullable
     */
    rate: number | null
    /** Category label from the pinned configuration. */
    label: string
}

export interface OfflineScorerSummaryApi {
    /** Items without a composite request. These are excluded from missing results and pass rates. */
    not_requested_count: number
    /** Exact scorer version summarized. */
    scorer: OfflineScorerVersionReadApi
    /** All observed experiment items, independent of scorer selection or item pagination. */
    observed_item_count: number
    /** Submitted results for this scorer version, across all statuses. */
    result_count: number
    /** Counts for each submitted outcome. */
    status_counts: OfflineStatusCountsApi
    /** Observed items without a result for this version; not the number of all intended missing items. */
    missing_result_count: number
    /** Distinct non-null case keys in observed items. */
    distinct_case_count: number
    /** Observed items with case keys. */
    items_with_case_key_count: number
    /** Observed items without case keys. */
    items_without_case_key_count: number
    /** Observed items with trial identifiers. */
    trial_item_count: number
    /** Distinct case/trial identities; trial-only items remain independent. */
    distinct_trial_count: number
    /**
     * Numeric mean of successful scores only; null for other kinds or no successes.
     * @nullable
     */
    mean: number | null
    /**
     * Successful boolean true results; null for other kinds.
     * @nullable
     */
    true_count: number | null
    /**
     * Successful boolean false results; null for other kinds.
     * @nullable
     */
    false_count: number | null
    /**
     * Boolean true fraction among successes; null with no successes or for other kinds.
     * @nullable
     */
    true_rate: number | null
    /**
     * Successful results passing the pinned rule. Boolean scores default to true passing; null for unconfigured numeric or categorical scorers.
     * @nullable
     */
    pass_count: number | null
    /**
     * Successful results failing the pinned rule; null for unconfigured numeric or categorical scorers.
     * @nullable
     */
    fail_count: number | null
    /**
     * Passing fraction among successful results; null without successful results or an applicable rule. Boolean scores default to true passing. Excludes errors, skipped, not-applicable, and missing results.
     * @nullable
     */
    pass_rate: number | null
    /** Pinned categorical distribution; multiselect rates may sum above one. */
    categories: OfflineCategorySummaryApi[]
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface OfflineSummaryPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total authorized rows matching the filters, independent of this page. */
    count: number
    /**
     * Continuation cursor, or null after the final page.
     * @nullable
     */
    next_cursor: string | null
    /** Scorer-version summary page; each group includes all matching results. */
    results: OfflineScorerSummaryApi[]
}

export interface ItemSubmissionApi {
    /** Caller-generated UUID for one input/output execution. Reuse for exact retries. */
    id: string
    /**
     * Model used for this item. Omitted or null values inherit the experiment's model.
     * @maxLength 255
     * @nullable
     */
    model_version?: string | null
    /**
     * Stable case identifier for matching inputs across experiments.
     * @maxLength 255
     * @nullable
     */
    case_key?: string | null
    /**
     * Identifier for a repeated execution of the same case.
     * @maxLength 255
     * @nullable
     */
    trial?: string | null
    /**
     * Stable item identifier in an external dataset.
     * @maxLength 255
     * @nullable
     */
    dataset_item_identifier?: string | null
    /**
     * Pinned item-version identifier in an external dataset.
     * @maxLength 255
     * @nullable
     */
    dataset_item_version_identifier?: string | null
    /**
     * UUID of the hosted item version in the experiment's dataset revision.
     * @nullable
     */
    dataset_item_version_id?: string | null
    /**
     * Trace identifier for the application execution that produced this output.
     * @maxLength 255
     * @nullable
     */
    application_trace_id?: string | null
    /** Optional input/output payload, up to 1 MiB and 32 JSON levels. Omission, {} and null properties differ. */
    payload?: OfflineExperimentItemPayloadInputApi
}

export interface ResultSubmissionApi {
    /** UUID of an item declared in this request or already accepted in this experiment. */
    item_id: string
    /** Exact UUID of an existing scorer version in this project. */
    scorer_version_id: string
    /** Set true only for composite scorers to calculate this item's result from the saved formula. Supply only item_id, scorer_version_id, and calculate. Include every pinned input result, or reuse stored inputs with evaluation:read and llm_analytics:read. For reported scorers, omit this flag or set false and supply the result. */
    calculate?: boolean
    /** Outcome of this scorer execution.
     *
     * * `ok` - OK
     * * `error` - Error
     * * `skipped` - Skipped
     * * `not_applicable` - Not applicable */
    status?: OfflineEvaluationResultStatusEnumApi
    /** Required for an ok reported result: finite number, boolean, or distinct category keys matching the scorer version. Omit when calculate is true. */
    value?: number | boolean | string[] | null
    /**
     * Optional stable error code, permitted only for error outcomes.
     * @maxLength 128
     * @nullable
     */
    error_code?: string | null
    /**
     * Trace identifier of the evaluator that produced this result.
     * @maxLength 255
     * @nullable
     */
    evaluator_trace_id?: string | null
    /**
     * Caller-supplied evaluation time in ISO 8601 format.
     * @nullable
     */
    evaluated_at?: string | null
    /** Optional reasoning, error message, and metadata, up to 256 KiB and 32 JSON levels. */
    payload?: OfflineEvaluationResultPayloadInputApi
}

export interface UploadSubmissionApi {
    /**
     * Complete immutable declarations for referenced items. Omit existing items to reuse them without a payload.
     * @maxItems 1000
     */
    items?: ItemSubmissionApi[]
    /**
     * One to 1,000 unique item/scorer-version results. The entire request commits atomically.
     * @minItems 1
     * @maxItems 1000
     */
    results: ResultSubmissionApi[]
}

export interface ItemReceiptApi {
    /** Accepted item UUID. */
    id: string
    /** Whether this upload created the item. */
    created: boolean
    /** Original server acceptance time, unchanged on retry. */
    accepted_at: string
}

export interface ResultReceiptApi {
    /** Accepted item UUID. */
    id: string
    /** Whether this upload created the item. */
    created: boolean
    /** Original server acceptance time, unchanged on retry. */
    accepted_at: string
    /** Item this result evaluates. */
    item_id: string
    /** Pinned scorer version used by this result. */
    scorer_version_id: string
    /** Stored result status, including calculation failures.
     *
     * * `ok` - OK
     * * `error` - Error
     * * `skipped` - Skipped
     * * `not_applicable` - Not applicable */
    status: OfflineEvaluationResultStatusEnumApi
    /**
     * Error code for a failed result, otherwise null.
     * @nullable
     */
    error_code: string | null
}

export interface UploadReceiptApi {
    /** One acknowledgment per referenced item. */
    items: ItemReceiptApi[]
    /** Acknowledgments in the submitted result order. */
    results: ResultReceiptApi[]
}

export interface OfflineHistoryPointApi {
    /**
     * Breakdown value for this summary; null when unspecified or no breakdown is selected.
     * @nullable
     */
    breakdown_value?: string | null
    /** Experiment execution and cohort context. */
    experiment: OfflineExperimentReadApi
    /** Item score summary. For an experiment scorer, this is null and experiment.experiment_score holds the run's result. */
    summary: OfflineScorerSummaryApi | null
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface OfflineHistoryPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total authorized rows matching the filters, independent of this page. */
    count: number
    /**
     * Continuation cursor, or null after the final page.
     * @nullable
     */
    next_cursor: string | null
    /** Experiment/scorer-version history page. */
    results: OfflineHistoryPointApi[]
}

export interface TracePersonApi {
    distinctId: string
    label: string
}

/**
 * A person with AI events in range. Every field reads only their events in range that match the property filters
 * and scopes. Whether they are new comes from the first seen sub-resource.
 */
export interface PersonListItemApi {
    /** The person's UUID. */
    id: string
    /** The latest identified distinct id among the person's events in range, or their latest anonymous one when they are anonymous, labeled by the project's display name properties, else by the distinct id. An anonymous person is labeled Anonymous and the first 8 characters of their distinct id. */
    person: TracePersonApi
    /** Whether every event of the person in range has the trace id as its distinct id, which is what an SDK sends when no user was identified. */
    anonymous: boolean
    /** How many sessions the person's events in range carry. */
    sessionCount: number
    /** How many traces have an event of the person in range. */
    traceCount: number
    /** The summed cost in USD of the person's own events in range. A trace shared with other people adds only the person's events. Null when none of their events reports a cost. */
    cost: number | null
    /** The time of the person's earliest event in range. */
    firstSeenInRange: string
    /** The time of the person's latest event in range. */
    lastSeen: string
}

export interface PersonListCountsApi {
    /** How many people in range are anonymous, whether or not they are listed. */
    anonymous: number
}

export type PeopleOrderApi = (typeof PeopleOrderApi)[keyof typeof PeopleOrderApi]

export const PeopleOrderApi = {
    LastSeen: 'last_seen',
    Cost: 'cost',
} as const

export interface PersonListApi {
    /** How many people the list holds across every page, only new ones in the new view. */
    count: number
    /** A page of people in the requested order. */
    results: PersonListItemApi[]
    /** How many people in range are anonymous, the same on every page and in the new people view. The number of new people is its own sub-resource, because only it and the new people view read the lookback. */
    counts: PersonListCountsApi
    /** How many days before the range starts a person's AI activity makes them not new, the same for the new people view and the new people count. */
    lookbackDays: number
    /** Whether the people in range are all anonymous, so hiding anonymous people lists nobody until users are identified. False while a person search, the new people view, a scope or a property filter narrows the list. */
    needsIdentification: boolean
    /** The order the people are sorted by: the one the request asked for, or last seen when it asked for none. */
    order: PeopleOrderApi
    /** URL of the next page, or null on the last page. */
    next: string | null
    /** URL of the previous page, or null on the first page. */
    previous: string | null
}

export interface PeopleFirstSeenRequestApi {
    /** Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago. */
    date_from?: string
    /** End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now. */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * The UUIDs of the people on a page of the list, from 1 to 100. Items come back in this order, once per person.
     * @minItems 1
     * @maxItems 100
     */
    person_ids: string[]
}

export interface PersonFirstSeenApi {
    /** The person's UUID. */
    personId: string
    /** The time of the person's earliest AI event from the checked date to the end of the range, whatever day it falls on. Null when they have none there. */
    firstSeen: string | null
    /** Whether the person has no AI activity in the 30 days before the range starts, under the test-account filter only. */
    isNew: boolean
}

export interface PersonFirstSeenListApi {
    /** One item per requested person, once each, in the order first requested. */
    items: PersonFirstSeenApi[]
    /** The lookback bound: the date 30 days before the range starts. Nothing before it was read, so a person first seen on it may have been active earlier. */
    checkedFrom: string
}

export interface PeopleNewCountApi {
    /** How many of the people the list shows have no AI activity in the 30 days before the range starts, under the test-account filter only. The new people view lists them. */
    count: number
}

export interface TraceNodeStatsApi {
    costUsd: number | null
    inputTokens: number | null
    outputTokens: number | null
    cacheReadTokens: number | null
    cacheWriteTokens: number | null
    latencyMs: number | null
}

/**
 * A session and its facts. The facts cover every trace of the session that the AI events retention still holds,
 * whatever a list's date range, and at most its 1,000 most recent traces. A session the AI events retention does not
 * hold whole is read from the shared events table instead, over fewer of its most recent traces the more such
 * sessions a list page holds: from a week before a list's date range to its end, or for a single session from 10
 * minutes before its timestamp hint to now.
 */
export interface SessionListItemApi {
    /** The session id, as sent in `$ai_session_id`. */
    id: string
    /** When the session's first turn started. Send it as the timestamp hint of links into the session. */
    firstSeen: string
    /** When the session's last activity ended. */
    lastSeen: string
    /** Milliseconds from the first turn's start to the last answer. */
    durationMs: number | null
    /** How many traces the session holds, one per turn. */
    turnCount: number
    /** The sum of the session's trace totals. Latency is the total time the user waited, summed over the turns. */
    totals: TraceNodeStatsApi
    /** How many of the session's turns have an error. */
    erroredTurns: number
    /** Whether the session holds more traces than were read, so that the first seen time, duration, turn count, totals and errored turns were computed from only its most recent traces. */
    totalsPartial: boolean
}

export interface SessionListApi {
    /** A page of sessions, by latest activity in range, newest first. */
    items: SessionListItemApi[]
    /** The cursor of the next page, or null on the last one. */
    nextCursor: string | null
}

export interface TraceHumanReviewScoreApi {
    /** The scorer's name. */
    name: string
    /** The saved score as a reviewer reads it: option labels joined by commas, a number, or the scorer's yes or no label. */
    value: string
    /** The scorer's name and the score together, such as `Tone: 4.5`. */
    label: string
}

export interface TraceHumanReviewApi {
    /** The display name of whoever last saved the review, or null when that user was removed. */
    reviewedBy: string | null
    /** When the review was last saved. */
    reviewedAt: string
    /** The reviewer's reasoning, if any. */
    comment: string | null
    /** Ordered by scorer name. Empty when the review only marks the trace as reviewed. */
    scores: TraceHumanReviewScoreApi[]
}

export interface TraceReviewQueueAssignmentApi {
    /** The review queue's id. */
    id: string
    /** The review queue's name. */
    name: string
    /** The queue item that holds the trace, for moving or removing it. */
    itemId: string
}

export interface TraceReviewStatusApi {
    /** The trace's human review, or null when it has none or the user may not see it. */
    review: TraceHumanReviewApi | null
    /** The review queue the trace waits in, or null when it waits in none the user may see. Saving a review normally takes the trace out of its queue. */
    queue: TraceReviewQueueAssignmentApi | null
}

export interface SessionTurnApi {
    id: string
    name: string | null
    createdAt: string
    sessionId: string | null
    totals: TraceNodeStatsApi
    hasError: boolean
    errorCount: number
    /** Whether the token counts, error count and tools were computed from only some of the trace's events, because the trace has more events than were read or may have started before the time range read. */
    totalsPartial: boolean
    /** Whether the cost and latency were computed from only some of the trace's events, because the trace may have started before the time range read. Otherwise they cover the whole trace, even when the token counts are partial. */
    costAndLatencyPartial: boolean
    /** The step the trace opens on. Null when the totals are partial, because the opening step may be among the events not read. */
    defaultNodeId: string | null
    /** The error text of the trace's earliest failed step that carries one, cut at 200 characters. Null when no failed step carries error text. */
    firstError: string | null
    /** The tools the trace's steps called, each once, in the order first called. */
    toolsCalled: string[]
    /** Whether a support agent ran the trace while impersonating the user. */
    isSupportTrace: boolean
    /** The trace's review and review queue, or null when it has neither that the user may see. */
    review: TraceReviewStatusApi | null
    /** Whether the user waited 10 seconds or more for the turn's answer. */
    waitSlow: boolean
    /** Milliseconds from the previous turn's answer to this turn's start, when they are a minute or more. Null for a shorter gap and for the session's first turn. */
    silenceBeforeMs: number | null
}

export interface SessionTurnPageApi {
    /** A page of the session's traces, one per turn, oldest first, each read as the traces list reads it. A turn's input and output are read by trace id from the traces' turns. */
    items: SessionTurnApi[]
    /** The cursor of the page before this one, or null on the first. */
    previousCursor: string | null
    /** The cursor of the next page, or null on the last one. A page read before a cursor always has one. */
    nextCursor: string | null
}

export interface SessionPageRequestApi {
    /**
     * The IDs of the sessions on a page of the list, from 1 to 100. Items come back in this order, once per ID. A session ID is at most 400 characters, the longest the sessions list hands out.
     * @minItems 1
     * @maxItems 100
     * @items.maxLength 400
     */
    session_ids: string[]
}

export interface SessionPersonItemApi {
    /** The session the person belongs to. */
    sessionId: string
    /** The person the session's first trace ran for, labeled by the project's display name properties or else by their distinct id. Null when the AI events retention no longer holds the session, or its first trace carries no distinct id. */
    person: TracePersonApi | null
}

export interface SessionPeopleListApi {
    /** One item per requested session, in the order requested. */
    items: SessionPersonItemApi[]
}

export type TracePreviewMissingReasonApi =
    (typeof TracePreviewMissingReasonApi)[keyof typeof TracePreviewMissingReasonApi]

export const TracePreviewMissingReasonApi = {
    TooLarge: 'too_large',
    TimedOut: 'timed_out',
} as const

export interface SessionPreviewApi {
    /** The session the title belongs to. */
    sessionId: string
    /** The session's title: the user's message its first trace answered, cut at 200 characters. The first trace is the one whose first event came earliest, ties broken by trace id. Null when there is nothing to show, when the AI events retention no longer holds the session, or when the message could not be read and `inputMissingReason` says why. */
    input: string | null
    /** Why `input` is null: `too_large` when the message is too large to preview, `timed_out` when the page ran out of time before reading it. Set only when `input` is null. Null with a null `input` means there is nothing to show. */
    inputMissingReason: TracePreviewMissingReasonApi | null
}

export interface SessionPreviewListApi {
    /** One title per requested session, in the order requested. A session that is not found has a null title. */
    items: SessionPreviewApi[]
}

export type ToolFailureStateApi = (typeof ToolFailureStateApi)[keyof typeof ToolFailureStateApi]

export const ToolFailureStateApi = {
    Captured: 'captured',
    NotCaptured: 'not_captured',
} as const

export interface ToolListItemApi {
    /** The tool's id, to read it on its own. */
    key: string
    /** The tool's name, as generations call it. */
    name: string
    /** How many times generations called the tool in the date range. */
    calls: number
    /** How far calls moved from the period of the same length before the date range, such as `+40%` or `was 0`. Null when the range has no previous period. */
    changeLabel: string | null
    /** Always `neutral`, as more calls are neither good nor bad. */
    changeTone: TraceMetricChangeToneApi
    /** How many traces called the tool in the date range. */
    traces: number
    /** The share of the tool's captured results that failed, from 0 to 1. Null when no result of the tool was captured in the date range. */
    failureRate: number | null
    /** How many of the tool's captured results failed in the date range. Null when no result of the tool was captured. */
    failures: number | null
    /** `captured` when results of the tool were captured in the date range, so failures can be counted, `not_captured` otherwise. */
    failureState: ToolFailureStateApi
    /** Whether enough of the tool's captured results failed to pass the failing thresholds. */
    isFailing: boolean
    /** The share of calls from generations that made exactly one tool call, from 0 to 1. */
    onlyToolShare: number
    /** The latest call in the date range. */
    lastSeen: string
    /** The calls in each bucket of `bucketStarts`. */
    series: number[]
}

export interface ToolListCountsApi {
    /** How many tools the selection holds, ignoring the view. */
    total: number
    /** How many of them are failing. */
    failing: number
    /** The most calls of any one tool in the selection, ignoring the view, so every page can scale its rows against the same busiest tool. 0 when the selection holds none. */
    maxCalls: number
}

export type ToolOrderApi = (typeof ToolOrderApi)[keyof typeof ToolOrderApi]

export const ToolOrderApi = {
    Calls: 'calls',
    Change: 'change',
    Traces: 'traces',
    FailureRate: 'failure_rate',
    LastSeen: 'last_seen',
} as const

export interface ToolListApi {
    /** How many tools the view holds. */
    count: number
    /** The URL of the next page, or null on the last one. */
    next: string | null
    /** The URL of the previous page, or null on the first one. */
    previous: string | null
    /** A page of tools. */
    results: ToolListItemApi[]
    /** How many tools the selection holds, and how many of them are failing. */
    counts: ToolListCountsApi
    /** The start of each hour or day of the date range in the project's time zone, oldest first. */
    bucketStarts: string[]
    /** Whether the last bucket ends after the date range or after now, so its counts cover only part of it. */
    lastBucketPartial: boolean
    /** Whether no generation called a tool from 30 days before the date range to its end. Sent on the first page only, and false on the others. */
    nothingCaptured: boolean
    /** The order the tools are sorted by: the one the request asked for, or calls when it asked for none. */
    order: ToolOrderApi
}

export interface ToolGroupDetailApi {
    /** The tool as the tools list shows it. */
    item: ToolListItemApi
    /** The start of each hour or day of the date range in the project's time zone, oldest first. */
    bucketStarts: string[]
    /** Whether the last bucket ends after the date range or after now, so its counts cover only part of it. */
    lastBucketPartial: boolean
    /** The calls in each bucket of the period of the same length before the date range, one per bucket of `bucketStarts` in the same position. When the period's bounds give it a bucket more, its last bucket is left out. Empty when the range has no previous period. */
    previousSeries: number[]
}

export interface ToolTraceCallsRequestApi {
    /**
     * The tool's key, as the tools list hands it out.
     * @maxLength 65536
     */
    key: string
    /**
     * Up to 100 trace ids, as the traces list hands them out.
     * @minItems 1
     * @maxItems 100
     * @items.maxLength 65536
     */
    trace_ids: string[]
}

export interface ToolTraceCallsApi {
    /** The trace's id, as requested. */
    traceId: string
    /** How many times the trace's generations in the date range called the tool. */
    calls: number
    /** The latest of those calls, null without one. */
    lastCallAt: string | null
    /** How many of the tool's results in the trace in the date range failed. */
    failures: number
    /** The latest of those failures, null without one. */
    lastFailureAt: string | null
}

export interface ToolTraceCallListApi {
    /** One item per requested trace id, once each, in the order first requested. */
    items: ToolTraceCallsApi[]
}

export interface ToolTraceSharesRequestApi {
    /**
     * Up to 100 tool keys, as the tools list hands them out.
     * @minItems 1
     * @maxItems 100
     * @items.maxLength 65536
     */
    keys: string[]
}

export interface ToolTraceShareApi {
    /** The tool's id, as requested. */
    key: string
    /** The share of the date range's traces that called the tool, from 0 to 1. 0 when the range has no trace or no trace called the tool. The range's trace count can be a few minutes old. */
    traceShare: number
}

export interface ToolTraceShareListApi {
    /** One item per requested key, once each, in the order first requested. */
    items: ToolTraceShareApi[]
}

export interface TraceListItemApi {
    id: string
    name: string | null
    createdAt: string
    sessionId: string | null
    totals: TraceNodeStatsApi
    hasError: boolean
    errorCount: number
    /** Whether the token counts, error count and tools were computed from only some of the trace's events, because the trace has more events than were read or may have started before the time range read. */
    totalsPartial: boolean
    /** Whether the cost and latency were computed from only some of the trace's events, because the trace may have started before the time range read. Otherwise they cover the whole trace, even when the token counts are partial. */
    costAndLatencyPartial: boolean
    /** The step the trace opens on. Null when the totals are partial, because the opening step may be among the events not read. */
    defaultNodeId: string | null
    /** The error text of the trace's earliest failed step that carries one, cut at 200 characters. Null when no failed step carries error text. */
    firstError: string | null
    /** The tools the trace's steps called, each once, in the order first called. */
    toolsCalled: string[]
    /** Whether a support agent ran the trace while impersonating the user. */
    isSupportTrace: boolean
    /** The trace's review and review queue, or null when it has neither that the user may see. */
    review: TraceReviewStatusApi | null
}

export interface TraceListCountsApi {
    /** How many traces the selection holds, ignoring its quick filter. */
    total: number
    /** How many of them have an error. */
    errors: number
    /** How many of them have user feedback. */
    feedback: number
    /** How many of them have an error and have no saved human review. */
    needsReview: number
}

export interface TraceListApi {
    /** A page of traces, newest first. */
    items: TraceListItemApi[]
    /** The selection's counts, on the first page only. */
    counts: TraceListCountsApi | null
    /** The cursor of the next page, or null on the last one. */
    nextCursor: string | null
}

export interface TraceClusterApi {
    /** The clustering run that put the trace in this cluster. The cluster page is addressed by this id and the cluster id. */
    runId: string
    /** When the run finished. */
    runAt: string
    /** The clustering job the run belongs to, null for a run without a job. */
    jobId: string | null
    jobName: string | null
    /** The cluster's id within its run. -1 is the run's outliers. */
    clusterId: number
    title: string | null
    /** The cluster's title, or Outliers for the run's outliers, or Cluster <id> when the run gave it no title. */
    label: string
    description: string | null
    /** The trace fit no cluster in this run. */
    isOutlier: boolean
}

export interface TraceClustersApi {
    /** The clusters that list the trace: for each clustering job, the newest scheduled run that lists it. Manual runs are left out. Clusters come before outliers, then newest first. */
    clusters: TraceClusterApi[]
}

export interface DistributedTraceLinkApi {
    /** The distributed trace, as lowercase hex. Tracing stores at least one span of it. */
    traceId: string
}

export interface StepDistributedTraceLinkApi {
    /** The tree node of the step: its event uuid. */
    nodeId: string
    /** The distributed trace, as lowercase hex. Tracing stores at least one span of it. */
    traceId: string
    /** The step's span in that trace, as lowercase hex. Null when the step sent no valid span id. */
    spanId: string | null
}

export interface TraceDistributedTracesApi {
    /** The distributed trace the AI trace as a whole links to: its own id when Tracing stores it, else its trace event's, else the earliest step's that Tracing stores. Null when none holds spans or the viewer cannot view Tracing. */
    trace: DistributedTraceLinkApi | null
    /** One link per step whose distributed trace Tracing stores, in time order. At most 20 distinct traces are checked per AI trace: the AI trace's own, its trace event's, then its steps' by time. */
    steps: StepDistributedTraceLinkApi[]
}

export type TraceEvaluationResultOutcomeEnumApi =
    (typeof TraceEvaluationResultOutcomeEnumApi)[keyof typeof TraceEvaluationResultOutcomeEnumApi]

export const TraceEvaluationResultOutcomeEnumApi = {
    Pass: 'pass',
    Fail: 'fail',
    Inconclusive: 'inconclusive',
    Unrated: 'unrated',
} as const

export interface TraceEvaluationResultApi {
    id: string
    evaluationId: string | null
    evaluationName: string
    /** The tree node the result grades: the generation's event uuid, or the trace id for a trace-level result. */
    targetNodeId: string
    outcome: TraceEvaluationResultOutcomeEnumApi
    /** What the result says, such as "True", "0.82", "Positive" or "Skipped". */
    label: string
    /** The numeric result of a numeric evaluation, null for every other type. */
    score: number | null
    reasoning: string | null
    timestamp: string
    isBackfill: boolean
}

export type TraceNodeEvaluationRollupOutcomeEnumApi =
    (typeof TraceNodeEvaluationRollupOutcomeEnumApi)[keyof typeof TraceNodeEvaluationRollupOutcomeEnumApi]

export const TraceNodeEvaluationRollupOutcomeEnumApi = {
    Pass: 'pass',
    Fail: 'fail',
    Unrated: 'unrated',
} as const

export interface TraceNodeEvaluationRollupApi {
    /** The tree node the results grade. */
    nodeId: string
    /** Fail if any evaluation fails on the node, else pass if any passes, else unrated. */
    outcome: TraceNodeEvaluationRollupOutcomeEnumApi
}

/**
 * Counts the latest run of each evaluation on each node, by when the run started, so re-runs and backfills
 * count once. Inconclusive results count as unrated. Computed over the results returned, at most 250.
 */
export interface TraceEvaluationSummaryApi {
    passed: number
    failed: number
    unrated: number
    /** One entry per node with results, sorted by node id. */
    nodes: TraceNodeEvaluationRollupApi[]
}

export interface TraceEvaluationResultsApi {
    results: TraceEvaluationResultApi[]
    summary: TraceEvaluationSummaryApi
}

export interface TraceExportCreateApi {
    /** When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table. */
    timestamp_hint?: string
}

export type ExportStatusEnumApi = (typeof ExportStatusEnumApi)[keyof typeof ExportStatusEnumApi]

export const ExportStatusEnumApi = {
    Pending: 'pending',
    Complete: 'complete',
    Failed: 'failed',
} as const

export interface TraceExportApi {
    /** The export id, used to read its status and download the file. */
    id: number
    /** Whether the file is still being written, ready, or failed. */
    status: ExportStatusEnumApi
    /** The name the downloaded JSON file gets. */
    filename: string
    /** When the export was requested. */
    createdAt: string
    /** When the file is deleted. */
    expiresAfter: string | null
    /** Why the export failed, null unless status is failed. */
    exception: string | null
}

export type TraceNodeKindEnumApi = (typeof TraceNodeKindEnumApi)[keyof typeof TraceNodeKindEnumApi]

export const TraceNodeKindEnumApi = {
    Trace: 'trace',
    Span: 'span',
    Generation: 'generation',
    Embedding: 'embedding',
} as const

export interface TraceNodeApi {
    id: string
    kind: TraceNodeKindEnumApi
    name: string
    /** The node's name, numbered #1, #2 and so on when nodes in the trace share it, in tree order. */
    label: string
    model: string | null
    stats: TraceNodeStatsApi
    hasError: boolean
    children: TraceNodeApi[]
}

export interface TraceTimelineRowApi {
    id: string
    kind: TraceNodeKindEnumApi
    name: string
    depth: number
    startMs: number
    durationMs: number | null
    hasError: boolean
}

export interface TraceGitApi {
    /** The git branch checked out when the trace ran. */
    branch: string
    /** The repository as owner/name, or null when the branch's event has none. */
    repo: string | null
}

export type TraceApiNodeIdsByAlias = { [key: string]: string }

export interface TraceApi {
    id: string
    name: string | null
    createdAt: string
    sessionId: string | null
    totals: TraceNodeStatsApi
    hasError: boolean
    errorCount: number
    /** Whether the token counts, error count and tools were computed from only some of the trace's events, because the trace has more events than were read or may have started before the time range read. */
    totalsPartial: boolean
    /** Whether the cost and latency were computed from only some of the trace's events, because the trace may have started before the time range read. Otherwise they cover the whole trace, even when the token counts are partial. */
    costAndLatencyPartial: boolean
    person: TracePersonApi | null
    tree: TraceNodeApi[]
    timeline: TraceTimelineRowApi[]
    totalMs: number
    threadNodeIds: string[]
    defaultNodeId: string
    nodeIdsByAlias: TraceApiNodeIdsByAlias
    /** The branch the trace's work ran on: the latest stamped branch other than main or master, else the first stamp. Null when no event carries a branch. */
    git: TraceGitApi | null
}

export interface TraceNodeIOKeysApi {
    input: string | null
    output: string | null
    tools: string | null
}

/**
 * The event's properties as ingested, including its input and output values.
 */
export type TraceNodeEventApiProperties = { [key: string]: unknown }

export interface TraceNodeEventApi {
    name: string
    uuid: string
    timestamp: string
    /** The event's properties as ingested, including its input and output values. */
    properties: TraceNodeEventApiProperties
    /** Which keys of `properties` hold the node's input, output and tools, or null when it has none. */
    ioKeys: TraceNodeIOKeysApi
}

export interface TraceNodeRawApi {
    /** The node id: the event's uuid, or the trace id for the root node. */
    id: string
    kind: TraceNodeKindEnumApi
    /** The node's event as ingested, or null for a root node whose trace has no `$ai_trace` event. */
    event: TraceNodeEventApi | null
}

export interface TraceExportFileApi {
    /** The trace as the trace endpoint returns it. */
    trace: TraceApi
    /** True when the trace has more events than an export reads. The file then holds the earliest events only, and leaves out the later steps. */
    truncated: boolean
    /** Every node with its event as ingested: the root first, then the tree in pre-order. */
    nodes: TraceNodeRawApi[]
}

export interface TraceExportErrorApi {
    /** Why the file cannot be downloaded yet. */
    detail: string
}

export interface TraceFeedbackScoreApi {
    id: string
    name: string | null
    /** The score as text: a string as sent, any other value as compact JSON, such as 0, false or 4.5. */
    value: string
    /** The tree node the score targets: the step's event uuid, or the trace id for a trace-level score. */
    nodeId: string
    timestamp: string
}

export interface TraceFeedbackTextApi {
    kind: 'text'
    id: string
    text: string
    /** The tree node the feedback targets: the step's event uuid, or the trace id for trace-level feedback. */
    nodeId: string
    timestamp: string
}

export interface TraceSurveyApi {
    id: string
    /** Null when the survey no longer exists. */
    name: string | null
}

export interface TraceThumbsAnswerApi {
    kind: 'thumbs'
    question: string
    up: boolean
}

export interface TraceRatingAnswerApi {
    kind: 'rating'
    question: string
    value: string
    scale: number | null
    lowerLabel: string | null
    upperLabel: string | null
}

export interface TraceChoiceAnswerApi {
    kind: 'choice'
    question: string
    choices: string[]
}

export interface TraceTextAnswerApi {
    kind: 'text'
    question: string
    text: string
}

/**
 * Why the answers cannot be shown: the survey was deleted, or it has no questions.
 */
export type TraceSurveyResponseApiUnavailable =
    | (typeof TraceSurveyResponseApiUnavailable)[keyof typeof TraceSurveyResponseApiUnavailable]
    | null

export const TraceSurveyResponseApiUnavailable = {
    SurveyNotFound: 'survey_not_found',
    NoQuestions: 'no_questions',
} as const

export interface TraceSurveyResponseApi {
    kind: 'survey'
    id: string
    /** The tree node the response targets: the trace id, as a survey response covers the whole trace. */
    nodeId: string
    timestamp: string
    survey: TraceSurveyApi
    answers: (TraceThumbsAnswerApi | TraceRatingAnswerApi | TraceChoiceAnswerApi | TraceTextAnswerApi)[]
    /** False when the user left the survey before its end. */
    complete: boolean
    /** Why the answers cannot be shown: the survey was deleted, or it has no questions. */
    unavailable: TraceSurveyResponseApiUnavailable
}

export interface TraceUnansweredSurveyApi {
    survey: TraceSurveyApi
    /** When the survey was first shown. */
    timestamp: string
}

export type SurveyResponsesStatusEnumApi =
    (typeof SurveyResponsesStatusEnumApi)[keyof typeof SurveyResponsesStatusEnumApi]

export const SurveyResponsesStatusEnumApi = {
    Ok: 'ok',
    Failed: 'failed',
    NotPermitted: 'not_permitted',
} as const

export interface TraceFeedbackSummaryApi {
    /** Scores plus responses. */
    total: number
    /** Thumbs up answers to 2-point survey rating questions. */
    thumbsUp: number
    /** Thumbs down answers to 2-point survey rating questions. */
    thumbsDown: number
}

export interface TraceStepFeedbackApi {
    /** The tree node the entries target: the step's event uuid, or the trace id for trace-level feedback. */
    nodeId: string
    /** Oldest first. */
    scores: TraceFeedbackScoreApi[]
    responseCount: number
    /** Scores plus responses. */
    total: number
}

export interface TraceFeedbackApi {
    /** Oldest first. */
    scores: TraceFeedbackScoreApi[]
    /** What users said, oldest first. */
    responses: (TraceFeedbackTextApi | TraceSurveyResponseApi)[]
    /** Surveys shown with the trace and not answered, oldest first. */
    unanswered: TraceUnansweredSurveyApi[]
    /** ok when survey responses are included, failed when the survey read failed, not_permitted when the token lacks the survey:read and query:read scopes. */
    surveyResponsesStatus: SurveyResponsesStatusEnumApi
    summary: TraceFeedbackSummaryApi
    /** One entry per node with feedback, sorted by node id. */
    steps: TraceStepFeedbackApi[]
}

export interface TraceNodeMetadataApi {
    provider: string | null
    temperature: number | null
    sessionId: string | null
    promptName: string | null
    promptVersion: number | null
}

export interface TraceNodeDetailEventApi {
    name: string
    uuid: string
    timestamp: string
}

export type TraceMessageRoleEnumApi = (typeof TraceMessageRoleEnumApi)[keyof typeof TraceMessageRoleEnumApi]

export const TraceMessageRoleEnumApi = {
    System: 'system',
    User: 'user',
    Assistant: 'assistant',
    Tool: 'tool',
} as const

export interface TraceTextPartApi {
    kind: 'text'
    /** The text of the message, as captured. */
    text: string
}

export interface TraceThinkingPartApi {
    kind: 'thinking'
    /** The model's reasoning text. */
    text: string
}

export interface TraceToolCallPartApi {
    kind: 'toolCall'
    /** The name of the called tool, or an empty string when the event has none. */
    name: string
    /** The call's arguments, parsed from JSON text when they parse, with JSON text inside them parsed too. Otherwise the text as captured. */
    args: unknown
    /** The content of the tool message that answers this call, parsed from JSON text when no number loses precision in a browser, with JSON text inside it parsed the same way. Null when no tool message answers the call. */
    result: unknown
}

export type TraceAttachmentMediaTypeApi = (typeof TraceAttachmentMediaTypeApi)[keyof typeof TraceAttachmentMediaTypeApi]

export const TraceAttachmentMediaTypeApi = {
    Image: 'image',
    Audio: 'audio',
    Video: 'video',
    File: 'file',
} as const

export interface TraceAttachmentPartApi {
    kind: 'attachment'
    /** The kind of media, which decides how it is shown. */
    mediaType: TraceAttachmentMediaTypeApi
    /** The file name, or the content item's type for an item that is not known media. Null otherwise. */
    name: string | null
    /** The MIME type, such as `image/png`, or null when it is not known. */
    mimeType: string | null
    /** A URL that loads the media: a link or data URI from the event, a project blob URL for offloaded media, or a data URI built from base64 data. Null when the media cannot be shown or was redacted. */
    url: string | null
}

export interface TraceMessageApi {
    /** An id that is unique within the node, made of the node id, the side and a position. */
    id: string
    role: TraceMessageRoleEnumApi
    /** The message's text, reasoning, tool calls and attachments, in order. */
    parts: (TraceTextPartApi | TraceThinkingPartApi | TraceToolCallPartApi | TraceAttachmentPartApi)[]
    /** Whether the message is a tool message, or holds only reasoning and tool calls. */
    isInternal: boolean
    /** The id of the node whose input or output holds this message, or null when it is not known. */
    sourceNodeId: string | null
}

export interface TraceMessagesSideApi {
    kind: 'messages'
    /** The conversation, normalized from the provider's format by the built-in parsers and the project's custom parsers. */
    messages: TraceMessageApi[]
}

export interface TraceJsonSideApi {
    kind: 'json'
    /** The side's value for a side that is not a conversation, with JSON text in it parsed when no number loses precision in a browser. The value as captured when the side could not be normalized. */
    value: unknown
}

export interface TraceNodeContentApi {
    /** The node's input, as messages or as JSON. */
    input: TraceMessagesSideApi | TraceJsonSideApi
    /** The node's output, as messages or as JSON. */
    output: TraceMessagesSideApi | TraceJsonSideApi
}

export interface TraceNodeDetailApi {
    id: string
    kind: TraceNodeKindEnumApi
    error: string | null
    metadata: TraceNodeMetadataApi
    event: TraceNodeDetailEventApi | null
    /** The node's input and output, ready to render. */
    content: TraceNodeContentApi
}

/**
 * The step's input value as ingested, or an empty object when it has none.
 */
export type TraceNodeDatasetItemApiInput = { [key: string]: unknown } | unknown[] | string | number | boolean

/**
 * The step's output value as ingested, or null when it has none.
 */
export type TraceNodeDatasetItemApiSourceOutput =
    | { [key: string]: unknown }
    | unknown[]
    | string
    | number
    | boolean
    | null

/**
 * The step's custom event properties, without `$` names. Empty for the root.
 */
export type TraceNodeDatasetItemApiMetadata = { [key: string]: unknown }

export interface TraceNodeDatasetItemApi {
    /** An id that identifies the step among dataset items: the event's uuid, or the trace id for the root. */
    clientItemId: string
    /** The id of the trace the step belongs to. */
    sourceTraceId: string
    /** The step's event uuid, or the trace id for the root. */
    sourceEventId: string
    /** When the trace happened, as given by the timestamp hint. */
    sourceTimestamp: string
    /** The step's input value as ingested, or an empty object when it has none. */
    input: TraceNodeDatasetItemApiInput
    /** The step's output value as ingested, or null when it has none. */
    sourceOutput: TraceNodeDatasetItemApiSourceOutput
    /** The step's custom event properties, without `$` names. Empty for the root. */
    metadata: TraceNodeDatasetItemApiMetadata
}

export interface TraceNodeParserTestRequestApi {
    /**
     * The parser recipe to test, as raw YAML in the custom parser DSL.
     * @maxLength 100000
     */
    source: string
}

export type TraceParserTestErrorSourceEnumApi =
    (typeof TraceParserTestErrorSourceEnumApi)[keyof typeof TraceParserTestErrorSourceEnumApi]

export const TraceParserTestErrorSourceEnumApi = {
    ExistingRecipes: 'existing_recipes',
    Candidate: 'candidate',
} as const

export interface TraceParserTestErrorApi {
    /** Whose parsers failed on the side: the project's saved ones, so the side fails with or without the parser under test, or the parser under test. */
    source: TraceParserTestErrorSourceEnumApi
    /** Why the parsers stopped, such as running out of time or work budget. */
    message: string
}

export interface TraceParserTestSideApi {
    /** The side has content that the project's saved parsers leave unparsed, so it renders as raw JSON or as one message holding its JSON. */
    neededFixing: boolean
    /** The side needed fixing, and the parser under test makes it recognized. */
    fixed: boolean
    /** The project's saved parsers parse the side, and with the parser under test added it is no longer parsed, for example because the parser uses up the time the side needed. */
    broken: boolean
    /** Set when parsing the side failed instead of finishing. */
    error: TraceParserTestErrorApi | null
}

export interface TraceNodeParserTestApi {
    /** The node's input and output as they would render with the parser under test saved. */
    content: TraceNodeContentApi
    input: TraceParserTestSideApi
    output: TraceParserTestSideApi
    /** At least one side needed fixing, the parser under test fixes every side that did, and it breaks no side. Nothing is saved either way. */
    passed: boolean
}

export interface TracePullRequestApi {
    /** The owner of the pull request's repository. */
    repoOwner: string
    /** The name of the pull request's repository. */
    repoName: string
    /** The pull request number. */
    number: number
    /** The pull request title, or null when the synced data has none. */
    title: string | null
}

export interface TracePullRequestLookupApi {
    /** The pull request the trace's git branch belongs to, ranked by engineering analytics, or null when the trace has no branch, the project has no GitHub source, or no pull request matches. */
    pullRequest: TracePullRequestApi | null
}

export interface TraceSearchMatchApi {
    /** A step whose stored data contains the query. The root's id is the trace id. */
    nodeId: string
    /** How many times the query occurs in the step's stored inputs, outputs, state, tools, name, model, provider and error, ignoring case. Keys of the stored JSON count too. */
    count: number
}

export interface TraceSearchResultsApi {
    /** Occurrences of the query across every matching step. */
    total: number
    /** Matching steps in tree order, the root first. Steps without a match are left out. */
    matches: TraceSearchMatchApi[]
}

export type TraceSummaryStatusEnumApi = (typeof TraceSummaryStatusEnumApi)[keyof typeof TraceSummaryStatusEnumApi]

export const TraceSummaryStatusEnumApi = {
    Pending: 'pending',
    Ready: 'ready',
    Failed: 'failed',
} as const

export interface TraceSummaryItemApi {
    text: string
    /** The step the item refers to, or null when it names none. */
    nodeId: string | null
}

export interface TraceSummaryContentApi {
    title: string
    bullets: TraceSummaryItemApi[]
    /** Details worth a second look, or empty. */
    notes: TraceSummaryItemApi[]
    /** The main steps of the trace as a small text diagram. */
    flow: string
    /** The model that wrote the summary. */
    model: string
    generatedAt: string
}

export type TraceSummaryFailureReasonEnumApi =
    (typeof TraceSummaryFailureReasonEnumApi)[keyof typeof TraceSummaryFailureReasonEnumApi]

export const TraceSummaryFailureReasonEnumApi = {
    TraceNotFound: 'trace_not_found',
    TooLarge: 'too_large',
    Timeout: 'timeout',
    ProviderError: 'provider_error',
    NotApproved: 'not_approved',
    AccessChanged: 'access_changed',
    Error: 'error',
} as const

export interface TraceSummaryFailureApi {
    reason: TraceSummaryFailureReasonEnumApi
    /** Why the summary failed, ready to show to the user. */
    message: string
    /** Whether a new request could succeed; false when it would fail the same way. */
    retryable: boolean
}

export interface TraceSummaryApi {
    /** `pending` while the summary is written, then `ready` or `failed`. */
    status: TraceSummaryStatusEnumApi
    /** The summary when `status` is `ready`, else null. */
    content: TraceSummaryContentApi | null
    /** Why it failed when `status` is `failed`, else null. */
    failure: TraceSummaryFailureApi | null
}

export interface TraceSummaryRequestApi {
    /** Replace a ready summary with a new one. A pending summary is never replaced. */
    regenerate?: boolean
}

export interface TraceAvailabilityRequestApi {
    /**
     * Application and evaluator trace IDs to check without loading trace contents.
     * @minItems 1
     * @maxItems 2
     * @items.maxLength 255
     */
    trace_ids: string[]
}

export interface TraceAvailabilityApi {
    /** Requested trace IDs readable from AI events or the shared events table. */
    available_trace_ids: string[]
}

export type TraceMetricBucketSizeApi = (typeof TraceMetricBucketSizeApi)[keyof typeof TraceMetricBucketSizeApi]

export const TraceMetricBucketSizeApi = {
    Hour: 'hour',
    Day: 'day',
} as const

export type TraceMetricKeyApi = (typeof TraceMetricKeyApi)[keyof typeof TraceMetricKeyApi]

export const TraceMetricKeyApi = {
    Cost: 'cost',
    Users: 'users',
    Sessions: 'sessions',
    Traces: 'traces',
    ErrorRate: 'error_rate',
    P95Latency: 'p95_latency',
} as const

export type TraceMetricChangeUnitApi = (typeof TraceMetricChangeUnitApi)[keyof typeof TraceMetricChangeUnitApi]

export const TraceMetricChangeUnitApi = {
    Percent: 'percent',
    Points: 'points',
    Seconds: 'seconds',
} as const

export type TraceMetricStatusApi = (typeof TraceMetricStatusApi)[keyof typeof TraceMetricStatusApi]

export const TraceMetricStatusApi = {
    Ok: 'ok',
    NotSetUp: 'not_set_up',
} as const

export interface TraceMetricLatencyQuantilesApi {
    /** The median trace latency, in seconds. */
    p50Seconds: number
    /** The 99th percentile trace latency, in seconds. */
    p99Seconds: number
}

export interface TraceMetricTileApi {
    /** The metric this tile shows. */
    key: TraceMetricKeyApi
    /** The metric's display name. */
    label: string
    /** The metric over the date range. Cost is in USD, error rate is a fraction from 0 to 1, p95 latency is in seconds. Null when the range has nothing to compute it from. */
    value: number | null
    /** The metric over the period of the same length right before the date range, or null. */
    previous: number | null
    /** How far the value moved from the previous period, in `changeUnit`. Null when either side is null, or when a percent change has a previous value of zero. */
    change: number | null
    /** The unit of `change`. */
    changeUnit: TraceMetricChangeUnitApi
    /** Whether the change is good or bad news. A rising error rate or p95 latency is `bad` and a falling one `good`. Every other metric, and no change, is `neutral`. */
    changeTone: TraceMetricChangeToneApi
    /** `not_set_up` when the project has traces in the range but none carries the data this metric needs, such as no cost, no latency, no session or no identified user. */
    status: TraceMetricStatusApi
    /** The docs page that explains how to capture this metric. Set only when `status` is `not_set_up`. */
    docsUrl: string | null
    /** The text of the link to `docsUrl`, such as Identify users. Set only when `status` is `not_set_up`. */
    setupLabel: string | null
    /** One line about the value, such as the number of errored traces. Null on the p95 latency tile, which has `latencyQuantiles` instead, and when the range has nothing to compute it from. */
    detail: string | null
    /** The p50 and p99 trace latency over the date range. Set only on the p95 latency tile, and null when the range has no latency. */
    latencyQuantiles: TraceMetricLatencyQuantilesApi | null
    /** The metric over the traces that started in each bucket, in the order of `bucketStarts`. Null where a bucket has nothing to compute it from. */
    series: (number | null)[]
    /** A HogQL query that returns `series`: one row per bucket, with its start in `bucket` and the metric in `value`. Run it as an SQL insight to explore the same numbers. */
    insightQuery: string
}

export interface TraceMetricsApi {
    /** The start of the date range. */
    dateFrom: string
    /** The end of the date range. */
    dateTo: string
    /** The start of the previous period the tiles compare against. */
    previousDateFrom: string
    /** The end of the previous period, which is `dateFrom`. */
    previousDateTo: string
    /** The width of each bucket. */
    bucketSize: TraceMetricBucketSizeApi
    /** The start of each hour or day of the date range in the project's time zone, oldest first, with no gaps. */
    bucketStarts: string[]
    /** Whether the last bucket ends after the date range or after now, so its counts cover only part of it. */
    lastBucketPartial: boolean
    /** One tile for each metric. */
    tiles: TraceMetricTileApi[]
}

export interface TracePageWithBoundsRequestApi {
    /**
     * The IDs of the traces on a page of the list, from 1 to 100. Items come back in this order, once per ID.
     * @minItems 1
     * @maxItems 100
     */
    trace_ids: string[]
    /** The earliest createdAt of the rows on the page. With latest_created_at, it bounds the read of traces older than the AI events retention. */
    earliest_created_at: string
    /** The latest createdAt of the rows on the page. It can't be before earliest_created_at. */
    latest_created_at: string
}

export interface TracePersonItemApi {
    /** The trace the person belongs to. */
    traceId: string
    /** The person the trace ran for, labeled by the project's display name properties or else by their distinct id. Null when the trace is not found or carries no distinct id. */
    person: TracePersonApi | null
}

export interface TracePeopleListApi {
    /** One item per requested trace, in the order requested. */
    items: TracePersonItemApi[]
}

export interface TracePageRequestApi {
    /**
     * The IDs of the traces on a page of the list, from 1 to 100. Items come back in this order, once per ID.
     * @minItems 1
     * @maxItems 100
     */
    trace_ids: string[]
}

export interface TracePreviewApi {
    /** The trace the preview belongs to. */
    traceId: string
    /** The user's message the trace answered, cut at 200 characters. Null when there is nothing to show, or when it could not be read and `inputMissingReason` says why. */
    input: string | null
    /** The trace's answer, cut at 200 characters. Null when there is nothing to show, or when it could not be read and `outputMissingReason` says why. */
    output: string | null
    /** Why `input` is null: `too_large` when the message is too large to preview, `timed_out` when the page ran out of time before reading it. Set only when `input` is null. Null with a null `input` means there is nothing to show. */
    inputMissingReason: TracePreviewMissingReasonApi | null
    /** Why `output` is null: `too_large` when the answer is too large to preview, `timed_out` when the page ran out of time before reading it. Set only when `output` is null. Null with a null `output` means there is nothing to show. */
    outputMissingReason: TracePreviewMissingReasonApi | null
}

export interface TracePreviewListApi {
    /** One preview per requested trace, in the order requested. A trace that is not found previews as nulls. */
    items: TracePreviewApi[]
}

export type TraceSentimentLabelEnumApi = (typeof TraceSentimentLabelEnumApi)[keyof typeof TraceSentimentLabelEnumApi]

export const TraceSentimentLabelEnumApi = {
    Positive: 'positive',
    Neutral: 'neutral',
    Negative: 'negative',
} as const

export interface TraceSentimentApi {
    /** The trace's sentiment, from the average of its latest sentiment result per generation. Neutral when neither positive nor negative beats neutral by a clear margin. */
    label: TraceSentimentLabelEnumApi
    /** The average score of the label, from 0 to 1. */
    score: number
}

export interface TraceSentimentItemApi {
    /** The trace the sentiment belongs to. */
    traceId: string
    /** Null when the trace is not found or has no sentiment result. */
    sentiment: TraceSentimentApi | null
}

export interface TraceSentimentListApi {
    /** One item per requested trace, in the order requested. */
    items: TraceSentimentItemApi[]
}

export interface TraceTurnsRequestApi {
    /**
     * The IDs of the traces to read the turns of, from 1 to 20. Items come back in this order, at most once per ID. A trace with no generation and no trace event is left out.
     * @minItems 1
     * @maxItems 20
     */
    trace_ids: string[]
    /** The earliest createdAt of the rows on the page. With latest_created_at, it bounds the read of traces older than the AI events retention. */
    earliest_created_at: string
    /** The latest createdAt of the traces. It can't be before earliest_created_at, nor more than 30 days after it. */
    latest_created_at: string
}

export interface TraceTurnApi {
    /** What the trace added to the conversation: the user's message and what followed it, without the history earlier turns carry. Null when it could not be read or there is nothing to show. */
    input: TraceMessagesSideApi | TraceJsonSideApi | null
    /** The trace's answer, with the hidden steps that led to it. Null when it could not be read or there is nothing to show. */
    output: TraceMessagesSideApi | TraceJsonSideApi | null
    /** Why `input` is null or cut: `too_large` when part of it is too large to read, `timed_out` when the page ran out of time before reading it. Null with a null `input` means there is nothing to show. */
    inputMissingReason: TracePreviewMissingReasonApi | null
    /** Why `output` is null or cut: `too_large` when part of it is too large to read, `timed_out` when the page ran out of time before reading it. Null with a null `output` means there is nothing to show. */
    outputMissingReason: TracePreviewMissingReasonApi | null
    /** The trace the turn belongs to. */
    traceId: string
}

export interface TraceTurnListApi {
    /** One turn per requested trace that was found, in the order requested. A trace that is not found is left out. */
    items: TraceTurnApi[]
}

export type DatasetJSONValueApi = { [key: string]: unknown } | unknown[] | string | number | boolean

/**
 * JSON object with item metadata.
 */
export type DatasetItemReadApiMetadata = { [key: string]: unknown }

export interface DatasetItemReadApi {
    /** Stable dataset item ID shared by every version. */
    readonly id: string
    /** Dataset that owns the item. */
    readonly dataset: string
    /**
     * Optional caller-owned stable key that cannot be changed.
     * @nullable
     */
    readonly client_item_id: string | null
    readonly version: number
    /** ID of this immutable item version. */
    readonly version_id: string
    /** Dataset revision that introduced this item version. */
    readonly dataset_revision: number
    /** ID of the dataset revision that introduced this item version. */
    readonly dataset_revision_id: string
    readonly archived: boolean
    /** Input supplied to the system under test. */
    readonly input: DatasetJSONValueApi
    /** Optional user-authored expected output. */
    readonly expected_output: DatasetJSONValueApi | null
    /** Optional actual output captured from the source trace. */
    readonly source_output: DatasetJSONValueApi | null
    /** JSON object with item metadata. */
    readonly metadata: DatasetItemReadApiMetadata
    /** @nullable */
    readonly source_trace_id: string | null
    /** @nullable */
    readonly source_event_id: string | null
    /** @nullable */
    readonly source_timestamp: string | null
    /** When the stable item was created. */
    readonly created_at: string
    /**
     * When the item last received a new version.
     * @nullable
     */
    readonly updated_at: string | null
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly created_by_project_key_id: string | null
    /** When this immutable version was created. */
    readonly version_created_at: string
    readonly version_created_by: UserBasicApi | null
    /** @nullable */
    readonly version_created_by_project_key_id: string | null
    /** Project that owns the item. */
    readonly team_id: number
}

export interface PaginatedDatasetItemReadListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: DatasetItemReadApi[]
}

/**
 * Optional JSON object with item metadata.
 */
export type DatasetItemCreateApiMetadata = { [key: string]: unknown }

export interface DatasetItemCreateApi {
    /** Dataset that will own the item. */
    dataset: string
    /**
     * Optional case-sensitive stable key used for idempotent creates. It cannot be changed.
     * @maxLength 255
     * @nullable
     */
    client_item_id?: string | null
    /** Input supplied to the system under test. Any non-null JSON value is accepted. */
    input: DatasetJSONValueApi
    /** Optional user-authored expected output. */
    expected_output?: DatasetJSONValueApi | null
    /** Optional actual output captured from the source trace. */
    source_output?: DatasetJSONValueApi | null
    /** Optional JSON object with item metadata. */
    metadata?: DatasetItemCreateApiMetadata
    /**
     * Trace ID copied from the source event.
     * @maxLength 255
     * @nullable
     */
    source_trace_id?: string | null
    /**
     * Event ID copied from the source trace.
     * @maxLength 255
     * @nullable
     */
    source_event_id?: string | null
    /**
     * Timestamp needed to retrieve the event-backed source trace.
     * @nullable
     */
    source_timestamp?: string | null
}

/**
 * * `dataset_archived` - dataset_archived
 * * `dataset_name_conflict` - dataset_name_conflict
 * * `dataset_item_archived` - dataset_item_archived
 * * `dataset_item_active` - dataset_item_active
 * * `client_item_id_conflict` - client_item_id_conflict
 * * `limit_reached` - limit_reached
 * * `stale_version` - stale_version
 */
export type CodeEnumApi = (typeof CodeEnumApi)[keyof typeof CodeEnumApi]

export const CodeEnumApi = {
    DatasetArchived: 'dataset_archived',
    DatasetNameConflict: 'dataset_name_conflict',
    DatasetItemArchived: 'dataset_item_archived',
    DatasetItemActive: 'dataset_item_active',
    ClientItemIdConflict: 'client_item_id_conflict',
    LimitReached: 'limit_reached',
    StaleVersion: 'stale_version',
} as const

/**
 * * `datasets` - Datasets
 * * `dataset_items` - Dataset Items
 * * `dataset_item_versions` - Dataset Item Versions
 * * `project_dataset_item_versions` - Project Dataset Item Versions
 */
export type DatasetConflictResponseResourceEnumApi =
    (typeof DatasetConflictResponseResourceEnumApi)[keyof typeof DatasetConflictResponseResourceEnumApi]

export const DatasetConflictResponseResourceEnumApi = {
    Datasets: 'datasets',
    DatasetItems: 'dataset_items',
    DatasetItemVersions: 'dataset_item_versions',
    ProjectDatasetItemVersions: 'project_dataset_item_versions',
} as const

export interface DatasetConflictResponseApi {
    /** Stable code identifying why the mutation was rejected.
     *
     * * `dataset_archived` - dataset_archived
     * * `dataset_name_conflict` - dataset_name_conflict
     * * `dataset_item_archived` - dataset_item_archived
     * * `dataset_item_active` - dataset_item_active
     * * `client_item_id_conflict` - client_item_id_conflict
     * * `limit_reached` - limit_reached
     * * `stale_version` - stale_version */
    code: CodeEnumApi
    /** Explanation of how to resolve the conflict. */
    detail: string
    /**
     * Current item version when the conflict concerns an item.
     * @nullable
     */
    current_version?: number | null
    /**
     * Existing item ID when the conflict concerns a client item ID.
     * @nullable
     */
    current_item_id?: string | null
    /** Resource whose configured limit was reached.
     *
     * * `datasets` - Datasets
     * * `dataset_items` - Dataset Items
     * * `dataset_item_versions` - Dataset Item Versions
     * * `project_dataset_item_versions` - Project Dataset Item Versions */
    resource?: DatasetConflictResponseResourceEnumApi
    /** Number of resources that already exist. */
    current_count?: number
    /** Maximum number of resources allowed. */
    limit?: number
}

export interface DatasetItemArchiveApi {
    /**
     * Current item version observed by the caller.
     * @minimum 1
     */
    base_version: number
}

export interface DatasetItemRestoreApi {
    /**
     * Current item version observed by the caller.
     * @minimum 1
     */
    base_version: number
    /**
     * Historical version to copy. Omit to restore the archived version's content.
     * @minimum 1
     * @nullable
     */
    source_version?: number | null
}

/**
 * JSON object with descriptive dataset metadata.
 */
export type DatasetReadApiMetadata = { [key: string]: unknown }

/**
 * Mixin for serializers to add user access control fields
 */
export interface DatasetReadApi {
    readonly id: string
    readonly name: string
    readonly description: string
    /** JSON object with descriptive dataset metadata. */
    readonly metadata: DatasetReadApiMetadata
    /** Project tag names assigned to this resource. */
    readonly tags: readonly string[]
    readonly archived: boolean
    /**
     * Earliest cleanup time if the dataset remains unused.
     * @nullable
     */
    readonly expires_at: string | null
    /** Whether the dataset is within seven days of expiry. */
    readonly expiring_soon: boolean
    /**
     * Latest dataset revision, or null before the first item is added.
     * @nullable
     */
    readonly current_revision: number | null
    /**
     * ID of the latest committed dataset revision.
     * @nullable
     */
    readonly current_revision_id: string | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly created_by_project_key_id: string | null
    /** Project that owns the dataset. */
    readonly team_id: number
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
}

export interface PaginatedDatasetReadListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: DatasetReadApi[]
}

/**
 * Optional JSON object with descriptive dataset metadata.
 */
export type DatasetCreateApiMetadata = { [key: string]: unknown }

export interface DatasetCreateApi {
    /**
     * Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
    /**
     * Dataset name. Names are unique within a project.
     * @maxLength 400
     */
    name: string
    /**
     * Optional description of what the dataset contains.
     * @maxLength 10000
     */
    description?: string
    /** Optional JSON object with descriptive dataset metadata. */
    metadata?: DatasetCreateApiMetadata
}

/**
 * Replacement JSON object for descriptive dataset metadata.
 */
export type PatchedDatasetUpdateApiMetadata = { [key: string]: unknown }

export interface PatchedDatasetUpdateApi {
    /**
     * Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
    /**
     * New dataset name. Names are unique within a project.
     * @maxLength 400
     */
    name?: string
    /**
     * New dataset description.
     * @maxLength 10000
     */
    description?: string
    /** Replacement JSON object for descriptive dataset metadata. */
    metadata?: PatchedDatasetUpdateApiMetadata
}

export interface DatasetExportCreateApi {
    /**
     * Dataset revision to export. Defaults to the latest revision when the export is created.
     * @minimum 1
     */
    revision?: number
}

export interface DatasetExportReadApi {
    /** Export ID used to check status and download the file. */
    readonly id: number
    /** Current export state: pending, complete, or failed. */
    readonly status: ExportStatusEnumApi
    /** Immutable dataset revision included in the export. */
    readonly dataset_revision: number
    /** Generated JSONL filename. */
    readonly filename: string
    /** When the export was requested. */
    readonly created_at: string
    /** When the generated file expires. */
    readonly expires_after: string
    /**
     * Reason the export failed, or null while it is pending or complete.
     * @nullable
     */
    readonly exception: string | null
}

export interface DatasetExportErrorApi {
    /** Why the export cannot be created or downloaded yet. */
    detail: string
}

export interface DatasetExtendRetentionApi {
    /**
     * Revision to extend along with its dataset. Omit to extend only the dataset.
     * @minimum 1
     */
    revision?: number
}

export interface DatasetRetentionEntryApi {
    /** Dataset to open or extend. */
    readonly dataset_id: string
    /** Name of the dataset. */
    readonly dataset_name: string
    /** Whether the dataset is archived. */
    readonly dataset_archived: boolean
    /**
     * Historical revision number, or null for a dataset.
     * @nullable
     */
    readonly revision: number | null
    /**
     * Earliest cleanup time if this dataset or revision remains unused.
     * @nullable
     */
    readonly expires_at: string | null
}

export interface DatasetRevisionReadApi {
    readonly id: string
    /** Dataset this revision belongs to. */
    readonly dataset_id: string
    readonly revision: number
    readonly created_at: string
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly created_by_project_key_id: string | null
    /** Project that owns the revision. */
    readonly team_id: number
    /**
     * Earliest expiry time of this dataset snapshot if unused.
     * @nullable
     */
    readonly expires_at: string | null
    /** Whether this snapshot is within seven days of expiry. */
    readonly expiring_soon: boolean
}

export interface PaginatedDatasetRevisionReadListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: DatasetRevisionReadApi[]
}

export interface DatasetRetentionReadApi {
    /** Accessible active and archived datasets within seven days of expiry. */
    readonly datasets_count: number
    /** Accessible older revisions within seven days of expiry, excluding the latest revision. */
    readonly revisions_count: number
    /** Total expiring entries of the requested kind. */
    readonly count: number
    /** Expiring entries, ordered by earliest cleanup time. */
    readonly results: readonly DatasetRetentionEntryApi[]
}

export interface EvaluationDirectoryApi {
    readonly id: string
    /**
     * Directory name shown in the online evals list.
     * @maxLength 400
     */
    name: string
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** User who created the directory. */
    readonly created_by: UserBasicApi | null
    /** Number of active evaluations in the directory. */
    readonly evaluation_count: number
}

export interface PatchedEvaluationDirectoryApi {
    readonly id?: string
    /**
     * Directory name shown in the online evals list.
     * @maxLength 400
     */
    name?: string
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
    /** User who created the directory. */
    readonly created_by?: UserBasicApi | null
    /** Number of active evaluations in the directory. */
    readonly evaluation_count?: number
}

export interface EvaluationRunRequestApi {
    /** UUID of the evaluation to run. */
    evaluation_id: string
    /** UUID of the $ai_generation event to evaluate. */
    target_event_id: string
    /** ISO 8601 timestamp of the target event (needed for efficient ClickHouse lookup). */
    timestamp: string
    /** Event name. Defaults to '$ai_generation'. */
    event?: string
    /**
     * Distinct ID of the event (optional, improves lookup performance).
     * @nullable
     */
    distinct_id?: string | null
}

export interface EvaluationRunEvaluationApi {
    /** UUID of the evaluation being run. */
    id: string
    /** Display name of the evaluation being run. */
    name: string
}

export interface EvaluationRunResponseApi {
    /** Temporal workflow ID of the enqueued run. */
    workflow_id: string
    /** Workflow status at the time of the response. */
    status: string
    /** Evaluation selected for this run. */
    evaluation: EvaluationRunEvaluationApi
    /** UUID of the event being evaluated. */
    target_event_id: string
}

/**
 * * `scheduled` - Scheduled
 * * `first_visit` - First visit
 * * `manual` - Manual
 */
export type EvalSuggestionRunTriggerEnumApi =
    (typeof EvalSuggestionRunTriggerEnumApi)[keyof typeof EvalSuggestionRunTriggerEnumApi]

export const EvalSuggestionRunTriggerEnumApi = {
    Scheduled: 'scheduled',
    FirstVisit: 'first_visit',
    Manual: 'manual',
} as const

export interface EvalSuggestionRunApi {
    /** Run identifier. */
    readonly id: string
    /** scheduled (weekly), first_visit, or manual.
     *
     * * `scheduled` - Scheduled
     * * `first_visit` - First visit
     * * `manual` - Manual */
    readonly trigger: EvalSuggestionRunTriggerEnumApi
    /** When the run started. */
    readonly created_at: string
    /**
     * When the run published its suggestions.
     * @nullable
     */
    readonly completed_at: string | null
}

/**
 * * `new_hog` - New Hog eval
 * * `new_llm_judge` - New LLM judge
 * * `fix_eval` - Fix an evaluation
 * * `fix_prompt` - Fix a prompt
 */
export type EvalSuggestionKindEnumApi = (typeof EvalSuggestionKindEnumApi)[keyof typeof EvalSuggestionKindEnumApi]

export const EvalSuggestionKindEnumApi = {
    NewHog: 'new_hog',
    NewLlmJudge: 'new_llm_judge',
    FixEval: 'fix_eval',
    FixPrompt: 'fix_prompt',
} as const

/**
 * * `proposed` - Proposed
 * * `accepted` - Accepted
 * * `dismissed` - Dismissed
 * * `expired` - Expired
 */
export type EvalSuggestionStatusEnumApi = (typeof EvalSuggestionStatusEnumApi)[keyof typeof EvalSuggestionStatusEnumApi]

export const EvalSuggestionStatusEnumApi = {
    Proposed: 'proposed',
    Accepted: 'accepted',
    Dismissed: 'dismissed',
    Expired: 'expired',
} as const

export interface EvalSuggestionFilterApi {
    /** Event property the suggested evaluation filters on. */
    key: string
    /** Values that match. Any of them matches. */
    value: string[]
    /** Property filter operator, such as 'exact'. */
    operator: string
    /** Property filter type, such as 'event'. */
    type: string
}

export interface EvalSuggestionEvidenceApi {
    /** Trace that shows the problem. Open it to read the example. */
    trace_id: string
    /** One line on what this trace shows. */
    reason: string
}

/**
 * * `no_runs` - No runs
 * * `one_outcome` - One outcome
 */
export type EvalFixProblemEnumApi = (typeof EvalFixProblemEnumApi)[keyof typeof EvalFixProblemEnumApi]

export const EvalFixProblemEnumApi = {
    NoRuns: 'no_runs',
    OneOutcome: 'one_outcome',
} as const

/**
 * * `not_relevant` - Not relevant
 * * `already_covered` - Already covered
 * * `too_noisy` - Too noisy
 * * `fixed_cause` - Fixed the cause
 */
export type EvalSuggestionDismissReasonEnumApi =
    (typeof EvalSuggestionDismissReasonEnumApi)[keyof typeof EvalSuggestionDismissReasonEnumApi]

export const EvalSuggestionDismissReasonEnumApi = {
    NotRelevant: 'not_relevant',
    AlreadyCovered: 'already_covered',
    TooNoisy: 'too_noisy',
    FixedCause: 'fixed_cause',
} as const

/**
 * For new_hog and new_llm_judge: the evaluation create input (name, description, evaluation_type, evaluation_config, output_type, output_config, target), without conditions, which accept builds from `filters` and `rollout_percentage`. For fix_eval: the update body apply_fix applies to the target evaluation, or {} when the evaluation needs a manual fix. For fix_prompt: the check's name and description, and prompt_name when one managed prompt holds the rule.
 */
export type EvalSuggestionApiDraft = { [key: string]: unknown }

export interface EvalSuggestionApi {
    /** Suggestion identifier. */
    readonly id: string
    /** new_hog: a Hog check, measured on a sample. new_llm_judge: an LLM judge that possibly applies, with examples. fix_eval: an existing evaluation that matches nothing or gives inconsistent results. fix_prompt: a rule the prompt sets that most sampled calls break, which a prompt change fixes and an evaluation cannot; it has no evaluation to accept.
     *
     * * `new_hog` - New Hog eval
     * * `new_llm_judge` - New LLM judge
     * * `fix_eval` - Fix an evaluation
     * * `fix_prompt` - Fix a prompt */
    readonly kind: EvalSuggestionKindEnumApi
    /** proposed until someone accepts or dismisses it.
     *
     * * `proposed` - Proposed
     * * `accepted` - Accepted
     * * `dismissed` - Dismissed
     * * `expired` - Expired */
    readonly status: EvalSuggestionStatusEnumApi
    /** False for a fix_eval whose evaluation is gone or changed after the run, so its patch would undo that change. Always true for other kinds. */
    readonly applies: boolean
    /** Catalog template or adapted check the suggestion comes from. Empty for fix_eval. */
    readonly template_key: string
    /** A short, stable name for the issue, such as 'Tool or model calls that never succeed'. For fix_eval, the condition observed on the evaluation. It carries no counts; `observation` does. */
    readonly headline: string
    /** One sentence on what the evaluation flags and where it applies, starting with 'Flags'. For fix_eval and fix_prompt, what was observed and the next step. */
    readonly outcome: string
    /** Why the issue matters for the project's users, or empty when nothing supports it. */
    readonly reason: string
    /** What the sample showed, such as '9 of 27 sampled generations flagged', or empty when nothing was measured. */
    readonly observation: string
    /** Where the observation came from, such as 'Sampled from the last 7 days'. */
    readonly observation_scope: string
    /** For new_hog and new_llm_judge: the evaluation create input (name, description, evaluation_type, evaluation_config, output_type, output_config, target), without conditions, which accept builds from `filters` and `rollout_percentage`. For fix_eval: the update body apply_fix applies to the target evaluation, or {} when the evaluation needs a manual fix. For fix_prompt: the check's name and description, and prompt_name when one managed prompt holds the rule. */
    readonly draft: EvalSuggestionApiDraft
    /** Property filters the suggested evaluation runs on. Empty means all AI traffic. */
    readonly filters: readonly EvalSuggestionFilterApi[]
    /** Percentage (0-100) of matching units the evaluation runs on. */
    readonly rollout_percentage: number
    /**
     * Share (0-1) of sampled traces or generations, per the draft's target, that fail the check. Null when nothing measured it.
     * @nullable
     */
    readonly measured_failure_rate: number | null
    /**
     * Traces or generations, per the draft's target, that the failure rate was measured on. Null when there is no rate.
     * @nullable
     */
    readonly sample_size: number | null
    /** Up to 5 example traces, each with a one-line reason. */
    readonly evidence: readonly EvalSuggestionEvidenceApi[]
    /**
     * Runs a week at the suggested rollout, for judges.
     * @nullable
     */
    readonly estimated_weekly_runs: number | null
    /**
     * Estimated weekly cost in USD on the project's own provider key, for judges. Null when unknown.
     * @nullable
     */
    readonly estimated_weekly_cost_usd: number | null
    /** Model the weekly cost assumes, for LLM judges. Empty for Hog checks and fixes. */
    readonly judge_model: string
    /**
     * Evaluation that accepting this suggestion created.
     * @nullable
     */
    readonly created_evaluation: string | null
    /**
     * Evaluation a fix_eval suggestion repairs.
     * @nullable
     */
    readonly target_evaluation: string | null
    /**
     * Name of the evaluation a fix_eval suggestion repairs.
     * @nullable
     */
    readonly target_evaluation_name: string | null
    /** What a fix_eval suggestion found. no_runs: the evaluation ran nothing in the lookback. one_outcome: it returned the same result and reasoning almost every time. Null for other kinds.
     *
     * * `no_runs` - No runs
     * * `one_outcome` - One outcome */
    readonly fix_problem: EvalFixProblemEnumApi | null
    /**
     * Existing evaluation that may already cover this suggestion.
     * @nullable
     */
    readonly similar_evaluation: string | null
    /**
     * Name of an existing evaluation that may already cover this suggestion.
     * @nullable
     */
    readonly similar_evaluation_name: string | null
    /** Reason given when the suggestion was dismissed, if any.
     *
     * * `not_relevant` - Not relevant
     * * `already_covered` - Already covered
     * * `too_noisy` - Too noisy
     * * `fixed_cause` - Fixed the cause */
    readonly dismiss_reason: EvalSuggestionDismissReasonEnumApi | null
    /** When the run that produced the suggestion published it. */
    readonly created_at: string
}

export interface EvalSuggestionListApi {
    /** The latest completed run, which the suggestions come from. Null before the first one. */
    run: EvalSuggestionRunApi | null
    /** True while a run for this project is in progress. */
    pending: boolean
    /** Open suggestions of the latest run, best first. At most 3. */
    results: EvalSuggestionApi[]
}

export interface EvalSuggestionAcceptApi {
    /** The accepted suggestion. */
    suggestion: EvalSuggestionApi
    /** The evaluation the suggestion created, enabled. */
    evaluation_id: string
    /**
     * Backfill that runs the new evaluation on recent data. Null when recent data holds no matching unit.
     * @nullable
     */
    backfill_id: string | null
    /**
     * Units the backfill evaluates: at most 500 for a Hog check and 50 for a judge.
     * @nullable
     */
    backfill_units: number | null
}

/**
 * * `generation` - Generation
 * * `trace` - Trace
 * * `session` - Session
 */
export type EvaluationTargetEnumApi = (typeof EvaluationTargetEnumApi)[keyof typeof EvaluationTargetEnumApi]

export const EvaluationTargetEnumApi = {
    Generation: 'generation',
    Trace: 'trace',
    Session: 'session',
} as const

export interface EvalSuggestionEstimateApi {
    /** What one unit is: a generation, a trace, or a session.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target: EvaluationTargetEnumApi
    /** Units accept would evaluate on recent data. */
    units: number
    /**
     * Start of the recent window accept covers.
     * @nullable
     */
    window_start: string | null
    /**
     * End of the recent window accept covers.
     * @nullable
     */
    window_end: string | null
    /**
     * Model a judge runs on: the default for the project's active key. Null for Hog checks.
     * @nullable
     */
    judge_model: string | null
    /**
     * units x input tokens one judge run reads x the input price of the model accept uses, in USD. 0 for Hog checks, null when the price or token count is unknown.
     * @nullable
     */
    estimated_cost_usd: number | null
}

export interface EvalSuggestionDismissApi {
    /** Optional reason: not_relevant, already_covered, too_noisy, or fixed_cause.
     *
     * * `not_relevant` - Not relevant
     * * `already_covered` - Already covered
     * * `too_noisy` - Too noisy
     * * `fixed_cause` - Fixed the cause */
    reason?: EvalSuggestionDismissReasonEnumApi | null
}

export interface EvalSuggestionSettingsApi {
    /** Whether the project gets suggestions. While false, the list returns none and the weekly run skips the project. */
    enabled: boolean
}

export interface PatchedEvalSuggestionSettingsApi {
    /** Whether the project gets suggestions. While false, the list returns none and the weekly run skips the project. */
    enabled?: boolean
}

/**
 * * `active` - Active
 * * `paused` - Paused
 * * `error` - Error
 */
export type EvaluationStatusEnumApi = (typeof EvaluationStatusEnumApi)[keyof typeof EvaluationStatusEnumApi]

export const EvaluationStatusEnumApi = {
    Active: 'active',
    Paused: 'paused',
    Error: 'error',
} as const

/**
 * * `provider_key_required` - No provider API key configured
 * * `provider_key_deleted` - Provider API key was deleted
 * * `no_default_model` - No default model available for the selected provider
 * * `provider_key_invalid` - Provider API key is invalid
 * * `provider_key_permission_denied` - Provider API key lacks model access
 * * `provider_key_quota_exceeded` - Provider API key quota exceeded
 * * `provider_key_rate_limited` - Provider API key is rate limited
 * * `model_not_found` - Model not found
 * * `model_not_supported` - Model does not support chat completions
 * * `hog_error` - Hog evaluation code failed
 */
export type EvaluationStatusReasonEnumApi =
    (typeof EvaluationStatusReasonEnumApi)[keyof typeof EvaluationStatusReasonEnumApi]

export const EvaluationStatusReasonEnumApi = {
    ProviderKeyRequired: 'provider_key_required',
    ProviderKeyDeleted: 'provider_key_deleted',
    NoDefaultModel: 'no_default_model',
    ProviderKeyInvalid: 'provider_key_invalid',
    ProviderKeyPermissionDenied: 'provider_key_permission_denied',
    ProviderKeyQuotaExceeded: 'provider_key_quota_exceeded',
    ProviderKeyRateLimited: 'provider_key_rate_limited',
    ModelNotFound: 'model_not_found',
    ModelNotSupported: 'model_not_supported',
    HogError: 'hog_error',
} as const

/**
 * * `llm_judge` - LLM as a judge
 * * `hog` - Hog
 * * `sentiment` - Sentiment analysis
 */
export type EvaluationTypeEnumApi = (typeof EvaluationTypeEnumApi)[keyof typeof EvaluationTypeEnumApi]

export const EvaluationTypeEnumApi = {
    LlmJudge: 'llm_judge',
    Hog: 'hog',
    Sentiment: 'sentiment',
} as const

/**
 * * `boolean` - Boolean (Pass/Fail)
 * * `numeric` - Numeric
 * * `categorical` - Categorical
 * * `sentiment` - Sentiment
 */
export type OutputTypeEnumApi = (typeof OutputTypeEnumApi)[keyof typeof OutputTypeEnumApi]

export const OutputTypeEnumApi = {
    Boolean: 'boolean',
    Numeric: 'numeric',
    Categorical: 'categorical',
    Sentiment: 'sentiment',
} as const

/**
 * Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.
 */
export type EvaluationApiOutputConfigSelectionMode =
    (typeof EvaluationApiOutputConfigSelectionMode)[keyof typeof EvaluationApiOutputConfigSelectionMode]

export const EvaluationApiOutputConfigSelectionMode = {
    Single: 'single',
    Multiple: 'multiple',
} as const

export type EvaluationConditionApiPropertiesItem = { [key: string]: unknown }

/**
 * A trigger condition set controlling which generations an evaluation runs on.
 */
export interface EvaluationConditionApi {
    /**
     * Stable identifier for this condition set.
     * @maxLength 100
     */
    id: string
    /**
     * Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.
     * @minimum 0
     * @maximum 100
     */
    rollout_percentage?: number
    /** Property filters (event or person) that scope which generations match this condition set. */
    properties?: EvaluationConditionApiPropertiesItem[]
}

/**
 * 'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'.
 */
export type EvaluationApiTargetConfigStrategy =
    (typeof EvaluationApiTargetConfigStrategy)[keyof typeof EvaluationApiTargetConfigStrategy]

export const EvaluationApiTargetConfigStrategy = {
    FixedWindow: 'fixed_window',
    Inactivity: 'inactivity',
} as const

/**
 * * `openai` - Openai
 * * `anthropic` - Anthropic
 * * `gemini` - Gemini
 * * `openrouter` - Openrouter
 * * `fireworks` - Fireworks
 * * `azure_openai` - Azure OpenAI
 * * `together_ai` - Together AI
 * * `minimax` - MiniMax
 * * `system_one` - System One
 * * `openai_compatible` - OpenAI-compatible
 */
export type LLMProviderEnumApi = (typeof LLMProviderEnumApi)[keyof typeof LLMProviderEnumApi]

export const LLMProviderEnumApi = {
    Openai: 'openai',
    Anthropic: 'anthropic',
    Gemini: 'gemini',
    Openrouter: 'openrouter',
    Fireworks: 'fireworks',
    AzureOpenai: 'azure_openai',
    TogetherAi: 'together_ai',
    Minimax: 'minimax',
    SystemOne: 'system_one',
    OpenaiCompatible: 'openai_compatible',
} as const

/**
 * Nested serializer for model configuration.
 */
export interface ModelConfigurationApi {
    provider: LLMProviderEnumApi
    /** @maxLength 100 */
    model: string
    /**
     * Optional team provider key to run this evaluation with; it must use the same provider. May be null when no key is pinned or after the selected key is removed.
     * @nullable
     */
    provider_key_id?: string | null
    /** @nullable */
    readonly provider_key_name: string | null
}

/**
 * Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}.
 */
export type EvaluationApiEvaluationConfig =
    | {
          /**
           * Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.
           * @minLength 1
           */
          prompt: string
          /**
           * Judge method. Omit to keep the saved method; null restores automatic routing.
           * @nullable
           */
          judge_method?: 'llm' | 'decision' | null
          /** Set to false to judge text only. */
          include_media?: boolean
          /**
           * How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default.
           * @nullable
           */
          reasoning_level?: 'minimal' | 'low' | 'medium' | 'high' | null
      }
    | {
          /**
           * Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N/A. Output settings determine which boolean counts as a failure.
           * @minLength 1
           */
          source: string
      }
    | {
          /** Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents. */
          source?: 'user_messages'
      }

export type EvaluationApiOutputConfigOptionsItem = {
    /**
     * Stable category key.
     * @minLength 1
     * @maxLength 128
     * @pattern ^[a-z0-9]+(?:[_-][a-z0-9]+)*$
     */
    key: string
    /**
     * Category display label.
     * @minLength 1
     * @maxLength 256
     */
    label: string
}

/**
 * Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.
 */
export type EvaluationApiOutputConfigPassingRule =
    | {
          /** Pass at or above (gte), or at or below (lte), the threshold. */
          operator: 'gte' | 'lte'
          /** Finite passing threshold within any configured score bounds. */
          threshold: number
      }
    | {
          /** Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes. */
          categories: string[]
      }
    | null

/**
 * Output config. For 'boolean' output_type: {allows_na} to permit N/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min/max/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}.
 */
export type EvaluationApiOutputConfig = {
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /** Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail. */
    true_is_failure?: boolean
    /**
     * Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    decision_threshold?: number | null
    /**
     * Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.
     * @nullable
     */
    min?: number | null
    /**
     * Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.
     * @nullable
     */
    max?: number | null
    /**
     * Optional positive input increment. Does not round evaluation results.
     * @minimum 0
     * @exclusiveMinimum true
     * @nullable
     */
    step?: number | null
    /**
     * Categorical output options. Keys identify stored results; labels are displayed to users.
     * @minItems 1
     * @maxItems 100
     */
    options?: EvaluationApiOutputConfigOptionsItem[]
    /** Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single. */
    selection_mode?: EvaluationApiOutputConfigSelectionMode
    /** Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule. */
    passing_rule?: EvaluationApiOutputConfigPassingRule
}

/**
 * Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`.
 */
export type EvaluationApiTargetConfig = {
    /** 'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'. */
    strategy?: EvaluationApiTargetConfigStrategy
    /**
     * fixed_window only. Seconds to wait after the first matching generation before evaluating the whole unit. Captured when the run is scheduled — editing it does not change runs already in flight. The accepted range depends on `target`: 10–7200 for 'trace', 10–604800 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 10
     * @maximum 604800
     */
    window_seconds?: number
    /**
     * inactivity only. Seconds without new activity before the unit counts as settled. The accepted range depends on `target`: 10–1800 for 'trace', 10–86400 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 10
     * @maximum 86400
     */
    quiet_period_seconds?: number
    /**
     * inactivity only. Hard cap in seconds on the total wait from the first matching generation, even if the unit stays active. Must be at least quiet_period_seconds. The accepted range depends on `target`: 60–7200 for 'trace', 60–604800 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 60
     * @maximum 604800
     */
    max_age_seconds?: number
}

/**
 * An evaluation that scores LLM generations, traces, or sessions.
 */
export interface EvaluationApi {
    readonly id: string
    /**
     * Name of the evaluation.
     * @maxLength 400
     */
    name: string
    /** Optional description of what this evaluation checks. */
    description?: string
    /**
     * Directory containing the evaluation. Pass null to move the evaluation to the top level.
     * @nullable
     */
    directory_id?: string | null
    /** Whether the evaluation runs automatically on new $ai_generation events. */
    enabled?: boolean
    readonly status: EvaluationStatusEnumApi
    readonly status_reason: EvaluationStatusReasonEnumApi | null
    /**
     * Additional detail for the current system-disabled status. This is only populated when the detail is safe to show in the evaluation UI.
     * @nullable
     */
    readonly status_reason_detail: string | null
    /** 'llm_judge' uses an LLM to score outputs against a prompt; 'hog' runs deterministic Hog code; 'sentiment' classifies user-message sentiment (trained on English, so use 'llm_judge' for multilingual agents).
     *
     * * `llm_judge` - LLM as a judge
     * * `hog` - Hog
     * * `sentiment` - Sentiment analysis */
    evaluation_type: EvaluationTypeEnumApi
    /** Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}. */
    evaluation_config?: EvaluationApiEvaluationConfig
    /** Output format: 'boolean', 'numeric' for a finite score, 'categorical' for category keys, or 'sentiment' for sentiment analysis.
     *
     * * `boolean` - Boolean (Pass/Fail)
     * * `numeric` - Numeric
     * * `categorical` - Categorical
     * * `sentiment` - Sentiment */
    output_type: OutputTypeEnumApi
    /** Output config. For 'boolean' output_type: {allows_na} to permit N/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min/max/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}. */
    output_config?: EvaluationApiOutputConfig
    /** Trigger conditions that filter which events are evaluated. OR between condition sets, AND within each. Each set is {id, rollout_percentage, properties[]} — `rollout_percentage` (0-100, defaults to 100) is the sampling field the dispatcher reads. */
    conditions?: EvaluationConditionApi[]
    /** What the evaluation runs on. 'generation' evaluates each matching $ai_generation event individually. 'trace' evaluates the whole trace once and 'session' the whole $ai_session_id session once: the first matching generation schedules a run that waits for the unit to settle, then evaluates all of its events together. Condition filters still match individual generations — a unit is evaluated when any of its generations matches, and sampling applies per unit. A 'session' evaluation only fires for generations that carry $ai_session_id. When and how the run fires is controlled by target_config's settle strategy.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target?: EvaluationTargetEnumApi
    /** Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`. */
    target_config?: EvaluationApiTargetConfig
    /** Provider and model for an llm_judge evaluation. Required when creating or switching to llm_judge. To add or replace a model, provide both provider and model. On an existing configured llm_judge, omit this field to keep the current model; null is rejected. When switching an llm_judge to hog or sentiment, set this field to null. Legacy llm_judge evaluations without a model remain editable without adding one. The nested provider_key_id may be null. */
    model_configuration?: ModelConfigurationApi | null
    readonly created_at: string
    readonly updated_at: string
    /** User who created the evaluation. */
    readonly created_by: UserBasicApi | null
    /** Set to true to soft-delete the evaluation. */
    deleted?: boolean
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level: string | null
}

export interface PaginatedEvaluationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: EvaluationApi[]
}

/**
 * * `running` - Running
 * * `completed` - Completed
 * * `cancelled` - Cancelled
 * * `interrupted` - Interrupted
 */
export type EvaluationBackfillStatusEnumApi =
    (typeof EvaluationBackfillStatusEnumApi)[keyof typeof EvaluationBackfillStatusEnumApi]

export const EvaluationBackfillStatusEnumApi = {
    Running: 'running',
    Completed: 'completed',
    Cancelled: 'cancelled',
    Interrupted: 'interrupted',
} as const

export type EvaluationBackfillConditionApiPropertiesItem = { [key: string]: unknown }

/**
 * One condition set as it was frozen onto the backfill: no id, no compiled bytecode.
 */
export interface EvaluationBackfillConditionApi {
    /** Property filters (event or person) that scope which units match this condition set. */
    properties?: EvaluationBackfillConditionApiPropertiesItem[]
    /** Percentage (0-100) of matching units sampled for this condition set. */
    rollout_percentage?: number
}

export interface EvaluationBackfillApi {
    /** Backfill identifier. */
    readonly id: string
    /** Running, completed, interrupted by an error, or cancelled by a user.
     *
     * * `running` - Running
     * * `completed` - Completed
     * * `cancelled` - Cancelled
     * * `interrupted` - Interrupted */
    readonly status: EvaluationBackfillStatusEnumApi
    /** Reason an interrupted backfill stopped; empty otherwise. */
    readonly status_reason: string
    /** What one unit is, frozen at creation: a generation, a trace, or a session.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    readonly target: EvaluationTargetEnumApi
    /** Inclusive start of the window, by unit timestamp. */
    readonly window_start: string
    /** Exclusive end of the window. */
    readonly window_end: string
    /** Condition sets frozen at creation, so an edit to the evaluation does not change this run. */
    readonly conditions: readonly EvaluationBackfillConditionApi[]
    /** Whether units with an existing result are evaluated again. */
    readonly rerun_existing: boolean
    /**
     * Most units this backfill evaluates, for a capped preview such as an accepted eval suggestion. Null means no cap.
     * @nullable
     */
    readonly max_units: number | null
    /** Units matched at creation. Units that land in the window later can take dispatched_count and skipped_count past it. */
    readonly total_count: number
    /** Units the backfill has started an evaluation for so far. */
    readonly dispatched_count: number
    /**
     * Evaluations that finished with a verdict. Null for legacy runs.
     * @nullable
     */
    readonly completed_count: number | null
    /** Evaluations that finished with a recorded skip instead of a verdict. */
    readonly evaluation_skipped_count: number
    /** Units the live path had already covered, so nothing was dispatched. */
    readonly skipped_count: number
    /** Units whose evaluation failed to start or finish. Legacy runs only counted start failures. */
    readonly failed_count: number
    /**
     * Units left to retry after completion. Legacy runs estimated this before evaluations finished.
     * @nullable
     */
    readonly remaining_count: number | null
    /** User who started the backfill. */
    readonly created_by: UserBasicApi | null
    /** When the backfill was created. */
    readonly created_at: string
    /**
     * When the backfill reached a terminal status; null while it runs.
     * @nullable
     */
    readonly finished_at: string | null
}

export interface PaginatedEvaluationBackfillListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: EvaluationBackfillApi[]
}

export interface EvaluationBackfillRequestApi {
    /** Inclusive start of the window, by unit timestamp. */
    window_start: string
    /** Exclusive end of the window. Values in the future are clamped to now. */
    window_end: string
    /** Condition sets to match. Defaults to the evaluation's own condition sets. */
    conditions?: EvaluationConditionApi[]
    /** Evaluate units again even when this evaluation already has a result for them. */
    rerun_existing?: boolean
}

export interface EvaluationBackfillEstimateApi {
    /** Units that would be evaluated. */
    total_units: number
    /** Units in the range this evaluation has already judged. They are excluded from total_units unless rerun_existing is set. */
    already_evaluated_units: number
    /** What one unit is: a generation, a trace, or a session.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    unit: EvaluationTargetEnumApi
    /** Window start after clamping. */
    window_start: string
    /** Window end after clamping. */
    window_end: string
}

/**
 * Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}.
 */
export type PatchedEvaluationApiEvaluationConfig =
    | {
          /**
           * Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.
           * @minLength 1
           */
          prompt: string
          /**
           * Judge method. Omit to keep the saved method; null restores automatic routing.
           * @nullable
           */
          judge_method?: 'llm' | 'decision' | null
          /** Set to false to judge text only. */
          include_media?: boolean
          /**
           * How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default.
           * @nullable
           */
          reasoning_level?: 'minimal' | 'low' | 'medium' | 'high' | null
      }
    | {
          /**
           * Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N/A. Output settings determine which boolean counts as a failure.
           * @minLength 1
           */
          source: string
      }
    | {
          /** Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents. */
          source?: 'user_messages'
      }

export type PatchedEvaluationApiOutputConfigOptionsItem = {
    /**
     * Stable category key.
     * @minLength 1
     * @maxLength 128
     * @pattern ^[a-z0-9]+(?:[_-][a-z0-9]+)*$
     */
    key: string
    /**
     * Category display label.
     * @minLength 1
     * @maxLength 256
     */
    label: string
}

/**
 * Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.
 */
export type PatchedEvaluationApiOutputConfigSelectionMode =
    (typeof PatchedEvaluationApiOutputConfigSelectionMode)[keyof typeof PatchedEvaluationApiOutputConfigSelectionMode]

export const PatchedEvaluationApiOutputConfigSelectionMode = {
    Single: 'single',
    Multiple: 'multiple',
} as const

/**
 * Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.
 */
export type PatchedEvaluationApiOutputConfigPassingRule =
    | {
          /** Pass at or above (gte), or at or below (lte), the threshold. */
          operator: 'gte' | 'lte'
          /** Finite passing threshold within any configured score bounds. */
          threshold: number
      }
    | {
          /** Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes. */
          categories: string[]
      }
    | null

/**
 * Output config. For 'boolean' output_type: {allows_na} to permit N/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min/max/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}.
 */
export type PatchedEvaluationApiOutputConfig = {
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /** Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail. */
    true_is_failure?: boolean
    /**
     * Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    decision_threshold?: number | null
    /**
     * Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.
     * @nullable
     */
    min?: number | null
    /**
     * Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.
     * @nullable
     */
    max?: number | null
    /**
     * Optional positive input increment. Does not round evaluation results.
     * @minimum 0
     * @exclusiveMinimum true
     * @nullable
     */
    step?: number | null
    /**
     * Categorical output options. Keys identify stored results; labels are displayed to users.
     * @minItems 1
     * @maxItems 100
     */
    options?: PatchedEvaluationApiOutputConfigOptionsItem[]
    /** Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single. */
    selection_mode?: PatchedEvaluationApiOutputConfigSelectionMode
    /** Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule. */
    passing_rule?: PatchedEvaluationApiOutputConfigPassingRule
}

/**
 * 'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'.
 */
export type PatchedEvaluationApiTargetConfigStrategy =
    (typeof PatchedEvaluationApiTargetConfigStrategy)[keyof typeof PatchedEvaluationApiTargetConfigStrategy]

export const PatchedEvaluationApiTargetConfigStrategy = {
    FixedWindow: 'fixed_window',
    Inactivity: 'inactivity',
} as const

/**
 * Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`.
 */
export type PatchedEvaluationApiTargetConfig = {
    /** 'fixed_window' waits a fixed window after the first matching generation, then evaluates. 'inactivity' evaluates once the unit has had no new activity for the quiet period. Omit it to use the target's default: 'fixed_window' for 'trace', 'inactivity' for 'session'. */
    strategy?: PatchedEvaluationApiTargetConfigStrategy
    /**
     * fixed_window only. Seconds to wait after the first matching generation before evaluating the whole unit. Captured when the run is scheduled — editing it does not change runs already in flight. The accepted range depends on `target`: 10–7200 for 'trace', 10–604800 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 10
     * @maximum 604800
     */
    window_seconds?: number
    /**
     * inactivity only. Seconds without new activity before the unit counts as settled. The accepted range depends on `target`: 10–1800 for 'trace', 10–86400 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 10
     * @maximum 86400
     */
    quiet_period_seconds?: number
    /**
     * inactivity only. Hard cap in seconds on the total wait from the first matching generation, even if the unit stays active. Must be at least quiet_period_seconds. The accepted range depends on `target`: 60–7200 for 'trace', 60–604800 for 'session'. The default also depends on `target`; see the field-level help_text.
     * @minimum 60
     * @maximum 604800
     */
    max_age_seconds?: number
}

/**
 * An evaluation that scores LLM generations, traces, or sessions.
 */
export interface PatchedEvaluationApi {
    readonly id?: string
    /**
     * Name of the evaluation.
     * @maxLength 400
     */
    name?: string
    /** Optional description of what this evaluation checks. */
    description?: string
    /**
     * Directory containing the evaluation. Pass null to move the evaluation to the top level.
     * @nullable
     */
    directory_id?: string | null
    /** Whether the evaluation runs automatically on new $ai_generation events. */
    enabled?: boolean
    readonly status?: EvaluationStatusEnumApi
    readonly status_reason?: EvaluationStatusReasonEnumApi | null
    /**
     * Additional detail for the current system-disabled status. This is only populated when the detail is safe to show in the evaluation UI.
     * @nullable
     */
    readonly status_reason_detail?: string | null
    /** 'llm_judge' uses an LLM to score outputs against a prompt; 'hog' runs deterministic Hog code; 'sentiment' classifies user-message sentiment (trained on English, so use 'llm_judge' for multilingual agents).
     *
     * * `llm_judge` - LLM as a judge
     * * `hog` - Hog
     * * `sentiment` - Sentiment analysis */
    evaluation_type?: EvaluationTypeEnumApi
    /** Configuration dict. For 'llm_judge': {prompt}; for 'hog': {source}; for 'sentiment': {source: 'user_messages'}. */
    evaluation_config?: PatchedEvaluationApiEvaluationConfig
    /** Output format: 'boolean', 'numeric' for a finite score, 'categorical' for category keys, or 'sentiment' for sentiment analysis.
     *
     * * `boolean` - Boolean (Pass/Fail)
     * * `numeric` - Numeric
     * * `categorical` - Categorical
     * * `sentiment` - Sentiment */
    output_type?: OutputTypeEnumApi
    /** Output config. For 'boolean' output_type: {allows_na} to permit N/A results, and {true_is_failure} to declare that a true result means the evaluation found a problem. For boolean decision-model judges, decision_threshold is a probability from 0 to 1 (default 0.5). For 'numeric': only min/max/step, allows_na, and passing_rule {operator: 'gte'|'lte', threshold}. For 'categorical': options [{key, label}], selection_mode (single or multiple), allows_na, and optional passing_rule {categories: [key]}. Do not send true_is_failure for numeric or categorical output. For 'sentiment': {}. */
    output_config?: PatchedEvaluationApiOutputConfig
    /** Trigger conditions that filter which events are evaluated. OR between condition sets, AND within each. Each set is {id, rollout_percentage, properties[]} — `rollout_percentage` (0-100, defaults to 100) is the sampling field the dispatcher reads. */
    conditions?: EvaluationConditionApi[]
    /** What the evaluation runs on. 'generation' evaluates each matching $ai_generation event individually. 'trace' evaluates the whole trace once and 'session' the whole $ai_session_id session once: the first matching generation schedules a run that waits for the unit to settle, then evaluates all of its events together. Condition filters still match individual generations — a unit is evaluated when any of its generations matches, and sampling applies per unit. A 'session' evaluation only fires for generations that carry $ai_session_id. When and how the run fires is controlled by target_config's settle strategy.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target?: EvaluationTargetEnumApi
    /** Target-specific config. Send {} or omit it for 'generation'. For 'trace' and 'session' targets: a settle config, either 'fixed_window' {window_seconds} or 'inactivity' {quiet_period_seconds, max_age_seconds}. Omit `strategy` to use the target's default. The server fills in any other field you omit, using per-target defaults, and the accepted bounds also depend on `target`. */
    target_config?: PatchedEvaluationApiTargetConfig
    /** Provider and model for an llm_judge evaluation. Required when creating or switching to llm_judge. To add or replace a model, provide both provider and model. On an existing configured llm_judge, omit this field to keep the current model; null is rejected. When switching an llm_judge to hog or sentiment, set this field to null. Legacy llm_judge evaluations without a model remain editable without adding one. The nested provider_key_id may be null. */
    model_configuration?: ModelConfigurationApi | null
    readonly created_at?: string
    readonly updated_at?: string
    /** User who created the evaluation. */
    readonly created_by?: UserBasicApi | null
    /** Set to true to soft-delete the evaluation. */
    deleted?: boolean
    /**
     * The effective access level the user has for this object
     * @nullable
     */
    readonly user_access_level?: string | null
}

/**
 * not_applicable when the evaluator found the run does not apply. Null when the evaluation has no passing rule, or the run was not graded by it.
 */
export type EvaluationRunApiOutcome = (typeof EvaluationRunApiOutcome)[keyof typeof EvaluationRunApiOutcome] | null

export const EvaluationRunApiOutcome = {
    Passed: 'passed',
    Failed: 'failed',
    NotApplicable: 'not_applicable',
} as const

export interface EvaluationRunApi {
    timestamp: string
    /** not_applicable when the evaluator found the run does not apply. Null when the evaluation has no passing rule, or the run was not graded by it. */
    outcome: EvaluationRunApiOutcome
    /** The evaluator's reasoning, cut to about 1,000 characters. */
    reasoning: string | null
    /** The generation the run graded. Null for trace and session runs. */
    targetEventId: string | null
    traceId: string | null
    /** The score a numeric run gave. Null for other runs. */
    score: number | null
    /** The category keys a categorical run chose. Empty for other runs. */
    categories: string[]
    /** The label a sentiment run gave. Null for other runs. */
    sentiment: string | null
}

export interface EvaluationRunsApi {
    /** Newest first. */
    results: EvaluationRunApi[]
}

export interface ScoreScaleApi {
    min: number
    max: number
}

export interface ScoreBucketApi {
    label: string
    count: number
}

export interface ScoreHistogramApi {
    scale: ScoreScaleApi
    /** One bucket per integer on a small integer scale, else ten equal buckets across the scale. */
    buckets: ScoreBucketApi[]
}

export type EvaluationsOverviewIntervalEnumApi =
    (typeof EvaluationsOverviewIntervalEnumApi)[keyof typeof EvaluationsOverviewIntervalEnumApi]

export const EvaluationsOverviewIntervalEnumApi = {
    Hour: 'hour',
    Day: 'day',
} as const

export interface PassFailCountsApi {
    passed: number
    failed: number
}

export interface ScoreDistributionApi {
    mean: number
    /** The configured score bounds, or null when the evaluation sets none. */
    scale: ScoreScaleApi | null
}

export interface PassRateSummaryApi {
    kind: 'pass_rate'
    passed: number
    failed: number
    /** Counts in the previous period, or null when it graded too few to compare. */
    previous: PassFailCountsApi | null
    /** The score of numeric evaluations with a passing rule. */
    score: ScoreDistributionApi | null
}

export interface ScoreSummaryApi {
    kind: 'score'
    /** Null when the current period scored nothing. */
    score: ScoreDistributionApi | null
    previousMean: number | null
}

export interface CategoryCountApi {
    key: string
    label: string
    count: number
    /** Percentage of the previous period's graded runs with this category, or null when it graded too few to compare. */
    previousShare: number | null
}

export interface CategoriesSummaryApi {
    kind: 'categories'
    multiple: boolean
    /** Sorted by count, most frequent first. */
    categories: CategoryCountApi[]
    /** Multiple-selection runs that returned no category. */
    noCategoriesCount: number
}

export interface SentimentSummaryApi {
    kind: 'sentiment'
    positive: number
    neutral: number
    negative: number
    previousNegativeShare: number | null
}

export interface EvaluationResultTrendApi {
    /** Headline value per bucket, aligned with the overview's `buckets`. Null where nothing was graded. */
    values: (number | null)[]
    /** Graded runs per bucket. */
    volume: number[]
}

export type ResultChangeUnitEnumApi = (typeof ResultChangeUnitEnumApi)[keyof typeof ResultChangeUnitEnumApi]

export const ResultChangeUnitEnumApi = {
    Pp: 'pp',
    Points: 'points',
} as const

export interface ResultChangeApi {
    /** Signed difference against the previous period, rounded for display. */
    value: number
    unit: ResultChangeUnitEnumApi
    /** What changed when it is not the headline, such as a category label. */
    subject: string | null
}

export type AttentionReasonsEnumApi = (typeof AttentionReasonsEnumApi)[keyof typeof AttentionReasonsEnumApi]

export const AttentionReasonsEnumApi = {
    Errored: 'errored',
    Silent: 'silent',
    Worse: 'worse',
} as const

export type BucketStatusEnumApi = (typeof BucketStatusEnumApi)[keyof typeof BucketStatusEnumApi]

export const BucketStatusEnumApi = {
    None: 'none',
    Dip: 'dip',
    Normal: 'normal',
} as const

export interface EvaluationResultApi {
    id: string
    name: string
    directoryName: string | null
    evaluationType: string
    outputType: string
    enabled: boolean
    /** Why the evaluation stopped with an error, as an evaluation status reason, or null when it has none. */
    statusReason: string | null
    createdBy: string | null
    gradedCount: number
    /** Graded runs in the previous period, or null when none. */
    previousGradedCount: number | null
    notApplicableCount: number
    /** Runs skipped before scoring. */
    skippedCount: number
    /** The latest graded run in the current or previous period. */
    lastRunAt: string | null
    summary: PassRateSummaryApi | ScoreSummaryApi | CategoriesSummaryApi | SentimentSummaryApi
    trend: EvaluationResultTrendApi
    /** Change against the previous period, or null when not comparable. */
    change: ResultChangeApi | null
    lowEvidence: boolean
    attentionReasons: AttentionReasonsEnumApi[]
    /** Each bucket against the previous period. A bucket with too few graded runs to judge is never a dip. */
    bucketStatus: BucketStatusEnumApi[]
    /** Key of the category a categorical evaluation's trend follows. */
    trackedCategory: string | null
    /** Position in the default urgency order: errored, then worse by how much worse, then silent, then running evaluations by graded volume, then disabled ones and ones without results. 0 is the most urgent. */
    urgencyRank: number
}

/**
 * The same figure for both periods, over only the evaluations with results in both.
 */
export interface PeriodComparisonApi {
    current: number
    previous: number
}

export interface OverviewSentimentApi {
    evaluationId: string
    negativeShare: number
    previousShare: number | null
}

export interface OverviewTotalsApi {
    graded: number
    /** Graded runs in each period, over evaluations with results in both. Null when none has. */
    gradedComparison: PeriodComparisonApi | null
    gradedTrend: number[]
    sentiment: OverviewSentimentApi | null
}

export interface PassRateOverviewEntryApi {
    evaluationId: string
    rate: number
    lowEvidence: boolean
}

export interface PassRateOverviewApi {
    /** Pass rate evaluations with results in the period, paused ones included, lowest rate first. */
    entries: PassRateOverviewEntryApi[]
    /** Median of the per-evaluation pass rates without low evidence. */
    median: number | null
    /** Median pass rate in each period, over evaluations with results in both. Null when none has. */
    medianComparison: PeriodComparisonApi | null
}

/**
 * How many evaluations in the scope need attention, before the attention filter applies.
 */
export interface AttentionCountsApi {
    /** Evaluations with at least one attention reason. */
    needsAttention: number
    errored: number
    silent: number
    worse: number
}

export interface EvaluationsOverviewApi {
    /** Start of the period, in the project's timezone. */
    start: string
    /** End of the period, exclusive. */
    end: string
    previousStart: string
    /** End of the previous period. While the current period runs, the previous one stops at the same point, so both cover the same length of time. */
    previousEnd: string
    /** `hour` for a period of two days or less, else `day`. */
    interval: EvaluationsOverviewIntervalEnumApi
    /** Start of each bucket, in the project's timezone. Every series is aligned with it. The first bucket can start before `start`. */
    buckets: string[]
    /** The evaluations in the scope, only those that match the attention filter when one is set. */
    evaluations: EvaluationResultApi[]
    /** Totals over the listed evaluations' results in the period, paused ones included. */
    totals: OverviewTotalsApi
    passRateOverview: PassRateOverviewApi
    attentionCounts: AttentionCountsApi
}

export type PreviewConditionApiPropertiesItem = { [key: string]: unknown }

/**
 * A trigger condition set, as on an evaluation. The id is optional here.
 */
export interface PreviewConditionApi {
    /**
     * Identifier of this condition set, if any.
     * @maxLength 100
     */
    id?: string
    /**
     * Percentage (0-100) of matching events to sample for this evaluation. Defaults to 100.
     * @minimum 0
     * @maximum 100
     */
    rollout_percentage?: number
    /** Property filters (event or person) that scope which generations match this condition set. */
    properties?: PreviewConditionApiPropertiesItem[]
}

/**
 * * `fixed_window` - Fixed window
 * * `inactivity` - Inactivity
 */
export type PreviewSettleStrategyEnumApi =
    (typeof PreviewSettleStrategyEnumApi)[keyof typeof PreviewSettleStrategyEnumApi]

export const PreviewSettleStrategyEnumApi = {
    FixedWindow: 'fixed_window',
    Inactivity: 'inactivity',
} as const

/**
 * The evaluation's own `target_config` works here, so a client sends it as it is.
 */
export interface TestHogTargetConfigApi {
    /** The evaluation's settle strategy. A session evaluation with a fixed window is previewed on sessions that have been quiet for `window_seconds`, otherwise for `quiet_period_seconds`.
     *
     * * `fixed_window` - Fixed window
     * * `inactivity` - Inactivity */
    strategy?: PreviewSettleStrategyEnumApi
    /**
     * Aggregation window in seconds. A trace preview defaults to 1800 and uses at most 7200.
     * @minimum 10
     * @maximum 604800
     */
    window_seconds?: number
    /**
     * For session samples: only sessions with no activity for this long are previewed, matching when a session evaluation would actually run. Defaults to 3600.
     * @minimum 10
     * @maximum 86400
     */
    quiet_period_seconds?: number
}

/**
 * What a preview samples from: the unsaved evaluation's conditions and target.
 */
export interface EvaluationSampleTrafficRequestApi {
    /** Optional trigger conditions to filter which events are sampled. */
    conditions?: PreviewConditionApi[]
    /** What the evaluation runs against: 'generation' samples individual generations, 'trace' samples whole traces, and 'session' samples whole sessions that have gone quiet. Each target runs against the same globals it would run against online.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target?: EvaluationTargetEnumApi
    /** Target-specific preview settings. For a trace target, set window_seconds between 10 and 7200. */
    target_config?: TestHogTargetConfigApi
    /**
     * How many units to return, 5 by default. Sessions return at most 3, the number a session test covers.
     * @minimum 1
     * @maximum 10
     */
    count?: number
}

export interface EvaluationSampleTrafficItemApi {
    /** Generation event UUID, trace ID, or session ID, matching `target`. */
    sample_id: string
    /** Type of unit: generation, trace, or session.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    sample_type: EvaluationTargetEnumApi
    /**
     * Trace to open for this unit. For a session, its most recent trace. Null when the unit has none.
     * @nullable
     */
    trace_id: string | null
    /** When the unit's latest generation happened. */
    timestamp: string
    /** First 200 characters of the last user message in the unit's latest generation. */
    input_preview: string
    /** First 200 characters of the last assistant message in the unit's latest generation. */
    output_preview: string
}

export interface EvaluationSampleTrafficResponseApi {
    results: EvaluationSampleTrafficItemApi[]
}

export type TestHogRequestApiOutputConfigOptionsItem = {
    /**
     * Stable category key.
     * @minLength 1
     * @maxLength 128
     * @pattern ^[a-z0-9]+(?:[_-][a-z0-9]+)*$
     */
    key: string
    /**
     * Category display label.
     * @minLength 1
     * @maxLength 256
     */
    label: string
}

/**
 * Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.
 */
export type TestHogRequestApiOutputConfigSelectionMode =
    (typeof TestHogRequestApiOutputConfigSelectionMode)[keyof typeof TestHogRequestApiOutputConfigSelectionMode]

export const TestHogRequestApiOutputConfigSelectionMode = {
    Single: 'single',
    Multiple: 'multiple',
} as const

/**
 * Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.
 */
export type TestHogRequestApiOutputConfigPassingRule =
    | {
          /** Pass at or above (gte), or at or below (lte), the threshold. */
          operator: 'gte' | 'lte'
          /** Finite passing threshold within any configured score bounds. */
          threshold: number
      }
    | {
          /** Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes. */
          categories: string[]
      }
    | null

/**
 * Output settings used to validate the preview, including bounds, categories, and allows_na.
 */
export type TestHogRequestApiOutputConfig = {
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /** Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail. */
    true_is_failure?: boolean
    /**
     * Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    decision_threshold?: number | null
    /**
     * Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.
     * @nullable
     */
    min?: number | null
    /**
     * Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.
     * @nullable
     */
    max?: number | null
    /**
     * Optional positive input increment. Does not round evaluation results.
     * @minimum 0
     * @exclusiveMinimum true
     * @nullable
     */
    step?: number | null
    /**
     * Categorical output options. Keys identify stored results; labels are displayed to users.
     * @minItems 1
     * @maxItems 100
     */
    options?: TestHogRequestApiOutputConfigOptionsItem[]
    /** Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single. */
    selection_mode?: TestHogRequestApiOutputConfigSelectionMode
    /** Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule. */
    passing_rule?: TestHogRequestApiOutputConfigPassingRule
}

/**
 * * `boolean` - Boolean (Pass/Fail)
 * * `numeric` - Numeric
 * * `categorical` - Categorical
 */
export type HogEvaluationOutputTypeEnumApi =
    (typeof HogEvaluationOutputTypeEnumApi)[keyof typeof HogEvaluationOutputTypeEnumApi]

export const HogEvaluationOutputTypeEnumApi = {
    Boolean: 'boolean',
    Numeric: 'numeric',
    Categorical: 'categorical',
} as const

/**
 * What a preview samples from: the unsaved evaluation's conditions and target.
 */
export interface TestHogRequestApi {
    /** Optional trigger conditions to filter which events are sampled. */
    conditions?: PreviewConditionApi[]
    /** What the evaluation runs against: 'generation' samples individual generations, 'trace' samples whole traces, and 'session' samples whole sessions that have gone quiet. Each target runs against the same globals it would run against online.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target?: EvaluationTargetEnumApi
    /** Target-specific preview settings. For a trace target, set window_seconds between 10 and 7200. */
    target_config?: TestHogTargetConfigApi
    /** Expected output: boolean, numeric, or categorical. Sentiment is not supported by Hog.
     *
     * * `boolean` - Boolean (Pass/Fail)
     * * `numeric` - Numeric
     * * `categorical` - Categorical */
    output_type?: HogEvaluationOutputTypeEnumApi
    /** Output settings used to validate the preview, including bounds, categories, and allows_na. */
    output_config?: TestHogRequestApiOutputConfig
    /**
     * Hog source code to test. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N/A. Output settings determine which boolean counts as a failure.
     * @minLength 1
     */
    source: string
    /**
     * Number of recent $ai_generation events to test against (1–10, default 5).
     * @minimum 1
     * @maximum 10
     */
    sample_count?: number
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /**
     * Test exactly these units instead of sampling: generation event UUIDs, trace IDs, or session IDs, matching `target`. Up to 10, and only units from the last 7 days. Conditions and sampling are ignored for pinned units, and unknown IDs are skipped. A session target tests at most 3 sessions.
     * @maxItems 10
     * @items.maxLength 400
     */
    sample_ids?: string[]
}

/**
 * * `pass` - Pass
 * * `fail` - Fail
 * * `na` - Not applicable
 * * `error` - Error
 */
export type PreviewOutcomeEnumApi = (typeof PreviewOutcomeEnumApi)[keyof typeof PreviewOutcomeEnumApi]

export const PreviewOutcomeEnumApi = {
    Pass: 'pass',
    Fail: 'fail',
    Na: 'na',
    Error: 'error',
} as const

export interface TestHogResultItemApi {
    /**
     * Selected category keys. An empty list is an applicable result; null means no categorical result was produced.
     * @nullable
     */
    categories?: string[] | null
    /**
     * Raw numeric score, or null when no numeric score was produced.
     * @nullable
     */
    score?: number | null
    /** Stable identifier for the sampled generation, trace, or session. */
    sample_id: string
    /** Type of sampled unit: generation, trace, or session.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    sample_type: EvaluationTargetEnumApi
    /**
     * UUID of the sampled $ai_generation event, or null for a trace or session sample.
     * @nullable
     */
    event_uuid: string | null
    /**
     * Trace ID if available.
     * @nullable
     */
    trace_id: string | null
    /** First 200 characters of input from the sampled unit. */
    input_preview: string
    /** First 200 characters of output from the sampled unit. */
    output_preview: string
    /**
     * Raw boolean result, or null when the evaluation returns N/A or raises an error.
     * @nullable
     */
    result: boolean | null
    /**
     * Hog evaluation reasoning string, if any.
     * @nullable
     */
    reasoning: string | null
    /**
     * Error message if the Hog code raised an exception.
     * @nullable
     */
    error: string | null
    /** How the evaluation's passing rule grades this result: pass, fail, na for a not-applicable result, or error. Null when there is no rule to grade it, such as a score with no passing rule.
     *
     * * `pass` - Pass
     * * `fail` - Fail
     * * `na` - Not applicable
     * * `error` - Error */
    outcome: PreviewOutcomeEnumApi | null
}

export interface TestHogResponseApi {
    results: TestHogResultItemApi[]
    /** Optional message, e.g. when no recent events were found. */
    message?: string
}

/**
 * Same as on an evaluation: {prompt, judge_method}.
 */
export type EvaluationTestOnSampleRequestApiEvaluationConfig =
    | {
          /**
           * Evaluation criteria for the LLM judge. Describe what makes a good vs bad response.
           * @minLength 1
           */
          prompt: string
          /**
           * Judge method. Omit to keep the saved method; null restores automatic routing.
           * @nullable
           */
          judge_method?: 'llm' | 'decision' | null
          /** Set to false to judge text only. */
          include_media?: boolean
          /**
           * How much the judge model reasons before it answers. Only Anthropic and OpenAI reasoning models with the 'llm' judge method support it. Omit to keep the saved level; null uses the model's default.
           * @nullable
           */
          reasoning_level?: 'minimal' | 'low' | 'medium' | 'high' | null
      }
    | {
          /**
           * Hog source code. Return a boolean, finite number, or category keys matching output_type. Categorical single selection accepts one key or a one-item list; multiple selection accepts a list, including []. Return null only for allowed N/A. Output settings determine which boolean counts as a failure.
           * @minLength 1
           */
          source: string
      }
    | {
          /** Classify sentiment from user messages in the generation input. The classifier is trained on English, so labels are unreliable for other languages; use an 'llm_judge' evaluation for multilingual agents. */
          source?: 'user_messages'
      }

export type EvaluationTestOnSampleRequestApiOutputConfigOptionsItem = {
    /**
     * Stable category key.
     * @minLength 1
     * @maxLength 128
     * @pattern ^[a-z0-9]+(?:[_-][a-z0-9]+)*$
     */
    key: string
    /**
     * Category display label.
     * @minLength 1
     * @maxLength 256
     */
    label: string
}

/**
 * Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.
 */
export type EvaluationTestOnSampleRequestApiOutputConfigSelectionMode =
    (typeof EvaluationTestOnSampleRequestApiOutputConfigSelectionMode)[keyof typeof EvaluationTestOnSampleRequestApiOutputConfigSelectionMode]

export const EvaluationTestOnSampleRequestApiOutputConfigSelectionMode = {
    Single: 'single',
    Multiple: 'multiple',
} as const

/**
 * Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.
 */
export type EvaluationTestOnSampleRequestApiOutputConfigPassingRule =
    | {
          /** Pass at or above (gte), or at or below (lte), the threshold. */
          operator: 'gte' | 'lte'
          /** Finite passing threshold within any configured score bounds. */
          threshold: number
      }
    | {
          /** Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes. */
          categories: string[]
      }
    | null

/**
 * Output settings, as on an evaluation: bounds, categories, allows_na, and passing rules.
 */
export type EvaluationTestOnSampleRequestApiOutputConfig = {
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /** Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail. */
    true_is_failure?: boolean
    /**
     * Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    decision_threshold?: number | null
    /**
     * Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.
     * @nullable
     */
    min?: number | null
    /**
     * Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.
     * @nullable
     */
    max?: number | null
    /**
     * Optional positive input increment. Does not round evaluation results.
     * @minimum 0
     * @exclusiveMinimum true
     * @nullable
     */
    step?: number | null
    /**
     * Categorical output options. Keys identify stored results; labels are displayed to users.
     * @minItems 1
     * @maxItems 100
     */
    options?: EvaluationTestOnSampleRequestApiOutputConfigOptionsItem[]
    /** Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single. */
    selection_mode?: EvaluationTestOnSampleRequestApiOutputConfigSelectionMode
    /** Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule. */
    passing_rule?: EvaluationTestOnSampleRequestApiOutputConfigPassingRule
}

/**
 * * `llm_judge` - LLM as a judge
 */
export type TestOnSampleEvaluationTypeEnumApi =
    (typeof TestOnSampleEvaluationTypeEnumApi)[keyof typeof TestOnSampleEvaluationTypeEnumApi]

export const TestOnSampleEvaluationTypeEnumApi = {
    LlmJudge: 'llm_judge',
} as const

/**
 * What a preview samples from: the unsaved evaluation's conditions and target.
 */
export interface EvaluationTestOnSampleRequestApi {
    /** Optional trigger conditions to filter which events are sampled. */
    conditions?: PreviewConditionApi[]
    /** What the evaluation runs against: 'generation' samples individual generations, 'trace' samples whole traces, and 'session' samples whole sessions that have gone quiet. Each target runs against the same globals it would run against online.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    target?: EvaluationTargetEnumApi
    /** Target-specific preview settings. For a trace target, set window_seconds between 10 and 7200. */
    target_config?: TestHogTargetConfigApi
    /** 'llm_judge' runs the judge, or the decision model, on your own provider key.
     *
     * * `llm_judge` - LLM as a judge */
    evaluation_type: TestOnSampleEvaluationTypeEnumApi
    /** Same as on an evaluation: {prompt, judge_method}. */
    evaluation_config: EvaluationTestOnSampleRequestApiEvaluationConfig
    /** Provider and model for an llm_judge, as on an evaluation. Required for llm_judge. */
    model_configuration?: ModelConfigurationApi | null
    /** Expected output: boolean, numeric, or categorical.
     *
     * * `boolean` - Boolean (Pass/Fail)
     * * `numeric` - Numeric
     * * `categorical` - Categorical
     * * `sentiment` - Sentiment */
    output_type?: OutputTypeEnumApi
    /** Output settings, as on an evaluation: bounds, categories, allows_na, and passing rules. */
    output_config?: EvaluationTestOnSampleRequestApiOutputConfig
    /**
     * Test exactly these units instead of sampling, up to 3: generation event UUIDs, trace IDs, or session IDs, matching `target`. Conditions are ignored for pinned units, and unknown IDs are skipped.
     * @maxItems 3
     * @items.maxLength 400
     */
    sample_ids?: string[]
}

export type ClusteringConfigApiEventFiltersItem = { [key: string]: unknown }

export interface ClusteringConfigApi {
    /** Whether this project has opted in to automated clustering. */
    enabled: boolean
    readonly trends_enabled: boolean
    /** PostHog property filters that scope automated clustering jobs. Empty array means no saved filters. */
    event_filters: ClusteringConfigApiEventFiltersItem[]
    readonly created_at: string
    readonly updated_at: string
}

export interface ClusteringConfigSetEnabledApi {
    /** Enable or disable automated clustering for this project. */
    enabled: boolean
}

export type ClusteringConfigSetEventFiltersApiEventFiltersItem = { [key: string]: unknown }

export interface ClusteringConfigSetEventFiltersApi {
    /** PostHog property filters to save for automated clustering jobs. Pass an empty array to clear filters. */
    event_filters: ClusteringConfigSetEventFiltersApiEventFiltersItem[]
}

export type ClusteringJobApiEventFiltersItem = { [key: string]: unknown }

export interface ClusteringJobApi {
    readonly id: string
    /** @maxLength 100 */
    name: string
    analysis_level: ClusteringAnalysisLevelEnumApi
    /** PostHog property filters that scope this clustering job. Empty array means no filters. */
    event_filters?: ClusteringJobApiEventFiltersItem[]
    enabled?: boolean
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedClusteringJobListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ClusteringJobApi[]
}

export type PatchedClusteringJobApiEventFiltersItem = { [key: string]: unknown }

export interface PatchedClusteringJobApi {
    readonly id?: string
    /** @maxLength 100 */
    name?: string
    analysis_level?: ClusteringAnalysisLevelEnumApi
    /** PostHog property filters that scope this clustering job. Empty array means no filters. */
    event_filters?: PatchedClusteringJobApiEventFiltersItem[]
    enabled?: boolean
    readonly created_at?: string
    readonly updated_at?: string
}

export type ClusteringRunRequestApiEventFiltersItem = { [key: string]: unknown }

/**
 * * `none` - none
 * * `l2` - l2
 */
export type EmbeddingNormalizationEnumApi =
    (typeof EmbeddingNormalizationEnumApi)[keyof typeof EmbeddingNormalizationEnumApi]

export const EmbeddingNormalizationEnumApi = {
    None: 'none',
    L2: 'l2',
} as const

/**
 * * `none` - none
 * * `umap` - umap
 * * `pca` - pca
 */
export type DimensionalityReductionMethodEnumApi =
    (typeof DimensionalityReductionMethodEnumApi)[keyof typeof DimensionalityReductionMethodEnumApi]

export const DimensionalityReductionMethodEnumApi = {
    None: 'none',
    Umap: 'umap',
    Pca: 'pca',
} as const

/**
 * * `hdbscan` - hdbscan
 * * `kmeans` - kmeans
 */
export type ClusteringMethodEnumApi = (typeof ClusteringMethodEnumApi)[keyof typeof ClusteringMethodEnumApi]

export const ClusteringMethodEnumApi = {
    Hdbscan: 'hdbscan',
    Kmeans: 'kmeans',
} as const

/**
 * * `umap` - umap
 * * `pca` - pca
 * * `tsne` - tsne
 */
export type VisualizationMethodEnumApi = (typeof VisualizationMethodEnumApi)[keyof typeof VisualizationMethodEnumApi]

export const VisualizationMethodEnumApi = {
    Umap: 'umap',
    Pca: 'pca',
    Tsne: 'tsne',
} as const

/**
 * Serializer for clustering workflow request parameters.
 */
export interface ClusteringRunRequestApi {
    /**
     * Number of days to look back for traces
     * @minimum 1
     * @maximum 90
     */
    lookback_days?: number
    /**
     * Maximum number of traces to sample for clustering
     * @minimum 20
     * @maximum 10000
     */
    max_samples?: number
    /** Embedding normalization method: 'none' (raw embeddings) or 'l2' (L2 normalize before clustering)
     *
     * * `none` - none
     * * `l2` - l2 */
    embedding_normalization?: EmbeddingNormalizationEnumApi
    /** Dimensionality reduction method: 'none' (cluster on raw), 'umap', or 'pca'
     *
     * * `none` - none
     * * `umap` - umap
     * * `pca` - pca */
    dimensionality_reduction_method?: DimensionalityReductionMethodEnumApi
    /**
     * Target dimensions for dimensionality reduction (ignored if method is 'none')
     * @minimum 2
     * @maximum 500
     */
    dimensionality_reduction_ndims?: number
    /** Clustering algorithm: 'hdbscan' (density-based, auto-determines k) or 'kmeans' (centroid-based)
     *
     * * `hdbscan` - hdbscan
     * * `kmeans` - kmeans */
    clustering_method?: ClusteringMethodEnumApi
    /**
     * Minimum cluster size as fraction of total samples (e.g., 0.02 = 2%)
     * @minimum 0.02
     * @maximum 0.5
     */
    min_cluster_size_fraction?: number
    /**
     * HDBSCAN min_samples parameter (higher = more conservative clustering)
     * @minimum 1
     * @maximum 100
     */
    hdbscan_min_samples?: number
    /**
     * Minimum number of clusters to try for k-means
     * @minimum 2
     * @maximum 50
     */
    kmeans_min_k?: number
    /**
     * Maximum number of clusters to try for k-means
     * @minimum 2
     * @maximum 100
     */
    kmeans_max_k?: number
    /**
     * Optional label/tag for the clustering run, used as the suffix of its run_id. Defaults to `manual`.
     * @maxLength 50
     */
    run_label?: string
    /** Method for 2D scatter plot visualization: 'umap', 'pca', or 'tsne'
     *
     * * `umap` - umap
     * * `pca` - pca
     * * `tsne` - tsne */
    visualization_method?: VisualizationMethodEnumApi
    /** Property filters to scope which traces are included in clustering (PostHog standard format) */
    event_filters?: ClusteringRunRequestApiEventFiltersItem[]
    /**
     * If provided, use this clustering job's analysis_level and event_filters instead of request params
     * @nullable
     */
    clustering_job_id?: string | null
}

/**
 * * `unknown` - Unknown
 * * `ok` - Ok
 * * `invalid` - Invalid
 * * `error` - Error
 */
export type LLMProviderKeyStateEnumApi = (typeof LLMProviderKeyStateEnumApi)[keyof typeof LLMProviderKeyStateEnumApi]

export const LLMProviderKeyStateEnumApi = {
    Unknown: 'unknown',
    Ok: 'ok',
    Invalid: 'invalid',
    Error: 'error',
} as const

export interface LLMProviderKeyApi {
    readonly id: string
    provider: LLMProviderEnumApi
    /** @maxLength 255 */
    name: string
    readonly state: LLMProviderKeyStateEnumApi
    /** @nullable */
    readonly error_message: string | null
    api_key?: string
    readonly api_key_masked: string
    /** Public HTTPS base URL of an OpenAI-compatible or System One API. For System One, end before /systemone. */
    base_url?: string
    /**
     * Model ID served by the System One endpoint.
     * @maxLength 100
     */
    system_one_model?: string
    /**
     * Configured provider base URL (read-only, for display)
     * @nullable
     */
    readonly base_url_display: string | null
    /**
     * Configured System One model ID.
     * @nullable
     */
    readonly system_one_model_display: string | null
    /** Azure OpenAI endpoint URL. For an Anthropic key, the endpoint of the Microsoft Foundry resource that serves Claude, e.g. https://my-resource.services.ai.azure.com/. Omit it for a key from the Anthropic API. */
    azure_endpoint?: string
    /**
     * Azure OpenAI API version
     * @maxLength 20
     */
    api_version?: string
    /**
     * Azure endpoint (read-only, for display)
     * @nullable
     */
    readonly azure_endpoint_display: string | null
    /**
     * Azure API version (read-only, for display)
     * @nullable
     */
    readonly api_version_display: string | null
    set_as_active?: boolean
    readonly created_at: string
    readonly created_by: UserBasicApi
    /** @nullable */
    readonly last_used_at: string | null
}

export interface EvaluationConfigApi {
    /** Provider key used to run llm_judge evals; null if none configured yet. */
    readonly active_provider_key: LLMProviderKeyApi | null
    /** Timestamp when the evaluation config row was created. */
    readonly created_at: string
    /** Timestamp when the evaluation config row was last modified. */
    readonly updated_at: string
}

export interface EvaluationConfigSetActiveKeyRequestApi {
    /** UUID of an existing LLM provider key (state must be 'ok') to mark as the active key for running llm_judge evaluations team-wide. */
    key_id: string
}

/**
 * * `scheduled` - Scheduled
 * * `every_n` - Every N
 */
export type EvaluationReportFrequencyEnumApi =
    (typeof EvaluationReportFrequencyEnumApi)[keyof typeof EvaluationReportFrequencyEnumApi]

export const EvaluationReportFrequencyEnumApi = {
    Scheduled: 'scheduled',
    EveryN: 'every_n',
} as const

export interface EvaluationReportApi {
    readonly id: string
    /** UUID of the evaluation this report config belongs to. */
    evaluation: string
    /** How report generation is triggered. 'every_n' fires once N new evaluation results have accumulated (subject to cooldown_minutes and daily_run_cap). 'scheduled' fires on the cadence defined by rrule.
     *
     * * `scheduled` - Scheduled
     * * `every_n` - Every N */
    frequency?: EvaluationReportFrequencyEnumApi
    /** RFC 5545 recurrence rule string for scheduled reports. Only daily and weekly cadences are supported: use 'FREQ=DAILY' or 'FREQ=WEEKLY;BYDAY=MO,FR'. Required when frequency is 'scheduled'; ignored otherwise. */
    rrule?: string
    /**
     * Read-only anchor datetime used to expand scheduled reports. The server sets this automatically when a report is switched to scheduled mode.
     * @nullable
     */
    readonly starts_at: string | null
    /** Read-only timezone used for scheduled reports. Evaluation reports use UTC. */
    readonly timezone_name: string
    /** @nullable */
    readonly next_delivery_date: string | null
    /** List of delivery targets. Each entry is either {type: 'email', value: 'user@example.com'} or {type: 'slack', integration_id: <int>, channel: '<channel>'}. Slack integration_id must belong to this team. */
    delivery_targets?: unknown
    /**
     * Maximum number of evaluation runs included in each report. Defaults to 200.
     * @minimum -2147483648
     * @maximum 2147483647
     */
    max_sample_size?: number
    /** Whether report delivery is active. Disabled configs do not fire. */
    enabled?: boolean
    /** Read-only. Report configs are soft-deleted only when their evaluation is deleted. Use enabled=false to stop deliveries. */
    readonly deleted: boolean
    /** @nullable */
    readonly last_delivered_at: string | null
    /** Number of reports generated from this evaluation report config. */
    readonly generated_report_count: number
    /**
     * When the most recent report was generated, or null if no reports have been generated.
     * @nullable
     */
    readonly last_generated_at: string | null
    /** Optional custom instructions appended to the AI report prompt to steer focus, scope, or section choices without modifying the base prompt. */
    report_prompt_guidance?: string
    /**
     * Number of new evaluation results that triggers a report (every_n mode only). Min 100, max 10000. Defaults to 100. Required when frequency is 'every_n'.
     * @minimum 100
     * @maximum 10000
     * @nullable
     */
    trigger_threshold?: number | null
    /**
     * Minimum minutes between count-triggered reports to prevent spam (every_n mode only). Min 60, max 1440 (24 hours). Defaults to 1440.
     * @minimum 60
     * @maximum 1440
     */
    cooldown_minutes?: number
    /**
     * Maximum count-triggered report runs per calendar day (UTC). Min 1, max 24 (one per cooldown window). Defaults to 10.
     * @minimum 1
     * @maximum 24
     */
    daily_run_cap?: number
    /** @nullable */
    readonly created_by: number | null
    readonly created_at: string
}

export interface PaginatedEvaluationReportListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: EvaluationReportApi[]
}

export interface EvaluationReportUpdateApi {
    readonly id: string
    /** UUID of the evaluation this report config belongs to. */
    readonly evaluation: string
    /** How report generation is triggered. 'every_n' fires once N new evaluation results have accumulated (subject to cooldown_minutes and daily_run_cap). 'scheduled' fires on the cadence defined by rrule.
     *
     * * `scheduled` - Scheduled
     * * `every_n` - Every N */
    frequency?: EvaluationReportFrequencyEnumApi
    /** RFC 5545 recurrence rule string for scheduled reports. Only daily and weekly cadences are supported: use 'FREQ=DAILY' or 'FREQ=WEEKLY;BYDAY=MO,FR'. Required when frequency is 'scheduled'; ignored otherwise. */
    rrule?: string
    /**
     * Read-only anchor datetime used to expand scheduled reports. The server sets this automatically when a report is switched to scheduled mode.
     * @nullable
     */
    readonly starts_at: string | null
    /** Read-only timezone used for scheduled reports. Evaluation reports use UTC. */
    readonly timezone_name: string
    /** @nullable */
    readonly next_delivery_date: string | null
    /** List of delivery targets. Each entry is either {type: 'email', value: 'user@example.com'} or {type: 'slack', integration_id: <int>, channel: '<channel>'}. Slack integration_id must belong to this team. */
    delivery_targets?: unknown
    /**
     * Maximum number of evaluation runs included in each report. Defaults to 200.
     * @minimum -2147483648
     * @maximum 2147483647
     */
    max_sample_size?: number
    /** Whether report delivery is active. Disabled configs do not fire. */
    enabled?: boolean
    /** Read-only. Report configs are soft-deleted only when their evaluation is deleted. Use enabled=false to stop deliveries. */
    readonly deleted: boolean
    /** @nullable */
    readonly last_delivered_at: string | null
    /** Number of reports generated from this evaluation report config. */
    readonly generated_report_count: number
    /**
     * When the most recent report was generated, or null if no reports have been generated.
     * @nullable
     */
    readonly last_generated_at: string | null
    /** Optional custom instructions appended to the AI report prompt to steer focus, scope, or section choices without modifying the base prompt. */
    report_prompt_guidance?: string
    /**
     * Number of new evaluation results that triggers a report (every_n mode only). Min 100, max 10000. Defaults to 100. Required when frequency is 'every_n'.
     * @minimum 100
     * @maximum 10000
     * @nullable
     */
    trigger_threshold?: number | null
    /**
     * Minimum minutes between count-triggered reports to prevent spam (every_n mode only). Min 60, max 1440 (24 hours). Defaults to 1440.
     * @minimum 60
     * @maximum 1440
     */
    cooldown_minutes?: number
    /**
     * Maximum count-triggered report runs per calendar day (UTC). Min 1, max 24 (one per cooldown window). Defaults to 10.
     * @minimum 1
     * @maximum 24
     */
    daily_run_cap?: number
    /** @nullable */
    readonly created_by: number | null
    readonly created_at: string
}

export interface PatchedEvaluationReportUpdateApi {
    readonly id?: string
    /** UUID of the evaluation this report config belongs to. */
    readonly evaluation?: string
    /** How report generation is triggered. 'every_n' fires once N new evaluation results have accumulated (subject to cooldown_minutes and daily_run_cap). 'scheduled' fires on the cadence defined by rrule.
     *
     * * `scheduled` - Scheduled
     * * `every_n` - Every N */
    frequency?: EvaluationReportFrequencyEnumApi
    /** RFC 5545 recurrence rule string for scheduled reports. Only daily and weekly cadences are supported: use 'FREQ=DAILY' or 'FREQ=WEEKLY;BYDAY=MO,FR'. Required when frequency is 'scheduled'; ignored otherwise. */
    rrule?: string
    /**
     * Read-only anchor datetime used to expand scheduled reports. The server sets this automatically when a report is switched to scheduled mode.
     * @nullable
     */
    readonly starts_at?: string | null
    /** Read-only timezone used for scheduled reports. Evaluation reports use UTC. */
    readonly timezone_name?: string
    /** @nullable */
    readonly next_delivery_date?: string | null
    /** List of delivery targets. Each entry is either {type: 'email', value: 'user@example.com'} or {type: 'slack', integration_id: <int>, channel: '<channel>'}. Slack integration_id must belong to this team. */
    delivery_targets?: unknown
    /**
     * Maximum number of evaluation runs included in each report. Defaults to 200.
     * @minimum -2147483648
     * @maximum 2147483647
     */
    max_sample_size?: number
    /** Whether report delivery is active. Disabled configs do not fire. */
    enabled?: boolean
    /** Read-only. Report configs are soft-deleted only when their evaluation is deleted. Use enabled=false to stop deliveries. */
    readonly deleted?: boolean
    /** @nullable */
    readonly last_delivered_at?: string | null
    /** Number of reports generated from this evaluation report config. */
    readonly generated_report_count?: number
    /**
     * When the most recent report was generated, or null if no reports have been generated.
     * @nullable
     */
    readonly last_generated_at?: string | null
    /** Optional custom instructions appended to the AI report prompt to steer focus, scope, or section choices without modifying the base prompt. */
    report_prompt_guidance?: string
    /**
     * Number of new evaluation results that triggers a report (every_n mode only). Min 100, max 10000. Defaults to 100. Required when frequency is 'every_n'.
     * @minimum 100
     * @maximum 10000
     * @nullable
     */
    trigger_threshold?: number | null
    /**
     * Minimum minutes between count-triggered reports to prevent spam (every_n mode only). Min 60, max 1440 (24 hours). Defaults to 1440.
     * @minimum 60
     * @maximum 1440
     */
    cooldown_minutes?: number
    /**
     * Maximum count-triggered report runs per calendar day (UTC). Min 1, max 24 (one per cooldown window). Defaults to 10.
     * @minimum 1
     * @maximum 24
     */
    daily_run_cap?: number
    /** @nullable */
    readonly created_by?: number | null
    readonly created_at?: string
}

export interface EvaluationReportGenerateResponseApi {
    /** Server time of the request. The new report is the first run created after it. */
    requested_at: string
}

export interface EvaluationReportSectionApi {
    /** Agent-generated section heading. */
    title?: string
    /** Markdown narrative for this section. */
    content?: string
}

export interface EvaluationReportCitationApi {
    /** Optional generation UUID for generation-target report citations. */
    generation_id?: string
    /** Identifier of the trace cited by this report. */
    trace_id?: string
    /** Optional session identifier for session-target report citations. */
    session_id?: string
    /** Short explanation of why this example is cited. */
    reason?: string
}

/**
 * * `completed` - completed
 * * `metrics_unavailable` - metrics_unavailable
 */
export type GenerationStatusEnumApi = (typeof GenerationStatusEnumApi)[keyof typeof GenerationStatusEnumApi]

export const GenerationStatusEnumApi = {
    Completed: 'completed',
    MetricsUnavailable: 'metrics_unavailable',
} as const

/**
 * Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single.
 */
export type EvaluationReportMetricsApiOutputConfigSelectionMode =
    (typeof EvaluationReportMetricsApiOutputConfigSelectionMode)[keyof typeof EvaluationReportMetricsApiOutputConfigSelectionMode]

export const EvaluationReportMetricsApiOutputConfigSelectionMode = {
    Single: 'single',
    Multiple: 'multiple',
} as const

export type EvaluationReportMetricsApiOutputConfigOptionsItem = {
    /**
     * Stable category key.
     * @minLength 1
     * @maxLength 128
     * @pattern ^[a-z0-9]+(?:[_-][a-z0-9]+)*$
     */
    key: string
    /**
     * Category display label.
     * @minLength 1
     * @maxLength 256
     */
    label: string
}

/**
 * Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule.
 */
export type EvaluationReportMetricsApiOutputConfigPassingRule =
    | {
          /** Pass at or above (gte), or at or below (lte), the threshold. */
          operator: 'gte' | 'lte'
          /** Finite passing threshold within any configured score bounds. */
          threshold: number
      }
    | {
          /** Passing category keys. With keys selected, results must be non-empty and contain only these keys. If no passing keys are selected, only an empty result passes. */
          categories: string[]
      }
    | null

/**
 * Output configuration and passing rule used for both report periods.
 */
export type EvaluationReportMetricsApiOutputConfig = {
    /** Whether the evaluation can return N/A for non-applicable generations. */
    allows_na?: boolean
    /** Boolean output only. Omit for numeric, categorical, and sentiment output. Whether a true result means the evaluation found a problem. False (the default) suits pass/fail evaluations, where a true result satisfied the criteria. Set it to true for detector-style evaluations, so a true result is counted and labeled as a fail. */
    true_is_failure?: boolean
    /**
     * Boolean decision-model judges only. Minimum probability of true required for a true result, inclusive. Omit or set null to use 0.5. Applies to new runs; historical results are unchanged.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    decision_threshold?: number | null
    /**
     * Inclusive minimum numeric score. Omit for no lower bound. Required for numeric decision models.
     * @nullable
     */
    min?: number | null
    /**
     * Inclusive maximum numeric score. Omit for no upper bound. Required for numeric decision models and must exceed min.
     * @nullable
     */
    max?: number | null
    /**
     * Optional positive input increment. Does not round evaluation results.
     * @minimum 0
     * @exclusiveMinimum true
     * @nullable
     */
    step?: number | null
    /**
     * Categorical output options. Keys identify stored results; labels are displayed to users.
     * @minItems 1
     * @maxItems 100
     */
    options?: EvaluationReportMetricsApiOutputConfigOptionsItem[]
    /** Select one category or multiple categories. Multiple selection allows an empty result. Defaults to single. */
    selection_mode?: EvaluationReportMetricsApiOutputConfigSelectionMode
    /** Optional numeric or categorical passing rule. Null removes the rule; historical results use the current rule. */
    passing_rule?: EvaluationReportMetricsApiOutputConfigPassingRule
}

/**
 * Count by output-specific result label, such as pass/fail/N/A or positive/neutral/negative.
 */
export type EvaluationReportMetricsApiResultCounts = { [key: string]: number }

/**
 * Percentage by output-specific result label, from 0 to 100.
 */
export type EvaluationReportMetricsApiResultRates = { [key: string]: number }

/**
 * Count by result label for the previous period, or null when unavailable.
 * @nullable
 */
export type EvaluationReportMetricsApiPreviousResultCounts = { [key: string]: number } | null

/**
 * Percentage by result label for the previous period, or null when unavailable.
 * @nullable
 */
export type EvaluationReportMetricsApiPreviousResultRates = { [key: string]: number } | null

export interface EvaluationReportMetricsApi {
    /** Output configuration and passing rule used for both report periods. */
    output_config?: EvaluationReportMetricsApiOutputConfig
    /** Evaluation result type. Stored metrics without this field represent boolean evaluations.
     *
     * * `boolean` - Boolean (Pass/Fail)
     * * `numeric` - Numeric
     * * `categorical` - Categorical
     * * `sentiment` - Sentiment */
    output_type?: OutputTypeEnumApi
    /** Number of evaluation results in the report period. */
    total_runs?: number
    /** Count by output-specific result label, such as pass/fail/N/A or positive/neutral/negative. */
    result_counts?: EvaluationReportMetricsApiResultCounts
    /** Percentage by output-specific result label, from 0 to 100. */
    result_rates?: EvaluationReportMetricsApiResultRates
    /** ISO 8601 start of the evaluation window represented by these metrics. */
    period_start?: string
    /** ISO 8601 end of the evaluation window represented by these metrics. */
    period_end?: string
    /**
     * Number of evaluation results in the previous comparison period, or null when unavailable.
     * @nullable
     */
    previous_total_runs?: number | null
    /**
     * Count by result label for the previous period, or null when unavailable.
     * @nullable
     */
    previous_result_counts?: EvaluationReportMetricsApiPreviousResultCounts
    /**
     * Percentage by result label for the previous period, or null when unavailable.
     * @nullable
     */
    previous_result_rates?: EvaluationReportMetricsApiPreviousResultRates
    /**
     * Pass percentage excluding N/A. Null when no results passed or failed.
     * @nullable
     */
    pass_rate?: number | null
    /**
     * Pass percentage for boolean, numeric, or categorical results in the previous period, or null when unavailable.
     * @nullable
     */
    previous_pass_rate?: number | null
}

export interface EvaluationReportRunContentApi {
    /** Evaluation target analyzed by this report run. Legacy runs without this field targeted generations.
     *
     * * `generation` - Generation
     * * `trace` - Trace
     * * `session` - Session */
    evaluation_target?: EvaluationTargetEnumApi
    /** Agent-generated report headline. */
    title?: string
    /** Ordered narrative sections in the report. */
    sections?: EvaluationReportSectionApi[]
    /** References grounding findings in the report. */
    citations?: EvaluationReportCitationApi[]
    /** Whether report generation completed or metrics were temporarily unavailable. Legacy runs without this field completed normally.
     *
     * * `completed` - completed
     * * `metrics_unavailable` - metrics_unavailable */
    generation_status?: GenerationStatusEnumApi
    /** Structured metrics for completed reports, or null when metrics were temporarily unavailable. */
    metrics?: EvaluationReportMetricsApi | null
}

/**
 * * `pending` - Pending
 * * `generated` - Generated
 * * `delivered` - Delivered
 * * `partial_failure` - Partial Failure
 * * `failed` - Failed
 */
export type EvaluationReportRunDeliveryStatusEnumApi =
    (typeof EvaluationReportRunDeliveryStatusEnumApi)[keyof typeof EvaluationReportRunDeliveryStatusEnumApi]

export const EvaluationReportRunDeliveryStatusEnumApi = {
    Pending: 'pending',
    Generated: 'generated',
    Delivered: 'delivered',
    PartialFailure: 'partial_failure',
    Failed: 'failed',
} as const

/**
 * * `slack` - Slack
 * * `email` - Email
 */
export type EvaluationReportRunDestinationTypeEnumApi =
    (typeof EvaluationReportRunDestinationTypeEnumApi)[keyof typeof EvaluationReportRunDestinationTypeEnumApi]

export const EvaluationReportRunDestinationTypeEnumApi = {
    Slack: 'slack',
    Email: 'email',
} as const

export interface EvaluationReportDestinationApi {
    /** Destination kind: 'slack' or 'email'.
     *
     * * `slack` - Slack
     * * `email` - Email */
    type: EvaluationReportRunDestinationTypeEnumApi
    /** Slack channel name or email address. */
    name: string
}

export interface EvaluationReportRunApi {
    /** UUID of this report run. */
    readonly id: string
    /** UUID of the report config that generated this run. */
    readonly report: string
    /** Structured report narrative, citations, and metrics. Legacy runs may contain only some fields. */
    readonly content: EvaluationReportRunContentApi
    /** Legacy mirror of content.metrics. May contain partial boolean metrics on older runs. */
    readonly metadata: EvaluationReportMetricsApi | null
    /** Start of the evaluation window covered by this report. */
    readonly period_start: string
    /** End of the evaluation window covered by this report. */
    readonly period_end: string
    /** Delivery result: 'pending', 'generated', 'delivered', 'partial_failure', or 'failed'.
     *
     * * `pending` - Pending
     * * `generated` - Generated
     * * `delivered` - Delivered
     * * `partial_failure` - Partial Failure
     * * `failed` - Failed */
    readonly delivery_status: EvaluationReportRunDeliveryStatusEnumApi
    /** Delivery error messages. Empty when all configured deliveries succeeded. */
    readonly delivery_errors: readonly string[]
    /** Slack channels and email addresses this report was addressed to, including any that failed (see delivery_errors). Empty for reports sent before this was recorded. */
    readonly delivery_destinations: readonly EvaluationReportDestinationApi[]
    /** When this report run was created. */
    readonly created_at: string
}

export interface PaginatedEvaluationReportRunListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: EvaluationReportRunApi[]
}

export interface LLMModelInfoApi {
    /** Provider-specific model identifier (e.g. 'gpt-4o-mini', 'claude-3-5-sonnet-20241022'). */
    id: string
    /** Provider this model belongs to. Pass this value together with `id` when configuring an llm_judge evaluation. */
    provider: string
}

export interface LLMProviderModelsSummaryApi {
    /** Supported provider value, exactly as the `provider` param accepts it. */
    provider: string
    /** How many of this provider's models appear in `models`. */
    model_count: number
    /** True when this provider's models can only be listed by passing `key_id` for one of the team's provider keys, so `model_count` is 0 until a key is supplied. False means PostHog funds some of the provider's models in the playground. LLM-judge evaluations always run on one of the team's own provider keys, whatever this value is. */
    requires_provider_key: boolean
}

export interface LLMModelsListResponseApi {
    /** Models supported for the requested provider, or for every supported provider when `provider` is omitted. */
    models: LLMModelInfoApi[]
    /** One entry per provider covered by this response. Read it to tell an unsupported provider apart from a provider whose models need a team key before they can be listed. */
    providers: LLMProviderModelsSummaryApi[]
}

export interface ParserRecipeApi {
    readonly id: string
    /**
     * Human-readable recipe name shown in the editor.
     * @maxLength 255
     */
    name: string
    /**
     * Raw YAML recipe source. Must compile as a parser recipe; a 400 response names the first problem found.
     * @maxLength 100000
     */
    source: string
    /** User who created the recipe. */
    readonly created_by: UserBasicApi | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedParserRecipeListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ParserRecipeApi[]
}

export interface PatchedParserRecipeApi {
    readonly id?: string
    /**
     * Human-readable recipe name shown in the editor.
     * @maxLength 255
     */
    name?: string
    /**
     * Raw YAML recipe source. Must compile as a parser recipe; a 400 response names the first problem found.
     * @maxLength 100000
     */
    source?: string
    /** User who created the recipe. */
    readonly created_by?: UserBasicApi | null
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
}

export interface PaginatedLLMProviderKeyListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LLMProviderKeyApi[]
}

export interface PatchedLLMProviderKeyApi {
    readonly id?: string
    provider?: LLMProviderEnumApi
    /** @maxLength 255 */
    name?: string
    readonly state?: LLMProviderKeyStateEnumApi
    /** @nullable */
    readonly error_message?: string | null
    api_key?: string
    readonly api_key_masked?: string
    /** Public HTTPS base URL of an OpenAI-compatible or System One API. For System One, end before /systemone. */
    base_url?: string
    /**
     * Model ID served by the System One endpoint.
     * @maxLength 100
     */
    system_one_model?: string
    /**
     * Configured provider base URL (read-only, for display)
     * @nullable
     */
    readonly base_url_display?: string | null
    /**
     * Configured System One model ID.
     * @nullable
     */
    readonly system_one_model_display?: string | null
    /** Azure OpenAI endpoint URL. For an Anthropic key, the endpoint of the Microsoft Foundry resource that serves Claude, e.g. https://my-resource.services.ai.azure.com/. Omit it for a key from the Anthropic API. */
    azure_endpoint?: string
    /**
     * Azure OpenAI API version
     * @maxLength 20
     */
    api_version?: string
    /**
     * Azure endpoint (read-only, for display)
     * @nullable
     */
    readonly azure_endpoint_display?: string | null
    /**
     * Azure API version (read-only, for display)
     * @nullable
     */
    readonly api_version_display?: string | null
    set_as_active?: boolean
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    /** @nullable */
    readonly last_used_at?: string | null
}

export interface ProviderKeyDependentEvaluationApi {
    /** Evaluation ID. */
    id: string
    /** Evaluation name. */
    name: string
    /** Model configuration that pins this key. Absent for evaluations on the active key. */
    model_configuration_id?: string
    /** Whether the evaluation is running. */
    enabled: boolean
    /**
     * Why the system turned the evaluation off, such as provider_key_quota_exceeded.
     * @nullable
     */
    status_reason: string | null
}

export interface ProviderKeyAlternativeApi {
    /** Provider key ID. */
    id: string
    /** Provider key name. */
    name: string
    /** Provider of the key. */
    provider: string
}

export interface ProviderKeyDependentConfigsApi {
    /** Evaluations whose model configuration pins this key. */
    evaluations: ProviderKeyDependentEvaluationApi[]
    /** Working keys for the same provider that could replace this one. */
    alternative_keys: ProviderKeyAlternativeApi[]
    /** Errored evaluations with no pinned key, which run on this key while it is the project's active key. */
    active_key_evaluations: ProviderKeyDependentEvaluationApi[]
}

export interface LLMProxyModelInfoApi {
    /** Provider-specific model identifier. */
    id: string
    /** Model display name. */
    name: string
    /** Provider display name. */
    provider: string
    /** Description of the model. */
    description: string
    /** Whether the provider recommends this model. */
    is_recommended: boolean
    /** Whether this model supports decision questions. */
    supports_decisions?: boolean
    /** Whether this model supports chat completions with written reasoning. */
    supports_chat?: boolean
    /** Whether an evaluation judge can set a reasoning level for this model. */
    supports_reasoning?: boolean
}

export interface ReviewQueueItemApi {
    readonly id: string
    /** Review queue ID that currently owns this pending trace. */
    readonly queue_id: string
    /** Human-readable name of the queue that currently owns this pending trace. */
    readonly queue_name: string
    /** Trace ID currently pending review. */
    readonly trace_id: string
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** User who queued this trace. */
    readonly created_by: UserBasicApi
    readonly team: number
}

export interface PaginatedReviewQueueItemListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ReviewQueueItemApi[]
}

export interface ReviewQueueItemCreateApi {
    /** Review queue ID that should own this pending trace. */
    queue_id: string
    /**
     * Trace ID to add to the selected review queue.
     * @maxLength 255
     */
    trace_id: string
}

export interface PatchedReviewQueueItemUpdateApi {
    /** Review queue ID that should own this pending trace. */
    queue_id?: string
}

export interface ReviewQueueApi {
    readonly id: string
    /** Human-readable queue name. */
    readonly name: string
    /** Number of pending traces currently assigned to this queue. */
    readonly pending_item_count: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** User who created this review queue. */
    readonly created_by: UserBasicApi
    readonly team: number
}

export interface PaginatedReviewQueueListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ReviewQueueApi[]
}

export interface ReviewQueueCreateApi {
    /**
     * Human-readable queue name.
     * @maxLength 255
     */
    name: string
}

export interface PatchedReviewQueueUpdateApi {
    /**
     * Human-readable queue name.
     * @maxLength 255
     */
    name?: string
}

export interface CompositeInputReadApi {
    /** Input name in the formula. */
    alias: string
    /** Pinned immutable input version. */
    scorer_version_id: string
    /** Input scorer definition. */
    definition_id: string
    /** Input scorer name. */
    name: string
    /** Input value kind.
     *
     * * `categorical` - categorical
     * * `numeric` - numeric
     * * `boolean` - boolean */
    kind: ScoreDefinitionKindEnumApi
    /** Pinned input version number. */
    version: number
    /** Scoring rules of the pinned input version. */
    readonly config: ScoreDefinitionConfigApi
    /**
     * Current input version. Updating requires a new composite version.
     * @nullable
     */
    latest_version_id: string | null
    /**
     * Current input version number.
     * @nullable
     */
    latest_version: number | null
}

export interface ScoreDefinitionApi {
    readonly id: string
    readonly name: string
    /** Optional compact label for table headers and other compact views. */
    readonly short_name: string
    readonly description: string
    /** Project tag names assigned to this resource. */
    readonly tags: readonly string[]
    readonly kind: ScoreDefinitionKindEnumApi
    readonly scope: ScoreDefinitionScopeEnumApi
    /** Suites that currently use this exact version for new experiments. */
    readonly suite_keys: readonly string[]
    /** Suite defaults across all visible versions. Included on retrieve. */
    assigned_suite_keys?: string[]
    /** Whether results are reported by the caller or calculated with a formula.
     *
     * * `reported` - Reported
     * * `composite` - Composite */
    readonly calculation: ScoreDefinitionCalculationEnumApi
    /** Formula and input selections for an item or experiment scorer. */
    readonly composition: CompositeConfigApi | null
    /** Pinned inputs and their latest versions. Empty for reported scorers. */
    readonly input_scorers: readonly CompositeInputReadApi[]
    /** Accessible active composite scorers whose current version depends on a version of this scorer. */
    readonly dependent_composite_count: number
    readonly archived: boolean
    /** Current immutable configuration version number. */
    readonly current_version: number
    /**
     * UUID of the current version row. Matches `system.score_definitions.current_version_id` in HogQL.
     * @nullable
     */
    readonly current_version_id: string | null
    /** Current immutable scorer configuration. */
    readonly config: ScoreDefinitionConfigApi
    /** User who created the scorer. */
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly created_by_project_key_id: string | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** User who last updated the scorer or created a version. */
    readonly updated_by: UserBasicApi | null
    /** @nullable */
    readonly updated_by_project_key_id: string | null
    readonly team: number
}

export interface PaginatedScoreDefinitionListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ScoreDefinitionApi[]
}

export interface ScoreDefinitionCreateApi {
    /**
     * Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
    /**
     * Apply this version to these suites for future runs. Omit to preserve existing assignments.
     * @maxItems 100
     * @items.maxLength 255
     */
    apply_to_suite_keys?: string[]
    scope?: ScoreDefinitionScopeEnumApi
    /** Reported or composite. This cannot be changed after creation.
     *
     * * `reported` - Reported
     * * `composite` - Composite */
    calculation?: ScoreDefinitionCalculationEnumApi
    /** Required for composite scorers: expression and exact input versions. */
    composition?: CompositeConfigApi | null
    /**
     * Human-readable scorer name.
     * @maxLength 255
     */
    name: string
    /**
     * Optional compact label. Blank uses the full name.
     * @maxLength 40
     */
    short_name?: string
    /**
     * Optional human-readable description.
     * @nullable
     */
    description?: string | null
    /** Scorer kind. This cannot be changed after creation.
     *
     * * `categorical` - categorical
     * * `numeric` - numeric
     * * `boolean` - boolean */
    kind: ScoreDefinitionKindEnumApi
    /** New scorers are always created as active. */
    archived?: boolean
    /** Initial immutable scorer configuration. */
    config: ScoreDefinitionConfigApi
}

export interface PatchedScoreDefinitionMetadataApi {
    /**
     * Tag names. Replaces existing tags; send [] to remove all tags. Names are trimmed and lowercased.
     * @maxItems 100
     * @items.maxLength 255
     */
    tags?: string[]
    /**
     * Apply this version to these suites for future runs. Omit to preserve existing assignments.
     * @maxItems 100
     * @items.maxLength 255
     */
    apply_to_suite_keys?: string[]
    /** Exact version to assign to the selected suites. Defaults to the current version. */
    suite_version_id?: string
    /**
     * Updated scorer name.
     * @maxLength 255
     */
    name?: string
    /**
     * Updated compact label. Blank uses the full name.
     * @maxLength 40
     */
    short_name?: string
    /**
     * Updated scorer description.
     * @nullable
     */
    description?: string | null
    /** Whether the scorer is archived. */
    archived?: boolean
}

export interface ScoreDefinitionNewVersionApi {
    /**
     * Apply this version to these suites for future runs. Omit to preserve existing assignments.
     * @maxItems 100
     * @items.maxLength 255
     */
    apply_to_suite_keys?: string[]
    /** Required for a composite scorer. Creates a new immutable formula and input selection. */
    composition?: CompositeConfigApi | null
    /**
     * Updated compact label, saved with this version.
     * @maxLength 40
     */
    short_name?: string
    /**
     * Updated scorer name, saved with this version.
     * @maxLength 255
     */
    name?: string
    /**
     * Updated scorer description, saved with this version.
     * @nullable
     */
    description?: string | null
    /** Next immutable scorer configuration. */
    config: ScoreDefinitionConfigApi
    /**
     * Version number the caller observed before requesting this bump. If provided and it does not match the scorer's current version, the request fails with 409. Omit to skip the optimistic-concurrency check.
     * @minimum 1
     */
    base_version?: number
}

export interface ScoreDefinitionVersionApi {
    /** UUID identifying this exact immutable version. */
    readonly id: string
    /** Scorer definition that owns this version. */
    readonly definition_id: string
    /** Immutable version number within this scorer. */
    readonly version: number
    /** Suites currently assigned to this exact version. */
    readonly suite_keys: readonly string[]
    /** Scorer value kind.
     *
     * * `categorical` - categorical
     * * `numeric` - numeric
     * * `boolean` - boolean */
    readonly kind: ScoreDefinitionKindEnumApi
    readonly scope: ScoreDefinitionScopeEnumApi
    /** How this scorer's results are produced.
     *
     * * `reported` - Reported
     * * `composite` - Composite */
    readonly calculation: ScoreDefinitionCalculationEnumApi
    /** Immutable formula and input versions, or null for reported scores. */
    readonly composition: CompositeConfigApi | null
    /** Immutable configuration for this exact version. */
    readonly config: ScoreDefinitionConfigApi
    /** Time this version was created. */
    readonly created_at: string
    /** User who created this version. */
    readonly created_by: UserBasicApi | null
    /** @nullable */
    readonly created_by_project_key_id: string | null
}

/**
 * Declares the `next` and `previous` links of a page response that the view fills with `page_link`.
 */
export interface ScoreDefinitionVersionPageApi {
    /**
     * URL of the next page, or null on the last page.
     * @nullable
     */
    readonly next: string | null
    /**
     * URL of the previous page, or null on the first page and on lists that page forward only.
     * @nullable
     */
    readonly previous: string | null
    /** Total immutable versions for this scorer. */
    count: number
    /**
     * Continuation cursor, or null on the last page.
     * @nullable
     */
    next_cursor: string | null
    /** Versions on this page, newest first. */
    results: ScoreDefinitionVersionApi[]
}

export interface CompositeValidationResponseApi {
    /** Whether the formula and any supplied output configuration are valid. */
    valid: boolean
}

/**
 * * `trace` - trace
 * * `event` - event
 */
export type SummarizeTypeEnumApi = (typeof SummarizeTypeEnumApi)[keyof typeof SummarizeTypeEnumApi]

export const SummarizeTypeEnumApi = {
    Trace: 'trace',
    Event: 'event',
} as const

/**
 * * `minimal` - minimal
 * * `detailed` - detailed
 */
export type DetailModeValueEnumApi = (typeof DetailModeValueEnumApi)[keyof typeof DetailModeValueEnumApi]

export const DetailModeValueEnumApi = {
    Minimal: 'minimal',
    Detailed: 'detailed',
} as const

export interface SummarizeRequestApi {
    /** Type of entity to summarize. Inferred automatically when using trace_id or generation_id.
     *
     * * `trace` - trace
     * * `event` - event */
    summarize_type?: SummarizeTypeEnumApi
    /** Summary detail level: 'minimal' for 3-5 points, 'detailed' for 5-10 points
     *
     * * `minimal` - minimal
     * * `detailed` - detailed */
    mode?: DetailModeValueEnumApi
    /** Data to summarize. For traces: {trace, hierarchy}. For events: {event}. Not required when using trace_id or generation_id. */
    data?: unknown
    /** Force regenerate summary, bypassing cache */
    force_refresh?: boolean
    /** Bound the input to a cost-conscious size instead of the full model context window. Use it when you summarize many traces at once and need only a short result such as the title. */
    compact_context?: boolean
    /**
     * LLM model to use (defaults based on provider)
     * @nullable
     */
    model?: string | null
    /** Trace ID to summarize. The backend fetches the trace data automatically. Requires date_from for efficient lookup. */
    trace_id?: string
    /** Generation event UUID to summarize. The backend fetches the event data automatically. Requires date_from for efficient lookup. */
    generation_id?: string
    /**
     * Start of date range for ID-based lookup (e.g. '-7d' or '2026-01-01'). Defaults to -30d.
     * @nullable
     */
    date_from?: string | null
    /**
     * End of date range for ID-based lookup. Defaults to now.
     * @nullable
     */
    date_to?: string | null
}

export interface SummaryBulletApi {
    text: string
    line_refs: string
}

export interface InterestingNoteApi {
    text: string
    line_refs: string
}

export interface StructuredSummaryApi {
    /** Concise title (no longer than 10 words) summarizing the trace/event */
    title: string
    /** Mermaid flowchart code showing the main flow */
    flow_diagram: string
    /** Main summary bullets */
    summary_bullets: SummaryBulletApi[]
    /** Interesting notes (0-2 for minimal, more for detailed) */
    interesting_notes: InterestingNoteApi[]
}

export interface SummarizeResponseApi {
    /** Structured AI-generated summary with flow, bullets, and optional notes */
    summary: StructuredSummaryApi
    /** Line-numbered text representation that the summary references */
    text_repr: string
    /** Metadata about the summarization */
    metadata?: unknown
}

export interface BatchCheckRequestApi {
    /**
     * List of trace IDs to check for cached summaries
     * @maxItems 100
     */
    trace_ids: string[]
    /** Summary detail level to check for
     *
     * * `minimal` - minimal
     * * `detailed` - detailed */
    mode?: DetailModeValueEnumApi
    /**
     * LLM model used for cached summaries
     * @nullable
     */
    model?: string | null
}

export interface CachedSummaryApi {
    trace_id: string
    title: string
    cached?: boolean
}

export interface BatchCheckResponseApi {
    summaries: CachedSummaryApi[]
}

/**
 * * `$ai_generation` - $ai_generation
 * * `$ai_span` - $ai_span
 * * `$ai_embedding` - $ai_embedding
 * * `$ai_trace` - $ai_trace
 */
export type EventTypeEnumApi = (typeof EventTypeEnumApi)[keyof typeof EventTypeEnumApi]

export const EventTypeEnumApi = {
    AiGeneration: '$ai_generation',
    AiSpan: '$ai_span',
    AiEmbedding: '$ai_embedding',
    AiTrace: '$ai_trace',
} as const

export interface TextReprOptionsApi {
    /** Maximum length of generated text (default: 2000000) */
    max_length?: number
    /** Use truncation for long content within events (default: true) */
    truncated?: boolean
    /** Characters to show at start/end when truncating (default: 1000) */
    truncate_buffer?: number
    /** Use interactive markers for frontend vs plain text for backend/LLM (default: true) */
    include_markers?: boolean
    /** Show summary vs full tree hierarchy for traces (default: false) */
    collapsed?: boolean
    /** Include metadata in response */
    include_metadata?: boolean
    /** Include hierarchy information (for traces) */
    include_hierarchy?: boolean
    /** Maximum depth for hierarchical rendering */
    max_depth?: number
    /** Number of tools before collapsing the list (default: 5) */
    tools_collapse_threshold?: number
    /** Prefix each line with line number (default: false) */
    include_line_numbers?: boolean
}

export interface TextReprRequestApi {
    /** Type of LLM event to stringify
     *
     * * `$ai_generation` - $ai_generation
     * * `$ai_span` - $ai_span
     * * `$ai_embedding` - $ai_embedding
     * * `$ai_trace` - $ai_trace */
    event_type: EventTypeEnumApi
    /** Event data to stringify. For traces, should include 'trace' and 'hierarchy' fields. */
    data: unknown
    /** Optional configuration for text generation */
    options?: TextReprOptionsApi
}

export interface TextReprMetadataApi {
    event_type?: string
    event_id?: string
    trace_id?: string
    rendering: string
    char_count: number
    truncated: boolean
    error?: string
}

export interface TextReprResponseApi {
    /** Generated text representation of the event */
    text: string
    /** Metadata about the text representation */
    metadata: TextReprMetadataApi
}

export interface TraceReviewScoreApi {
    readonly id: string
    /** Stable scorer definition ID. */
    readonly definition_id: string
    /** Human-readable scorer name. */
    readonly definition_name: string
    /** Scorer kind for this saved score. */
    readonly definition_kind: string
    /** Whether the scorer is currently archived. */
    readonly definition_archived: boolean
    /** Immutable scorer version ID used to validate this score. */
    readonly definition_version_id: string
    /** Immutable scorer version number used to validate this score. */
    readonly definition_version: number
    /** Immutable scorer configuration snapshot used to validate this score. */
    readonly definition_config: ScoreDefinitionConfigApi
    /**
     * Categorical option keys selected for this score.
     * @nullable
     */
    readonly categorical_values: readonly string[] | null
    /**
     * @nullable
     * @pattern ^-?\d{0,6}(?:\.\d{0,6})?$
     */
    readonly numeric_value: string | null
    /** @nullable */
    readonly boolean_value: boolean | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface TraceReviewApi {
    readonly id: string
    /** Trace ID for the review. */
    readonly trace_id: string
    /** Absolute URL to the trace this review is attached to. */
    readonly trace_url: string
    /**
     * Optional comment or reasoning for the review.
     * @nullable
     */
    readonly comment: string | null
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    readonly created_by: UserBasicApi | null
    /** User who last saved this review. */
    readonly reviewed_by: UserBasicApi | null
    /**
     * Public ID of the project key that last saved this review.
     * @nullable
     */
    readonly reviewed_by_project_key_id: string | null
    /** Saved scorer values for this review. */
    readonly scores: readonly TraceReviewScoreApi[]
    readonly team: number
}

export interface PaginatedTraceReviewListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: TraceReviewApi[]
}

export interface TraceReviewScoreWriteApi {
    /** Stable scorer definition ID. */
    definition_id: string
    /**
     * Optional immutable scorer version ID. Defaults to the scorer's current version.
     * @nullable
     */
    definition_version_id?: string | null
    /**
     * Categorical option keys selected for this score.
     * @minItems 1
     * @nullable
     * @items.maxLength 128
     */
    categorical_values?: string[] | null
    /**
     * Numeric value selected for this score.
     * @nullable
     * @pattern ^-?\d{0,6}(?:\.\d{0,6})?$
     */
    numeric_value?: string | null
    /**
     * Boolean value selected for this score.
     * @nullable
     */
    boolean_value?: boolean | null
}

export interface TraceReviewCreateApi {
    /**
     * Trace ID for the review. Only one active review can exist per trace and team.
     * @maxLength 255
     */
    trace_id: string
    /**
     * Optional comment or reasoning for the review.
     * @nullable
     */
    comment?: string | null
    /** Full desired score set for this review. Omit scorers you want to leave blank. */
    scores?: TraceReviewScoreWriteApi[]
    /**
     * Optional review queue ID for queue-context saves. When provided, the matching pending queue item is cleared after the review is saved. If omitted, any pending queue item for the same trace is cleared.
     * @nullable
     */
    queue_id?: string | null
}

export interface PatchedTraceReviewUpdateApi {
    /**
     * Trace ID for the review. Only one active review can exist per trace and team.
     * @maxLength 255
     */
    trace_id?: string
    /**
     * Optional comment or reasoning for the review.
     * @nullable
     */
    comment?: string | null
    /** Full desired score set for this review. Omit scorers you want to leave blank. */
    scores?: TraceReviewScoreWriteApi[]
    /**
     * Optional review queue ID for queue-context saves. When provided, the matching pending queue item is cleared after the review is saved. If omitted, any pending queue item for the same trace is cleared.
     * @nullable
     */
    queue_id?: string | null
}

export interface TranslateRequestApi {
    /**
     * The text to translate
     * @maxLength 10000
     */
    text: string
    /**
     * Target language code (default: 'en' for English)
     * @maxLength 10
     */
    target_language?: string
}

export interface LLMPromptOutlineEntryApi {
    /**
     * Markdown heading level (1-6).
     * @minimum 1
     * @maximum 6
     */
    level: number
    /** Heading text with markdown link syntax preserved. */
    text: string
}

export interface LLMPromptLabelSummaryApi {
    /** Label name, e.g. 'production'. */
    name: string
    /** Prompt version this label currently points to. */
    version: number
}

export interface LLMPromptResolvedReferenceApi {
    /** Name of the referenced prompt that was spliced in. */
    name: string
    /** Exact version whose content was spliced in. */
    version: number
    /**
     * Label the reference used, or null when it pinned a version directly.
     * @nullable
     */
    label: string | null
}

/**
 * Optional JSON object with model parameters or any agent configuration (e.g. model, temperature, tools). Versioned with the prompt and returned as-is when fetching it. Don't store secrets here: config is returned to anyone who can read the prompt.
 * @nullable
 */
export type LLMPromptListApiConfig = { [key: string]: unknown } | null

export interface LLMPromptListApi {
    readonly id: string
    /** Unique prompt name using letters, numbers, hyphens, and underscores only. */
    readonly name: string
    /** Prompt payload as JSON or string data. */
    readonly prompt: unknown
    /**
     * Optional JSON object with model parameters or any agent configuration (e.g. model, temperature, tools). Versioned with the prompt and returned as-is when fetching it. Don't store secrets here: config is returned to anyone who can read the prompt.
     * @nullable
     */
    config?: LLMPromptListApiConfig
    readonly version: number
    /**
     * Optional note describing what changed in this version. Set when the version is published.
     * @nullable
     */
    readonly version_description: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
    readonly deleted: boolean
    readonly is_latest: boolean
    readonly latest_version: number
    readonly version_count: number
    readonly first_version_created_at: string
    readonly outline: readonly LLMPromptOutlineEntryApi[]
    /** Names of the labels currently pointing at this version. */
    readonly labels: readonly string[]
    /** Key for this prompt's rows in the activity log, e.g. for the History tab. Derived from the name, at most 72 characters. */
    readonly activity_item_id: string
    readonly prompt_preview: string
    readonly prompt_size_bytes: number
    readonly all_labels: readonly LLMPromptLabelSummaryApi[]
    /** @nullable */
    readonly resolved_references: readonly LLMPromptResolvedReferenceApi[] | null
}

export interface PaginatedLLMPromptListListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LLMPromptListApi[]
}

/**
 * Optional JSON object with model parameters or any agent configuration (e.g. model, temperature, tools). Versioned with the prompt and returned as-is when fetching it. Don't store secrets here: config is returned to anyone who can read the prompt.
 * @nullable
 */
export type LLMPromptApiConfig = { [key: string]: unknown } | null

export interface LLMPromptApi {
    readonly id: string
    /**
     * Unique prompt name using letters, numbers, hyphens, and underscores only.
     * @maxLength 255
     */
    name: string
    /** Prompt payload as JSON or string data. */
    prompt: unknown
    /**
     * Optional JSON object with model parameters or any agent configuration (e.g. model, temperature, tools). Versioned with the prompt and returned as-is when fetching it. Don't store secrets here: config is returned to anyone who can read the prompt.
     * @nullable
     */
    config?: LLMPromptApiConfig
    readonly version: number
    /**
     * Optional note describing what changed in this version. Set when the version is published.
     * @maxLength 400
     * @nullable
     */
    version_description?: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
    readonly deleted: boolean
    readonly is_latest: boolean
    readonly latest_version: number
    readonly version_count: number
    readonly first_version_created_at: string
    readonly outline: readonly LLMPromptOutlineEntryApi[]
    /** Names of the labels currently pointing at this version. */
    readonly labels: readonly string[]
    /** Key for this prompt's rows in the activity log, e.g. for the History tab. Derived from the name, at most 72 characters. */
    readonly activity_item_id: string
}

/**
 * JSON object with model parameters or any agent configuration stored with this version, or null when the version has none. Omitted when 'content=preview' or 'content=none'.
 * @nullable
 */
export type LLMPromptPublicApiConfig = { [key: string]: unknown } | null

export interface LLMPromptPublicApi {
    id: string
    name: string
    /** Full prompt content. Omitted when 'content=preview' or 'content=none'. */
    prompt?: unknown
    /**
     * JSON object with model parameters or any agent configuration stored with this version, or null when the version has none. Omitted when 'content=preview' or 'content=none'.
     * @nullable
     */
    config?: LLMPromptPublicApiConfig
    /** First 160 characters of the prompt. Only present when 'content=preview'. */
    prompt_preview?: string
    /** Flat list of markdown headings parsed from the prompt. Useful as a lightweight table of contents. */
    outline: LLMPromptOutlineEntryApi[]
    version: number
    /** The label this prompt was fetched by. Only present when fetching with the label parameter. */
    label?: string
    /** The exact prompt versions spliced into the returned content, in order of first appearance. Empty when the prompt has no references. Only present when references were resolved. */
    resolved_references?: LLMPromptResolvedReferenceApi[]
    created_at: string
    updated_at: string
    deleted: boolean
    is_latest: boolean
    latest_version: number
    version_count: number
    first_version_created_at: string
}

/**
 * JSON object with model parameters or any agent configuration to store with this version. If omitted, the current version's config is carried forward; pass null to clear it. Can be combined with either prompt or edits. Don't store secrets here: config is returned to anyone who can read the prompt.
 * @nullable
 */
export type PatchedLLMPromptPublishApiConfig = { [key: string]: unknown } | null

export interface LLMPromptEditOperationApi {
    /** Text to find in the current prompt. Must match exactly once. */
    old: string
    /** Replacement text. */
    new: string
}

export interface PatchedLLMPromptPublishApi {
    /** Full prompt payload to publish as a new version. Mutually exclusive with edits. */
    prompt?: unknown
    /** List of find/replace operations to apply to the current prompt version. Each edit's 'old' text must match exactly once. Edits are applied sequentially. Mutually exclusive with prompt. */
    edits?: LLMPromptEditOperationApi[]
    /**
     * JSON object with model parameters or any agent configuration to store with this version. If omitted, the current version's config is carried forward; pass null to clear it. Can be combined with either prompt or edits. Don't store secrets here: config is returned to anyone who can read the prompt.
     * @nullable
     */
    config?: PatchedLLMPromptPublishApiConfig
    /**
     * Latest version you are editing from. Used for optimistic concurrency checks.
     * @minimum 1
     */
    base_version?: number
    /**
     * Optional note describing what changed in this version. Shown in the version history.
     * @maxLength 400
     */
    version_description?: string
}

export interface LLMPromptReferencedConflictApi {
    /** What is still referenced and what to do next. */
    detail: string
    /** Names of the prompts whose latest or labeled version holds the reference. */
    referencing_prompts: string[]
}

export interface LLMPromptDuplicateApi {
    /**
     * Name for the duplicated prompt. Must be unique and use only letters, numbers, hyphens, and underscores.
     * @maxLength 255
     */
    new_name: string
}

export interface LLMPromptSetLabelApi {
    /**
     * Prompt version this label should point to. If the label already exists on another version of the prompt, it is moved there.
     * @minimum 1
     */
    version: number
}

export interface LLMPromptLabelApi {
    readonly id: string
    /** Label name, e.g. 'production'. Points to exactly one version of the prompt. */
    readonly name: string
    /** Name of the prompt this label belongs to. */
    readonly prompt_name: string
    readonly version: number
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
}

export interface LLMPromptVersionSummaryApi {
    readonly id: string
    readonly version: number
    /** @nullable */
    readonly version_description: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly is_latest: boolean
    /** Names of the labels currently pointing at this version. */
    readonly labels: readonly string[]
}

export interface LLMPromptReferencedByApi {
    /** Prompt whose latest or labeled version references this prompt. */
    name: string
    /**
     * Label of this prompt the reference follows, or null when it pins a version.
     * @nullable
     */
    label: string | null
    /**
     * Version of this prompt the reference pins, or null when it follows a label.
     * @nullable
     */
    version: number | null
}

export interface LLMPromptResolveResponseApi {
    prompt: LLMPromptApi
    versions: LLMPromptVersionSummaryApi[]
    has_more: boolean
    /** All labels on this prompt with the version each one currently points to, across all versions (not just the returned page). */
    labels: LLMPromptLabelApi[]
    /** Prompts whose latest or labeled version references this prompt, with the label or version each reference uses. Empty when nothing references this prompt. At most 100 entries, ordered by prompt name. */
    referenced_by: LLMPromptReferencedByApi[]
}

export type LlmAnalyticsPersonalSpendListParams = {
    /**
     * When set, additionally return a `by_bucket` breakdown: a time-ascending UTC cost series for the scoped product at this bucket size in minutes, with per-bucket cost split into uncached input / output / cache read / cache creation components plus the matching token sums. Supported bucket sizes: 5, 15, 30, 60. The window may span at most 600 buckets of the chosen size (e.g. 50 hours at 5-minute buckets).
     *
     * * `5` - 5
     * * `15` - 15
     * * `30` - 30
     * * `60` - 60
     */
    bucket_minutes?: LlmAnalyticsPersonalSpendListBucketMinutes
    /**
     * Start of the spend window. Accepts absolute dates (`2026-04-23`) or relative strings (`-7d`, `-1m`, etc.) — same parser used elsewhere in PostHog. Defaults to `-30d`. The window between `date_from` and `date_to` cannot exceed 90 days.
     * @minLength 1
     * @maxLength 32
     */
    date_from?: string
    /**
     * End of the spend window. Accepts the same formats as `date_from`. Defaults to `now` when omitted.
     * @maxLength 32
     * @nullable
     */
    date_to?: string | null
    /**
     * Maximum number of rows to return per breakdown (1-200, defaults to 50). Each breakdown returns up to this many rows ordered by cost descending. Per-breakdown `truncated: true` indicates more rows exist beyond the limit.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Required `ai_product` key to scope the tool / model / trace breakdowns to a single product. Only the following products are currently supported: posthog_code.
     * @minLength 1
     * @maxLength 64
     */
    product: string
    /**
     * If true, bypass the result cache and re-run the underlying queries against ClickHouse.
     */
    refresh?: boolean
}

export type LlmAnalyticsPersonalSpendListBucketMinutes =
    (typeof LlmAnalyticsPersonalSpendListBucketMinutes)[keyof typeof LlmAnalyticsPersonalSpendListBucketMinutes]

export const LlmAnalyticsPersonalSpendListBucketMinutes = {
    Number5: 5,
    Number15: 15,
    Number30: 30,
    Number60: 60,
} as const

export type AiObservabilityErrorsListParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only errors from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * How many errors a page holds, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * How many errors to skip before the page starts, from 0 to 16777115. Defaults to 0.
     * @minimum 0
     * @maximum 16777115
     */
    offset?: number
    /**
     * Sorts the errors, largest first, by occurrences, by change from the previous period, by traces, by users, or by the latest occurrence. Defaults to occurrences.
     *
     * * `occurrences` - Occurrences
     * * `change` - Change
     * * `traces` - Traces
     * * `users` - Users
     * * `last_seen` - Last seen
     * @minLength 1
     */
    order?: AiObservabilityErrorsListOrder
    /**
     * Up to 50 property filters as a JSON-encoded list. Errors are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Text to look for in the error message, ignoring case. It narrows the counts too. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    search?: string
    /**
     * Lists only the increasing, the decreasing or the new errors. The counts ignore it.
     *
     * * `increasing` - Increasing
     * * `decreasing` - Decreasing
     * * `new` - New
     * @minLength 1
     */
    view?: AiObservabilityErrorsListView
}

export type AiObservabilityErrorsListOrder =
    (typeof AiObservabilityErrorsListOrder)[keyof typeof AiObservabilityErrorsListOrder]

export const AiObservabilityErrorsListOrder = {
    Occurrences: 'occurrences',
    Change: 'change',
    Traces: 'traces',
    Users: 'users',
    LastSeen: 'last_seen',
} as const

export type AiObservabilityErrorsListView =
    (typeof AiObservabilityErrorsListView)[keyof typeof AiObservabilityErrorsListView]

export const AiObservabilityErrorsListView = {
    Increasing: 'increasing',
    Decreasing: 'decreasing',
    New: 'new',
} as const

export type AiObservabilityErrorsRetrieveParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only errors from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Up to 50 property filters as a JSON-encoded list. Errors are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilityErrorsFirstSeenCreateParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
}

export type AiObservabilityErrorsNewCountRetrieveParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only errors from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Up to 50 property filters as a JSON-encoded list. Errors are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Text to look for in the error message, ignoring case. It narrows the counts too. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    search?: string
}

export type AiObservabilityInstrumentationChecklistRetrieveParams = {
    /**
     * Grade the checks against a fresh read instead of a recent cached one. Use it after changing instrumentation, when a cached verdict would still describe the old code.
     */
    refresh?: boolean
}

export type AiObservabilityOfflineExperimentsListParams = {
    /**
     * Exact application revision.
     * @minLength 1
     * @maxLength 255
     */
    application_version?: string
    /**
     * Filter experiments by the author's user ID.
     * @minimum 1
     */
    created_by?: number
    /**
     * Only include experiments without an author.
     */
    created_by_is_null?: boolean
    /**
     * Continuation cursor returned by the previous page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Exact durable dataset identifier.
     * @minLength 1
     * @maxLength 255
     */
    dataset_identifier?: string
    /**
     * Exact durable dataset revision identifier.
     * @minLength 1
     * @maxLength 255
     */
    dataset_revision_identifier?: string
    /**
     * Exact dataset source.
     * @minLength 1
     * @maxLength 255
     */
    dataset_source?: string
    /**
     * Inclusive execution start time, in ISO 8601 format.
     */
    date_from?: string
    /**
     * Exclusive execution end time, in ISO 8601 format.
     */
    date_to?: string
    /**
     * Page size, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Exact model revision.
     * @minLength 1
     * @maxLength 255
     */
    model_version?: string
    /**
     * Exact prompt revision.
     * @minLength 1
     * @maxLength 255
     */
    prompt_version?: string
    /**
     * Filter ci, local, scheduled, or not_specified for omitted run source.
     * @minLength 1
     * @maxLength 16
     */
    run_source?: string
    /**
     * Restrict results to this scorer definition.
     */
    scorer_definition_id?: string
    /**
     * Comma-separated list of at most 20 distinct scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids?: string
    /**
     * Search experiment names.
     * @minLength 1
     * @maxLength 400
     */
    search?: string
    /**
     * Comma-separated uploading, completed, or failed states. History defaults to completed; lists include all.
     * @minLength 1
     * @maxLength 32
     */
    statuses?: string
    /**
     * Exact evaluation suite identifier.
     * @minLength 1
     * @maxLength 255
     */
    suite_key?: string
    /**
     * Match any selected tag (OR) or all selected tags (AND).
     *
     * * `any` - Any
     * * `all` - All
     * @minLength 1
     */
    tag_match?: AiObservabilityOfflineExperimentsListTagMatch
    /**
     * JSON array of tag names, for example ["quality","production"]. Up to 20 tags. An empty array disables tag filtering.
     */
    tags?: string
}

export type AiObservabilityOfflineExperimentsListTagMatch =
    (typeof AiObservabilityOfflineExperimentsListTagMatch)[keyof typeof AiObservabilityOfflineExperimentsListTagMatch]

export const AiObservabilityOfflineExperimentsListTagMatch = {
    Any: 'any',
    All: 'all',
} as const

export type AiObservabilityOfflineExperimentsItemsListParams = {
    /**
     * Continuation cursor returned by the previous page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Page size, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Comma-separated list of at most 20 distinct scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids?: string
}

export type AiObservabilityOfflineExperimentsItemsDestroyParams = {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
}

export type AiObservabilityOfflineExperimentsItemsPayloadDestroyParams = {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
}

export type AiObservabilityOfflineExperimentsItemsResultsListParams = {
    /**
     * Continuation cursor returned by the previous page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Page size, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Restrict results to this scorer definition.
     */
    scorer_definition_id?: string
    /**
     * Comma-separated list of at most 20 distinct scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids?: string
}

export type AiObservabilityOfflineExperimentsResultCellsRetrieveParams = {
    /**
     * Comma-separated list of 1 to 50 distinct item UUIDs belonging to this experiment.
     * @minLength 1
     * @maxLength 1849
     */
    item_ids: string
    /**
     * Comma-separated list of 1 to 20 distinct authorized scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids: string
}

export type AiObservabilityOfflineExperimentsResultsDestroyParams = {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
}

export type AiObservabilityOfflineExperimentsResultsPayloadDestroyParams = {
    /**
     * Revision returned by the latest read of this item, result, or payload.
     * @minimum 0
     */
    revision: number
}

export type AiObservabilityOfflineExperimentsScorerSummariesListParams = {
    /**
     * Continuation cursor returned by the previous page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Page size, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Restrict results to this scorer definition.
     */
    scorer_definition_id?: string
    /**
     * Comma-separated list of at most 20 distinct scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids?: string
}

export type AiObservabilityOfflineScorersHistoryListParams = {
    /**
     * Exact application revision.
     * @minLength 1
     * @maxLength 255
     */
    application_version?: string
    /**
     * Split history by this property. Model uses the run's model for experiment scores. For item scores it uses the item's model, falling back to the run's model.
     *
     * * `model_version` - Model
     * * `prompt_version` - Prompt version
     * * `application_version` - Application version
     * * `suite_key` - Suite
     * * `run_source` - Run source
     * @minLength 1
     */
    breakdown?: AiObservabilityOfflineScorersHistoryListBreakdown
    /**
     * Filter experiments by the author's user ID.
     * @minimum 1
     */
    created_by?: number
    /**
     * Only include experiments without an author.
     */
    created_by_is_null?: boolean
    /**
     * Continuation cursor returned by the previous page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Exact durable dataset identifier.
     * @minLength 1
     * @maxLength 255
     */
    dataset_identifier?: string
    /**
     * Exact durable dataset revision identifier.
     * @minLength 1
     * @maxLength 255
     */
    dataset_revision_identifier?: string
    /**
     * Exact dataset source.
     * @minLength 1
     * @maxLength 255
     */
    dataset_source?: string
    /**
     * Inclusive execution start time, in ISO 8601 format.
     */
    date_from?: string
    /**
     * Exclusive execution end time, in ISO 8601 format.
     */
    date_to?: string
    /**
     * Page size, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Exact model revision.
     * @minLength 1
     * @maxLength 255
     */
    model_version?: string
    /**
     * Exact prompt revision.
     * @minLength 1
     * @maxLength 255
     */
    prompt_version?: string
    /**
     * Filter ci, local, scheduled, or not_specified for omitted run source.
     * @minLength 1
     * @maxLength 16
     */
    run_source?: string
    /**
     * Comma-separated list of at most 20 distinct scorer-version UUIDs.
     * @minLength 1
     * @maxLength 739
     */
    scorer_version_ids?: string
    /**
     * Search experiment names.
     * @minLength 1
     * @maxLength 400
     */
    search?: string
    /**
     * Comma-separated uploading, completed, or failed states. History defaults to completed; lists include all.
     * @minLength 1
     * @maxLength 32
     */
    statuses?: string
    /**
     * Exact evaluation suite identifier.
     * @minLength 1
     * @maxLength 255
     */
    suite_key?: string
    /**
     * Match any selected tag (OR) or all selected tags (AND).
     *
     * * `any` - Any
     * * `all` - All
     * @minLength 1
     */
    tag_match?: AiObservabilityOfflineScorersHistoryListTagMatch
    /**
     * JSON array of tag names, for example ["quality","production"]. Up to 20 tags. An empty array disables tag filtering.
     */
    tags?: string
}

export type AiObservabilityOfflineScorersHistoryListBreakdown =
    (typeof AiObservabilityOfflineScorersHistoryListBreakdown)[keyof typeof AiObservabilityOfflineScorersHistoryListBreakdown]

export const AiObservabilityOfflineScorersHistoryListBreakdown = {
    ModelVersion: 'model_version',
    PromptVersion: 'prompt_version',
    ApplicationVersion: 'application_version',
    SuiteKey: 'suite_key',
    RunSource: 'run_source',
} as const

export type AiObservabilityOfflineScorersHistoryListTagMatch =
    (typeof AiObservabilityOfflineScorersHistoryListTagMatch)[keyof typeof AiObservabilityOfflineScorersHistoryListTagMatch]

export const AiObservabilityOfflineScorersHistoryListTagMatch = {
    Any: 'any',
    All: 'all',
} as const

export type AiObservabilityPeopleListParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only people whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Whether to list anonymous people, whose events carry the trace id as their distinct id.
     */
    include_anonymous?: boolean
    /**
     * How many people a page holds, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * How many people to skip before the page starts, from 0 to 10000. Defaults to 0.
     * @minimum 0
     * @maximum 10000
     */
    offset?: number
    /**
     * last_seen lists the most recently seen people first, and cost lists the people whose events cost the most first, with unknown costs last. Ties go by person id. Defaults to last seen.
     *
     * * `last_seen` - Last seen
     * * `cost` - Cost
     * @minLength 1
     */
    order?: AiObservabilityPeopleListOrder
    /**
     * Lists only the person with this UUID.
     */
    person_id?: string
    /**
     * Text to look for in the distinct ids of each person's AI events in the date range and in their display name properties, ignoring case. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    person_search?: string
    /**
     * Up to 50 property filters as a JSON-encoded list. A person is listed when one of their events in range matches every filter, and their row counts only such events. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Lists only people with no AI activity in the 30 days before the range starts, a slower read. The response's count follows the view, and its counts field does not.
     *
     * * `new` - New
     * @minLength 1
     */
    view?: AiObservabilityPeopleListView
}

export type AiObservabilityPeopleListOrder =
    (typeof AiObservabilityPeopleListOrder)[keyof typeof AiObservabilityPeopleListOrder]

export const AiObservabilityPeopleListOrder = {
    LastSeen: 'last_seen',
    Cost: 'cost',
} as const

export type AiObservabilityPeopleListView =
    (typeof AiObservabilityPeopleListView)[keyof typeof AiObservabilityPeopleListView]

export const AiObservabilityPeopleListView = {
    New: 'new',
} as const

export type AiObservabilityPeopleRetrieveParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Up to 50 property filters as a JSON-encoded list. The person's row counts only their events that match every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilityPeopleNewCountRetrieveParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only people whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Whether to list anonymous people, whose events carry the trace id as their distinct id.
     */
    include_anonymous?: boolean
    /**
     * Lists only the person with this UUID.
     */
    person_id?: string
    /**
     * Text to look for in the distinct ids of each person's AI events in the date range and in their display name properties, ignoring case. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    person_search?: string
    /**
     * Up to 50 property filters as a JSON-encoded list. A person is listed when one of their events in range matches every filter, and their row counts only such events. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilitySessionsListParams = {
    /**
     * The nextCursor of the previous page, to read the page after it. Leave it out for the first page.
     * @minLength 1
     */
    cursor?: string
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only sessions with a trace whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * How many sessions a page holds, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Lists only sessions with a trace where any event belongs to the person with this UUID. A listed trace keeps the events of other people.
     */
    person_id?: string
    /**
     * Up to 50 property filters as a JSON-encoded list. A session is listed when one of its traces has an event that matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Text to look for in the inputs and outputs of the generations and embeddings of the session's traces, ignoring case. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    search?: string
}

export type AiObservabilitySessionsTurnsRetrieveParams = {
    /**
     * A trace id, to read the page that holds that turn with the turns before it. A trace outside the session reads the first page. Send only one of cursor, before_cursor and around.
     * @minLength 1
     * @maxLength 1000
     */
    around?: string
    /**
     * The previousCursor of a page, to read the page before it. Send only one of cursor, before_cursor and around.
     * @minLength 1
     */
    before_cursor?: string
    /**
     * The nextCursor of a page, to read the page after it. Leave out cursor, before_cursor and around for the session's first page.
     * @minLength 1
     */
    cursor?: string
    /**
     * How many turns a page holds, from 1 to 20. Defaults to 20.
     * @minimum 1
     * @maximum 20
     */
    limit?: number
    /**
     * When the session's first turn happened, as carried by links into it. Lets a session older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilitySessionsRetrieveParams = {
    /**
     * When the session's first turn happened, as carried by links into it. Lets a session older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityToolsListParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only tools from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * How many tools a page holds, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * How many tools to skip before the page starts, from 0 to 16777115. Defaults to 0.
     * @minimum 0
     * @maximum 16777115
     */
    offset?: number
    /**
     * Sorts the tools, largest first, by calls, by change from the previous period, by traces, by failure rate, or by the latest call. Tools with no captured result sort last by failure rate. Defaults to calls.
     *
     * * `calls` - Calls
     * * `change` - Change
     * * `traces` - Traces
     * * `failure_rate` - Failure rate
     * * `last_seen` - Last seen
     * @minLength 1
     */
    order?: AiObservabilityToolsListOrder
    /**
     * Up to 50 property filters as a JSON-encoded list. Tools are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Text to look for in the tool name, ignoring case. It narrows the counts too. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    search?: string
    /**
     * Lists only the failing tools. The counts ignore it.
     *
     * * `failing` - Failing
     * @minLength 1
     */
    view?: AiObservabilityToolsListView
}

export type AiObservabilityToolsListOrder =
    (typeof AiObservabilityToolsListOrder)[keyof typeof AiObservabilityToolsListOrder]

export const AiObservabilityToolsListOrder = {
    Calls: 'calls',
    Change: 'change',
    Traces: 'traces',
    FailureRate: 'failure_rate',
    LastSeen: 'last_seen',
} as const

export type AiObservabilityToolsListView =
    (typeof AiObservabilityToolsListView)[keyof typeof AiObservabilityToolsListView]

export const AiObservabilityToolsListView = {
    Failing: 'failing',
} as const

export type AiObservabilityToolsRetrieveParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only tools from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Up to 50 property filters as a JSON-encoded list. Tools are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilityToolsTraceCallsCreateParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only tools from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Up to 50 property filters as a JSON-encoded list. Tools are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilityToolsTraceSharesCreateParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only tools from traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * Up to 50 property filters as a JSON-encoded list. Tools are read from the traces where one event matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
}

export type AiObservabilityTracesListParams = {
    /**
     * The nextCursor of the previous page, to read the page after it. Leave it out for the first page.
     * @minLength 1
     */
    cursor?: string
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Lists only traces where any event has this normalized error message, as the errors list shows it. A listed trace keeps its other events.
     * @maxLength 65536
     */
    error?: string
    /**
     * Lists only traces where a call to the tool with this name failed. A listed trace keeps its other events.
     * @maxLength 65536
     */
    failed_tool?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
    /**
     * Lists only traces whose events belong to the group with this key. Send it with group_type_index.
     * @minLength 1
     * @maxLength 65536
     */
    group_key?: string
    /**
     * The index of the group type that group_key belongs to, from 0 to 4. Send it with group_key.
     * @minimum 0
     * @maximum 4
     */
    group_type_index?: number
    /**
     * How many traces a page holds, from 1 to 100. Defaults to 50.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Lists only traces where any event belongs to the person with this UUID. A listed trace keeps the events of other people.
     */
    person_id?: string
    /**
     * Up to 50 property filters as a JSON-encoded list. A trace is listed when one of its events matches every filter. Supported types are event, event_metadata, person, session, group, cohort and element, plus hogql, data_warehouse and data_warehouse_person_property, which need the query:read scope.
     */
    properties?: string
    /**
     * Text to look for in the inputs and outputs of the trace's generations and embeddings, ignoring case. Leading and trailing spaces are ignored, and a blank value searches nothing.
     * @maxLength 1000
     */
    search?: string
    /**
     * Lists only traces where any event called the tool with this name. A listed trace keeps its other events.
     * @maxLength 65536
     */
    tool?: string
    /**
     * `errors` lists only traces with an error, `feedback` only traces with user feedback, and `needs_review` only traces that errored and have no saved human review. The counts ignore it.
     *
     * * `errors` - errors
     * * `feedback` - feedback
     * * `needs_review` - needs_review
     * @minLength 1
     */
    view?: AiObservabilityTracesListView
}

export type AiObservabilityTracesListView =
    (typeof AiObservabilityTracesListView)[keyof typeof AiObservabilityTracesListView]

export const AiObservabilityTracesListView = {
    Errors: 'errors',
    Feedback: 'feedback',
    NeedsReview: 'needs_review',
} as const

export type AiObservabilityTracesClustersRetrieveParams = {
    /**
     * When the trace started, as the trace resource's createdAt. Bounds which clustering runs are read.
     */
    created_at: string
}

export type AiObservabilityTracesDistributedTracesRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesExportsContentRetrieveParams = {
    /**
     * What the file is read for. Only a download is recorded as one.
     *
     * * `download` - Download
     * * `copy` - Copy
     * @minLength 1
     */
    purpose?: AiObservabilityTracesExportsContentRetrievePurpose
}

export type AiObservabilityTracesExportsContentRetrievePurpose =
    (typeof AiObservabilityTracesExportsContentRetrievePurpose)[keyof typeof AiObservabilityTracesExportsContentRetrievePurpose]

export const AiObservabilityTracesExportsContentRetrievePurpose = {
    Download: 'download',
    Copy: 'copy',
} as const

export type AiObservabilityTracesFeedbackRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesNodesRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesNodesDatasetItemRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Saved as the dataset item's source timestamp, and lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint: string
}

export type AiObservabilityTracesNodesParserTestCreateParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesNodesRawRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesPullRequestRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesSearchRetrieveParams = {
    /**
     * The text to find in the trace's steps, ignoring case.
     * @minLength 1
     * @maxLength 200
     */
    q: string
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesSummaryCreateParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesRetrieveParams = {
    /**
     * When the trace happened, as carried by links into it. Lets a trace older than the AI events retention load from the shared events table.
     */
    timestamp_hint?: string
}

export type AiObservabilityTracesMetricsListParams = {
    /**
     * Start of the date range, as an ISO 8601 date or datetime, a relative date such as -24h or -7d, or all for the past year. Defaults to seven days ago.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the date range, as an ISO 8601 date or datetime or a relative date. A date without a time includes that whole day. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Whether to leave out events from the project's test accounts. Defaults to the project's own setting for filtering test accounts.
     * @nullable
     */
    filter_test_accounts?: boolean | null
}

export type DatasetItemsListParams = {
    /**
     * Return archived items instead of active items.
     */
    archived?: boolean
    /**
     * Dataset whose items should be returned.
     */
    dataset: string
    /**
     * Number of results to return per page.
     * @maximum 25
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Return the exact dataset snapshot at this revision.
     * @minimum 1
     */
    revision?: number
}

export type DatasetItemsRetrieveParams = {
    /**
     * Return the item as it appeared at this exact dataset revision.
     * @minimum 1
     */
    revision?: number
}

/**
 * Replacement input. Omit to keep the current value.
 */
export type DatasetItemsPartialUpdateBodyInput = { [key: string]: unknown } | unknown[] | string | number | boolean

/**
 * Replacement expected output. Send null to clear it.
 */
export type DatasetItemsPartialUpdateBodyExpectedOutput =
    | { [key: string]: unknown }
    | unknown[]
    | string
    | number
    | boolean
    | null

/**
 * Replacement metadata object. Send an empty object to clear it.
 */
export type DatasetItemsPartialUpdateBodyMetadata = { [key: string]: unknown }

export type DatasetItemsPartialUpdateBody = {
    /**
     * Current item version observed by the caller.
     * @minimum 1
     */
    base_version: number
    /** Replacement input. Omit to keep the current value. */
    input?: DatasetItemsPartialUpdateBodyInput
    /** Replacement expected output. Send null to clear it. */
    expected_output?: DatasetItemsPartialUpdateBodyExpectedOutput
    /** Replacement metadata object. Send an empty object to clear it. */
    metadata?: DatasetItemsPartialUpdateBodyMetadata
}

export type DatasetItemsVersionsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type DatasetsListParams = {
    /**
     * Return archived datasets instead of active datasets.
     */
    archived?: boolean
    /**
     * Filter to these dataset IDs. Repeat the parameter or pass one comma-separated list, up to 100 IDs.
     * @minItems 1
     * @maxItems 100
     */
    id__in?: string[]
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Field and direction used to order results.
     *
     * * `created_at` - created_at
     * * `-created_at` - -created_at
     * * `updated_at` - updated_at
     * * `-updated_at` - -updated_at
     * @minLength 1
     */
    order_by?: string
    /**
     * Search dataset names, descriptions, and metadata.
     * @minLength 1
     */
    search?: string
    /**
     * Match any selected tag (OR) or all selected tags (AND). Additional tags are allowed.
     *
     * * `any` - Any
     * * `all` - All
     * @minLength 1
     */
    tag_match?: DatasetsListTagMatch
    /**
     * JSON array of tag names, for example ["quality","production"]. Up to 20 tags. An empty array disables tag filtering.
     */
    tags?: string
}

export type DatasetsListTagMatch = (typeof DatasetsListTagMatch)[keyof typeof DatasetsListTagMatch]

export const DatasetsListTagMatch = {
    Any: 'any',
    All: 'all',
} as const

export type DatasetsRevisionsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type DatasetsRetentionRetrieveParams = {
    /**
     * Whether to return expiring datasets or older revisions. Counts always include both.
     *
     * * `datasets` - Datasets
     * * `revisions` - Older revisions
     * @minLength 1
     */
    kind?: DatasetsRetentionRetrieveKind
    /**
     * Maximum entries to return, up to 50.
     * @minimum 1
     * @maximum 50
     */
    limit?: number
    /**
     * Number of expiring entries to skip.
     * @minimum 0
     */
    offset?: number
}

export type DatasetsRetentionRetrieveKind =
    (typeof DatasetsRetentionRetrieveKind)[keyof typeof DatasetsRetentionRetrieveKind]

export const DatasetsRetentionRetrieveKind = {
    Datasets: 'datasets',
    Revisions: 'revisions',
} as const

export type EvaluationsListParams = {
    /**
     * Filter evaluations by directory UUID.
     */
    directory_id?: string
    /**
     * Filter evaluations by whether they are at the top level.
     */
    directory_id__isnull?: boolean
    /**
     * Filter by enabled status
     */
    enabled?: boolean
    /**
     * Filter by evaluation type
     *
     * * `llm_judge` - LLM as a judge
     * * `hog` - Hog
     * * `sentiment` - Sentiment analysis
     */
    evaluation_type?: EvaluationsListEvaluationType
    /**
     * Multiple values may be separated by commas.
     */
    id__in?: string[]
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Ordering
     *
     * * `created_at` - Created At
     * * `-created_at` - Created At (descending)
     * * `updated_at` - Updated At
     * * `-updated_at` - Updated At (descending)
     * * `name` - Name
     * * `-name` - Name (descending)
     */
    order_by?: string[]
    /**
     * Search in name or description
     */
    search?: string
}

export type EvaluationsListEvaluationType =
    (typeof EvaluationsListEvaluationType)[keyof typeof EvaluationsListEvaluationType]

export const EvaluationsListEvaluationType = {
    Hog: 'hog',
    LlmJudge: 'llm_judge',
    Sentiment: 'sentiment',
} as const

export type EvaluationsBackfillsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type EvaluationsRunsRetrieveParams = {
    /**
     * Start of the period: a date for the whole day in the project's timezone, an ISO 8601 datetime, or a relative date such as `-7d` or `mStart` for the whole day it falls on. Without `date_to`, `-24h` is the exact 24 hours up to the current minute and `-7d` the 7 whole days up to and including today. `all` is refused as too long. Defaults to 13 days before `date_to`.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the period: a date or a relative date includes that whole day, a datetime is an exclusive instant. Defaults to today.
     * @minLength 1
     */
    date_to?: string
    /**
     * How many runs to return, newest first.
     * @minimum 1
     * @maximum 50
     */
    limit?: number
    /**
     * Only runs with this outcome. passed and failed follow the evaluation's passing rule, and an evaluation without one rejects them with a 400. not_applicable is the runs the evaluator found do not apply, for any evaluation. Without it, every graded run, including scored, categorized and sentiment runs, and no not applicable runs.
     *
     * * `passed` - Passed
     * * `failed` - Failed
     * * `not_applicable` - Not applicable
     * @minLength 1
     */
    outcome?: EvaluationsRunsRetrieveOutcome
    /**
     * Skip the result cached for the last five minutes and compute it again.
     */
    refresh?: boolean
}

export type EvaluationsRunsRetrieveOutcome =
    (typeof EvaluationsRunsRetrieveOutcome)[keyof typeof EvaluationsRunsRetrieveOutcome]

export const EvaluationsRunsRetrieveOutcome = {
    Passed: 'passed',
    Failed: 'failed',
    NotApplicable: 'not_applicable',
} as const

export type EvaluationsScoreDistributionRetrieveParams = {
    /**
     * Start of the period: a date for the whole day in the project's timezone, an ISO 8601 datetime, or a relative date such as `-7d` or `mStart` for the whole day it falls on. Without `date_to`, `-24h` is the exact 24 hours up to the current minute and `-7d` the 7 whole days up to and including today. `all` is refused as too long. Defaults to 13 days before `date_to`.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the period: a date or a relative date includes that whole day, a datetime is an exclusive instant. Defaults to today.
     * @minLength 1
     */
    date_to?: string
    /**
     * Skip the result cached for the last five minutes and compute it again.
     */
    refresh?: boolean
}

export type EvaluationsOverviewRetrieveParams = {
    /**
     * Only the evaluations that need attention: any for at least one reason, or errored, silent (no results in the period) or worse (results got worse than the previous period). The totals cover only those evaluations, and the attention counts still cover the whole scope.
     *
     * * `any` - Any
     * * `errored` - Errored
     * * `silent` - Silent
     * * `worse` - Worse
     * @minLength 1
     */
    attention?: EvaluationsOverviewRetrieveAttention
    /**
     * Start of the period: a date for the whole day in the project's timezone, an ISO 8601 datetime, or a relative date such as `-7d` or `mStart` for the whole day it falls on. Without `date_to`, `-24h` is the exact 24 hours up to the current minute and `-7d` the 7 whole days up to and including today. `all` is refused as too long. Defaults to 13 days before `date_to`.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the period: a date or a relative date includes that whole day, a datetime is an exclusive instant. Defaults to today.
     * @minLength 1
     */
    date_to?: string
    /**
     * Only these evaluations. Defaults to every evaluation the user can see.
     */
    evaluation_ids?: string[]
    /**
     * Skip the result cached for the last five minutes and compute it again.
     */
    refresh?: boolean
}

export type EvaluationsOverviewRetrieveAttention =
    (typeof EvaluationsOverviewRetrieveAttention)[keyof typeof EvaluationsOverviewRetrieveAttention]

export const EvaluationsOverviewRetrieveAttention = {
    Any: 'any',
    Errored: 'errored',
    Silent: 'silent',
    Worse: 'worse',
} as const

export type LlmAnalyticsClusteringJobsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LlmAnalyticsEvaluationReportsListParams = {
    /**
     * Only return report configs for this evaluation UUID.
     */
    evaluation?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LlmAnalyticsEvaluationReportsRunsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LlmAnalyticsModelsRetrieveParams = {
    /**
     * Optional provider key UUID. When supplied, models reachable with that specific key are returned (useful for Azure OpenAI, where the deployment list depends on the configured endpoint). A key belongs to exactly one provider, so `provider` may be omitted alongside it; when both are given they must agree.
     */
    key_id?: string
    /**
     * LLM provider to list models for. Omit it to list every supported provider and its models in one call.
     */
    provider?: LlmAnalyticsModelsRetrieveProvider
}

export type LlmAnalyticsModelsRetrieveProvider =
    (typeof LlmAnalyticsModelsRetrieveProvider)[keyof typeof LlmAnalyticsModelsRetrieveProvider]

export const LlmAnalyticsModelsRetrieveProvider = {
    Anthropic: 'anthropic',
    AzureOpenai: 'azure_openai',
    Fireworks: 'fireworks',
    Gemini: 'gemini',
    Minimax: 'minimax',
    Openai: 'openai',
    OpenaiCompatible: 'openai_compatible',
    Openrouter: 'openrouter',
    SystemOne: 'system_one',
    TogetherAi: 'together_ai',
} as const

export type LlmAnalyticsParserRecipesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LlmAnalyticsProviderKeyValidationsCreate200 = { [key: string]: unknown }

export type LlmAnalyticsProviderKeysListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LlmAnalyticsReviewQueueItemsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Order by `created_at` or `updated_at`.
     */
    order_by?: string
    /**
     * Filter by a specific review queue ID.
     */
    queue_id?: string
    /**
     * Search pending trace IDs.
     */
    search?: string
    /**
     * Filter by an exact trace ID.
     */
    trace_id?: string
    /**
     * Filter by multiple trace IDs separated by commas.
     */
    trace_id__in?: string
}

export type LlmAnalyticsReviewQueuesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    name?: string
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Order by `name`, `updated_at`, or `created_at`.
     */
    order_by?: string
    /**
     * Search review queue names.
     */
    search?: string
}

export type LlmAnalyticsScoreDefinitionsListParams = {
    /**
     * Filter by archived state.
     */
    archived?: boolean
    /**
     * Filter reported or composite scorers.
     *
     * * `reported` - Reported
     * * `composite` - Composite
     */
    calculation?: LlmAnalyticsScoreDefinitionsListCalculation
    /**
     * Filter by the creator's user ID.
     */
    created_by?: number
    /**
     * Find current composite scorers that depend on this input scorer.
     */
    input_definition_id?: string
    /**
     * Filter by scorer kind.
     */
    kind?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Sort by name, kind, created_at, updated_at, or current_version.
     */
    order_by?: string
    /**
     * * `item` - Item
     * * `experiment` - Experiment
     */
    scope?: LlmAnalyticsScoreDefinitionsListScope
    /**
     * Search scorers by name, short name, or description.
     */
    search?: string
    /**
     * Match any selected tag (OR) or all selected tags (AND). Additional tags are allowed.
     *
     * * `any` - Any
     * * `all` - All
     * @minLength 1
     */
    tag_match?: LlmAnalyticsScoreDefinitionsListTagMatch
    /**
     * JSON array of tag names, for example ["quality","production"]. Up to 20 tags. An empty array disables tag filtering.
     */
    tags?: string
}

export type LlmAnalyticsScoreDefinitionsListCalculation =
    (typeof LlmAnalyticsScoreDefinitionsListCalculation)[keyof typeof LlmAnalyticsScoreDefinitionsListCalculation]

export const LlmAnalyticsScoreDefinitionsListCalculation = {
    Composite: 'composite',
    Reported: 'reported',
} as const

export type LlmAnalyticsScoreDefinitionsListScope =
    (typeof LlmAnalyticsScoreDefinitionsListScope)[keyof typeof LlmAnalyticsScoreDefinitionsListScope]

export const LlmAnalyticsScoreDefinitionsListScope = {
    Experiment: 'experiment',
    Item: 'item',
} as const

export type LlmAnalyticsScoreDefinitionsListTagMatch =
    (typeof LlmAnalyticsScoreDefinitionsListTagMatch)[keyof typeof LlmAnalyticsScoreDefinitionsListTagMatch]

export const LlmAnalyticsScoreDefinitionsListTagMatch = {
    Any: 'any',
    All: 'all',
} as const

export type LlmAnalyticsScoreDefinitionsVersionsListParams = {
    /**
     * Continuation cursor from the prior page.
     * @minLength 1
     * @maxLength 2048
     */
    cursor?: string
    /**
     * Maximum versions to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type LlmAnalyticsSummarizationCreate400 = { [key: string]: unknown }

export type LlmAnalyticsSummarizationCreate403 = { [key: string]: unknown }

export type LlmAnalyticsSummarizationCreate500 = { [key: string]: unknown }

export type LlmAnalyticsSummarizationBatchCheckCreate400 = { [key: string]: unknown }

export type LlmAnalyticsSummarizationBatchCheckCreate403 = { [key: string]: unknown }

export type LlmAnalyticsTextReprCreate400 = { [key: string]: unknown }

export type LlmAnalyticsTextReprCreate500 = { [key: string]: unknown }

export type LlmAnalyticsTextReprCreate503 = { [key: string]: unknown }

export type LlmAnalyticsTraceReviewsListParams = {
    /**
     * Filter by a stable scorer definition ID.
     */
    definition_id?: string
    /**
     * Filter by multiple scorer definition IDs separated by commas.
     */
    definition_id__in?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Order by `updated_at` or `created_at`.
     */
    order_by?: string
    /**
     * Search trace IDs and comments.
     */
    search?: string
    /**
     * Filter by an exact trace ID.
     */
    trace_id?: string
    /**
     * Filter by multiple trace IDs separated by commas.
     */
    trace_id__in?: string
}

export type LlmAnalyticsTranslateCreate200 = { [key: string]: unknown }

export type LlmPromptsListParams = {
    /**
     * Return archived prompts instead of active ones. Each archived prompt appears once, at its most recent version.
     */
    archived?: boolean
    /**
     * Controls how much prompt content is included in the response. 'full' includes the full prompt, 'preview' includes a short prompt_preview, and 'none' omits prompt content entirely. The config field is only included with 'full'. The outline field is always included.
     *
     * * `full` - full
     * * `preview` - preview
     * * `none` - none
     * @minLength 1
     */
    content?: LlmPromptsListContent
    /**
     * Filter prompts by the ID of the user who created them.
     */
    created_by_id?: number
    /**
     * Return each prompt at the version this label points to, e.g. 'production'. Prompts that do not carry the label are omitted. If omitted, the latest version of every prompt is returned.
     * @minLength 1
     * @maxLength 128
     */
    label?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Field to sort the prompt list by. Prefix with '-' for descending order.
     *
     * * `name` - name
     * * `-name` - -name
     * * `created_at` - created_at
     * * `-created_at` - -created_at
     * * `updated_at` - updated_at
     * * `-updated_at` - -updated_at
     * * `version` - version
     * * `-version` - -version
     * * `latest_version` - latest_version
     * * `-latest_version` - -latest_version
     * * `version_count` - version_count
     * * `-version_count` - -version_count
     * * `first_version_created_at` - first_version_created_at
     * * `-first_version_created_at` - -first_version_created_at
     * * `prompt_size_bytes` - prompt_size_bytes
     * * `-prompt_size_bytes` - -prompt_size_bytes
     * @minLength 1
     */
    order_by?: string
    /**
     * Replace @@@prompt:...@@@ references with the referenced prompts' content in labeled results with full content. Set to false to get the raw text with the reference tags.
     */
    resolve?: boolean
    /**
     * Optional substring filter applied to prompt names and prompt content.
     */
    search?: string
}

export type LlmPromptsListContent = (typeof LlmPromptsListContent)[keyof typeof LlmPromptsListContent]

export const LlmPromptsListContent = {
    Full: 'full',
    Preview: 'preview',
    None: 'none',
} as const

export type LlmPromptsNameRetrieveParams = {
    /**
     * Controls how much prompt content is included in the response. 'full' includes the full prompt, 'preview' includes a short prompt_preview, and 'none' omits prompt content entirely. The config field is only included with 'full'. The outline field is always included.
     *
     * * `full` - full
     * * `preview` - preview
     * * `none` - none
     * @minLength 1
     */
    content?: LlmPromptsNameRetrieveContent
    /**
     * Fetch the version this label currently points to, e.g. 'production'. Lowercase letters, numbers, dots, hyphens and underscores. Mutually exclusive with version.
     * @minLength 1
     * @maxLength 128
     */
    label?: string
    /**
     * Replace @@@prompt:...@@@ references with the referenced prompts' content before returning. Set to false to get the raw text with the reference tags, e.g. for editing or export. Only applies when content is 'full'.
     */
    resolve?: boolean
    /**
     * Specific prompt version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmPromptsNameRetrieveContent =
    (typeof LlmPromptsNameRetrieveContent)[keyof typeof LlmPromptsNameRetrieveContent]

export const LlmPromptsNameRetrieveContent = {
    Full: 'full',
    Preview: 'preview',
    None: 'none',
} as const

export type LlmPromptsResolveNameRetrieveParams = {
    /**
     * Return versions older than this version number. Mutually exclusive with offset.
     * @minimum 1
     */
    before_version?: number
    /**
     * Maximum number of versions to return per page (1-100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Zero-based offset into version history for pagination. Mutually exclusive with before_version.
     * @minimum 0
     */
    offset?: number
    /**
     * Specific prompt version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
    /**
     * Exact prompt version UUID to resolve. Can be used together with version for extra safety.
     */
    version_id?: string
}
