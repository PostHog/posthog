/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `ready` - Ready
 * * `not_ready` - Not Ready
 */
export type ActivitySummaryStatusEnumApi =
    (typeof ActivitySummaryStatusEnumApi)[keyof typeof ActivitySummaryStatusEnumApi]

export const ActivitySummaryStatusEnumApi = {
    Ready: 'ready',
    NotReady: 'not_ready',
} as const

/**
 * * `building` - Building
 * * `analyzing` - Analyzing
 * * `monitoring` - Monitoring
 * * `investigating` - Investigating
 * * `operating` - Operating
 * * `experimenting` - Experimenting
 */
export type ActivitySummaryModeEnumApi = (typeof ActivitySummaryModeEnumApi)[keyof typeof ActivitySummaryModeEnumApi]

export const ActivitySummaryModeEnumApi = {
    Building: 'building',
    Analyzing: 'analyzing',
    Monitoring: 'monitoring',
    Investigating: 'investigating',
    Operating: 'operating',
    Experimenting: 'experimenting',
} as const

export interface ActivitySummaryThemeApi {
    /** A main thread of the user's work, in at most 60 characters. */
    label: string
    /** How the user works on this thread. Null on summaries from before themes had a mode.
     *
     * * `building` - Building
     * * `analyzing` - Analyzing
     * * `monitoring` - Monitoring
     * * `investigating` - Investigating
     * * `operating` - Operating
     * * `experimenting` - Experimenting */
    mode: ActivitySummaryModeEnumApi | null
    /**
     * How much of the recent activity is about this thread: high, medium or low.
     * @nullable
     */
    strength: string | null
    /** Refs into `computed.owned`, `computed.watched`, `computed.pages`, `computed.tasks` and `computed.mcp_sessions` of the same version, such as `o1`, `p2`, `t3` or `m1`, that show this thread. A ref is valid only inside one version. */
    refs: string[]
    /**
     * The last day of activity on the refs of this thread, as YYYY-MM-DD.
     * @nullable
     */
    last_seen: string | null
}

export interface ActivitySummaryOwnedObjectApi {
    /** The ref that themes cite, such as `o1`. */
    ref: string
    /** The object type in snake case, such as `dashboard` or `feature_flag`. */
    type: string
    /** The id of the object. */
    id: string
    /** The latest name of the object. */
    name: string
    /** The number of distinct days the user changed the object. */
    edit_days: number
    /** The last day the user changed the object, as YYYY-MM-DD. */
    last_at: string
    /** True when the user created the object in the window. */
    created: boolean
}

export interface ActivitySummaryWatchedObjectApi {
    /** The ref that themes cite, such as `o21`. */
    ref: string
    /** The object type, such as `dashboard` or `insight`. */
    type: string
    /** The id of the object. */
    id: string
    /** The name of the object. */
    name: string
    /** The number of distinct days the user opened the object. */
    open_days: number
    /** The last day the user opened the object, as YYYY-MM-DD. */
    last_at: string
    /** True when someone else made the object. */
    not_theirs: boolean
}

/**
 * * `product_analytics` - Product Analytics
 * * `dashboards` - Dashboards
 * * `web_analytics` - Web Analytics
 * * `session_replay` - Session Replay
 * * `heatmaps` - Heatmaps
 * * `error_tracking` - Error Tracking
 * * `experiments` - Experiments
 * * `feature_flags` - Feature Flags
 * * `early_access_features` - Early Access Features
 * * `surveys` - Surveys
 * * `product_tours` - Product Tours
 * * `notebooks` - Notebooks
 * * `cohorts` - Cohorts
 * * `persons` - Persons
 * * `data_management` - Data Management
 * * `data_warehouse` - Data Warehouse
 * * `data_pipelines` - Data Pipelines
 * * `workflows` - Workflows
 * * `ai_observability` - Ai Observability
 * * `mcp_analytics` - Mcp Analytics
 * * `logs` - Logs
 * * `tracing` - Tracing
 * * `endpoints` - Endpoints
 * * `revenue_analytics` - Revenue Analytics
 * * `customer_analytics` - Customer Analytics
 * * `inbox` - Inbox
 * * `canvases` - Canvases
 * * `support` - Support
 */
export type ActivitySummaryProductEnumApi =
    (typeof ActivitySummaryProductEnumApi)[keyof typeof ActivitySummaryProductEnumApi]

export const ActivitySummaryProductEnumApi = {
    ProductAnalytics: 'product_analytics',
    Dashboards: 'dashboards',
    WebAnalytics: 'web_analytics',
    SessionReplay: 'session_replay',
    Heatmaps: 'heatmaps',
    ErrorTracking: 'error_tracking',
    Experiments: 'experiments',
    FeatureFlags: 'feature_flags',
    EarlyAccessFeatures: 'early_access_features',
    Surveys: 'surveys',
    ProductTours: 'product_tours',
    Notebooks: 'notebooks',
    Cohorts: 'cohorts',
    Persons: 'persons',
    DataManagement: 'data_management',
    DataWarehouse: 'data_warehouse',
    DataPipelines: 'data_pipelines',
    Workflows: 'workflows',
    AiObservability: 'ai_observability',
    McpAnalytics: 'mcp_analytics',
    Logs: 'logs',
    Tracing: 'tracing',
    Endpoints: 'endpoints',
    RevenueAnalytics: 'revenue_analytics',
    CustomerAnalytics: 'customer_analytics',
    Inbox: 'inbox',
    Canvases: 'canvases',
    Support: 'support',
} as const

export interface ActivitySummaryPageVisitsApi {
    /** The ref that themes cite, such as `p1`. */
    ref: string
    /** The product whose pages the user opened.
     *
     * * `product_analytics` - Product Analytics
     * * `dashboards` - Dashboards
     * * `web_analytics` - Web Analytics
     * * `session_replay` - Session Replay
     * * `heatmaps` - Heatmaps
     * * `error_tracking` - Error Tracking
     * * `experiments` - Experiments
     * * `feature_flags` - Feature Flags
     * * `early_access_features` - Early Access Features
     * * `surveys` - Surveys
     * * `product_tours` - Product Tours
     * * `notebooks` - Notebooks
     * * `cohorts` - Cohorts
     * * `persons` - Persons
     * * `data_management` - Data Management
     * * `data_warehouse` - Data Warehouse
     * * `data_pipelines` - Data Pipelines
     * * `workflows` - Workflows
     * * `ai_observability` - Ai Observability
     * * `mcp_analytics` - Mcp Analytics
     * * `logs` - Logs
     * * `tracing` - Tracing
     * * `endpoints` - Endpoints
     * * `revenue_analytics` - Revenue Analytics
     * * `customer_analytics` - Customer Analytics
     * * `inbox` - Inbox
     * * `canvases` - Canvases
     * * `support` - Support */
    product: ActivitySummaryProductEnumApi
    /** The number of distinct days the user opened its pages. */
    open_days: number
    /** The last day the user opened its pages, as YYYY-MM-DD. */
    last_at: string
}

export interface ActivitySummaryProductSplitApi {
    /** Products where the user changed something or tagged a task, the most active first. */
    works_in: ActivitySummaryProductEnumApi[]
    /** Products the user only opened, the most opened first. */
    visits: ActivitySummaryProductEnumApi[]
}

export interface ActivitySummaryLineRefApi {
    /** The ref that themes cite, such as `t1` for a task or `m1` for an MCP session. */
    ref: string
    /** The day of the task or MCP session, as YYYY-MM-DD. */
    last_at: string
}

export interface ActivitySummaryComputedApi {
    /** The version of the shape of these fields. */
    schema_version: number
    /** Objects the user created or changed, the most edited first. */
    owned: ActivitySummaryOwnedObjectApi[]
    /** Objects the user opened on 3 or more days, the most opened first. */
    watched: ActivitySummaryWatchedObjectApi[]
    /** Products whose pages the user opened, the most opened first. */
    pages: ActivitySummaryPageVisitsApi[]
    /** The products the user works in and the products they only visit. */
    products: ActivitySummaryProductSplitApi
    /** The number of tasks the user gave to PostHog AI or the Slack agent. */
    task_count: number
    /** Tasks the user gave to PostHog AI or the Slack agent that the summary input showed, oldest first. Empty on summaries from before task refs existed. */
    tasks: ActivitySummaryLineRefApi[]
    /** Sessions of the user's AI agent over MCP that the summary input showed, oldest first. Empty on summaries from before MCP refs existed. */
    mcp_sessions: ActivitySummaryLineRefApi[]
}

export interface ActivitySummaryApi {
    /** `ready` when a summary exists. `not_ready` when no summary exists yet, which is normal for new or quiet users.
     *
     * * `ready` - Ready
     * * `not_ready` - Not Ready */
    status: ActivitySummaryStatusEnumApi
    /**
     * One or two sentences about what the user works on and cares about in this project.
     * @nullable
     */
    headline: string | null
    /**
     * A one-page markdown profile of the user's work in this project. Null on summaries from before profiles existed.
     * @nullable
     */
    profile: string | null
    /** The main threads of the user's work. */
    themes: ActivitySummaryThemeApi[]
    /** How the user works in this project overall, the main mode first. */
    modes: ActivitySummaryModeEnumApi[]
    /**
     * What changed since the version before this one, or null when nothing changed.
     * @nullable
     */
    recent_shift: string | null
    /** Exact fields that code computed from the user's activity, with ids. The theme refs point into them. Null before the first update that computed them. */
    computed: ActivitySummaryComputedApi | null
    /**
     * When this version of the summary was written.
     * @nullable
     */
    generated_at: string | null
    /** The number of this version of the summary. 0 before the first. */
    version: number
    /**
     * The version of the prompt that wrote this summary.
     * @nullable
     */
    prompt_version: number | null
    /** True when a newer version will replace this summary soon. */
    stale: boolean
}

export interface ActivitySummaryVersionApi {
    /** The number of this version. Higher numbers are newer. */
    version: number
    /** When this version was written. */
    generated_at: string
    /** The version of the prompt that wrote this version. */
    prompt_version: number
    /**
     * One or two sentences about what the user works on and cares about in this project.
     * @nullable
     */
    headline: string | null
    /**
     * What changed since the version before this one, or null when nothing changed.
     * @nullable
     */
    recent_shift: string | null
    /** The main threads of the user's work. */
    themes: ActivitySummaryThemeApi[]
    /** How the user works in this project overall, the main mode first. */
    modes: ActivitySummaryModeEnumApi[]
    /**
     * The one-page markdown profile. Set only when the request asks for one version with `version`.
     * @nullable
     */
    profile: string | null
    /** Exact fields that code computed from the user's activity, with ids. The theme refs point into them. Set only when the request asks for one version with `version`. */
    computed: ActivitySummaryComputedApi | null
}

/**
 * * `semantic` - Semantic
 * * `headline` - Headline
 * * `themes` - Themes
 * * `owned` - Owned
 * * `watched` - Watched
 * * `profile` - Profile
 */
export type MatchKindEnumApi = (typeof MatchKindEnumApi)[keyof typeof MatchKindEnumApi]

export const MatchKindEnumApi = {
    Semantic: 'semantic',
    Headline: 'headline',
    Themes: 'themes',
    Owned: 'owned',
    Watched: 'watched',
    Profile: 'profile',
} as const

export interface ActivitySummarySearchMatchApi {
    /** `semantic` for a vector match, else the summary field a keyword matched.
     *
     * * `semantic` - Semantic
     * * `headline` - Headline
     * * `themes` - Themes
     * * `owned` - Owned
     * * `watched` - Watched
     * * `profile` - Profile */
    kind: MatchKindEnumApi
    /**
     * A short excerpt around the first keyword match. Null for a semantic match.
     * @nullable
     */
    snippet: string | null
}

/**
 * * `owned` - Owned
 * * `watched` - Watched
 */
export type SummaryObjectRelationEnumApi =
    (typeof SummaryObjectRelationEnumApi)[keyof typeof SummaryObjectRelationEnumApi]

export const SummaryObjectRelationEnumApi = {
    Owned: 'owned',
    Watched: 'watched',
} as const

export interface ActivitySummarySearchObjectApi {
    /** `owned` when the member changed the object, `watched` when they opened it on many days.
     *
     * * `owned` - Owned
     * * `watched` - Watched */
    relation: SummaryObjectRelationEnumApi
    /** The object type, such as `insight` or `dashboard`. */
    type: string
    /** The short id for an insight, a notebook or a replay playlist, else the primary key. */
    id: string
    /** The object name. */
    name: string
    /**
     * Days the member changed the object. Set on an owned object only.
     * @nullable
     */
    edit_days: number | null
    /**
     * Days the member opened the object. Set on a watched object only.
     * @nullable
     */
    open_days: number | null
    /**
     * The last day of the change or the view, as YYYY-MM-DD.
     * @nullable
     */
    last_at: string | null
    /**
     * True when someone else created the watched object. Null on an owned object.
     * @nullable
     */
    not_theirs: boolean | null
}

export interface ActivitySummarySearchProductsApi {
    /** Products the member changed something in, the most active first. */
    works_in: ActivitySummaryProductEnumApi[]
    /** Products the member only opened, the most opened first. */
    visits: ActivitySummaryProductEnumApi[]
}

export interface ActivitySummarySearchHitApi {
    /** The member. Use it in `suggested_reviewers`. */
    user_uuid: string
    /** The member's first name. */
    first_name: string
    /** The member's last name. */
    last_name: string
    /**
     * The member's GitHub login, lowercase. Null when no GitHub identity is linked.
     * @nullable
     */
    github_login: string | null
    /**
     * The reciprocal rank fusion score. Higher is a better match. Null when the request had no query.
     * @nullable
     */
    score: number | null
    /** Why this member matched. */
    matched_on: ActivitySummarySearchMatchApi[]
    /** The member's owned and watched objects that matched the object filter, or whose name matched a query term. */
    objects: ActivitySummarySearchObjectApi[]
    /**
     * One or two sentences about what the member works on in this project.
     * @nullable
     */
    headline: string | null
    /** The main threads of the member's work. */
    themes: ActivitySummaryThemeApi[]
    /** How the member works in this project overall, the main mode first. */
    modes: ActivitySummaryModeEnumApi[]
    /** The products the member works in or visits. */
    products: ActivitySummarySearchProductsApi
    /**
     * When this summary was written.
     * @nullable
     */
    generated_at: string | null
    /** True when a newer version will replace this summary soon. */
    stale: boolean
    /**
     * The one-page markdown profile. Set only when the request sets `include_profile`.
     * @nullable
     */
    profile: string | null
}

export interface ActivitySummarySearchResultApi {
    /** The matching members, best match first. */
    results: ActivitySummarySearchHitApi[]
    /** All the members that matched, before `offset` and `limit`. */
    total: number
    /** False when the search used keywords only: a `keyword` search, a request with no query, or a `hybrid` search whose vector search failed. */
    semantic_used: boolean
    /** Members with access to the project and no summary yet. The search cannot find them. */
    not_ready_count: number
}

/**
 * * `hour` - Hour
 * * `day` - Day
 * * `week` - Week
 * * `month` - Month
 */
export type AnomalyIntervalEnumApi = (typeof AnomalyIntervalEnumApi)[keyof typeof AnomalyIntervalEnumApi]

export const AnomalyIntervalEnumApi = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
    Month: 'month',
} as const

/**
 * * `spike` - Spike
 * * `drop` - Drop
 * * `flatline` - Flatline
 * * `trend_break` - Trend break
 * * `level_shift` - Level shift
 * * `pattern_change` - Pattern change
 */
export type AnomalyJudgeKindEnumApi = (typeof AnomalyJudgeKindEnumApi)[keyof typeof AnomalyJudgeKindEnumApi]

export const AnomalyJudgeKindEnumApi = {
    Spike: 'spike',
    Drop: 'drop',
    Flatline: 'flatline',
    TrendBreak: 'trend_break',
    LevelShift: 'level_shift',
    PatternChange: 'pattern_change',
} as const

/**
 * Detector-specific values for the bucket. The keys depend on the detector.
 * @nullable
 */
export type AnomalyBucketApiDetails = { [key: string]: unknown } | null

export interface AnomalyBucketApi {
    /** The start of the bucket, in the project timezone. */
    bucket_start: string
    /** False for a completed bucket that has no score. Its value, score and flag are unknown, not 0. */
    scored: boolean
    /**
     * The series value of the bucket at scoring time.
     * @nullable
     */
    value: number | null
    /**
     * The detector score. Null on an unscored or warm-up bucket.
     * @nullable
     */
    score: number | null
    /**
     * Whether the detector flagged the bucket. Null on an unscored or warm-up bucket.
     * @nullable
     */
    flag: boolean | null
    /**
     * When the bucket was scored.
     * @nullable
     */
    scored_at: string | null
    /**
     * Detector-specific values for the bucket. The keys depend on the detector.
     * @nullable
     */
    details: AnomalyBucketApiDetails
    /** The kind of anomaly the AI judge saw in a flagged bucket. Null when the bucket is not flagged, when the judge was not asked or gave no verdict, or when it named no kind.
     *
     * * `spike` - Spike
     * * `drop` - Drop
     * * `flatline` - Flatline
     * * `trend_break` - Trend break
     * * `level_shift` - Level shift
     * * `pattern_change` - Pattern change */
    anomaly_kind: AnomalyJudgeKindEnumApi | null
    /**
     * Why the AI judge confirmed the flag, in its own words. It is model output, so show it as plain text. Null when the bucket is not flagged, or when the judge was not asked or gave no verdict.
     * @nullable
     */
    anomaly_reason: string | null
}

export interface AnomalyInsightSeriesApi {
    /** Identifies the series. */
    series_key: string
    /**
     * The series name as the insight shows it.
     * @nullable
     */
    series_label: string | null
    /**
     * The breakdown value of the series, if any.
     * @nullable
     */
    breakdown_value: string | null
    /** Buckets in the range with a score. */
    scored_buckets: number
    /** Scored buckets in the range that the detector flagged. */
    flagged_buckets: number
    /**
     * `flagged_buckets / scored_buckets`.
     * @nullable
     */
    anomaly_rate: number | null
    /** Completed buckets in the range, scored or not. */
    expected_buckets: number
    /**
     * `scored_buckets / expected_buckets`.
     * @nullable
     */
    coverage: number | null
    /**
     * The newest flagged bucket in the range.
     * @nullable
     */
    last_flagged_bucket: string | null
    /** Oldest first, the newest result of each bucket. Empty when `include_buckets` is false. */
    buckets: AnomalyBucketApi[]
}

export interface AnomalyInsightResponseApi {
    /** Whether anomaly scoring scores this project now. False when scoring does not cover the project, or when the project turned it off in its Product analytics source. Scores written before scoring was turned off are still returned. */
    scoring_enabled: boolean
    /** The numeric id of the insight. */
    insight_id: number
    /**
     * The name of the insight. Null when it has none.
     * @nullable
     */
    insight_name: string | null
    /** Opens the insight with a date range around its flagged buckets. */
    insight_url: string
    /** The bucket interval the scorer used.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: AnomalyIntervalEnumApi | null
    /**
     * The scoring profile.
     * @nullable
     */
    profile: string | null
    /**
     * The detector type, for example `zscore`.
     * @nullable
     */
    detector: string | null
    /**
     * A hash of the detector settings. It changes when the settings change.
     * @nullable
     */
    detector_version: string | null
    /** Series scored in the range. */
    series_count: number
    /** Series with at least one flagged bucket in the range. */
    flagged_series: number
    /** Scored buckets, summed over the series. */
    scored_buckets: number
    /** Flagged buckets, summed over the series. */
    flagged_buckets: number
    /**
     * Summed `flagged_buckets / scored_buckets`. Never an average of series rates.
     * @nullable
     */
    anomaly_rate: number | null
    /** The applied start of the range, in the project timezone. */
    date_from: string
    /** The applied end of the range, in the project timezone. */
    date_to: string
    /** Every scored series, most anomalous first. */
    series: AnomalyInsightSeriesApi[]
    /** True when the cap of 2,000 buckets cut the history. */
    truncated: boolean
    /**
     * Says why the result is empty. Null when it is not.
     * @nullable
     */
    message: string | null
}

export interface AnomalySeriesRefApi {
    /** The numeric id of the insight, from an anomaly search row. */
    insight_id: number
    /**
     * The `series_key` of an anomaly search row.
     * @maxLength 64
     */
    series_key: string
    /** The `interval` of the anomaly search row. It sets the length of the chart window.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: AnomalyIntervalEnumApi
}

export interface AnomalyPointsRequestApi {
    /**
     * The series to read points for, usually one page of anomaly search rows. At most 100.
     * @minItems 1
     * @maxItems 100
     */
    series: AnomalySeriesRefApi[]
}

export interface AnomalySeriesPointApi {
    /** The start of the scored bucket, in the project timezone. */
    bucket_start: string
    /**
     * The series value of the bucket at scoring time.
     * @nullable
     */
    value: number | null
    /** Whether the detector flagged the bucket. */
    flag: boolean
    /** The kind of anomaly the AI judge saw in a flagged bucket. Null when the bucket is not flagged, when the judge was not asked or gave no verdict, or when it named no kind.
     *
     * * `spike` - Spike
     * * `drop` - Drop
     * * `flatline` - Flatline
     * * `trend_break` - Trend break
     * * `level_shift` - Level shift
     * * `pattern_change` - Pattern change */
    anomaly_kind: AnomalyJudgeKindEnumApi | null
    /**
     * Why the AI judge confirmed the flag, in its own words. It is model output, so show it as plain text. Null when the bucket is not flagged, or when the judge was not asked or gave no verdict.
     * @nullable
     */
    anomaly_reason: string | null
}

export interface AnomalySeriesPointsApi {
    /** The numeric id of the insight. */
    insight_id: number
    /** Identifies the series. */
    series_key: string
    /** The interval the chart window uses.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: AnomalyIntervalEnumApi
    /** The start of the chart window, in the project timezone: 7 days before `date_to` for `hour`, 14 days for `day`, 26 weeks for `week` and 24 months for `month`. */
    date_from: string
    /** The scored buckets of the series in the chart window, oldest first. A bucket that was not scored, or only has a warm-up row, has no point: it is unknown, not 0. */
    points: AnomalySeriesPointApi[]
}

export interface AnomalyPointsResponseApi {
    /** The end of every chart window: the time of the request, in the project timezone. */
    date_to: string
    /** One entry per requested series, in request order. A series whose insight does not exist, or that the caller cannot read, is left out. A series with no scored bucket in its chart window has no points. */
    series: AnomalySeriesPointsApi[]
}

export interface AnomalyIntervalRangeApi {
    /** The bucket interval.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: AnomalyIntervalEnumApi
    /** The applied start of the range for series of this interval, in the project timezone. For `week` it is never later than the start of the last 2 completed weeks, and for `month` the start of the last completed month, so a short range still checks them. For `hour` and `day` it is the requested start. */
    date_from: string
    /** The applied end of the range, in the project timezone. */
    date_to: string
}

/**
 * * `series` - Series
 * * `insight` - Insight
 */
export type AnomalyGroupByEnumApi = (typeof AnomalyGroupByEnumApi)[keyof typeof AnomalyGroupByEnumApi]

export const AnomalyGroupByEnumApi = {
    Series: 'series',
    Insight: 'insight',
} as const

/**
 * * `unusual` - Unusual
 * * `recent` - Recent
 */
export type AnomalyOrderEnumApi = (typeof AnomalyOrderEnumApi)[keyof typeof AnomalyOrderEnumApi]

export const AnomalyOrderEnumApi = {
    Unusual: 'unusual',
    Recent: 'recent',
} as const

export interface AnomalyFlaggedPointApi {
    /** The start of the flagged bucket, in the project timezone. */
    bucket_start: string
    /**
     * The series value of the bucket at scoring time.
     * @nullable
     */
    value: number | null
    /**
     * The detector score of the bucket. Compare it only with buckets of the same series.
     * @nullable
     */
    score: number | null
    /** The kind of anomaly the AI judge saw in a flagged bucket. Null when the bucket is not flagged, when the judge was not asked or gave no verdict, or when it named no kind.
     *
     * * `spike` - Spike
     * * `drop` - Drop
     * * `flatline` - Flatline
     * * `trend_break` - Trend break
     * * `level_shift` - Level shift
     * * `pattern_change` - Pattern change */
    anomaly_kind: AnomalyJudgeKindEnumApi | null
    /**
     * Why the AI judge confirmed the flag, in its own words. It is model output, so show it as plain text. Null when the bucket is not flagged, or when the judge was not asked or gave no verdict.
     * @nullable
     */
    anomaly_reason: string | null
}

export interface AnomalyDashboardApi {
    /** The numeric id of the dashboard. */
    id: number
    /**
     * The name of the dashboard. Null when it has none.
     * @nullable
     */
    name: string | null
}

export interface AnomalySeriesApi {
    /** The numeric id of the insight. */
    insight_id: number
    /**
     * The name of the insight. Null when it has none.
     * @nullable
     */
    insight_name: string | null
    /** Opens the insight with a date range around the flagged buckets of this series. */
    insight_url: string
    /** Identifies the series. Pass it to anomaly insight history. */
    series_key: string
    /**
     * The series name as the insight shows it.
     * @nullable
     */
    series_label: string | null
    /**
     * The breakdown value of the series, if any.
     * @nullable
     */
    breakdown_value: string | null
    /** The bucket interval of the series.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    interval: AnomalyIntervalEnumApi
    /** Buckets in the range with a score. Warm-up buckets do not count. */
    scored_buckets: number
    /** Scored buckets in the range that the detector flagged. */
    flagged_buckets: number
    /**
     * `flagged_buckets / scored_buckets`.
     * @nullable
     */
    anomaly_rate: number | null
    /** Completed buckets of the series interval in the range, scored or not. */
    expected_buckets: number
    /**
     * `scored_buckets / expected_buckets`: how much of the range was scored. Unscored buckets are unknown, not quiet.
     * @nullable
     */
    coverage: number | null
    /**
     * The newest scored bucket in the range. Buckets after it were not checked yet.
     * @nullable
     */
    scored_through: string | null
    /**
     * The oldest flagged bucket in the range, in the project timezone.
     * @nullable
     */
    first_flagged_bucket: string | null
    /**
     * The newest flagged bucket in the range, in the project timezone.
     * @nullable
     */
    last_flagged_bucket: string | null
    /** Up to 5 flagged buckets in the range, newest first. */
    flagged_points: AnomalyFlaggedPointApi[]
    /** The dashboards the insight sits on that the caller may view, oldest tile first. Empty when none. */
    dashboards: AnomalyDashboardApi[]
    /** Only with `include_points`. The scored buckets of the series in the chart window of its interval, oldest first. The chart window can start before `date_from`, so the points do not match `scored_buckets`. A bucket that was not scored, or only has a warm-up row, has no point: it is unknown, not 0. */
    points?: AnomalySeriesPointApi[]
}

export interface AnomalyTopSeriesApi {
    /** Identifies the series. */
    series_key: string
    /**
     * The series name as the insight shows it.
     * @nullable
     */
    series_label: string | null
    /**
     * The breakdown value of the series, if any.
     * @nullable
     */
    breakdown_value: string | null
    /** Scored buckets of the series in the range. */
    scored_buckets: number
    /** Flagged buckets of the series in the range. */
    flagged_buckets: number
    /**
     * `flagged_buckets / scored_buckets`.
     * @nullable
     */
    anomaly_rate: number | null
}

export interface AnomalyInsightRowApi {
    /** The numeric id of the insight. */
    insight_id: number
    /**
     * The name of the insight. Null when it has none.
     * @nullable
     */
    insight_name: string | null
    /** Opens the insight with a date range around its flagged buckets. */
    insight_url: string
    /** Series of the insight scored in the range. */
    series_count: number
    /** Series with at least one flagged bucket in the range. */
    flagged_series: number
    /** Scored buckets, summed over the series. */
    scored_buckets: number
    /** Flagged buckets, summed over the series. */
    flagged_buckets: number
    /**
     * Summed `flagged_buckets / scored_buckets`. Never an average of series rates.
     * @nullable
     */
    anomaly_rate: number | null
    /**
     * The newest flagged bucket of any series.
     * @nullable
     */
    last_flagged_bucket: string | null
    /** Up to 3 flagged series, in the requested `order`. */
    top_series: AnomalyTopSeriesApi[]
}

export interface AnomalySearchResponseApi {
    /** Whether anomaly scoring scores this project now. False when scoring does not cover the project, or when the project turned it off in its Product analytics source. Scores written before scoring was turned off are still returned. */
    scoring_enabled: boolean
    /** Active insights that scoring checks: saved trends insights that a person viewed, that sit on a dashboard someone opened, or that were edited in the active window (90 days by default), or that have an enabled alert or subscription. The count comes from a copy of these insights that scoring refreshes every few hours, so it can lag behind recent views, edits and alerts. */
    watched_insights: number
    /** Insights with at least one scored bucket in the range. Results cover only these insights. */
    insights_scored_in_range: number
    /** Distinct UTC days with a scored daily bucket of any insight series in the last 28 days. It does not follow the requested range, and it counts scores written before scoring was turned off. */
    scored_days: number
    /** True when `scored_days` is 14 or more. Until then the project has too little scored history to rely on its scores, even when `scoring_enabled` is true. */
    scored_history_ready: boolean
    /** The requested start of the range, in the project timezone. Weekly and monthly series can use an earlier start: see `interval_ranges`. */
    date_from: string
    /** The applied end of the range, in the project timezone. */
    date_to: string
    /** The range applied to the series of each interval the search covers, from `hour` to `month`. Only the requested `interval` when one was passed. Every count of a series row covers the range of its interval. */
    interval_ranges: AnomalyIntervalRangeApi[]
    /** The applied grouping.
     *
     * * `series` - Series
     * * `insight` - Insight */
    group_by: AnomalyGroupByEnumApi
    /** The applied order.
     *
     * * `unusual` - Unusual
     * * `recent` - Recent */
    order: AnomalyOrderEnumApi
    /** One row per series, in the requested `order`. Empty unless `group_by` is `series`. */
    series: AnomalySeriesApi[]
    /** One row per insight, in the requested `order`. Empty unless `group_by` is `insight`. */
    insights: AnomalyInsightRowApi[]
    /** True when rows exist after this page. Read them with `offset` set to `offset + limit`. */
    has_more: boolean
    /** True when `limit` or a read cap left rows out. */
    truncated: boolean
    /** True when the project has more scored series in the range than one search reads (10,000), so some series that match the filters are missing from every page. Narrow the range or the filters to see them. With `only_flagged`, series with a flagged bucket are read first, so this is true only when flagged series alone pass the cap. */
    series_capped: boolean
    /**
     * Says why the result is empty. Null when it is not.
     * @nullable
     */
    message: string | null
    /**
     * The newest scored bucket of any series that matches the filters, in the project timezone. It does not depend on `order`, `only_flagged` or the page. Null when no bucket in the range was scored.
     * @nullable
     */
    scored_through: string | null
    /**
     * The `viewed_within_days` of the request. Null when it passed none, so the result covers every insight in the project. When `viewed_scope_empty` is true, the result covers every insight too.
     * @nullable
     */
    viewed_within_days: number | null
    /** True when the request passed `viewed_within_days` and the caller viewed no insight or dashboard with an insight in that window, so the result covers every insight in the project instead. */
    viewed_scope_empty: boolean
}

/**
 * Per-repository base branch overrides for auto-started inbox PRs, keyed by 'organization/repository'. The branch is what the auto-PR targets; omit a repo (or send {}) to keep targeting the repo default branch.
 */
export type SignalTeamConfigApiAutostartBaseBranches = { [key: string]: string }

/**
 * Where in the tracker the issues land. Required keys depend on the integration kind: github -> {repository}; linear -> {team_id}; jira -> {project_key}; gitlab needs none, because its integration is already bound to one project. An optional 'label' is applied to created GitHub issues.
 */
export type SignalTeamConfigApiIssueTrackingConfig = { [key: string]: string }

/**
 * * `P0` - P0
 * * `P1` - P1
 * * `P2` - P2
 * * `P3` - P3
 * * `P4` - P4
 */
export type AutonomyPriorityEnumApi = (typeof AutonomyPriorityEnumApi)[keyof typeof AutonomyPriorityEnumApi]

export const AutonomyPriorityEnumApi = {
    P0: 'P0',
    P1: 'P1',
    P2: 'P2',
    P3: 'P3',
    P4: 'P4',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

export interface SignalTeamConfigApi {
    readonly id: string
    /**
     * Master switch for autonomous inbox PRs. Null (never set) leaves autostart on; set false to opt out, so actionable reports still generate and notify but the team never auto-starts an implementation task or opens a PR — reviewers open PRs manually.
     * @nullable
     */
    autostart_enabled?: boolean | null
    /** Lowest report priority that agents open PRs for, from P0 (highest) to P4 (every priority). Reads as P2 for a project that never set autostart_enabled and still stores the P4 default. Setting autostart_enabled on such a project stores P2, and choosing P4 here also sets autostart_enabled to true.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    default_autostart_priority?: AutonomyPriorityEnumApi
    /**
     * Default Slack channel for this team's signal inbox notifications, in the same `channel_id|#channel-name` shape PostHog uses elsewhere (only the channel id is required). Null means no team-level default; per-user channels still apply.
     * @maxLength 255
     * @nullable
     */
    default_slack_notification_channel?: string | null
    /** Minimum report priority for the project's team Slack channel. P0 is highest. Null includes all reports, including reports without a priority. A set threshold excludes reports without a priority. Personal notification settings are separate.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    default_slack_notification_min_priority?: AutonomyPriorityEnumApi | BlankEnumApi | null
    /**
     * Connected Slack integration that owns `default_slack_notification_channel`. Send it together with the channel. A channel saved without it is routed through the team's oldest Slack integration, and clearing the channel clears this too.
     * @nullable
     */
    default_slack_notification_integration?: number | null
    /** Per-repository base branch overrides for auto-started inbox PRs, keyed by 'organization/repository'. The branch is what the auto-PR targets; omit a repo (or send {}) to keep targeting the repo default branch. */
    autostart_base_branches?: SignalTeamConfigApiAutostartBaseBranches
    /**
     * Project-level instructions added to every scout run, alongside project instructions and the scout's own brief. Blank uses project instructions only.
     * @maxLength 20000
     */
    scout_instructions?: string
    /**
     * Project-level instructions for the dedicated signal report research stage. Other agent roles do not receive them. Blank uses project instructions only.
     * @maxLength 20000
     */
    research_instructions?: string
    /**
     * Project-level instructions for agents implementing signal reports. Other agent roles do not receive them. Blank uses project instructions only.
     * @maxLength 20000
     */
    implementation_instructions?: string
    /**
     * ID of a project-shared custom sandbox image that scout runs without their own image start from. Null uses the standard image. Only a project admin with editor access to skills can set it. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    scout_custom_image_id?: string | null
    /**
     * ID of a project-shared custom sandbox image that report research and monitoring assessment runs start from. Null uses the standard image. Only a project admin can change it. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    research_custom_image_id?: string | null
    /**
     * ID of a project-shared custom sandbox image that report implementation runs start from. Null uses the standard image. Only a project admin can change it. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    implementation_custom_image_id?: string | null
    /**
     * Connected GitHub, GitLab, Linear, or Jira integration that self-driving opens a tracker issue in for each pull request it makes. Null turns tracker issues off, which is the default.
     * @nullable
     */
    issue_tracking_integration?: number | null
    /** Where in the tracker the issues land. Required keys depend on the integration kind: github -> {repository}; linear -> {team_id}; jira -> {project_key}; gitlab needs none, because its integration is already bound to one project. An optional 'label' is applied to created GitHub issues. */
    issue_tracking_config?: SignalTeamConfigApiIssueTrackingConfig
    /**
     * Daily cap on new reports surfacing to the inbox, counted per calendar day in the project's timezone. Once reached, signal ingestion, scout runs, and report research pause until local midnight. Null means unlimited.
     * @minimum 1
     * @maximum 2147483647
     * @nullable
     */
    max_reports_per_day?: number | null
    /** Whether self-driving pull requests open ready for review instead of draft, so the full CI matrix starts when the pull request is created. False by default. A reviewer's own github_open_pull_request_ready overrides this for reports that suggest them as reviewer. */
    default_open_pull_request_ready?: boolean
    /** Whether self-driving comments back on a GitHub issue that raised a report, linking to the report so everybody watching the issue knows it is being researched. The comment is public on the issue thread and carries a link only, never report content. False by default. Needs a GitHub integration that can reach the issue's repository. */
    github_issue_writeback_enabled?: boolean
    /** Whether self-driving adds a label to every pull request it opens, so GitHub search, saved searches, and notification rules can separate them from other automation on the repository. False by default. Needs a GitHub integration that can reach the repository. */
    pull_request_label_enabled?: boolean
    /**
     * The label name self-driving applies, at most 50 characters. Null or blank means 'self-driving'. The label is created in the repository when it does not exist yet. Only used while pull_request_label_enabled is true.
     * @maxLength 50
     * @nullable
     */
    pull_request_label?: string | null
    /**
     * Extra GitHub repositories, as 'organization/repository', that self-driving implementation tasks can read and write within the connected GitHub App's permissions, for example an assets repository for PR screenshots. A task gets only the entries with the same owner as its selected repository. They are not cloned, and the PR still targets the selected repository. Each new entry must be reachable through one of the project's GitHub installations. Changes apply to tasks started afterwards. Empty by default.
     * @maxItems 20
     * @items.maxLength 255
     */
    implementation_repositories?: string[]
    /** Whether anomaly scoring runs while the Product analytics source (analytics / anomaly_investigation) is on. Scoring checks this project's active trends insights for anomalies and writes the results as $anomaly_score events, which are not billed. True by default. False stops new scores and keeps alert signals; events written before stay. Turning the source off stops scoring whatever this value is, and turning the source on again keeps this value. Turning it on does not enroll a project that anomaly_scoring_available reports as not covered. */
    anomaly_scoring_enabled?: boolean
    /**
     * Days without activity after which PostHog closes an inbox report. 0 keeps inactive reports open. Accepted values: 0, 14. A report counts as active when a signal joined it, an agent or a person added to its work log, a person opened it, or one of its pull requests changed on GitHub. A closed report moves to the dismissed list with the reason `inactive`, and its open pull requests that PostHog opened are closed with a comment, except pull requests from work a person claimed. The report can be restored. A later signal about the same issue starts a new report. Reports written by a person are never closed this way. 14 by default for projects created on or after 2026-12-01, 0 by default for older projects.
     * @minimum 0
     */
    auto_close_inactive_reports_after_days?: number
    /** Whether the anomaly scoring rollout covers this project. PostHog decides which projects it covers. A covered project is scored only while its Product analytics source is on. */
    readonly anomaly_scoring_available: boolean
    /**
     * How many reports first became visible in the inbox during the current project-timezone day. This is the count the daily report limit compares against.
     * @minimum 0
     */
    readonly reports_generated_today: number
    /** Whether the team hit its daily report limit, pausing new report generation until local midnight. Always false when max_reports_per_day is null. */
    readonly daily_report_limit_reached: boolean
    readonly created_at: string
    readonly updated_at: string
}

/**
 * * `not_started` - Not started
 * * `in_progress` - In progress
 * * `active` - Active
 * * `paused` - Paused
 * * `ai_disabled` - AI data processing disabled
 */
export type InboxSetupStateEnumApi = (typeof InboxSetupStateEnumApi)[keyof typeof InboxSetupStateEnumApi]

export const InboxSetupStateEnumApi = {
    NotStarted: 'not_started',
    InProgress: 'in_progress',
    Active: 'active',
    Paused: 'paused',
    AiDisabled: 'ai_disabled',
} as const

/**
 * * `pending` - Pending
 * * `running` - Running
 * * `no_data` - No data
 * * `report_created` - Report created
 * * `insufficient_data` - Insufficient data
 * * `no_actionable_finding` - No actionable finding
 * * `incomplete` - Incomplete
 */
export type FirstReportStatusEnumApi = (typeof FirstReportStatusEnumApi)[keyof typeof FirstReportStatusEnumApi]

export const FirstReportStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    NoData: 'no_data',
    ReportCreated: 'report_created',
    InsufficientData: 'insufficient_data',
    NoActionableFinding: 'no_actionable_finding',
    Incomplete: 'incomplete',
} as const

export interface InboxStatusApi {
    /** Current project setup state.
     *
     * * `not_started` - Not started
     * * `in_progress` - In progress
     * * `active` - Active
     * * `paused` - Paused
     * * `ai_disabled` - AI data processing disabled */
    setup_state: InboxSetupStateEnumApi
    /** Whether a report has surfaced in this project, including reports already handled or assigned to someone else. */
    has_report_history: boolean
    /** First investigation outcome, when known and the project has no report history. Does not expose scout run details.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `no_data` - No data
     * * `report_created` - Report created
     * * `insufficient_data` - Insufficient data
     * * `no_actionable_finding` - No actionable finding
     * * `incomplete` - Incomplete */
    first_report_status: FirstReportStatusEnumApi | null
    /** Whether the user has inbox and scout configuration access on the web. Integration and organization settings may require additional permissions. */
    can_configure: boolean
}

export interface InboxSummaryPullRequestApi {
    /** GitHub repository in owner/name format. */
    repository: string
    /** GitHub pull request number. */
    number: number
    /** URL of the GitHub pull request. */
    url: string
}

export interface InboxSummaryPersonApi {
    /** Stable GitHub user ID. */
    id: number
    /** Current GitHub login from the participant snapshot. */
    login: string
}

export interface InboxSummaryApi {
    /** Inclusive start of the rolling seven-day period. */
    period_start: string
    /** Exclusive end of the rolling seven-day period. */
    period_end: string
    /** Distinct verified Self-driving implementation PRs merged in the period. */
    merged_pr_count: number
    /**
     * Distinct human approvers and mergers, or null while incomplete.
     * @nullable
     */
    people_count: number | null
    /** Whether every counted PR has a complete participant snapshot. */
    participation_complete: boolean
    /** Verified Self-driving implementation PRs merged in the period. */
    pull_requests: InboxSummaryPullRequestApi[]
    /**
     * Distinct human approvers and mergers, or null while participation is incomplete.
     * @nullable
     */
    people: InboxSummaryPersonApi[] | null
}

export interface MonitorPRRequestApi {
    /**
     * GitHub pull request URL for a branch in a repository connected to this project's GitHub integration. Open, draft, and merged PRs within the last 90 days are supported.
     * @maxLength 500
     */
    pr_url: string
    /**
     * Optional team-visible steering context about what to monitor, such as a conversion step, error rate, or affected audience. Omit when the research agent should identify the key metric from the pull request and project data.
     * @maxLength 4000
     */
    note?: string
}

/**
 * * `potential` - Potential
 * * `candidate` - Candidate
 * * `in_progress` - In Progress
 * * `pending_input` - Pending Input
 * * `ready` - Ready
 * * `monitoring` - Monitoring
 * * `resolved` - Resolved
 * * `closed` - Closed
 * * `failed` - Failed
 * * `deleted` - Deleted
 * * `suppressed` - Suppressed
 */
export type SignalReportStatusEnumApi = (typeof SignalReportStatusEnumApi)[keyof typeof SignalReportStatusEnumApi]

export const SignalReportStatusEnumApi = {
    Potential: 'potential',
    Candidate: 'candidate',
    InProgress: 'in_progress',
    PendingInput: 'pending_input',
    Ready: 'ready',
    Monitoring: 'monitoring',
    Resolved: 'resolved',
    Closed: 'closed',
    Failed: 'failed',
    Deleted: 'deleted',
    Suppressed: 'suppressed',
} as const

export interface MonitorPRResponseApi {
    /** The report assigned to the person who requested monitoring. */
    report_id: string
    /** Open the report to follow research and monitoring. */
    report_url: string
    /** Current report status. Research runs asynchronously; monitoring starts after research and PR merge.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
    /** True when this person already requested monitoring for this PR in this project. */
    idempotent_replay: boolean
}

export interface FirstReportStateApi {
    /** Scout run ID for inspecting the investigation through the scout API. */
    scout_run_id?: string
    /** Task ID for following the investigation's live activity. */
    task_id?: string
    /** Task run ID for following the investigation's live activity. */
    task_run_id?: string
    /** When the investigation's task run started. */
    started_at?: string
    /** Progress of the first investigation.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `no_data` - No data
     * * `report_created` - Report created
     * * `insufficient_data` - Insufficient data
     * * `no_actionable_finding` - No actionable finding
     * * `incomplete` - Incomplete */
    status: FirstReportStatusEnumApi
    /** The first useful report produced by the investigation. */
    report_id?: string
    /** Products checked during the investigation. */
    checked_products?: string[]
    /** Data or history needed for a reliable finding. */
    missing_data?: string[]
}

/**
 * * `pending` - Pending
 * * `started` - Started
 * * `skipped` - Unavailable
 * * `failed` - Failed
 */
export type InboxOnboardingJobStatusEnumApi =
    (typeof InboxOnboardingJobStatusEnumApi)[keyof typeof InboxOnboardingJobStatusEnumApi]

export const InboxOnboardingJobStatusEnumApi = {
    Pending: 'pending',
    Started: 'started',
    Skipped: 'skipped',
    Failed: 'failed',
} as const

export interface InboxOnboardingJobsApi {
    /** Dispatch status of the first-report scout run.
     *
     * * `pending` - Pending
     * * `started` - Started
     * * `skipped` - Unavailable
     * * `failed` - Failed */
    scout: InboxOnboardingJobStatusEnumApi
    /** Dispatch status of personalized scout recommendations.
     *
     * * `pending` - Pending
     * * `started` - Started
     * * `skipped` - Unavailable
     * * `failed` - Failed */
    recommendations: InboxOnboardingJobStatusEnumApi
}

/**
 * * `app` - App
 * * `agent` - Agent
 */
export type InboxOnboardingOriginEnumApi =
    (typeof InboxOnboardingOriginEnumApi)[keyof typeof InboxOnboardingOriginEnumApi]

export const InboxOnboardingOriginEnumApi = {
    App: 'app',
    Agent: 'agent',
} as const

/**
 * * `github_optional` - GitHub optional
 */
export type InboxActivationModeEnumApi = (typeof InboxActivationModeEnumApi)[keyof typeof InboxActivationModeEnumApi]

export const InboxActivationModeEnumApi = {
    GithubOptional: 'github_optional',
} as const

/**
 * * `signals` - Signals
 * * `scouts` - Scouts
 * * `github` - GitHub
 */
export type InboxOnboardingStepEnumApi = (typeof InboxOnboardingStepEnumApi)[keyof typeof InboxOnboardingStepEnumApi]

export const InboxOnboardingStepEnumApi = {
    Signals: 'signals',
    Scouts: 'scouts',
    Github: 'github',
} as const

/**
 * * `quick` - Quick
 * * `guided` - Guided
 */
export type InboxOnboardingSetupModeEnumApi =
    (typeof InboxOnboardingSetupModeEnumApi)[keyof typeof InboxOnboardingSetupModeEnumApi]

export const InboxOnboardingSetupModeEnumApi = {
    Quick: 'quick',
    Guided: 'guided',
} as const

/**
 * * `session_replay` - Session replay
 * * `llm_analytics` - LLM analytics
 * * `github` - GitHub
 * * `linear` - Linear
 * * `jira` - Jira
 * * `zendesk` - Zendesk
 * * `conversations` - Conversations
 * * `error_tracking` - Error tracking
 * * `pganalyze` - pganalyze
 * * `signals_scout` - Signals scout
 * * `signals_check` - Report check
 * * `user_authored` - Team member
 * * `logs` - Logs
 * * `health_checks` - Health checks
 * * `endpoints` - Endpoints
 * * `replay_vision` - Replay Vision
 * * `analytics` - Product analytics
 * * `slack` - Slack
 * * `freshdesk` - Freshdesk
 * * `freshservice` - Freshservice
 * * `front` - Front
 * * `gorgias` - Gorgias
 * * `kustomer` - Kustomer
 * * `dixa` - Dixa
 * * `plain` - Plain
 * * `gitlab` - GitLab
 * * `gitea` - Gitea
 * * `shortcut` - Shortcut
 * * `sentry` - Sentry
 * * `rollbar` - Rollbar
 * * `bugsnag` - Bugsnag
 * * `honeybadger` - Honeybadger
 * * `raygun` - Raygun
 * * `datadog` - Datadog
 * * `snyk` - Snyk
 * * `sonarqube` - SonarQube
 * * `semgrep` - Semgrep
 * * `rapid7_insightvm` - Rapid7 InsightVM
 * * `featurebase` - Featurebase
 * * `frill` - Frill
 * * `aha` - Aha
 * * `uservoice` - UserVoice
 * * `productboard` - Productboard
 * * `canny` - Canny
 * * `asknicely` - AskNicely
 * * `retently` - Retently
 * * `appfigures` - Appfigures
 * * `appfollow` - AppFollow
 * * `judgeme_reviews` - Judge.me
 * * `intercom` - Intercom
 * * `hubspot` - HubSpot
 * * `engineering_analytics` - Engineering analytics
 * * `google_search_console` - Google Search Console
 * * `bing_webmaster_tools` - Bing Webmaster Tools
 * * `ahrefs` - Ahrefs
 * * `semrush` - Semrush
 * * `pagerduty` - PagerDuty
 * * `opsgenie` - Opsgenie
 * * `incident_io` - incident.io
 * * `firehydrant` - FireHydrant
 * * `squadcast` - Squadcast
 * * `servicenow` - ServiceNow
 * * `solarwinds_service_desk` - SolarWinds Service Desk
 * * `grafana_irm` - Grafana IRM
 * * `xmatters` - xMatters
 * * `betterstack` - Better Stack
 * * `newrelic` - New Relic
 * * `trigger_dev` - Trigger.dev
 * * `checkly` - Checkly
 * * `roark` - Roark
 * * `monte_carlo` - Monte Carlo
 * * `bigeye` - Bigeye
 * * `aws_security_hub` - AWS Security Hub
 * * `aws_guardduty` - AWS GuardDuty
 * * `aws_inspector` - AWS Inspector
 * * `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps
 * * `clickup` - ClickUp
 * * `wrike` - Wrike
 * * `trello` - Trello
 * * `bugherd` - BugHerd
 * * `dynamics365` - Dynamics 365
 * * `zoho_crm` - Zoho CRM
 * * `planhat` - Planhat
 * * `trustpilot` - Trustpilot
 * * `okendo` - Okendo
 * * `sleekplan` - Sleekplan
 * * `bettermode` - Bettermode
 * * `discourse` - Discourse
 * * `mintlify` - Mintlify
 * * `langsmith` - LangSmith
 * * `sprig` - Sprig
 * * `gainsight_px` - Gainsight PX
 * * `dynatrace` - Dynatrace
 * * `statuspage` - Statuspage
 * * `cronitor` - Cronitor
 * * `instatus` - Instatus
 * * `rootly` - Rootly
 * * `zenduty` - Zenduty
 * * `splunk_observability_cloud` - Splunk Observability Cloud
 * * `uptimerobot` - UptimeRobot
 * * `rootly_alerts` - Rootly alerts
 * * `incident_io_alerts` - incident.io alerts
 * * `firehydrant_alerts` - FireHydrant alerts
 * * `grafana_irm_alert_groups` - Grafana IRM alert groups
 * * `asana` - Asana
 * * `monday` - monday.com
 * * `plane` - Plane
 * * `azure_devops` - Azure DevOps
 * * `helpscout` - Help Scout
 * * `decagon` - Decagon
 * * `vitally` - Vitally
 * * `intercom_tickets` - Intercom tickets
 * * `pylon` - Pylon
 * * `usersnap` - Usersnap
 * * `typeform` - Typeform
 * * `qualtrics` - Qualtrics
 * * `surveymonkey` - SurveyMonkey
 * * `formbricks` - Formbricks
 * * `survicate` - Survicate
 * * `surveysparrow` - SurveySparrow
 * * `lacework` - Lacework
 * * `orca_security` - Orca Security
 * * `tenable_vulnerability_management` - Tenable Vulnerability Management
 * * `google_play_console` - Google Play Console
 * * `azure_application_insights` - Azure Application Insights
 * * `appsignal` - AppSignal
 * * `cursor` - Cursor
 * * `github_dependabot` - GitHub Dependabot
 * * `github_code_scanning` - GitHub code scanning
 * * `github_secret_scanning` - GitHub secret scanning
 * * `beamer` - Beamer
 * * `beamer_nps` - Beamer NPS
 * * `chameleon` - Chameleon
 * * `etsy` - Etsy
 * * `featurebase_surveys` - Featurebase surveys
 * * `g2` - G2
 * * `gumroad` - Gumroad
 * * `trustpilot_product_reviews` - Trustpilot product reviews
 * * `uservoice_nps` - UserVoice NPS
 * * `vitally_nps` - Vitally NPS
 * * `woocommerce` - WooCommerce
 * * `yotpo` - Yotpo
 * * `airbrake` - Airbrake
 * * `amazon_cloudwatch` - Amazon CloudWatch
 * * `logicmonitor` - LogicMonitor
 * * `mux` - Mux
 * * `sonarcloud` - SonarCloud
 * * `checkmarx` - Checkmarx
 * * `veracode` - Veracode
 * * `veracode_sca` - Veracode SCA
 * * `semgrep_sca` - Semgrep Supply Chain
 * * `gitguardian` - GitGuardian
 * * `infisical` - Infisical
 * * `aws_macie` - AWS Macie
 * * `sentinelone` - SentinelOne
 * * `jfrog_xray` - JFrog Xray
 * * `dynatrace_security` - Dynatrace Application Security
 * * `app_store_connect` - App Store Connect
 * * `sentry_feedback` - Sentry user feedback
 */
export type SignalSourceProductEnumApi = (typeof SignalSourceProductEnumApi)[keyof typeof SignalSourceProductEnumApi]

export const SignalSourceProductEnumApi = {
    SessionReplay: 'session_replay',
    LlmAnalytics: 'llm_analytics',
    Github: 'github',
    Linear: 'linear',
    Jira: 'jira',
    Zendesk: 'zendesk',
    Conversations: 'conversations',
    ErrorTracking: 'error_tracking',
    Pganalyze: 'pganalyze',
    SignalsScout: 'signals_scout',
    SignalsCheck: 'signals_check',
    UserAuthored: 'user_authored',
    Logs: 'logs',
    HealthChecks: 'health_checks',
    Endpoints: 'endpoints',
    ReplayVision: 'replay_vision',
    Analytics: 'analytics',
    Slack: 'slack',
    Freshdesk: 'freshdesk',
    Freshservice: 'freshservice',
    Front: 'front',
    Gorgias: 'gorgias',
    Kustomer: 'kustomer',
    Dixa: 'dixa',
    Plain: 'plain',
    Gitlab: 'gitlab',
    Gitea: 'gitea',
    Shortcut: 'shortcut',
    Sentry: 'sentry',
    Rollbar: 'rollbar',
    Bugsnag: 'bugsnag',
    Honeybadger: 'honeybadger',
    Raygun: 'raygun',
    Datadog: 'datadog',
    Snyk: 'snyk',
    Sonarqube: 'sonarqube',
    Semgrep: 'semgrep',
    Rapid7Insightvm: 'rapid7_insightvm',
    Featurebase: 'featurebase',
    Frill: 'frill',
    Aha: 'aha',
    Uservoice: 'uservoice',
    Productboard: 'productboard',
    Canny: 'canny',
    Asknicely: 'asknicely',
    Retently: 'retently',
    Appfigures: 'appfigures',
    Appfollow: 'appfollow',
    JudgemeReviews: 'judgeme_reviews',
    Intercom: 'intercom',
    Hubspot: 'hubspot',
    EngineeringAnalytics: 'engineering_analytics',
    GoogleSearchConsole: 'google_search_console',
    BingWebmasterTools: 'bing_webmaster_tools',
    Ahrefs: 'ahrefs',
    Semrush: 'semrush',
    Pagerduty: 'pagerduty',
    Opsgenie: 'opsgenie',
    IncidentIo: 'incident_io',
    Firehydrant: 'firehydrant',
    Squadcast: 'squadcast',
    Servicenow: 'servicenow',
    SolarwindsServiceDesk: 'solarwinds_service_desk',
    GrafanaIrm: 'grafana_irm',
    Xmatters: 'xmatters',
    Betterstack: 'betterstack',
    Newrelic: 'newrelic',
    TriggerDev: 'trigger_dev',
    Checkly: 'checkly',
    Roark: 'roark',
    MonteCarlo: 'monte_carlo',
    Bigeye: 'bigeye',
    AwsSecurityHub: 'aws_security_hub',
    AwsGuardduty: 'aws_guardduty',
    AwsInspector: 'aws_inspector',
    MicrosoftDefenderCloudApps: 'microsoft_defender_cloud_apps',
    Clickup: 'clickup',
    Wrike: 'wrike',
    Trello: 'trello',
    Bugherd: 'bugherd',
    Dynamics365: 'dynamics365',
    ZohoCrm: 'zoho_crm',
    Planhat: 'planhat',
    Trustpilot: 'trustpilot',
    Okendo: 'okendo',
    Sleekplan: 'sleekplan',
    Bettermode: 'bettermode',
    Discourse: 'discourse',
    Mintlify: 'mintlify',
    Langsmith: 'langsmith',
    Sprig: 'sprig',
    GainsightPx: 'gainsight_px',
    Dynatrace: 'dynatrace',
    Statuspage: 'statuspage',
    Cronitor: 'cronitor',
    Instatus: 'instatus',
    Rootly: 'rootly',
    Zenduty: 'zenduty',
    SplunkObservabilityCloud: 'splunk_observability_cloud',
    Uptimerobot: 'uptimerobot',
    RootlyAlerts: 'rootly_alerts',
    IncidentIoAlerts: 'incident_io_alerts',
    FirehydrantAlerts: 'firehydrant_alerts',
    GrafanaIrmAlertGroups: 'grafana_irm_alert_groups',
    Asana: 'asana',
    Monday: 'monday',
    Plane: 'plane',
    AzureDevops: 'azure_devops',
    Helpscout: 'helpscout',
    Decagon: 'decagon',
    Vitally: 'vitally',
    IntercomTickets: 'intercom_tickets',
    Pylon: 'pylon',
    Usersnap: 'usersnap',
    Typeform: 'typeform',
    Qualtrics: 'qualtrics',
    Surveymonkey: 'surveymonkey',
    Formbricks: 'formbricks',
    Survicate: 'survicate',
    Surveysparrow: 'surveysparrow',
    Lacework: 'lacework',
    OrcaSecurity: 'orca_security',
    TenableVulnerabilityManagement: 'tenable_vulnerability_management',
    GooglePlayConsole: 'google_play_console',
    AzureApplicationInsights: 'azure_application_insights',
    Appsignal: 'appsignal',
    Cursor: 'cursor',
    GithubDependabot: 'github_dependabot',
    GithubCodeScanning: 'github_code_scanning',
    GithubSecretScanning: 'github_secret_scanning',
    Beamer: 'beamer',
    BeamerNps: 'beamer_nps',
    Chameleon: 'chameleon',
    Etsy: 'etsy',
    FeaturebaseSurveys: 'featurebase_surveys',
    G2: 'g2',
    Gumroad: 'gumroad',
    TrustpilotProductReviews: 'trustpilot_product_reviews',
    UservoiceNps: 'uservoice_nps',
    VitallyNps: 'vitally_nps',
    Woocommerce: 'woocommerce',
    Yotpo: 'yotpo',
    Airbrake: 'airbrake',
    AmazonCloudwatch: 'amazon_cloudwatch',
    Logicmonitor: 'logicmonitor',
    Mux: 'mux',
    Sonarcloud: 'sonarcloud',
    Checkmarx: 'checkmarx',
    Veracode: 'veracode',
    VeracodeSca: 'veracode_sca',
    SemgrepSca: 'semgrep_sca',
    Gitguardian: 'gitguardian',
    Infisical: 'infisical',
    AwsMacie: 'aws_macie',
    Sentinelone: 'sentinelone',
    JfrogXray: 'jfrog_xray',
    DynatraceSecurity: 'dynatrace_security',
    AppStoreConnect: 'app_store_connect',
    SentryFeedback: 'sentry_feedback',
} as const

/**
 * * `session_analysis_cluster` - Session analysis cluster
 * * `evaluation_report` - Evaluation report
 * * `issue` - Issue
 * * `ticket` - Ticket
 * * `issue_created` - Issue created
 * * `issue_reopened` - Issue reopened
 * * `issue_spiking` - Issue spiking
 * * `cross_source_issue` - Cross source issue
 * * `alert_state_change` - Alert state change
 * * `health_issue` - Health issue
 * * `endpoint_execution_failed` - Endpoint execution failed
 * * `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded
 * * `scanner_finding` - Scanner finding
 * * `anomaly_investigation` - Anomaly investigation
 * * `feedback` - Feedback
 * * `review` - Review
 * * `ci_flaky_check` - CI flaky check
 * * `ci_broken_default_branch` - CI broken default branch
 * * `ci_duration_regression` - CI duration regression
 * * `search_opportunity` - Search opportunity
 * * `incident` - Incident
 */
export type SignalSourceConfigSourceTypeEnumApi =
    (typeof SignalSourceConfigSourceTypeEnumApi)[keyof typeof SignalSourceConfigSourceTypeEnumApi]

export const SignalSourceConfigSourceTypeEnumApi = {
    SessionAnalysisCluster: 'session_analysis_cluster',
    EvaluationReport: 'evaluation_report',
    Issue: 'issue',
    Ticket: 'ticket',
    IssueCreated: 'issue_created',
    IssueReopened: 'issue_reopened',
    IssueSpiking: 'issue_spiking',
    CrossSourceIssue: 'cross_source_issue',
    AlertStateChange: 'alert_state_change',
    HealthIssue: 'health_issue',
    EndpointExecutionFailed: 'endpoint_execution_failed',
    EndpointBreakdownLimitExceeded: 'endpoint_breakdown_limit_exceeded',
    ScannerFinding: 'scanner_finding',
    AnomalyInvestigation: 'anomaly_investigation',
    Feedback: 'feedback',
    Review: 'review',
    CiFlakyCheck: 'ci_flaky_check',
    CiBrokenDefaultBranch: 'ci_broken_default_branch',
    CiDurationRegression: 'ci_duration_regression',
    SearchOpportunity: 'search_opportunity',
    Incident: 'incident',
} as const

export interface InboxOnboardingSourceApi {
    /** Source product selected during setup.
     *
     * * `session_replay` - Session replay
     * * `llm_analytics` - LLM analytics
     * * `github` - GitHub
     * * `linear` - Linear
     * * `jira` - Jira
     * * `zendesk` - Zendesk
     * * `conversations` - Conversations
     * * `error_tracking` - Error tracking
     * * `pganalyze` - pganalyze
     * * `signals_scout` - Signals scout
     * * `signals_check` - Report check
     * * `user_authored` - Team member
     * * `logs` - Logs
     * * `health_checks` - Health checks
     * * `endpoints` - Endpoints
     * * `replay_vision` - Replay Vision
     * * `analytics` - Product analytics
     * * `slack` - Slack
     * * `freshdesk` - Freshdesk
     * * `freshservice` - Freshservice
     * * `front` - Front
     * * `gorgias` - Gorgias
     * * `kustomer` - Kustomer
     * * `dixa` - Dixa
     * * `plain` - Plain
     * * `gitlab` - GitLab
     * * `gitea` - Gitea
     * * `shortcut` - Shortcut
     * * `sentry` - Sentry
     * * `rollbar` - Rollbar
     * * `bugsnag` - Bugsnag
     * * `honeybadger` - Honeybadger
     * * `raygun` - Raygun
     * * `datadog` - Datadog
     * * `snyk` - Snyk
     * * `sonarqube` - SonarQube
     * * `semgrep` - Semgrep
     * * `rapid7_insightvm` - Rapid7 InsightVM
     * * `featurebase` - Featurebase
     * * `frill` - Frill
     * * `aha` - Aha
     * * `uservoice` - UserVoice
     * * `productboard` - Productboard
     * * `canny` - Canny
     * * `asknicely` - AskNicely
     * * `retently` - Retently
     * * `appfigures` - Appfigures
     * * `appfollow` - AppFollow
     * * `judgeme_reviews` - Judge.me
     * * `intercom` - Intercom
     * * `hubspot` - HubSpot
     * * `engineering_analytics` - Engineering analytics
     * * `google_search_console` - Google Search Console
     * * `bing_webmaster_tools` - Bing Webmaster Tools
     * * `ahrefs` - Ahrefs
     * * `semrush` - Semrush
     * * `pagerduty` - PagerDuty
     * * `opsgenie` - Opsgenie
     * * `incident_io` - incident.io
     * * `firehydrant` - FireHydrant
     * * `squadcast` - Squadcast
     * * `servicenow` - ServiceNow
     * * `solarwinds_service_desk` - SolarWinds Service Desk
     * * `grafana_irm` - Grafana IRM
     * * `xmatters` - xMatters
     * * `betterstack` - Better Stack
     * * `newrelic` - New Relic
     * * `trigger_dev` - Trigger.dev
     * * `checkly` - Checkly
     * * `roark` - Roark
     * * `monte_carlo` - Monte Carlo
     * * `bigeye` - Bigeye
     * * `aws_security_hub` - AWS Security Hub
     * * `aws_guardduty` - AWS GuardDuty
     * * `aws_inspector` - AWS Inspector
     * * `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps
     * * `clickup` - ClickUp
     * * `wrike` - Wrike
     * * `trello` - Trello
     * * `bugherd` - BugHerd
     * * `dynamics365` - Dynamics 365
     * * `zoho_crm` - Zoho CRM
     * * `planhat` - Planhat
     * * `trustpilot` - Trustpilot
     * * `okendo` - Okendo
     * * `sleekplan` - Sleekplan
     * * `bettermode` - Bettermode
     * * `discourse` - Discourse
     * * `mintlify` - Mintlify
     * * `langsmith` - LangSmith
     * * `sprig` - Sprig
     * * `gainsight_px` - Gainsight PX
     * * `dynatrace` - Dynatrace
     * * `statuspage` - Statuspage
     * * `cronitor` - Cronitor
     * * `instatus` - Instatus
     * * `rootly` - Rootly
     * * `zenduty` - Zenduty
     * * `splunk_observability_cloud` - Splunk Observability Cloud
     * * `uptimerobot` - UptimeRobot
     * * `rootly_alerts` - Rootly alerts
     * * `incident_io_alerts` - incident.io alerts
     * * `firehydrant_alerts` - FireHydrant alerts
     * * `grafana_irm_alert_groups` - Grafana IRM alert groups
     * * `asana` - Asana
     * * `monday` - monday.com
     * * `plane` - Plane
     * * `azure_devops` - Azure DevOps
     * * `helpscout` - Help Scout
     * * `decagon` - Decagon
     * * `vitally` - Vitally
     * * `intercom_tickets` - Intercom tickets
     * * `pylon` - Pylon
     * * `usersnap` - Usersnap
     * * `typeform` - Typeform
     * * `qualtrics` - Qualtrics
     * * `surveymonkey` - SurveyMonkey
     * * `formbricks` - Formbricks
     * * `survicate` - Survicate
     * * `surveysparrow` - SurveySparrow
     * * `lacework` - Lacework
     * * `orca_security` - Orca Security
     * * `tenable_vulnerability_management` - Tenable Vulnerability Management
     * * `google_play_console` - Google Play Console
     * * `azure_application_insights` - Azure Application Insights
     * * `appsignal` - AppSignal
     * * `cursor` - Cursor
     * * `github_dependabot` - GitHub Dependabot
     * * `github_code_scanning` - GitHub code scanning
     * * `github_secret_scanning` - GitHub secret scanning
     * * `beamer` - Beamer
     * * `beamer_nps` - Beamer NPS
     * * `chameleon` - Chameleon
     * * `etsy` - Etsy
     * * `featurebase_surveys` - Featurebase surveys
     * * `g2` - G2
     * * `gumroad` - Gumroad
     * * `trustpilot_product_reviews` - Trustpilot product reviews
     * * `uservoice_nps` - UserVoice NPS
     * * `vitally_nps` - Vitally NPS
     * * `woocommerce` - WooCommerce
     * * `yotpo` - Yotpo
     * * `airbrake` - Airbrake
     * * `amazon_cloudwatch` - Amazon CloudWatch
     * * `logicmonitor` - LogicMonitor
     * * `mux` - Mux
     * * `sonarcloud` - SonarCloud
     * * `checkmarx` - Checkmarx
     * * `veracode` - Veracode
     * * `veracode_sca` - Veracode SCA
     * * `semgrep_sca` - Semgrep Supply Chain
     * * `gitguardian` - GitGuardian
     * * `infisical` - Infisical
     * * `aws_macie` - AWS Macie
     * * `sentinelone` - SentinelOne
     * * `jfrog_xray` - JFrog Xray
     * * `dynatrace_security` - Dynatrace Application Security
     * * `app_store_connect` - App Store Connect
     * * `sentry_feedback` - Sentry user feedback */
    source_product: SignalSourceProductEnumApi
    /** Signal type selected during setup.
     *
     * * `session_analysis_cluster` - Session analysis cluster
     * * `evaluation_report` - Evaluation report
     * * `issue` - Issue
     * * `ticket` - Ticket
     * * `issue_created` - Issue created
     * * `issue_reopened` - Issue reopened
     * * `issue_spiking` - Issue spiking
     * * `cross_source_issue` - Cross source issue
     * * `alert_state_change` - Alert state change
     * * `health_issue` - Health issue
     * * `endpoint_execution_failed` - Endpoint execution failed
     * * `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded
     * * `scanner_finding` - Scanner finding
     * * `anomaly_investigation` - Anomaly investigation
     * * `feedback` - Feedback
     * * `review` - Review
     * * `ci_flaky_check` - CI flaky check
     * * `ci_broken_default_branch` - CI broken default branch
     * * `ci_duration_regression` - CI duration regression
     * * `search_opportunity` - Search opportunity
     * * `incident` - Incident */
    source_type: SignalSourceConfigSourceTypeEnumApi
    /** Whether this source should be enabled at activation. */
    enabled: boolean
}

/**
 * * `canonical` - canonical
 * * `custom` - custom
 */
export type ScoutOriginEnumApi = (typeof ScoutOriginEnumApi)[keyof typeof ScoutOriginEnumApi]

export const ScoutOriginEnumApi = {
    Canonical: 'canonical',
    Custom: 'custom',
} as const

export interface ScoutSuggestionProposedConfigApi {
    /**
     * Suggested five-field cron schedule in the project timezone, or null for an interval.
     * @nullable
     */
    run_cron_schedule?: string | null
    /**
     * Suggested minutes between runs when no cron is given; null means the daily default.
     * @nullable
     */
    run_interval_minutes?: number | null
    /** Whether the suggested scout should write to the inbox (false = dry run). */
    emit: boolean
}

/**
 * * `high` - high
 * * `medium` - medium
 * * `low` - low
 */
export type ConfidenceTierEnumApi = (typeof ConfidenceTierEnumApi)[keyof typeof ConfidenceTierEnumApi]

export const ConfidenceTierEnumApi = {
    High: 'high',
    Medium: 'medium',
    Low: 'low',
} as const

export interface ScoutSuggestionItemApi {
    /** Stable id of this suggestion within the batch; use it to dismiss. */
    id: string
    /** `canonical`: enable a PostHog-authored scout that exists but is off. `custom`: create a drafted scout.
     *
     * * `canonical` - canonical
     * * `custom` - custom */
    kind: ScoutOriginEnumApi
    /** The scout's `signals-scout-*` skill name (existing for canonical, proposed for custom). */
    skill_name: string
    /** Short sentence-case title: what the scout watches. */
    title: string
    /** Project-specific evidence for this suggestion, in prose. */
    why_here: string
    /** Custom only: the one-line description the scout would be created with. */
    description: string
    /** Custom only: the complete skill body the scout would be created with. */
    draft_body: string
    /** Suggested schedule and emit posture. */
    proposed_config: ScoutSuggestionProposedConfigApi
    /** True when nothing in the current fleet covers this. */
    gap: boolean
    /** The producer's confidence.
     *
     * * `low` - low
     * * `medium` - medium
     * * `high` - high */
    confidence: ConfidenceTierEnumApi
}

export interface InboxOnboardingDraftApi {
    /** Where setup started: the app or a link from an agent.
     *
     * * `app` - App
     * * `agent` - Agent */
    onboarding_origin?: InboxOnboardingOriginEnumApi
    /** Activate the GitHub-optional pilot. Requires project eligibility and leaves automatic implementation off.
     *
     * * `github_optional` - GitHub optional */
    activation_mode?: InboxActivationModeEnumApi
    /** Step to resume after returning.
     *
     * * `signals` - Signals
     * * `scouts` - Scouts
     * * `github` - GitHub */
    step: InboxOnboardingStepEnumApi
    /** How setup was chosen: quick activation from the welcome screen, or the guided steps.
     *
     * * `quick` - Quick
     * * `guided` - Guided */
    setup_mode?: InboxOnboardingSetupModeEnumApi
    /** Staged signal source choices. */
    sources: InboxOnboardingSourceApi[]
    /**
     * Existing enabled scanners selected to emit signals.
     * @maxItems 100
     */
    scanner_ids: string[]
    /** Selected scout suggestion drafts. */
    suggestions: ScoutSuggestionItemApi[]
    /**
     * Scouts enabled by an unfinished activation, retained to undo later deselections.
     * @maxItems 50
     * @items.maxLength 200
     */
    activation_scouts?: string[]
    /** Opt in to automatically creating pull requests. */
    automatic_implementation: boolean
    /** Lowest priority to implement automatically; P1 includes P0 and P1.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    implementation_priority: AutonomyPriorityEnumApi
}

export interface InboxOnboardingStateApi {
    /** Whether this project can activate Self-driving without connecting GitHub. */
    github_optional_available?: boolean
    /** Canonical scout skill names that quick setup enables for this project, with the general scout first. */
    setup_default_skills?: string[]
    /** Whether the current user can receive an in-app notification when this investigation finishes. */
    first_report_completion_notification?: boolean
    /**
     * The current user's email when enrolled for a first-report notification.
     * @nullable
     */
    first_report_notification_email?: string | null
    /** First investigation outcome. */
    first_report?: FirstReportStateApi | null
    /** Background work started by quick activation. */
    jobs?: InboxOnboardingJobsApi
    /** Saved setup choices, without activating them. */
    draft: InboxOnboardingDraftApi | null
    /**
     * When verified setup completed.
     * @nullable
     */
    completed_at: string | null
}

export interface InboxOnboardingExposureApi {
    /** Where setup started: the app or a link from an agent.
     *
     * * `app` - App
     * * `agent` - Agent */
    onboarding_origin?: InboxOnboardingOriginEnumApi
}

export interface PauseStateResponseApi {
    /**
     * The timestamp the pipeline is paused until, or null if not paused/not running.
     * @nullable
     */
    paused_until: string | null
}

export interface PaginatedPauseStateResponseListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: PauseStateResponseApi[]
}

export interface PauseUntilRequestApi {
    /** Pause the grouping pipeline until this timestamp (ISO 8601). */
    timestamp: string
}

export interface PauseResponseApi {
    /** Always 'paused'. */
    status: string
    /** The timestamp the pipeline is paused until. */
    paused_until: string
}

/**
 * * `open` - Open
 * * `closed` - Closed
 * * `merged` - Merged
 */
export type PRStateEnumApi = (typeof PRStateEnumApi)[keyof typeof PRStateEnumApi]

export const PRStateEnumApi = {
    Open: 'open',
    Closed: 'closed',
    Merged: 'merged',
} as const

export interface PRBrowserReportApi {
    /** Monitoring report assigned to the caller. */
    id: string
    /** Current report status, including research and waiting for merge.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
}

export interface PRBrowserItemApi {
    /** GitHub URL. */
    url: string
    /** Repository registered with this project, in owner/name format. */
    repository: string
    /** GitHub pull request number. */
    number: number
    /** Pull request title. */
    title: string
    /** Current GitHub pull request state.
     *
     * * `open` - Open
     * * `closed` - Closed
     * * `merged` - Merged */
    state: PRStateEnumApi
    /** Whether this is a draft pull request. */
    draft: boolean
    /** GitHub login of the author. */
    author: string
    /** When the PR was opened. */
    created_at: string
    /** When GitHub last updated the PR. */
    updated_at: string
    /** The caller’s monitoring report, or null when not requested. */
    report: PRBrowserReportApi | null
    /**
     * Why monitoring or retrying is unavailable for this pull request, or null when eligible.
     * @nullable
     */
    monitoring_disabled_reason?: string | null
}

export interface PRBrowserPageApi {
    /** Recent authored pull requests ordered by creation time, newest first. */
    results: PRBrowserItemApi[]
    /**
     * The caller’s connected GitHub identity, or null if not connected.
     * @nullable
     */
    github_login: string | null
    /** Whether the project has a GitHub installation. */
    has_integration: boolean
}

/**
 * Your own stored personal ranking, for every sort and also with scope=teammate. Read on the first page only. Null on later pages and when personal ranking is off for you.
 * @nullable
 */
export type PaginatedSignalReportListListApiPersonalRankingStatus = {
    /** real: the model personalized 2 or more reports, so the ranking can reorder the list. one_report: it personalized a single report. not_personalized: the build finished without personalizing. empty: the build had no reports to rank. fallback: the build kept the default order, see fallback_reason. none: no ranking is stored. */
    state: 'real' | 'one_report' | 'not_personalized' | 'empty' | 'fallback' | 'none'
    /**
     * Reports in the stored ranking. Null when state is none.
     * @nullable
     */
    size: number | null
    /**
     * Minutes since the ranking was built. Null when state is none.
     * @nullable
     */
    age_minutes: number | null
    /**
     * Minutes since a build or the scheduled check last confirmed the ranking's inputs. Null when state is none.
     * @nullable
     */
    checked_age_minutes: number | null
    /**
     * Why the build kept the default order, when state is fallback. Else null.
     * @nullable
     */
    fallback_reason: string | null
    /** True when no ranking is stored and a build of yours is queued or running. The web and desktop inbox start that build on the first page of sort=recommended or sort=personal, unless the request passes ordering or scope=teammate. Else false. */
    building: boolean
} | null | null

export interface ReviewerStateApi {
    /**
     * Current reviewer artefact ID, or null before the first list.
     * @nullable
     */
    reviewers_id: string | null
    /**
     * Current corrections artefact ID, or null before corrections are stored.
     * @nullable
     */
    corrections_id: string | null
}

export interface ReviewerControlResponseApi {
    /** State token for a selection, replacement, or list confirmation. */
    state: ReviewerStateApi
    /** People an automatic selection must retain. */
    pinned_user_uuids: string[]
    /** People an automatic selection must not restore. */
    excluded_user_uuids: string[]
    /** A person explicitly confirmed the complete reviewer list. */
    confirmed: boolean
    /** Older edits need recovery on the next protected write, or have incomplete history. Automatic changes are paused until recovery or list confirmation. */
    needs_review: boolean
    /** Whether this report uses saved reviewer corrections. */
    enabled: boolean
}

/**
 * * `claude` - Claude
 * * `codex` - Codex
 * * `pi` - Pi
 */
export type StartupProviderEnumApi = (typeof StartupProviderEnumApi)[keyof typeof StartupProviderEnumApi]

export const StartupProviderEnumApi = {
    Claude: 'claude',
    Codex: 'codex',
    Pi: 'pi',
} as const

/**
 * * `session_setup` - Session setup
 * * `sdk_initialization` - SDK initialization
 * * `setup_hooks` - Setup hooks
 */
export type StartupPhaseEnumApi = (typeof StartupPhaseEnumApi)[keyof typeof StartupPhaseEnumApi]

export const StartupPhaseEnumApi = {
    SessionSetup: 'session_setup',
    SdkInitialization: 'sdk_initialization',
    SetupHooks: 'setup_hooks',
} as const

/**
 * * `requires_action` - Requires action
 * * `transient` - Transient
 * * `unknown` - Unknown
 */
export type StartupRetryabilityEnumApi = (typeof StartupRetryabilityEnumApi)[keyof typeof StartupRetryabilityEnumApi]

export const StartupRetryabilityEnumApi = {
    RequiresAction: 'requires_action',
    Transient: 'transient',
    Unknown: 'unknown',
} as const

export interface ReportStartupFailureApi {
    /** Agent provider that failed to start.
     *
     * * `claude` - Claude
     * * `codex` - Codex
     * * `pi` - Pi */
    provider: StartupProviderEnumApi
    /** Startup stage that failed.
     *
     * * `session_setup` - Session setup
     * * `sdk_initialization` - SDK initialization
     * * `setup_hooks` - Setup hooks */
    phase: StartupPhaseEnumApi
    /**
     * Validated provider reason code, when available.
     * @nullable
     */
    reason: string | null
    /** Whether an unchanged startup can be retried.
     *
     * * `requires_action` - Requires action
     * * `transient` - Transient
     * * `unknown` - Unknown */
    retryability: StartupRetryabilityEnumApi
    /** Research task that could not start. */
    task_id: string
    /** Failed research task run. */
    run_id: string
    /** Safe explanation and suggested next action. */
    message: string
}

/**
 * * `small` - small
 * * `medium` - medium
 * * `large` - large
 */
export type SizeEnumApi = (typeof SizeEnumApi)[keyof typeof SizeEnumApi]

export const SizeEnumApi = {
    Small: 'small',
    Medium: 'medium',
    Large: 'large',
} as const

/**
 * One chart attached to a report — rendered in the inbox and referenceable from the summary.
 */
export interface ReportChartApi {
    /**
     * Stable slug for this chart within the report (lowercase letters, numbers, underscores, hyphens; must start with a letter or number). Reference it from `summary` as a markdown link with a `chart:` target — `[Daily signups](chart:signups-drop)` — to place the chart at that point in the body. A chart you don't reference still renders, below the summary.
     * @maxLength 100
     */
    chart_id: string
    /**
     * Short heading shown above the chart.
     * @maxLength 200
     */
    title: string
    /** The query node to render. `kind` must be `InsightVizNode` (an ad-hoc product analytics chart), `DataVisualizationNode` (a SQL series — a `HogQLQuery` source plus a `display`), or `SavedInsightNode` (an existing insight by `shortId`). Pin the window to absolute dates where the node supports it, so the reader sees the data you wrote about rather than whatever a relative range resolves to when they open the report. */
    query: unknown
    /**
     * Optional one-line note on what to look at in the chart.
     * @maxLength 500
     * @nullable
     */
    caption?: string | null
    /** How much height the chart gets: `small` for a single number or a short series, `medium` for an ordinary graph, `large` when there are rows or a grid to read (retention, paths, a wide breakdown). Leave it out unless the default looks wrong — the inbox sizes a chart from its query, and two charts referenced from the same paragraph sit side by side.
     *
     * * `small` - small
     * * `medium` - medium
     * * `large` - large */
    size?: SizeEnumApi | null
}

/**
 * * `affected_users` - affected_users
 * * `affected_sessions` - affected_sessions
 * * `occurrences` - occurrences
 * * `conversion_rate` - conversion_rate
 * * `error_rate` - error_rate
 * * `duration` - duration
 * * `revenue` - revenue
 * * `custom` - custom
 */
export type ReportMetricKindEnumApi = (typeof ReportMetricKindEnumApi)[keyof typeof ReportMetricKindEnumApi]

export const ReportMetricKindEnumApi = {
    AffectedUsers: 'affected_users',
    AffectedSessions: 'affected_sessions',
    Occurrences: 'occurrences',
    ConversionRate: 'conversion_rate',
    ErrorRate: 'error_rate',
    Duration: 'duration',
    Revenue: 'revenue',
    Custom: 'custom',
} as const

/**
 * * `primary` - primary
 * * `supporting` - supporting
 */
export type RoleEnumApi = (typeof RoleEnumApi)[keyof typeof RoleEnumApi]

export const RoleEnumApi = {
    Primary: 'primary',
    Supporting: 'supporting',
} as const

/**
 * * `number` - number
 * * `count` - count
 * * `percentage` - percentage
 * * `percentage_scaled` - percentage_scaled
 * * `duration` - duration
 * * `currency` - currency
 */
export type ValueFormatEnumApi = (typeof ValueFormatEnumApi)[keyof typeof ValueFormatEnumApi]

export const ValueFormatEnumApi = {
    Number: 'number',
    Count: 'count',
    Percentage: 'percentage',
    PercentageScaled: 'percentage_scaled',
    Duration: 'duration',
    Currency: 'currency',
} as const

/**
 * * `at_most` - at_most
 * * `at_least` - at_least
 */
export type GoalDirectionEnumApi = (typeof GoalDirectionEnumApi)[keyof typeof GoalDirectionEnumApi]

export const GoalDirectionEnumApi = {
    AtMost: 'at_most',
    AtLeast: 'at_least',
} as const

/**
 * * `whole_window` - whole_window
 * * `per_interval` - per_interval
 */
export type GoalGrainEnumApi = (typeof GoalGrainEnumApi)[keyof typeof GoalGrainEnumApi]

export const GoalGrainEnumApi = {
    WholeWindow: 'whole_window',
    PerInterval: 'per_interval',
} as const

/**
 * Snapshot-only metric shape for report lists.
 *
 * Omitting query definitions keeps the paginated inbox payload bounded.
 */
export interface ReportMetricListApi {
    /**
     * Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.
     * @maxLength 100
     */
    metric_id: string
    /**
     * Short human-readable label for the measurement.
     * @maxLength 200
     */
    title: string
    /** What the value measures, independent of how it is formatted or drawn.
     *
     * * `affected_users` - affected_users
     * * `affected_sessions` - affected_sessions
     * * `occurrences` - occurrences
     * * `conversion_rate` - conversion_rate
     * * `error_rate` - error_rate
     * * `duration` - duration
     * * `revenue` - revenue
     * * `custom` - custom */
    kind: ReportMetricKindEnumApi
    /** `primary` for the report's key observation, otherwise `supporting`.
     *
     * * `primary` - primary
     * * `supporting` - supporting */
    role?: RoleEnumApi
    /**
     * Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.
     * @nullable
     */
    value?: number | null
    /**
     * When the visible snapshot value was measured; null when value is null.
     * @nullable
     */
    value_at?: string | null
    /**
     * Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.
     * @maxItems 14
     * @nullable
     */
    series?: number[] | null
    /**
     * The Trends bucket label of each `series` point, oldest first, such as `2026-11-09` or `2026-11-09 10:00:00` in the project's timezone. Null when the snapshot did not record them or `series` is null for this viewer.
     * @maxItems 14
     * @nullable
     * @items.maxLength 32
     */
    series_buckets?: string[] | null
    /** How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms/s unit; revenue uses currency with an ISO currency unit.
     *
     * * `number` - number
     * * `count` - count
     * * `percentage` - percentage
     * * `percentage_scaled` - percentage_scaled
     * * `duration` - duration
     * * `currency` - currency */
    value_format?: ValueFormatEnumApi
    /**
     * Optional short suffix or currency code, such as `users`, `ms`, or `USD`.
     * @maxLength 40
     * @nullable
     */
    unit?: string | null
    /**
     * Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.
     * @maxLength 500
     * @nullable
     */
    caption?: string | null
    /**
     * Proposed threshold after release. Informational only; does not schedule a check.
     * @nullable
     */
    goal_value?: number | null
    /** Whether success means at most or at least goal_value.
     *
     * * `at_most` - at_most
     * * `at_least` - at_least */
    goal_direction?: GoalDirectionEnumApi | null
    /** Whether the goal compares with the whole query window or each chart bucket.
     *
     * * `whole_window` - whole_window
     * * `per_interval` - per_interval */
    goal_grain?: GoalGrainEnumApi
    /**
     * Suggested days after release before assessing impact, not a monitoring schedule.
     * @minimum 1
     * @maximum 30
     * @nullable
     */
    decision_window_days?: number | null
    /**
     * Optional number of qualifying observations before assessing impact.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    minimum_data_points?: number | null
    /**
     * Bucket size of `series`: `minute`, `hour`, `day`, `week`, or `month`; `day` when the stored query names none, as in Trends. Null when the query smooths its buckets into moving averages, whose values mix neighbouring buckets, or is not a Trends query.
     * @nullable
     */
    readonly interval: string | null
}

/**
 * * `logs` - Logs
 * * `session_replay` - Session replay
 * * `error_tracking` - Error tracking
 * * `llm_analytics` - AI observability
 */
export type SuggestedSourceProductEnumApi =
    (typeof SuggestedSourceProductEnumApi)[keyof typeof SuggestedSourceProductEnumApi]

export const SuggestedSourceProductEnumApi = {
    Logs: 'logs',
    SessionReplay: 'session_replay',
    ErrorTracking: 'error_tracking',
    LlmAnalytics: 'llm_analytics',
} as const

export interface ReportSourceSuggestionApi {
    /** The product the team does not use and could turn on to give reports like this one better evidence.
     *
     * * `logs` - Logs
     * * `session_replay` - Session replay
     * * `error_tracking` - Error tracking
     * * `llm_analytics` - AI observability */
    product: SuggestedSourceProductEnumApi
    /** One sentence on what the product would have shown for this report. */
    reason: string
}

/**
 * * `user` - User
 * * `task` - Task
 * * `agent` - Agent
 * * `system` - System
 */
export type SignalActorKindEnumApi = (typeof SignalActorKindEnumApi)[keyof typeof SignalActorKindEnumApi]

export const SignalActorKindEnumApi = {
    User: 'user',
    Task: 'task',
    Agent: 'agent',
    System: 'system',
} as const

export interface _UserApi {
    readonly id: number
    readonly uuid: string
    readonly first_name: string
    readonly last_name: string
    readonly email: string
}

export interface ReportDecisionSetByApi {
    /** Who set the value. `user`: a person in PostHog. `agent`: a person's external coding agent. `task`: a PostHog agent task, such as report research. `system`: the pipeline, or an older row with no recorded attribution.
     *
     * * `user` - User
     * * `task` - Task
     * * `agent` - Agent
     * * `system` - System */
    kind: SignalActorKindEnumApi
    /** The person who set the value, or whose external agent did. Null for task and system writes. */
    user: _UserApi | null
    /**
     * External agent client name when kind is `agent`, otherwise null.
     * @nullable
     */
    agent: string | null
    /**
     * PostHog task that set the value when kind is `task`.
     * @nullable
     */
    task_id: string | null
}

export interface ReportRepositoryDecisionApi {
    /**
     * The reason stored with the value by whoever set it. Null when none was stored.
     * @nullable
     */
    reason: string | null
    /** Who set the current value. */
    set_by: ReportDecisionSetByApi
    /** When the current value was set. */
    set_at: string
    /**
     * 'owner/repo' the report's work targets. Null when repository selection chose no repository.
     * @nullable
     */
    value: string | null
}

export interface ReportPriorityDecisionApi {
    /**
     * The reason stored with the value by whoever set it. Null when none was stored.
     * @nullable
     */
    reason: string | null
    /** Who set the current value. */
    set_by: ReportDecisionSetByApi
    /** When the current value was set. */
    set_at: string
    /** Report priority, from P0 (critical) to P4.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    value: AutonomyPriorityEnumApi | null
}

export interface ReportActionabilityDecisionApi {
    /**
     * The reason stored with the value by whoever set it. Null when none was stored.
     * @nullable
     */
    reason: string | null
    /** Who set the current value. */
    set_by: ReportDecisionSetByApi
    /** When the current value was set. */
    set_at: string
    /**
     * `immediately_actionable`, `requires_human_input`, or `not_actionable`: whether the report can be acted on now, needs a person's input first, or needs no action.
     * @nullable
     */
    value: string | null
}

export interface ReportAlreadyAddressedDecisionApi {
    /**
     * The reason stored with the value by whoever set it. Null when none was stored.
     * @nullable
     */
    reason: string | null
    /** Who set the current value. */
    set_by: ReportDecisionSetByApi
    /** When the current value was set. */
    set_at: string
    /**
     * Whether the issue is already fixed, or has a fix in flight that someone else is working on.
     * @nullable
     */
    value: boolean | null
}

export interface ReportDecisionsApi {
    /** From the latest repo_selection artefact. Null when there is none. */
    repository: ReportRepositoryDecisionApi | null
    /** From the latest priority_judgment artefact. Null when there is none. */
    priority: ReportPriorityDecisionApi | null
    /** From the latest actionability_judgment artefact. Null when there is none. */
    actionability: ReportActionabilityDecisionApi | null
    /** From the latest actionability_judgment artefact, so it shares the reason and the setter with actionability. Null when there is none. */
    already_addressed: ReportAlreadyAddressedDecisionApi | null
}

export type SignalReportSuppressionSourceEnumApi =
    (typeof SignalReportSuppressionSourceEnumApi)[keyof typeof SignalReportSuppressionSourceEnumApi]

export const SignalReportSuppressionSourceEnumApi = {
    Dismissed: 'dismissed',
    SafetyJudge: 'safety_judge',
    NotActionable: 'not_actionable',
    System: 'system',
} as const

/**
 * * `code` - Code context
 * * `data_only` - Project data
 */
export type ReportResearchModeEnumApi = (typeof ReportResearchModeEnumApi)[keyof typeof ReportResearchModeEnumApi]

export const ReportResearchModeEnumApi = {
    Code: 'code',
    DataOnly: 'data_only',
} as const

/**
 * * `available` - Available
 * * `no_integration` - Not connected
 * * `no_repositories` - No repositories
 * * `selection_unresolved` - No repository selected
 * * `github_unavailable` - GitHub unavailable
 */
export type ReportRepositoryStatusEnumApi =
    (typeof ReportRepositoryStatusEnumApi)[keyof typeof ReportRepositoryStatusEnumApi]

export const ReportRepositoryStatusEnumApi = {
    Available: 'available',
    NoIntegration: 'no_integration',
    NoRepositories: 'no_repositories',
    SelectionUnresolved: 'selection_unresolved',
    GithubUnavailable: 'github_unavailable',
} as const

export interface ReportResearchContextApi {
    /** Whether research had access to a repository.
     *
     * * `code` - Code context
     * * `data_only` - Project data */
    mode: ReportResearchModeEnumApi
    /** Code availability when the report was researched; not a live integration health check.
     *
     * * `available` - Available
     * * `no_integration` - Not connected
     * * `no_repositories` - No repositories
     * * `selection_unresolved` - No repository selected
     * * `github_unavailable` - GitHub unavailable */
    repository_status: ReportRepositoryStatusEnumApi
}

/**
 * * `unknown` - Unknown
 * * `draft` - Draft
 * * `open` - Open
 * * `closed` - Closed
 * * `merged` - Merged
 */
export type SignalReportAssignmentPrStateEnumApi =
    (typeof SignalReportAssignmentPrStateEnumApi)[keyof typeof SignalReportAssignmentPrStateEnumApi]

export const SignalReportAssignmentPrStateEnumApi = {
    Unknown: 'unknown',
    Draft: 'draft',
    Open: 'open',
    Closed: 'closed',
    Merged: 'merged',
} as const

/**
 * * `approved` - Approved
 * * `changes_requested` - Changes requested
 * * `review_required` - Review required
 */
export type SignalReportPullRequestReviewDecisionEnumApi =
    (typeof SignalReportPullRequestReviewDecisionEnumApi)[keyof typeof SignalReportPullRequestReviewDecisionEnumApi]

export const SignalReportPullRequestReviewDecisionEnumApi = {
    Approved: 'approved',
    ChangesRequested: 'changes_requested',
    ReviewRequired: 'review_required',
} as const

export interface SignalReportPullRequestAttachedByApi {
    /** Kind of actor who attached the PR. Null when legacy attribution is unknown.
     *
     * * `user` - User
     * * `task` - Task
     * * `agent` - Agent
     * * `system` - System */
    kind: SignalActorKindEnumApi | null
    /** Authenticated principal who attached the PR, when recorded. */
    user: _UserApi | null
    /**
     * External agent client name, when recorded.
     * @nullable
     */
    agent: string | null
    /**
     * Internal task that attached the PR, when recorded.
     * @nullable
     */
    task_id: string | null
}

export interface SignalReportPullRequestApi {
    /**
     * PR selection ID. Task-output links use a deterministic ID until attached as an artefact.
     * @nullable
     */
    id: string | null
    /** GitHub pull request URL. */
    url: string
    /** Latest known GitHub state.
     *
     * * `unknown` - Unknown
     * * `draft` - Draft
     * * `open` - Open
     * * `closed` - Closed
     * * `merged` - Merged */
    state: SignalReportAssignmentPrStateEnumApi
    /** Whether this PR merged. */
    merged: boolean
    /** Current GitHub code review decision: approved, changes_requested, or review_required. Null when GitHub does not provide a review decision.
     *
     * * `approved` - Approved
     * * `changes_requested` - Changes requested
     * * `review_required` - Review required */
    review_decision: SignalReportPullRequestReviewDecisionEnumApi | null
    /**
     * When GitHub reports that this pull request merged. Null when it has not merged or the time is unavailable.
     * @nullable
     */
    merged_at: string | null
    /** Who first attached this PR to the report, not necessarily its GitHub author. Task-output links identify the originating task. */
    readonly attached_by: SignalReportPullRequestAttachedByApi | null
    /**
     * Originating work claim. Null for legacy links without a recorded claim.
     * @nullable
     */
    claim_id: string | null
    /**
     * When the first PR link was recorded. For backfilled links this is the import time; null for an unmigrated link.
     * @nullable
     */
    attached_at: string | null
}

export type SignalReportWorkStateEnumApi =
    (typeof SignalReportWorkStateEnumApi)[keyof typeof SignalReportWorkStateEnumApi]

export const SignalReportWorkStateEnumApi = {
    Unclaimed: 'unclaimed',
    Working: 'working',
    InReview: 'in_review',
    Done: 'done',
} as const

export interface SignalReportAssigneeApi {
    /**
     * Identifier for the active work attempt.
     * @nullable
     */
    claim_id: string | null
    kind: SignalActorKindEnumApi
    user: _UserApi | null
    /** @nullable */
    task_id: string | null
    /** @nullable */
    agent: string | null
    /** @nullable */
    claimed_at: string | null
    /** The person who answers for the claim: the user for a user claim, the user an MCP agent acts for, or the user who started an internal task. Null when no person stands behind the claim. */
    responsible_user: _UserApi | null
}

/**
 * * `pr_incorrect` - PR incorrect
 * * `pr_not_useful` - PR not useful
 * * `duplicate` - Duplicate
 * * `other` - Other
 */
export type SignalReportRefundReasonEnumApi =
    (typeof SignalReportRefundReasonEnumApi)[keyof typeof SignalReportRefundReasonEnumApi]

export const SignalReportRefundReasonEnumApi = {
    PrIncorrect: 'pr_incorrect',
    PrNotUseful: 'pr_not_useful',
    Duplicate: 'duplicate',
    Other: 'other',
} as const

/**
 * * `excluded` - Excluded
 * * `credited` - Credited
 */
export type SignalReportRefundBillingPathEnumApi =
    (typeof SignalReportRefundBillingPathEnumApi)[keyof typeof SignalReportRefundBillingPathEnumApi]

export const SignalReportRefundBillingPathEnumApi = {
    Excluded: 'excluded',
    Credited: 'credited',
} as const

export interface SignalReportRefundApi {
    readonly id: string
    /** Why the user refunded this PR (feeds the refund review).
     *
     * * `pr_incorrect` - PR incorrect
     * * `pr_not_useful` - PR not useful
     * * `duplicate` - Duplicate
     * * `other` - Other */
    readonly reason: SignalReportRefundReasonEnumApi
    /** Optional free-form note captured with the refund. */
    readonly note: string
    /** How the refund was executed, frozen at refund time: 'excluded' (same UTC day as the billable PR run — the report never reaches billing) or 'credited' (billing issues a Stripe customer-balance credit).
     *
     * * `excluded` - Excluded
     * * `credited` - Credited */
    readonly billing_path: SignalReportRefundBillingPathEnumApi
    /** Signals credits refunded (flat per-PR charge snapshot; 1 credit = $0.01). */
    readonly credits: number
    /** The refunded implementation PR's GitHub URL, snapshotted at refund time. */
    readonly pr_url: string
    /** When the first billable PR run was created — the charge this reverses. */
    readonly pr_run_created_at: string
    /**
     * USD amount the billing service credited (credited path only). Null until the sync completes; '0.00' is a legitimate outcome (e.g. the PR was inside the free tier).
     * @nullable
     * @pattern ^-?\d{0,8}(?:\.\d{0,2})?$
     */
    readonly credit_amount_usd: string | null
    /** Whether the billing service has acknowledged this refund. Always relevant for the credited path (the Stripe credit is issued asynchronously); excluded-path refunds need no billing sync and report false. */
    readonly billing_synced: boolean
    /** When the refund was created. */
    readonly created_at: string
}

export type RefundIneligibilityReasonEnumApi =
    (typeof RefundIneligibilityReasonEnumApi)[keyof typeof RefundIneligibilityReasonEnumApi]

export const RefundIneligibilityReasonEnumApi = {
    AlreadyRefunded: 'already_refunded',
    BillingExempt: 'billing_exempt',
    NoBillablePr: 'no_billable_pr',
    OutOfPeriod: 'out_of_period',
} as const

/**
 * * `posthog_health_check` - PostHog health check
 * * `posthog_onboarding` - PostHog onboarding
 * * `posthog_system` - PostHog system
 */
export type SignalReportBillingExemptReasonEnumApi =
    (typeof SignalReportBillingExemptReasonEnumApi)[keyof typeof SignalReportBillingExemptReasonEnumApi]

export const SignalReportBillingExemptReasonEnumApi = {
    PosthogHealthCheck: 'posthog_health_check',
    PosthogOnboarding: 'posthog_onboarding',
    PosthogSystem: 'posthog_system',
} as const

/**
 * * `scored` - scored
 * * `stale` - stale
 * * `unscored` - unscored
 * * `not_available` - not_available
 */
export type RankingStatusEnumApi = (typeof RankingStatusEnumApi)[keyof typeof RankingStatusEnumApi]

export const RankingStatusEnumApi = {
    Scored: 'scored',
    Stale: 'stale',
    Unscored: 'unscored',
    NotAvailable: 'not_available',
} as const

/**
 * * `open` - Open
 * * `action` - Action
 * * `fix` - Fix
 */
export type RankingOutcomeEnumApi = (typeof RankingOutcomeEnumApi)[keyof typeof RankingOutcomeEnumApi]

export const RankingOutcomeEnumApi = {
    Open: 'open',
    Action: 'action',
    Fix: 'fix',
} as const

export interface ReportRankingPredictionApi {
    /** Outcome the model predicts. Read inbox-ranking-outcomes-list for what each outcome means.
     *
     * * `open` - Open
     * * `action` - Action
     * * `fix` - Fix */
    outcome: RankingOutcomeEnumApi
    /** The model's calibrated probability that the outcome happens within the outcome's horizon. */
    probability: number
    /**
     * The probability divided by the outcome's base rate. 1.0 is an average report, 2.7 means 2.7x as likely as the average report. Compare lifts across outcomes, not raw probabilities. Null when the model has no saved base rate for the outcome.
     * @nullable
     */
    lift: number | null
    /** True when the training run could read the outcome's holdout AUC. Treat other outcomes with caution. */
    readable: boolean
}

export interface ReportRankingApi {
    /** scored: the predictions describe the current text. stale: the title or summary changed after the text the model read, so the predictions describe the old text. The model sorts and filters still use them. unscored: the model has not scored the report yet, or skipped it. This does not mean a low score. not_available: you cannot see the ranking model's output, so every other field is empty.
     *
     * * `scored` - scored
     * * `stale` - stale
     * * `unscored` - unscored
     * * `not_available` - not_available */
    status: RankingStatusEnumApi
    /**
     * Key of the served model that wrote the score, as `<model_name>@<model_version>`. Do not compare predictions from different keys.
     * @nullable
     */
    model: string | null
    /**
     * When the scoring sweep scored the report.
     * @nullable
     */
    scored_at: string | null
    /** The served model's predictions, one per public outcome that it scored. A prediction says what may happen, never what did: the report's status and its PR fields say whether it was resolved. */
    predictions: ReportRankingPredictionApi[]
}

export interface ReportPlanStepApi {
    /** The step's report id. */
    readonly id: string
    /**
     * The step's report title.
     * @nullable
     */
    readonly title: string | null
    /** The step's report status. Monitoring reads as resolved when its rollout is disabled.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    readonly status: SignalReportStatusEnumApi
    /** Ids of the other steps in this plan that this step builds on. Empty when it builds on none. */
    readonly depends_on: readonly string[]
    /**
     * The step's implementation pull request, if one is attached.
     * @nullable
     */
    readonly implementation_pr_url: string | null
    /** Latest known state of that pull request: unknown, draft, open, closed, or merged.
     *
     * * `unknown` - Unknown
     * * `draft` - Draft
     * * `open` - Open
     * * `closed` - Closed
     * * `merged` - Merged */
    readonly implementation_pr_state: SignalReportAssignmentPrStateEnumApi | null
    /** Who or what suppressed the step, with the same values as the report's `suppression_source`. Null unless the step is suppressed. */
    readonly suppression_source: SignalReportSuppressionSourceEnumApi | null
}

export interface ReportPlanApi {
    /** The plan's report id. Equals the report's own id when the report is the plan. */
    readonly id: string
    /**
     * The plan's report title.
     * @nullable
     */
    readonly title: string | null
    /** The plan's report status. Monitoring reads as resolved when its rollout is disabled.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    readonly status: SignalReportStatusEnumApi
    /** The reports linked to the plan with `part_of`, in the order they were linked. Deleted steps are left out. */
    readonly steps: readonly ReportPlanStepApi[]
}

/**
 * * `not_on_track` - Not on track
 * * `on_track` - On track
 * * `awaiting_reading` - Awaiting first reading
 * * `readings_hidden` - Readings hidden
 * * `final_check_only` - Final check only
 * * `window_ended` - Window ended
 */
export type MonitoringSummaryStateEnumApi =
    (typeof MonitoringSummaryStateEnumApi)[keyof typeof MonitoringSummaryStateEnumApi]

export const MonitoringSummaryStateEnumApi = {
    NotOnTrack: 'not_on_track',
    OnTrack: 'on_track',
    AwaitingReading: 'awaiting_reading',
    ReadingsHidden: 'readings_hidden',
    FinalCheckOnly: 'final_check_only',
    WindowEnded: 'window_ended',
} as const

export type CheckComparisonOperatorEnumApi =
    (typeof CheckComparisonOperatorEnumApi)[keyof typeof CheckComparisonOperatorEnumApi]

export const CheckComparisonOperatorEnumApi = {
    Lte: 'lte',
    Gte: 'gte',
    Between: 'between',
} as const

export interface CheckThresholdBoundsApi {
    lower: number
    upper: number
}

/**
 * What the measured value must satisfy for the check to pass.
 *
 * The operators are the ones the shared alerts comparator expresses exactly. Strict `lt` / `gt`
 * would need a second comparison engine for a distinction a soak window does not make, so they are
 * not offered: "stays at or below 10 a day" is the same expectation.
 */
export interface CheckComparisonApi {
    /** `lte`, `gte`, or `between`. */
    operator: CheckComparisonOperatorEnumApi
    /** The bound for `lte` and `gte`; unused by `between`. */
    value?: number | null
    /** The inclusive range for `between`; unused by `lte` and `gte`. */
    bounds?: CheckThresholdBoundsApi | null
}

export type MonitoringMetricConfigPurposeEnumApi =
    (typeof MonitoringMetricConfigPurposeEnumApi)[keyof typeof MonitoringMetricConfigPurposeEnumApi]

export const MonitoringMetricConfigPurposeEnumApi = {
    Expectation: 'expectation',
    MinimumEvidence: 'minimum_evidence',
} as const

export type ThresholdScalingEnumApi = (typeof ThresholdScalingEnumApi)[keyof typeof ThresholdScalingEnumApi]

export const ThresholdScalingEnumApi = {
    Linear: 'linear',
    Fixed: 'fixed',
} as const

export interface MonitoringMetricConfigApi {
    /** `expectation` evaluates whether the implementation met its target. `minimum_evidence` checks a fixed minimum sample count: meeting it passes the guard; missing it is inconclusive and requires assessment, never an implementation failure. Use a positive whole-number `gte` target on one unsampled raw count. */
    purpose?: MonitoringMetricConfigPurposeEnumApi
    /**
     * The period the comparison target describes, in minutes. Independent of the soak and run schedule.
     * @maximum 527040
     * @exclusiveMinimum 0
     */
    reference_period_minutes: number
    /** How the target applies to a measurement from Monitoring start to the observation time. `linear` multiplies the target by elapsed minutes / reference_period_minutes and requires an additive event count or property sum. `fixed` keeps the target unchanged, including for rates and averages. This definition does not enable Monitoring execution. */
    threshold_scaling: ThresholdScalingEnumApi
    /** The actual period measured by baseline_value, in minutes. Required when a baseline is supplied. */
    baseline_period_minutes?: number | null
}

export interface MonitoringReadingApi {
    /** When this interim reading was measured. */
    measured_at: string
    /**
     * Whether the reading met the target at that point in the window. Null when the measurement failed or this viewer may not read the check's data.
     * @nullable
     */
    matches: boolean | null
    /**
     * Value measured from Monitoring start to `measured_at`. Null when the measurement failed or this viewer may not read the check's data.
     * @nullable
     */
    observed_value: number | null
    /**
     * Target the reading was compared with, scaled to elapsed time when the check scales linearly. Null for a `between` target, a failed measurement, or a viewer who may not read the check's data.
     * @nullable
     */
    threshold: number | null
}

export interface MonitoringLeadCheckApi {
    /** The follow-up check this summary is drawn from. */
    check_id: string
    /** The check's short label. */
    title: string
    /**
     * The report metric the check measures, matching `metrics[].metric_id`. Null when the check names none, or the report metric with that id no longer runs the check's query.
     * @nullable
     */
    metric_id: string | null
    /** What the measured value means, when the check names it.
     *
     * * `affected_users` - affected_users
     * * `affected_sessions` - affected_sessions
     * * `occurrences` - occurrences
     * * `conversion_rate` - conversion_rate
     * * `error_rate` - error_rate
     * * `duration` - duration
     * * `revenue` - revenue
     * * `custom` - custom */
    metric_kind: ReportMetricKindEnumApi | null
    /** How to format measured values, matching a report metric's `value_format`.
     *
     * * `number` - number
     * * `count` - count
     * * `percentage` - percentage
     * * `percentage_scaled` - percentage_scaled
     * * `duration` - duration
     * * `currency` - currency */
    value_format: ValueFormatEnumApi | null
    /**
     * Optional value suffix, such as `users`.
     * @nullable
     */
    unit: string | null
    /** What the measured value must satisfy over the reference period. */
    readonly comparison: CheckComparisonApi
    /** The target's reference period and whether it scales with elapsed time. */
    readonly monitoring: MonitoringMetricConfigApi
    /**
     * The value before the fix, over `monitoring.baseline_period_minutes`. Null when absent or redacted.
     * @nullable
     */
    baseline_value: number | null
    /** End of this check's observation window. */
    ends_at: string
    /**
     * When the next interim reading is scheduled, if one falls inside the window.
     * @nullable
     */
    next_measurement_at: string | null
    /** Interim readings in this Monitoring period, oldest first. */
    readings: MonitoringReadingApi[]
}

/**
 * * `metric_threshold` - Metric Threshold
 * * `agent` - Agent
 */
export type SignalReportCheckKindEnumApi =
    (typeof SignalReportCheckKindEnumApi)[keyof typeof SignalReportCheckKindEnumApi]

export const SignalReportCheckKindEnumApi = {
    MetricThreshold: 'metric_threshold',
    Agent: 'agent',
} as const

/**
 * * `passed` - Passed
 * * `failed` - Failed
 * * `cancelled` - Cancelled
 * * `not_on_track` - Not on track
 * * `on_track` - On track
 * * `awaiting_reading` - Awaiting first reading
 * * `readings_hidden` - Readings hidden
 * * `final_check_only` - Final check only
 */
export type MonitoringCheckStateEnumApi = (typeof MonitoringCheckStateEnumApi)[keyof typeof MonitoringCheckStateEnumApi]

export const MonitoringCheckStateEnumApi = {
    Passed: 'passed',
    Failed: 'failed',
    Cancelled: 'cancelled',
    NotOnTrack: 'not_on_track',
    OnTrack: 'on_track',
    AwaitingReading: 'awaiting_reading',
    ReadingsHidden: 'readings_hidden',
    FinalCheckOnly: 'final_check_only',
} as const

export interface MonitoringCheckSummaryApi {
    /** The follow-up check. */
    check_id: string
    /** The check's short label. */
    title: string
    /** `metric_threshold` compares a query result with a target; `agent` runs a scout that judges the claim.
     *
     * * `metric_threshold` - Metric Threshold
     * * `agent` - Agent */
    kind: SignalReportCheckKindEnumApi
    /** Where this check stands. `passed` and `failed`: final verification recorded a verdict. `cancelled`: removed from verification. `on_track` and `not_on_track`: whether its latest interim reading meets its target. `awaiting_reading`: it takes interim readings and has none yet. `readings_hidden`: this viewer may not read its data. `final_check_only`: it takes no interim readings and is judged when its window ends.
     *
     * * `passed` - Passed
     * * `failed` - Failed
     * * `cancelled` - Cancelled
     * * `not_on_track` - Not on track
     * * `on_track` - On track
     * * `awaiting_reading` - Awaiting first reading
     * * `readings_hidden` - Readings hidden
     * * `final_check_only` - Final check only */
    state: MonitoringCheckStateEnumApi
    /** End of this check's observation window. */
    ends_at: string
}

export interface ReportMonitoringSummaryApi {
    /** Where the Monitoring period stands. `not_on_track`: a check's latest interim reading misses its target. `awaiting_reading`: a metric check has no interim reading yet. `readings_hidden`: this viewer may not read the data of a metric check whose readings would decide the state. `on_track`: every metric check's latest reading meets its target. `final_check_only`: no metric check takes interim readings, so the outcome waits for the final checks. `window_ended`: every observation window has ended and final verification is due or running.
     *
     * * `not_on_track` - Not on track
     * * `on_track` - On track
     * * `awaiting_reading` - Awaiting first reading
     * * `readings_hidden` - Readings hidden
     * * `final_check_only` - Final check only
     * * `window_ended` - Window ended */
    state: MonitoringSummaryStateEnumApi
    /** When this Monitoring period started. */
    started_at: string
    /** When the last open check's observation window ends. */
    ends_at: string
    /** The metric check that best stands for the report: the first one this viewer can see is off track, otherwise the first metric check that takes interim readings. Null when none does. */
    lead_check: MonitoringLeadCheckApi | null
    /** Every check this Monitoring period is verified with, oldest first, including cancelled ones. */
    checks: MonitoringCheckSummaryApi[]
}

/**
 * * `resolved` - Resolved
 * * `resolved_by_assessment` - Resolved by assessment
 * * `resolved_manually` - Resolved manually
 * * `resolved_unverified` - Resolved without verification
 * * `closed` - Closed
 */
export type MonitoringOutcomeKindEnumApi =
    (typeof MonitoringOutcomeKindEnumApi)[keyof typeof MonitoringOutcomeKindEnumApi]

export const MonitoringOutcomeKindEnumApi = {
    Resolved: 'resolved',
    ResolvedByAssessment: 'resolved_by_assessment',
    ResolvedManually: 'resolved_manually',
    ResolvedUnverified: 'resolved_unverified',
    Closed: 'closed',
} as const

export interface MonitoringFollowUpApi {
    /** The follow-up report researching why the fix was not shown to work. */
    report_id: string
    /**
     * The follow-up report's title. Null until research names it.
     * @nullable
     */
    title: string | null
    /** The follow-up report's current status.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
}

export interface ReportMonitoringOutcomeApi {
    /** How Monitoring ended. `resolved`: every check passed. `resolved_by_assessment`: the checks were inconclusive and a report-level assessment established the fix worked. `resolved_manually`: a person resolved it; `dismissal_reason` says why. `resolved_unverified`: every check was cancelled, so nothing verified the fix. `closed`: the fix was not shown to work, and follow-up research was requested.
     *
     * * `resolved` - Resolved
     * * `resolved_by_assessment` - Resolved by assessment
     * * `resolved_manually` - Resolved manually
     * * `resolved_unverified` - Resolved without verification
     * * `closed` - Closed */
    kind: MonitoringOutcomeKindEnumApi
    /** When Monitoring ended. */
    ended_at: string
    /** The report researching why this Monitoring period did not establish the fix. Null until grouping places its research signal. */
    follow_up: MonitoringFollowUpApi | null
}

/**
 * * `part_of` - Part of
 * * `plan` - Plan
 * * `recurrence_of` - Recurrence of
 * * `duplicate_of` - Duplicate of
 * * `depends_on` - Depends on
 * * `follow_up_of` - Follow-up of
 */
export type LinkStripKindEnumApi = (typeof LinkStripKindEnumApi)[keyof typeof LinkStripKindEnumApi]

export const LinkStripKindEnumApi = {
    PartOf: 'part_of',
    Plan: 'plan',
    RecurrenceOf: 'recurrence_of',
    DuplicateOf: 'duplicate_of',
    DependsOn: 'depends_on',
    FollowUpOf: 'follow_up_of',
} as const

export interface LinkedReportRefApi {
    /** The linked report's id. */
    id: string
    /**
     * The linked report's title.
     * @nullable
     */
    title: string | null
    /** The linked report's status. Monitoring reads as resolved when its rollout is disabled.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
    /**
     * The linked report's primary implementation pull request, if one is attached.
     * @nullable
     */
    implementation_pr_url: string | null
    /** Latest known state of that pull request: unknown, draft, open, closed, or merged.
     *
     * * `unknown` - Unknown
     * * `draft` - Draft
     * * `open` - Open
     * * `closed` - Closed
     * * `merged` - Merged */
    implementation_pr_state: SignalReportAssignmentPrStateEnumApi | null
}

/**
 * * `merged` - Merged
 * * `in_review` - In review
 * * `waiting` - Waiting
 * * `dismissed` - Dismissed
 */
export type PlanStepStateEnumApi = (typeof PlanStepStateEnumApi)[keyof typeof PlanStepStateEnumApi]

export const PlanStepStateEnumApi = {
    Merged: 'merged',
    InReview: 'in_review',
    Waiting: 'waiting',
    Dismissed: 'dismissed',
} as const

export interface LinkPlanStepApi {
    /** The step's report id. */
    id: string
    /**
     * The step's report title.
     * @nullable
     */
    title: string | null
    /** `merged`: the step's pull request merged or the step resolved. `in_review`: the step has a pull request that is not closed. `waiting`: no work is in flight yet. `dismissed`: the step was archived.
     *
     * * `merged` - Merged
     * * `in_review` - In review
     * * `waiting` - Waiting
     * * `dismissed` - Dismissed */
    state: PlanStepStateEnumApi
}

export interface LinkPlanSummaryApi {
    /** The plan's report id. */
    id: string
    /**
     * The plan's report title.
     * @nullable
     */
    title: string | null
    /** The reports linked to the plan with `part_of`, in the order they were linked. Deleted steps are left out. */
    steps: LinkPlanStepApi[]
    /** The step to show for the whole plan: the first step in review, else the first waiting step, else the last step. */
    lead_step_id: string
}

/**
 * * `depends_on` - Depends on
 * * `part_of` - Part of
 * * `follow_up_of` - Follow-up of
 * * `duplicate_of` - Duplicate of
 * * `recurrence_of` - Recurrence of
 */
export type ReportLinkKindEnumApi = (typeof ReportLinkKindEnumApi)[keyof typeof ReportLinkKindEnumApi]

export const ReportLinkKindEnumApi = {
    DependsOn: 'depends_on',
    PartOf: 'part_of',
    FollowUpOf: 'follow_up_of',
    DuplicateOf: 'duplicate_of',
    RecurrenceOf: 'recurrence_of',
} as const

export interface OtherReportLinkApi {
    /** How this report relates to the other.
     *
     * * `depends_on` - Depends on
     * * `part_of` - Part of
     * * `follow_up_of` - Follow-up of
     * * `duplicate_of` - Duplicate of
     * * `recurrence_of` - Recurrence of */
    kind: ReportLinkKindEnumApi
    /** The other report. */
    report: LinkedReportRefApi
}

export interface ReportLinkSummaryApi {
    /** The link the inbox row shows. `part_of`: this report is a step of `plan`. `plan`: this report is the plan, and `plan` lists its steps. Other values name an outgoing link to `report`. The order of preference is plan, `recurrence_of`, `duplicate_of`, `depends_on`, `follow_up_of`.
     *
     * * `part_of` - Part of
     * * `plan` - Plan
     * * `recurrence_of` - Recurrence of
     * * `duplicate_of` - Duplicate of
     * * `depends_on` - Depends on
     * * `follow_up_of` - Follow-up of */
    kind: LinkStripKindEnumApi
    /** The report the link points at. For `part_of` this is the plan. Null when `kind` is `plan`. */
    report: LinkedReportRefApi | null
    /** The plan, when `kind` is `part_of` or `plan`. Null otherwise. */
    plan: LinkPlanSummaryApi | null
    /** This report's other outgoing links to live reports, oldest first. Links inside the same plan are left out, and so is a `follow_up_of` to the report a `recurrence_of` strip names. */
    other_links: OtherReportLinkApi[]
}

export interface SignalReportListApi {
    readonly id: string
    /** @nullable */
    readonly title: string | null
    /** @nullable */
    readonly summary: string | null
    /** The opening of `summary` as plain text on one line: the text before its first section heading, with chart links removed and other links reduced to their text. At most 450 characters. */
    readonly summary_lead: string
    /** Reviewer control and state token for preparing an automatic proposal. */
    readonly reviewer_assignment: ReviewerControlResponseApi | null
    /** Current report status. Monitoring reads as resolved when its rollout is disabled. */
    readonly status: SignalReportStatusEnumApi
    /**
     * Original implementation-complete time for this Monitoring period, null before entry. Present only when Monitoring is enabled.
     * @nullable
     */
    readonly monitoring_started_at?: string | null
    /**
     * When this Monitoring period ended in resolved or closed. Null while Monitoring continues, when it was archived (archiving pauses it), and after the report is reopened. Present only when Monitoring is enabled.
     * @nullable
     */
    readonly monitoring_ended_at?: string | null
    readonly total_weight: number
    readonly signal_count: number
    readonly signals_at_run: number
    /** How many scout notes this report received beyond the few its work log keeps as entries. 0 when nothing was dropped. These say the finding still holds, so the count is shown in place of the entries. */
    readonly collapsed_note_count: number
    /** Startup failure from the latest failed research attempt, when available. */
    readonly startup_failure: ReportStartupFailureApi | null
    readonly created_at: string
    readonly updated_at: string
    readonly artefact_count: number
    /** Charts the report shows, in the order they were written. The summary places one with a `[label](chart:<chart_id>)` link; the rest render below it. */
    readonly charts: readonly ReportChartApi[]
    /** Snapshot-only impact measurements for inbox rows. Live query definitions and authored comparisons are available from the report detail endpoint. */
    readonly metrics: readonly ReportMetricListApi[]
    /** Follow-up prompts the report's author suggests sending about it (questions to ask, or next-step actions to request), in the order they were written. The inbox offers them above the `Ask AI` box; clicking one fills the box with it. */
    readonly suggested_prompts: readonly string[]
    /** Free-form lowercase kebab-case slug tags for grouping and filtering reports, at most 10. Empty when the report has no tags. */
    readonly tags: readonly string[]
    /** A product the team does not use that would have given this report better evidence, from the latest source suggestion artefact. Null when there is none, or when the team now uses the product. Always null in list responses, because its in-use check can query ClickHouse. */
    readonly source_suggestion: ReportSourceSuggestionApi | null
    /**
     * P0–P4 from the latest priority judgment artefact (when present).
     * @nullable
     */
    readonly priority: string | null
    /**
     * Actionability choice from the latest actionability judgment artefact (when present).
     * @nullable
     */
    readonly actionability: string | null
    /**
     * Whether the issue is already being handled — fixed in recent changes, or with a fix in flight (an open PR, a recently active branch, an assigned / in-progress issue or agent task) — from the actionability judgment artefact.
     * @nullable
     */
    readonly already_addressed: boolean | null
    /** The current value of each decision made about the report (repository, priority, actionability, already addressed), with the reason stored with it and who set it. Always null in list responses. */
    readonly decisions: ReportDecisionsApi | null
    /**
     * Reason code from the latest dismissal artefact, set when the report was suppressed (when present).
     * @nullable
     */
    readonly dismissal_reason: string | null
    /**
     * Free-form note captured alongside the dismissal reason (when present).
     * @nullable
     */
    readonly dismissal_note: string | null
    /** Who or what suppressed the report. Null unless status is suppressed. `dismissed`: a person or agent dismissed it, it was merged into another report, its pull request closed without merging, or PostHog closed it for inactivity; dismissal_reason says which when one was given. `safety_judge`: the safety judge marked it unsafe. `not_actionable`: the actionability judge marked it not actionable. `system`: suppressed by the pipeline for another reason. Every value except `dismissed` is a verdict nobody has reviewed, listed by the `held_back` inbox view. */
    readonly suppression_source: SignalReportSuppressionSourceEnumApi | null
    /**
     * The judge's explanation when suppression_source is `safety_judge` or `not_actionable`. Null otherwise, or when the judge gave none.
     * @nullable
     */
    readonly suppression_explanation: string | null
    /**
     * `organization/repository` the report's work targets, from the latest repo-selection artefact (when present). Lets list cards show repository context without a per-card fetch.
     * @nullable
     */
    readonly repo_slug: string | null
    /** Whether this is a scout self-improvement report. Most update a team-owned skill in the skills store, but reports with a selected repository can still produce a pull request. */
    readonly is_self_improvement_report: boolean
    /** Evidence available to the latest research pass. Null for legacy reports. */
    readonly research_context: ReportResearchContextApi | null
    readonly is_suggested_reviewer: boolean
    /** Distinct source products contributing signals to this report (from ClickHouse). */
    readonly source_products: readonly string[]
    /**
     * skill_name slug of the scout that authored this report, when scout-authored (from ClickHouse); null otherwise.
     * @nullable
     */
    readonly scout_name: string | null
    /**
     * Pull request attached to this report's claim, if available.
     * @nullable
     */
    readonly implementation_pr_url: string | null
    /** All distinct PRs linked to this report across work attempts. */
    readonly pull_requests: readonly SignalReportPullRequestApi[]
    /** Latest known pull request state: unknown, draft, open, closed, or merged. */
    readonly implementation_pr_state: SignalReportAssignmentPrStateEnumApi | null
    /** Whether that implementation PR is merged, per the GitHub webhook. False when there is no PR or it hasn't merged. Report status doesn't imply this: a resolved report may have been resolved directly, without a merged PR. */
    readonly implementation_pr_merged: boolean
    /**
     * Link to the issue self-driving opened in the team's tracker for this report's pull request. Null when the team tracks no issues, or the issue could not be opened.
     * @nullable
     */
    readonly tracker_issue_url: string | null
    /**
     * How that tracker issue reads in its provider, for example '#12' or 'ENG-123'. Null when there is no tracker issue.
     * @nullable
     */
    readonly tracker_issue_reference: string | null
    /**
     * Why the tracker issue could not be opened, for a team that wants one. Null when the issue exists or the team tracks no issues.
     * @nullable
     */
    readonly tracker_issue_error: string | null
    /** URLs of the external issues this report is about, as recorded by the scout or person that filed it, oldest first. Normalized to `https://github.com/<owner>/<repo>/issues/<number>`. Empty when the report names none. Issues the report learned about from a GitHub issue signal are not listed here. */
    readonly source_issues: readonly string[]
    /** Derived remediation state: unclaimed, working, in_review, or done. */
    readonly work_state: SignalReportWorkStateEnumApi
    /** Current user, internal task, or external agent claim owner. Null when unclaimed. */
    readonly assignee: SignalReportAssigneeApi | null
    /** Whether an implementation run for this report is still working. A new implementation run cannot start until it settles. */
    readonly implementation_in_flight: boolean
    /** The report's PR refund, when one exists. One refund per report, ever. */
    readonly refund: SignalReportRefundApi | null
    /** Why refunding this report's PR would be rejected right now, or null when a refund would be accepted (see the field's schema for the reason values). */
    readonly refund_ineligibility_reason: RefundIneligibilityReasonEnumApi | null
    /** Non-null when this report is system-marked never-billable (PostHog-system origin, e.g. a health-check scout finding) — its implementation PRs are free and cannot be refunded because nothing was charged.
     *
     * * `posthog_health_check` - PostHog health check
     * * `posthog_onboarding` - PostHog onboarding
     * * `posthog_system` - PostHog system */
    readonly billing_exempt_reason: SignalReportBillingExemptReasonEnumApi | null
    /**
     * The space (task channel) this report is assigned to, or null when unassigned. The general view lists every report regardless of this value.
     * @nullable
     */
    readonly channel_id: string | null
    /** The Self-driving spaces that hold this report. A space here is backed by a collection, and is unrelated to `channel_id`. Empty when the report is in no space. */
    readonly space_ids: readonly string[]
    /** The served ranking model's predictions from the latest ranking score artefact. Its status says whether the report is scored, stale or unscored, or that the user cannot see the ranking model. */
    readonly ranking: ReportRankingApi
    /** The plan this report leads or is a step of, with every step in it. A report that other reports link to with `part_of` is a plan. Null when the report is in no plan, and always null in list responses, because finding a plan's steps costs several queries per report. */
    readonly plan: ReportPlanApi | null
    /**
     * Sort key from the ranker named by the list response's ranker field, for sort=recommended and sort=personal only. Lower keys rank first, so rows from several requests merge in the order of one request. The priority ranker uses the priority rank only, from 0 (P0) to 5 (no priority). For the personal ranker, a report in the stored personal ranking gets its position in that ranking from 0, and every other report gets the number of those positions plus its priority rank. Null for every other sort.
     * @nullable
     */
    readonly inbox_merge_key: number | null
    /**
     * The tier your personal ranking gave this report, when the list response's ranker is personal. Null when the language model did not rank the report, and for every other ranker.
     * @nullable
     */
    readonly personal_tier: string | null
    /**
     * Why your personal ranking put this report where it is, when the list response's ranker is personal. Null when the language model did not rank the report, and for every other ranker.
     * @nullable
     */
    readonly personal_reason: string | null
    /** How many reviewers the report's newest reviewer suggestion names. */
    readonly suggested_reviewer_count: number
    /** Progress of the current Monitoring period, for the inbox row. Null unless the report is in Monitoring with follow-up checks, or, with `view=monitoring_recent`, left Monitoring in the last 14 days. */
    readonly monitoring_summary: ReportMonitoringSummaryApi | null
    /** How Monitoring ended, for a resolved or closed report that went through it. Null otherwise, and when Monitoring is disabled. */
    readonly monitoring_outcome: ReportMonitoringOutcomeApi | null
    /** The one link the inbox row shows, read for the whole page at once. Null when the report links to no live report, is no plan, or the inbox card links rollout is off for the organization. */
    readonly link_summary: ReportLinkSummaryApi | null
}

export interface PaginatedSignalReportListListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SignalReportListApi[]
    /**
     * The ranker that ordered the page when sort=recommended or sort=personal: personal when a stored personal ranking ordered the page, else priority. With scope=teammate that is the teammate's ranking, else yours. Null for every other sort. Each row's inbox_merge_key belongs to this ranker.
     * @nullable
     */
    ranker?: string | null
    /**
     * The stored personal ranking that ordered the page, when the ranker is personal. Pass it back as ranking_id on later pages, so a new ranking does not reorder them. Null when no personal ranking applied, and for every other sort.
     * @nullable
     */
    ranking_id?: string | null
    /**
     * Your own stored personal ranking, for every sort and also with scope=teammate. Read on the first page only. Null on later pages and when personal ranking is off for you.
     * @nullable
     */
    personal_ranking_status?: PaginatedSignalReportListListApiPersonalRankingStatus
    /** True when `count` stopped at a cap, so it is a lower bound and `next` keeps paging past it. Only a search with a full page can cap the count. */
    count_is_capped?: boolean
    /**
     * Whether the client shows a ranking score pill on each card, when sort=recommended or sort=personal. True when a stored personal ranking ordered the page. Null for every other sort.
     * @nullable
     */
    ranking_pill?: boolean | null
    /** Whether the rows carry their source metadata. False when the request passed include_source_metadata=false, or when the ClickHouse read failed or took too long. Then each row has an empty source_products and a null scout_name that do not mean the report has none. Load them with source_metadata. */
    source_metadata_available?: boolean
}

/**
 * One observation backing an authored report — becomes a bound signal row on the report.
 */
export interface ReportEvidenceApi {
    /**
     * Prose for this observation. Embedded and rendered to the safety/research surfaces.
     * @maxLength 4000
     */
    description: string
    /** Stable id for this observation within the report (lets a later edit address it). */
    source_id: string
}

/**
 * * `immediately_actionable` - immediately_actionable
 * * `requires_human_input` - requires_human_input
 * * `not_actionable` - not_actionable
 */
export type ActionabilityEnumApi = (typeof ActionabilityEnumApi)[keyof typeof ActionabilityEnumApi]

export const ActionabilityEnumApi = {
    ImmediatelyActionable: 'immediately_actionable',
    RequiresHumanInput: 'requires_human_input',
    NotActionable: 'not_actionable',
} as const

/**
 * One suggested reviewer — identified by `github_login`, `user_uuid`, or both.
 *
 * A reviewer is a PostHog user, so a `user_uuid` only has to name an org member of this team: a
 * member with no linked GitHub account routes the report like anyone else. A `user_uuid` that
 * isn't an org member of this team is rejected — so a reviewer is never silently dropped.
 */
export interface SuggestedReviewerApi {
    /**
     * GitHub login (case-insensitive, stored lowercased) — e.g. `octocat`, no `@`, no display name. Resolve one via `scout-members-list` (each member row carries a resolved `github_login`) or git history when you only have a name.
     * @maxLength 200
     */
    github_login?: string
    /** PostHog user UUID (e.g. from `scout-members-list`, or an entity's `created_by`). Use this when you know the PostHog user, whether or not they have a GitHub handle — every member is routable this way. Must be a concrete UUID; the `@me` alias is not valid here. */
    user_uuid?: string
    /**
     * One sentence of evidence for WHY this person: what ties them to the affected surface (e.g. 'authored 4 of the last 10 commits touching products/tracing/mcp/', 'human correction routed the prior tracing report to them'). Persisted on the report so the routing is auditable — always set it when you can name the evidence; 'precedent' alone is weak, prefer code-derived ownership.
     * @maxLength 500
     * @nullable
     */
    reason?: string | null
}

export interface ReportMetricComparisonApi {
    /** Baseline or previous value, formatted like the current value. */
    value: number
    /**
     * Short context for the comparison, such as `Previous period`.
     * @maxLength 40
     */
    label: string
}

/**
 * Authoring shape: unlike a read response, the live query cannot be absent or redacted.
 */
export interface ReportMetricWriteApi {
    /**
     * Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.
     * @maxLength 100
     */
    metric_id: string
    /**
     * Short human-readable label for the measurement.
     * @maxLength 200
     */
    title: string
    /** What the value measures, independent of how it is formatted or drawn.
     *
     * * `affected_users` - affected_users
     * * `affected_sessions` - affected_sessions
     * * `occurrences` - occurrences
     * * `conversion_rate` - conversion_rate
     * * `error_rate` - error_rate
     * * `duration` - duration
     * * `revenue` - revenue
     * * `custom` - custom */
    kind: ReportMetricKindEnumApi
    /** `primary` for the report's key observation, otherwise `supporting`.
     *
     * * `primary` - primary
     * * `supporting` - supporting */
    role?: RoleEnumApi
    /**
     * Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.
     * @nullable
     */
    value?: number | null
    /**
     * When the visible snapshot value was measured; null when value is null.
     * @nullable
     */
    value_at?: string | null
    /**
     * Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.
     * @maxItems 14
     * @nullable
     */
    series?: number[] | null
    /** How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms/s unit; revenue uses currency with an ISO currency unit.
     *
     * * `number` - number
     * * `count` - count
     * * `percentage` - percentage
     * * `percentage_scaled` - percentage_scaled
     * * `duration` - duration
     * * `currency` - currency */
    value_format?: ValueFormatEnumApi
    /**
     * Optional short suffix or currency code, such as `users`, `ms`, or `USD`.
     * @maxLength 40
     * @nullable
     */
    unit?: string | null
    /** Required when authoring: a live InsightVizNode wrapping one bounded TrendsQuery. Consumers derive a BoldNumber execution for the whole-window aggregate and an ActionsBar execution for longitudinal buckets. The query must produce exactly one output series and no more than 1000 estimated longitudinal points; one formula may combine up to ten event or action source series. An affected_users metric uses exactly one source with `math: dau`; never sum its per-bucket unique-user values. A response omits this on list or redacts it to null on detail when the viewer lacks access to the definition. */
    query: unknown
    /**
     * Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.
     * @maxLength 500
     * @nullable
     */
    caption?: string | null
    /** Legacy optional comparison. New report metrics must omit it. */
    comparison?: ReportMetricComparisonApi | null
}

/**
 * One typed, directed link to write on the report being emitted or edited.
 */
export interface ReportLinkWriteApi {
    /** How this report relates to `report_id`. `depends_on` for work that cannot land until the other report's fix does, `part_of` for one piece of a larger report, `follow_up_of` for work the other report left behind, `duplicate_of` for the same problem filed twice, and `recurrence_of` for a problem a resolved report already covered.
     *
     * * `depends_on` - Depends on
     * * `part_of` - Part of
     * * `follow_up_of` - Follow-up of
     * * `duplicate_of` - Duplicate of
     * * `recurrence_of` - Recurrence of */
    kind: ReportLinkKindEnumApi
    /** Id of the report to link to. Must be another report in this project. */
    report_id: string
    /**
     * Optional one-line note on why the reports are linked this way.
     * @maxLength 500
     */
    reason?: string
}

/**
 * One external issue the report is about.
 */
export interface SourceIssueWriteApi {
    /**
     * The issue's URL, `https://github.com/<owner>/<repo>/issues/<number>`. Only GitHub issues are accepted today. Pull request URLs are rejected.
     * @maxLength 500
     */
    url: string
}

/**
 * Request body for the scout `emit-report` action and the inbox report `create` action. A scout run is
 * taken from the URL path; a person is the authenticated caller.
 */
export interface EmitReportRequestApi {
    /**
     * One-line report title the inbox shows. Conventional-commit style (`type(scope): description`, e.g. `fix(insights): missing series color`) renders with type/scope styling.
     * @maxLength 300
     */
    title: string
    /** The report body the inbox shows. Markdown is supported (headings, lists, code, links; images are not rendered). Lead with one plain declarative sentence — the inbox card uses your first line verbatim as the headline (~140 chars, emphasis stripped), then renders the full markdown in the detail view. A heading, or a bold label on a line of its own with a blank line above it, marks a section that a threaded Slack delivery splits into its own reply. */
    summary: string
    /**
     * The observations backing the report — each becomes a bound signal. At least one.
     * @minItems 1
     */
    evidence: ReportEvidenceApi[]
    /** 2-3 sentence evidence-grounded justification for the actionability call below. */
    actionability_explanation: string
    /** The scout's actionability call: `immediately_actionable` -> the report surfaces READY; `requires_human_input` -> PENDING_INPUT; `not_actionable` -> suppressed. A safety-judge failure suppresses the report regardless. A root cause you have not found is not human input: a report that names the evidence, the code surface, or a reproducible failure path is `immediately_actionable`, because investigating it is the action. Reserve `requires_human_input` for a report blocked on a decision only a person can make.
     *
     * * `immediately_actionable` - immediately_actionable
     * * `requires_human_input` - requires_human_input
     * * `not_actionable` - not_actionable */
    actionability: ActionabilityEnumApi
    /** Whether the issue is already being handled — fixed in recent changes, or with a fix in flight (an open PR, a recently active branch, an assigned / in-progress issue or agent task). Gates autostart of a scout report, so a wrong `false` opens a duplicate PR. Tracked separately. */
    already_addressed?: boolean
    /**
     * Optional repo for opening a draft PR, by autostart of a scout report or by a person from the inbox. Pass `owner/repo` whenever you can say where a fix would land. Nothing selects a repository for you: omit the field when you can't tell, and the report records no repository unless its text links exactly one connected repo, so it cannot autostart a draft PR. Keep the `NO_REPO` sentinel for the rare report where nothing under version control could change, since a skill body, a config file, or a doc still lives in a repo.
     * @nullable
     */
    repository?: string | null
    /** Optional priority (`P0`-`P4`). Required for autostart; pair with `priority_explanation`.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority?: AutonomyPriorityEnumApi | null
    /**
     * 2-3 sentence justification for `priority`. Required when `priority` is set.
     * @nullable
     */
    priority_explanation?: string | null
    /**
     * Optional reviewers to route the report to (each a `github_login` and/or `user_uuid`). This is the primary way a report reaches a human — the inbox floats a reviewer's own reports to the top of their inbox even when no PR is involved — so set it whenever you can name a plausible owner. On a scout report it also gates autostart: a PR opens only if at least one reviewer clears their autonomy threshold. A report a person files never autostarts.
     * @maxItems 10
     */
    suggested_reviewers?: SuggestedReviewerApi[]
    /**
     * Optional charts to attach to the report — the inbox renders them inline, so a metric move is something the reader sees rather than a number they take on trust. Attach one whenever the finding rests on a trend, a spike, or a comparison you already queried. Reference a chart from `summary` as `[label](chart:<chart_id>)` to place it in the body; an unreferenced chart renders below the summary.
     * @maxItems 20
     */
    charts?: ReportChartApi[]
    /**
     * Optional typed impact measurements, at most 6. Mark one metric `primary` for the key observation and the rest `supporting`, for users, sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode sources, with at most 1000 estimated longitudinal points. An affected-users metric counts distinct people through one series with `math: dau`; never sum its buckets. A `value`/`value_at` snapshot is only an optional cached fallback, and a metric without a query is invalid.
     * @maxItems 6
     */
    metrics?: ReportMetricWriteApi[]
    /**
     * Optional follow-up prompts to offer above the report's `Ask AI` box: questions to ask, or next-step actions to request (e.g. carrying out the report's recommendation). The reader clicks one to fill the box with it, then sends or edits it. Write the prompts your own research left open, phrased as the reader would send them. The report stores at most 3 unique prompts of up to 200 characters each. A prompt past those bounds is left out, not cut, and the rest of the report is stored. `quality_hints` says which bound left a prompt out.
     * @maxItems 10
     * @items.maxLength 2000
     */
    suggested_prompts?: string[]
    /**
     * Typed, directed links from the new report to reports that already exist. Send them here, not in a later `edit-report` call, because autostart reads them when the report is created: a `duplicate_of` link to a report that already has a pull request, or a `depends_on` link to a report with no pull request yet, stops a second draft PR. Only the new report gets a row, so link from the side the sentence starts at. Links of the same kind must stay acyclic and every report must be in this project.
     * @maxItems 10
     */
    links?: ReportLinkWriteApi[]
    /**
     * The GitHub issues this report is about, when the finding came from an issue tracker. Pass the issue whenever the report is about one, so the report links back to it: a GitHub issue signal for the same issue then joins this report instead of opening a second one. When the project turned on GitHub issue comments, the issue gets one comment that links the report once its GitHub source ingests the issue. At most 5 per call.
     * @maxItems 5
     */
    source_issues?: SourceIssueWriteApi[]
    /**
     * Optional slug tags that group the report with related ones, at most 10. Write lowercase kebab-case slugs that name the category of the report (`cost-spike`, `tracking-gap`), not the specific entity. Reuse a slug the project already uses before you coin a new one. Near-miss formats are normalized to slugs, and a tag that is empty or longer than 50 characters after normalization is rejected.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Optional name for this emission, unique within a scout's run or within a person's own reports. Reuse it verbatim to retry a call whose outcome you don't know (a timeout, a dropped connection): the retry returns the report the first call authored, with `idempotent_replay` true, instead of a second report. Omit it and the report's own content is the key, which covers a retry of the identical call — pass one when a retry might reword the report.
     * @maxLength 200
     * @nullable
     */
    idempotency_key?: string | null
}

/**
 * * `repair` - repair
 * * `hint` - hint
 */
export type ReportQualityHintSeverityEnumApi =
    (typeof ReportQualityHintSeverityEnumApi)[keyof typeof ReportQualityHintSeverityEnumApi]

export const ReportQualityHintSeverityEnumApi = {
    Repair: 'repair',
    Hint: 'hint',
} as const

/**
 * * `title` - title
 * * `summary` - summary
 * * `suggested_prompts` - suggested_prompts
 */
export type ReportQualityHintFieldEnumApi =
    (typeof ReportQualityHintFieldEnumApi)[keyof typeof ReportQualityHintFieldEnumApi]

export const ReportQualityHintFieldEnumApi = {
    Title: 'title',
    Summary: 'summary',
    SuggestedPrompts: 'suggested_prompts',
} as const

export interface ReportQualityHintApi {
    /** Stable id of the quality check, e.g. `literal_newline_escapes`. */
    check_id: string
    /** `repair`: the text was fixed before it was stored. `hint`: the text was stored as sent.
     *
     * * `repair` - repair
     * * `hint` - hint */
    severity: ReportQualityHintSeverityEnumApi
    /** The field the check matched.
     *
     * * `title` - title
     * * `summary` - summary
     * * `suggested_prompts` - suggested_prompts */
    field: ReportQualityHintFieldEnumApi
    /** What the check found and what to do next time. */
    message: string
}

export interface EmitReportResponseApi {
    /**
     * The authored report's id (null only when a preflight gate skipped the call). Returned even when suppressed, so you can edit/dedup against it. With `source_issue_already_reported`, the id of the open report that already names the issue: edit that report.
     * @nullable
     */
    report_id: string | null
    /**
     * Birth status: `ready` | `pending_input` | `suppressed`, or null when gate-skipped. With `source_issue_already_reported`, the current status of the open report.
     * @nullable
     */
    report_status: string | null
    /** True when the report actually surfaced in the inbox (READY or PENDING_INPUT). */
    emitted: boolean
    /**
     * `scout_config_missing` | `scout_emit_disabled` | `ai_processing_not_approved` | `source_disabled` | `source_issue_already_reported` | null when a report was authored. `source_issue_already_reported` means an open report already names one of your `source_issues`, so no report was created: add your findings to the report in `report_id` with edit-report.
     * @nullable
     */
    skipped_reason: string | null
    /**
     * When the safety judge suppressed the report, why; null when safe.
     * @nullable
     */
    safety_explanation: string | null
    /**
     * One-line, actionable next step when `skipped_reason` is set and the block is fixable (e.g. an org admin must approve AI data processing). Null when the report was authored or the skip isn't something the scout can act on.
     * @nullable
     */
    remediation: string | null
    /** True when this call authored nothing because the emission had already landed — the fields above describe that first report. Expected on a retry; treat the report as filed and don't send it again. */
    idempotent_replay: boolean
    /** Quality checks the title, summary, or suggested prompts matched. A `repair` hint means what was stored differs from what you sent: escape the JSON one time only next time, and keep suggested prompts within their bounds. A `hint` means the text was stored as sent: correct it with edit_report if the hint applies. Empty when no check matched. */
    quality_hints: ReportQualityHintApi[]
}

/**
 * One impact measurement shown on a report.
 */
export interface ReportMetricApi {
    /**
     * Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.
     * @maxLength 100
     */
    metric_id: string
    /**
     * Short human-readable label for the measurement.
     * @maxLength 200
     */
    title: string
    /** What the value measures, independent of how it is formatted or drawn.
     *
     * * `affected_users` - affected_users
     * * `affected_sessions` - affected_sessions
     * * `occurrences` - occurrences
     * * `conversion_rate` - conversion_rate
     * * `error_rate` - error_rate
     * * `duration` - duration
     * * `revenue` - revenue
     * * `custom` - custom */
    kind: ReportMetricKindEnumApi
    /** `primary` for the report's key observation, otherwise `supporting`.
     *
     * * `primary` - primary
     * * `supporting` - supporting */
    role?: RoleEnumApi
    /**
     * Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.
     * @nullable
     */
    value?: number | null
    /**
     * When the visible snapshot value was measured; null when value is null.
     * @nullable
     */
    value_at?: string | null
    /**
     * Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.
     * @maxItems 14
     * @nullable
     */
    series?: number[] | null
    /**
     * The Trends bucket label of each `series` point, oldest first, such as `2026-11-09` or `2026-11-09 10:00:00` in the project's timezone. Null when the snapshot did not record them or `series` is null for this viewer.
     * @maxItems 14
     * @nullable
     * @items.maxLength 32
     */
    series_buckets?: string[] | null
    /** How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms/s unit; revenue uses currency with an ISO currency unit.
     *
     * * `number` - number
     * * `count` - count
     * * `percentage` - percentage
     * * `percentage_scaled` - percentage_scaled
     * * `duration` - duration
     * * `currency` - currency */
    value_format?: ValueFormatEnumApi
    /**
     * Optional short suffix or currency code, such as `users`, `ms`, or `USD`.
     * @maxLength 40
     * @nullable
     */
    unit?: string | null
    /** Required when authoring: a live InsightVizNode wrapping one bounded TrendsQuery. Consumers derive a BoldNumber execution for the whole-window aggregate and an ActionsBar execution for longitudinal buckets. The query must produce exactly one output series and no more than 1000 estimated longitudinal points; one formula may combine up to ten event or action source series. An affected_users metric uses exactly one source with `math: dau`; never sum its per-bucket unique-user values. A response omits this on list or redacts it to null on detail when the viewer lacks access to the definition. */
    query?: unknown
    /**
     * Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.
     * @maxLength 500
     * @nullable
     */
    caption?: string | null
    /**
     * Proposed threshold after release. Informational only; does not schedule a check.
     * @nullable
     */
    goal_value?: number | null
    /** Whether success means at most or at least goal_value.
     *
     * * `at_most` - at_most
     * * `at_least` - at_least */
    goal_direction?: GoalDirectionEnumApi | null
    /** Whether the goal compares with the whole query window or each chart bucket.
     *
     * * `whole_window` - whole_window
     * * `per_interval` - per_interval */
    goal_grain?: GoalGrainEnumApi
    /**
     * Suggested days after release before assessing impact, not a monitoring schedule.
     * @minimum 1
     * @maximum 30
     * @nullable
     */
    decision_window_days?: number | null
    /**
     * Optional number of qualifying observations before assessing impact.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    minimum_data_points?: number | null
}

export interface SignalReportApi {
    readonly id: string
    /** @nullable */
    readonly title: string | null
    /** @nullable */
    readonly summary: string | null
    /** The opening of `summary` as plain text on one line: the text before its first section heading, with chart links removed and other links reduced to their text. At most 450 characters. */
    readonly summary_lead: string
    /** Reviewer control and state token for preparing an automatic proposal. */
    readonly reviewer_assignment: ReviewerControlResponseApi | null
    /** Current report status. Monitoring reads as resolved when its rollout is disabled. */
    readonly status: SignalReportStatusEnumApi
    /**
     * Original implementation-complete time for this Monitoring period, null before entry. Present only when Monitoring is enabled.
     * @nullable
     */
    readonly monitoring_started_at?: string | null
    /**
     * When this Monitoring period ended in resolved or closed. Null while Monitoring continues, when it was archived (archiving pauses it), and after the report is reopened. Present only when Monitoring is enabled.
     * @nullable
     */
    readonly monitoring_ended_at?: string | null
    readonly total_weight: number
    readonly signal_count: number
    readonly signals_at_run: number
    /** How many scout notes this report received beyond the few its work log keeps as entries. 0 when nothing was dropped. These say the finding still holds, so the count is shown in place of the entries. */
    readonly collapsed_note_count: number
    /** Startup failure from the latest failed research attempt, when available. */
    readonly startup_failure: ReportStartupFailureApi | null
    readonly created_at: string
    readonly updated_at: string
    readonly artefact_count: number
    /** Charts the report shows, in the order they were written. The summary places one with a `[label](chart:<chart_id>)` link; the rest render below it. */
    readonly charts: readonly ReportChartApi[]
    /** Typed impact measurements in display order. At most one is primary. Live metric values and history come from their query; value/value_at are the latest saved fallback snapshots. */
    readonly metrics: readonly ReportMetricApi[]
    /** Follow-up prompts the report's author suggests sending about it (questions to ask, or next-step actions to request), in the order they were written. The inbox offers them above the `Ask AI` box; clicking one fills the box with it. */
    readonly suggested_prompts: readonly string[]
    /** Free-form lowercase kebab-case slug tags for grouping and filtering reports, at most 10. Empty when the report has no tags. */
    readonly tags: readonly string[]
    /** A product the team does not use that would have given this report better evidence, from the latest source suggestion artefact. Null when there is none, or when the team now uses the product. Always null in list responses, because its in-use check can query ClickHouse. */
    readonly source_suggestion: ReportSourceSuggestionApi | null
    /**
     * P0–P4 from the latest priority judgment artefact (when present).
     * @nullable
     */
    readonly priority: string | null
    /**
     * Actionability choice from the latest actionability judgment artefact (when present).
     * @nullable
     */
    readonly actionability: string | null
    /**
     * Whether the issue is already being handled — fixed in recent changes, or with a fix in flight (an open PR, a recently active branch, an assigned / in-progress issue or agent task) — from the actionability judgment artefact.
     * @nullable
     */
    readonly already_addressed: boolean | null
    /** The current value of each decision made about the report (repository, priority, actionability, already addressed), with the reason stored with it and who set it. Always null in list responses. */
    readonly decisions: ReportDecisionsApi | null
    /**
     * Reason code from the latest dismissal artefact, set when the report was suppressed (when present).
     * @nullable
     */
    readonly dismissal_reason: string | null
    /**
     * Free-form note captured alongside the dismissal reason (when present).
     * @nullable
     */
    readonly dismissal_note: string | null
    /** Who or what suppressed the report. Null unless status is suppressed. `dismissed`: a person or agent dismissed it, it was merged into another report, its pull request closed without merging, or PostHog closed it for inactivity; dismissal_reason says which when one was given. `safety_judge`: the safety judge marked it unsafe. `not_actionable`: the actionability judge marked it not actionable. `system`: suppressed by the pipeline for another reason. Every value except `dismissed` is a verdict nobody has reviewed, listed by the `held_back` inbox view. */
    readonly suppression_source: SignalReportSuppressionSourceEnumApi | null
    /**
     * The judge's explanation when suppression_source is `safety_judge` or `not_actionable`. Null otherwise, or when the judge gave none.
     * @nullable
     */
    readonly suppression_explanation: string | null
    /**
     * `organization/repository` the report's work targets, from the latest repo-selection artefact (when present). Lets list cards show repository context without a per-card fetch.
     * @nullable
     */
    readonly repo_slug: string | null
    /** Whether this is a scout self-improvement report. Most update a team-owned skill in the skills store, but reports with a selected repository can still produce a pull request. */
    readonly is_self_improvement_report: boolean
    /** Evidence available to the latest research pass. Null for legacy reports. */
    readonly research_context: ReportResearchContextApi | null
    readonly is_suggested_reviewer: boolean
    /** Distinct source products contributing signals to this report (from ClickHouse). */
    readonly source_products: readonly string[]
    /**
     * skill_name slug of the scout that authored this report, when scout-authored (from ClickHouse); null otherwise.
     * @nullable
     */
    readonly scout_name: string | null
    /**
     * Pull request attached to this report's claim, if available.
     * @nullable
     */
    readonly implementation_pr_url: string | null
    /** All distinct PRs linked to this report across work attempts. */
    readonly pull_requests: readonly SignalReportPullRequestApi[]
    /** Latest known pull request state: unknown, draft, open, closed, or merged. */
    readonly implementation_pr_state: SignalReportAssignmentPrStateEnumApi | null
    /** Whether that implementation PR is merged, per the GitHub webhook. False when there is no PR or it hasn't merged. Report status doesn't imply this: a resolved report may have been resolved directly, without a merged PR. */
    readonly implementation_pr_merged: boolean
    /**
     * Link to the issue self-driving opened in the team's tracker for this report's pull request. Null when the team tracks no issues, or the issue could not be opened.
     * @nullable
     */
    readonly tracker_issue_url: string | null
    /**
     * How that tracker issue reads in its provider, for example '#12' or 'ENG-123'. Null when there is no tracker issue.
     * @nullable
     */
    readonly tracker_issue_reference: string | null
    /**
     * Why the tracker issue could not be opened, for a team that wants one. Null when the issue exists or the team tracks no issues.
     * @nullable
     */
    readonly tracker_issue_error: string | null
    /** URLs of the external issues this report is about, as recorded by the scout or person that filed it, oldest first. Normalized to `https://github.com/<owner>/<repo>/issues/<number>`. Empty when the report names none. Issues the report learned about from a GitHub issue signal are not listed here. */
    readonly source_issues: readonly string[]
    /** Derived remediation state: unclaimed, working, in_review, or done. */
    readonly work_state: SignalReportWorkStateEnumApi
    /** Current user, internal task, or external agent claim owner. Null when unclaimed. */
    readonly assignee: SignalReportAssigneeApi | null
    /** Whether an implementation run for this report is still working. A new implementation run cannot start until it settles. */
    readonly implementation_in_flight: boolean
    /** The report's PR refund, when one exists. One refund per report, ever. */
    readonly refund: SignalReportRefundApi | null
    /** Why refunding this report's PR would be rejected right now, or null when a refund would be accepted (see the field's schema for the reason values). */
    readonly refund_ineligibility_reason: RefundIneligibilityReasonEnumApi | null
    /** Non-null when this report is system-marked never-billable (PostHog-system origin, e.g. a health-check scout finding) — its implementation PRs are free and cannot be refunded because nothing was charged.
     *
     * * `posthog_health_check` - PostHog health check
     * * `posthog_onboarding` - PostHog onboarding
     * * `posthog_system` - PostHog system */
    readonly billing_exempt_reason: SignalReportBillingExemptReasonEnumApi | null
    /**
     * The space (task channel) this report is assigned to, or null when unassigned. The general view lists every report regardless of this value.
     * @nullable
     */
    readonly channel_id: string | null
    /** The Self-driving spaces that hold this report. A space here is backed by a collection, and is unrelated to `channel_id`. Empty when the report is in no space. */
    readonly space_ids: readonly string[]
    /** The served ranking model's predictions from the latest ranking score artefact. Its status says whether the report is scored, stale or unscored, or that the user cannot see the ranking model. */
    readonly ranking: ReportRankingApi
    /** The plan this report leads or is a step of, with every step in it. A report that other reports link to with `part_of` is a plan. Null when the report is in no plan, and always null in list responses, because finding a plan's steps costs several queries per report. */
    readonly plan: ReportPlanApi | null
}

/**
 * Editable human-facing fields on a signal report (PATCH).
 *
 * Both fields are optional so a caller can change either independently, but at least one
 * must be supplied. Every other report field — status, weights, judgments — is owned by the
 * signals pipeline and is deliberately not writable here.
 */
export interface PatchedSignalReportContentUpdateApi {
    /**
     * New human-facing title for the report. Omit to leave the title unchanged.
     * @minLength 1
     * @maxLength 300
     */
    title?: string
    /**
     * New summary (the report's description) explaining what the report is about. Omit to leave the summary unchanged.
     * @minLength 1
     * @maxLength 10000
     */
    summary?: string
}

/**
 * * `deletion_started` - deletion_started
 * * `already_running` - already_running
 */
export type SignalReportDeletionStatusStatusEnumApi =
    (typeof SignalReportDeletionStatusStatusEnumApi)[keyof typeof SignalReportDeletionStatusStatusEnumApi]

export const SignalReportDeletionStatusStatusEnumApi = {
    DeletionStarted: 'deletion_started',
    AlreadyRunning: 'already_running',
} as const

/**
 * Envelope the report delete returns once it has kicked off the deletion workflow.
 */
export interface SignalReportDeletionStatusApi {
    /** Whether this request started the deletion or found one already running.
     *
     * * `deletion_started` - deletion_started
     * * `already_running` - already_running */
    status: SignalReportDeletionStatusStatusEnumApi
    /** Report being deleted. */
    report_id: string
}

export interface SignalReportActionabilityUpdateApi {
    /** `immediately_actionable`, `requires_human_input`, or `not_actionable`. Omit to keep the current value. Required when the report has no actionability yet. */
    actionability?: string
    /** Whether the issue is already fixed, or has a fix in flight that someone else is working on. Omit to keep the current value. */
    already_addressed?: boolean
}

/**
 * * `get_it_merged` - Get it merged
 * * `make_it_green` - Make it green
 * * `resolve_conflicts` - Resolve conflicts
 * * `implement` - Implement
 * * `suggested_prompt` - Suggested prompt
 * * `ask` - Ask
 */
export type ReportTaskActionKindEnumApi = (typeof ReportTaskActionKindEnumApi)[keyof typeof ReportTaskActionKindEnumApi]

export const ReportTaskActionKindEnumApi = {
    GetItMerged: 'get_it_merged',
    MakeItGreen: 'make_it_green',
    ResolveConflicts: 'resolve_conflicts',
    Implement: 'implement',
    SuggestedPrompt: 'suggested_prompt',
    Ask: 'ask',
} as const

/**
 * One report action that starts an agent run, with whether the report offers it now.
 */
export interface SignalReportTaskActionApi {
    /** The action. `get_it_merged` fixes CI on the report's open, approved pull request and merges it. `make_it_green` fixes failing CI and resolves merge conflicts on the report's open pull request, and stops without merging it. `resolve_conflicts` updates the report's open pull request from its base branch, resolves the conflicts, pushes, and stops without merging it or fixing unrelated CI. `implement` starts the run the inbox's Implement button starts: it claims the report, implements the fix, and opens a pull request that is attached to the report. `suggested_prompt` sends one of the prompts the report suggests.
     *
     * * `get_it_merged` - Get it merged
     * * `make_it_green` - Make it green
     * * `resolve_conflicts` - Resolve conflicts
     * * `implement` - Implement
     * * `suggested_prompt` - Suggested prompt
     * * `ask` - Ask */
    action: ReportTaskActionKindEnumApi
    /** Whether a run of this action can start now. */
    available: boolean
    /**
     * Why the action cannot start now. Null when `available` is true.
     * @nullable
     */
    disabled_reason: string | null
    /**
     * Position of the prompt in the report's suggested prompts. Null for other actions.
     * @nullable
     */
    suggested_prompt_index: number | null
    /** The message the run gets as its first request. */
    text: string
}

export interface SignalReportTaskActionListResponseApi {
    /** Every action the report has, available or not, in a stable order. */
    results: SignalReportTaskActionApi[]
}

export interface SignalReportTaskActionRunRequestApi {
    /** The action to run. Use a value from the actions list, or `ask` to send your own `message`.
     *
     * * `get_it_merged` - Get it merged
     * * `make_it_green` - Make it green
     * * `resolve_conflicts` - Resolve conflicts
     * * `implement` - Implement
     * * `suggested_prompt` - Suggested prompt
     * * `ask` - Ask */
    action: ReportTaskActionKindEnumApi
    /**
     * Required for `suggested_prompt`: the `suggested_prompt_index` from the actions list.
     * @minimum 0
     */
    suggested_prompt_index?: number
    /**
     * Your own request for the run. Required for `ask`, where it is the question or the work you want done on the report. Optional for `get_it_merged`, `make_it_green`, and `resolve_conflicts`, where it replaces the action's fixed request and keeps its instructions and gates: pass it when you know something the report does not, such as a merge order, a failure that is already on the base branch, or an expected conflict. Optional for `implement`, where it is added to the prompt as extra instructions. Not accepted for `suggested_prompt`.
     * @maxLength 2000
     */
    message?: string
    /**
     * Only for `implement`: the repository to implement in, in 'owner/repo' format (case-insensitive). It must be connected to the project, and it becomes the report's repo selection. Omit it to use the report's own repository. A report whose repository cannot be resolved returns `report_implementation_repository_unresolved`.
     * @minLength 1
     * @maxLength 140
     */
    repository?: string
}

export interface SignalReportTaskActionRunResponseApi {
    /** The task the action created. It is linked to the report. */
    task_id: string
    /**
     * The background run that started, if one did.
     * @nullable
     */
    run_id: string | null
    /** Link to the task in PostHog. */
    task_url: string
    /**
     * Why the run did not start. Null when it started. The task exists either way.
     * @nullable
     */
    run_error: string | null
}

export interface SignalReportTaskActionErrorApi {
    /** Machine-readable error code. */
    code: string
    /** Human-readable error message. */
    detail: string
    /** For `report_action_run_active`: the task of the run that is still working. */
    task_id?: string
    /** For `report_action_run_active`: the run that is still working. */
    run_id?: string
}

export interface SignalReportClaimApi {
    /** Active claim ID returned by an earlier call. Stale claims are rejected. */
    claim_id?: string
    /**
     * GitHub PR URLs to add to this report's work. Additive and deduplicated; may span repositories.
     * @maxItems 50
     * @items.maxLength 2048
     */
    pull_requests?: string[]
    /** Explicitly end another actor's claim and take ownership. */
    takeover?: boolean
    /** With takeover, the claim the caller expects to replace. The takeover is rejected when a different claim is active, so a takeover based on a stale read cannot replace a newer claim. Required to take over a claim that another person holds, directly or through their agent. That person is notified. */
    takeover_claim_id?: string
    /** Compatibility alias for adding one PR. Prefer pull_requests for new callers. */
    pr_url?: string
    /** Release ownership while preserving any attached pull request. */
    release?: boolean
}

/**
 * * `positive` - positive
 * * `negative` - negative
 */
export type SignalReportFeedbackSentimentEnumApi =
    (typeof SignalReportFeedbackSentimentEnumApi)[keyof typeof SignalReportFeedbackSentimentEnumApi]

export const SignalReportFeedbackSentimentEnumApi = {
    Positive: 'positive',
    Negative: 'negative',
} as const

export interface SignalReportFeedbackRequestApi {
    /** The report rating: 'positive' (thumbs up), 'negative' (thumbs down), or null to clear it.
     *
     * * `positive` - positive
     * * `negative` - negative */
    sentiment: SignalReportFeedbackSentimentEnumApi | null
    /**
     * Free-form note explaining the rating. Capped at 4000 characters. Optional — a bare thumb carries none. When present and the report was authored by a scout, the note is forwarded to that scout as a steering note.
     * @maxLength 4000
     */
    note?: string
}

export interface SignalReportFeedbackResponseApi {
    /** Whether the note was forwarded to the report's authoring scout as a steering note. False when the report has no resolvable authoring scout, or the caller lacks scout-steering access. */
    forwarded: boolean
}

export interface SignalReportFeedbackStateApi {
    /** The report rating: 'positive' (thumbs up), 'negative' (thumbs down), or null to clear it.
     *
     * * `positive` - positive
     * * `negative` - negative */
    sentiment: SignalReportFeedbackSentimentEnumApi | null
    /** The current user's saved note, or an empty string. */
    note: string
}

export interface SignalReportMergeRequestApi {
    /**
     * Ids of the duplicate reports to fold into this one (1–10). Each must be a live report in this project: a resolved, archived or deleted report is rejected with 409, as is the survivor's own id. Duplicates in the list are de-duplicated. The whole merge applies or none of it does.
     * @minItems 1
     * @maxItems 10
     */
    source_report_ids: string[]
    /**
     * Optional one-line explanation of why these reports are the same issue. Recorded on each source's 'duplicate of' link and on the note left on the survivor. Capped at 500 characters.
     * @maxLength 500
     */
    reason?: string
}

export interface SignalReportMergeSourceResultApi {
    /** The source report that was folded into the survivor. */
    id: string
    /** How many work-log artefacts moved to the survivor (notes, findings, pull requests, task runs, code references, commits, checks). */
    artefacts_moved: number
    /** How many signals the survivor took on from this source. The signals themselves are re-pointed asynchronously; the survivor's counters already include them. */
    signals_moved: number
    /** Whether an active work claim held by another actor was released before the move. */
    released_claim: boolean
}

export interface SignalReportMergeResponseApi {
    /** The surviving report, as it stands after the merge. */
    report: SignalReportApi
    /** One result per merged source, in request order (after de-duplication). */
    sources: SignalReportMergeSourceResultApi[]
}

export interface SignalReportPlanStepAddRequestApi {
    /** Id of the report to add as a step of this plan. It must be a live report in this project that is not already a step of a plan. The report itself is unchanged. */
    report_id: string
    /**
     * Ids of steps already in this plan that the new step builds on. Omit when it builds on none. At most 10.
     * @maxItems 10
     */
    depends_on?: string[]
    /**
     * Optional one-line note on why. Recorded on the links this call writes, or on the work-log note it leaves. Capped at 500 characters.
     * @maxLength 500
     */
    reason?: string
}

export interface SignalReportPlanStepDependenciesRequestApi {
    /**
     * Ids of the other steps of this plan that this step builds on, replacing the current set. Pass an empty list for a step that builds on none. At most 10.
     * @maxItems 10
     */
    depends_on: string[]
    /**
     * Optional one-line note on why. Recorded on the links this call writes, or on the work-log note it leaves. Capped at 500 characters.
     * @maxLength 500
     */
    reason?: string
}

/**
 * One CI check on a pull request's head commit — a GitHub Actions check run or a legacy commit
 * status, normalized to a common shape.
 */
export interface PullRequestCheckApi {
    /** Check run name or status context. */
    readonly name: string
    /**
     * Lifecycle state: 'queued', 'in_progress', or 'completed'.
     * @nullable
     */
    readonly status: string | null
    /**
     * Outcome once completed: 'success', 'failure', 'neutral', 'cancelled', 'skipped', 'timed_out', or 'action_required'. Null while still running.
     * @nullable
     */
    readonly conclusion: string | null
    /**
     * Link to the check run / status detail on GitHub.
     * @nullable
     */
    readonly url: string | null
}

/**
 * Response for the PR checks endpoint — the CI status of a report's implementation PR.
 */
export interface PullRequestChecksResponseApi {
    readonly checks: readonly PullRequestCheckApi[]
    /** True when GitHub reports that the pull request conflicts with its base branch. False while GitHub is still computing it. */
    readonly has_conflict: boolean
}

/**
 * Response when the GitHub App cannot read pull request checks.
 */
export interface PullRequestChecksPermissionErrorApi {
    /** Stable code for a missing GitHub Checks permission. */
    readonly code: string
    /** What the GitHub App permission prevents. */
    readonly error: string
    /** Project integrations settings where a project admin can reconnect GitHub. */
    readonly remediation_url: string
}

/**
 * * `conversation` - conversation
 * * `review` - review
 */
export type CommentTypeEnumApi = (typeof CommentTypeEnumApi)[keyof typeof CommentTypeEnumApi]

export const CommentTypeEnumApi = {
    Conversation: 'conversation',
    Review: 'review',
} as const

/**
 * * `LEFT` - LEFT
 * * `RIGHT` - RIGHT
 */
export type SideEnumApi = (typeof SideEnumApi)[keyof typeof SideEnumApi]

export const SideEnumApi = {
    Left: 'LEFT',
    Right: 'RIGHT',
} as const

/**
 * One emoji reaction on a review comment, with the reactor so the viewer's own can be toggled.
 */
export interface PullRequestCommentReactionApi {
    /** GitHub reaction id (needed to remove it). */
    readonly id: string
    /** Reaction key: '+1', '-1', 'laugh', 'hooray', 'confused', 'heart', 'rocket', or 'eyes'. */
    readonly content: string
    /**
     * GitHub login of the user who added the reaction.
     * @nullable
     */
    readonly user_login: string | null
}

/**
 * One comment on a pull request — a conversation comment or an inline review comment.
 */
export interface PullRequestCommentApi {
    /** GitHub comment id. */
    readonly id: string
    /**
     * Comment author's GitHub login.
     * @nullable
     */
    readonly author: string | null
    /**
     * Author's GitHub avatar URL.
     * @nullable
     */
    readonly author_avatar_url: string | null
    /** Comment body (GitHub-flavored markdown). */
    readonly body: string
    /**
     * ISO 8601 creation timestamp.
     * @nullable
     */
    readonly created_at: string | null
    /**
     * Link to the comment on GitHub.
     * @nullable
     */
    readonly url: string | null
    /** 'conversation' for a PR discussion comment, 'review' for an inline code-review comment.
     *
     * * `conversation` - conversation
     * * `review` - review */
    readonly comment_type: CommentTypeEnumApi
    /**
     * File path the review comment is anchored to (review comments only).
     * @nullable
     */
    readonly path: string | null
    /**
     * Line in the diff the review comment is anchored to — the end line for multi-line comments (review comments only; null when the comment is outdated relative to the PR head).
     * @nullable
     */
    readonly line: number | null
    /**
     * First line of a multi-line review comment's range (review comments only).
     * @nullable
     */
    readonly start_line: number | null
    /** Diff side the review comment is anchored to: 'LEFT' = deletions, 'RIGHT' = additions (review comments only).
     *
     * * `LEFT` - LEFT
     * * `RIGHT` - RIGHT */
    readonly side: SideEnumApi | null
    /**
     * Diff hunk excerpt the review comment applies to (review comments only).
     * @nullable
     */
    readonly diff_hunk: string | null
    /**
     * Id of the thread root comment this one replies to; null for thread roots and conversation comments.
     * @nullable
     */
    readonly in_reply_to_id: string | null
    /**
     * SHA of the commit the review comment was made against (review comments only).
     * @nullable
     */
    readonly commit_id: string | null
    /** Emoji reactions on this review comment, one entry per reactor. */
    readonly reactions: readonly PullRequestCommentReactionApi[]
}

/**
 * Response for the PR comments endpoint — conversation and review comments merged chronologically.
 */
export interface PullRequestCommentsResponseApi {
    readonly comments: readonly PullRequestCommentApi[]
}

/**
 * Response when the team's GitHub App installation is suspended or uninstalled.
 */
export interface GitHubInstallationUnavailableErrorApi {
    /** Stable code for a suspended or uninstalled GitHub App installation. */
    readonly code: string
    /** What happened to the GitHub connection, and who can fix it. */
    readonly error: string
    /** Project integrations settings where a project admin can reconnect GitHub. */
    readonly remediation_url: string
}

/**
 * Request body for posting an inline PR review comment as the requesting user.
 *
 * Two shapes: a reply to an existing thread (only `body` + `in_reply_to`), or a new
 * thread on a diff line (`body` + `path` + `line`, optionally `side`).
 */
export interface PullRequestReviewCommentCreateApi {
    /**
     * Comment body (GitHub-flavored markdown).
     * @maxLength 65536
     */
    body: string
    /**
     * Numeric id of the thread root comment to reply to. When set, path/line/side are ignored.
     * @nullable
     * @pattern ^[0-9]+$
     */
    in_reply_to?: string | null
    /**
     * File path to anchor a new comment thread to (required when starting a new thread).
     * @nullable
     */
    path?: string | null
    /**
     * Diff line to anchor a new comment thread to (required when starting a new thread).
     * @minimum 1
     * @nullable
     */
    line?: number | null
    /** Diff side of the anchor line: 'LEFT' = deletions, 'RIGHT' = additions. Defaults to 'RIGHT'.
     *
     * * `LEFT` - LEFT
     * * `RIGHT` - RIGHT */
    side?: SideEnumApi | null
}

/**
 * Response after posting a review comment — the created comment in the normalized PR-comment shape.
 */
export interface PullRequestReviewCommentCreateResponseApi {
    readonly comment: PullRequestCommentApi
}

/**
 * Request body for editing a review comment's markdown body.
 */
export interface PatchedPullRequestReviewCommentUpdateApi {
    /**
     * New comment body (GitHub-flavored markdown).
     * @maxLength 65536
     */
    body?: string
}

/**
 * * `+1` - +1
 * * `-1` - -1
 * * `laugh` - laugh
 * * `hooray` - hooray
 * * `confused` - confused
 * * `heart` - heart
 * * `rocket` - rocket
 * * `eyes` - eyes
 */
export type ContentEnumApi = (typeof ContentEnumApi)[keyof typeof ContentEnumApi]

export const ContentEnumApi = {
    '1': '+1',
    NumberMinus1: '-1',
    Laugh: 'laugh',
    Hooray: 'hooray',
    Confused: 'confused',
    Heart: 'heart',
    Rocket: 'rocket',
    Eyes: 'eyes',
} as const

/**
 * Request body for adding an emoji reaction to a review comment.
 */
export interface PullRequestReviewCommentReactionCreateApi {
    /** Reaction to add: one of '+1', '-1', 'laugh', 'hooray', 'confused', 'heart', 'rocket', 'eyes'.
     *
     * * `+1` - +1
     * * `-1` - -1
     * * `laugh` - laugh
     * * `hooray` - hooray
     * * `confused` - confused
     * * `heart` - heart
     * * `rocket` - rocket
     * * `eyes` - eyes */
    content: ContentEnumApi
}

/**
 * Response after adding a reaction — the created reaction, so the frontend can track its id.
 */
export interface PullRequestReviewCommentReactionCreateResponseApi {
    readonly reaction: PullRequestCommentReactionApi
}

export interface SignalReportPriorityUpdateApi {
    /** New report priority, from P0 (critical) to P4 (minimal).
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority: AutonomyPriorityEnumApi
}

export interface SignalReportRefundRequestApi {
    /** Why this PR is being refunded. One of: pr_incorrect (the PR doesn't address what the report promised), pr_not_useful (technically fine but not worth paying for), duplicate (covers work already charged elsewhere), other. Required — refund reviews key on it.
     *
     * * `pr_incorrect` - PR incorrect
     * * `pr_not_useful` - PR not useful
     * * `duplicate` - Duplicate
     * * `other` - Other */
    reason: SignalReportRefundReasonEnumApi
    /**
     * Optional free-form context for the refund; stored on the refund and echoed in the report's dismissal artefact. Capped at 4000 characters.
     * @maxLength 4000
     */
    note?: string
}

export interface SignalReportRefundResponseApi {
    readonly id: string
    /** Why the user refunded this PR (feeds the refund review).
     *
     * * `pr_incorrect` - PR incorrect
     * * `pr_not_useful` - PR not useful
     * * `duplicate` - Duplicate
     * * `other` - Other */
    readonly reason: SignalReportRefundReasonEnumApi
    /** Optional free-form note captured with the refund. */
    readonly note: string
    /** How the refund was executed, frozen at refund time: 'excluded' (same UTC day as the billable PR run — the report never reaches billing) or 'credited' (billing issues a Stripe customer-balance credit).
     *
     * * `excluded` - Excluded
     * * `credited` - Credited */
    readonly billing_path: SignalReportRefundBillingPathEnumApi
    /** Signals credits refunded (flat per-PR charge snapshot; 1 credit = $0.01). */
    readonly credits: number
    /** The refunded implementation PR's GitHub URL, snapshotted at refund time. */
    readonly pr_url: string
    /** When the first billable PR run was created — the charge this reverses. */
    readonly pr_run_created_at: string
    /**
     * USD amount the billing service credited (credited path only). Null until the sync completes; '0.00' is a legitimate outcome (e.g. the PR was inside the free tier).
     * @nullable
     * @pattern ^-?\d{0,8}(?:\.\d{0,2})?$
     */
    readonly credit_amount_usd: string | null
    /** Whether the billing service has acknowledged this refund. Always relevant for the credited path (the Stripe credit is issued asynchronously); excluded-path refunds need no billing sync and report false. */
    readonly billing_synced: boolean
    /** When the refund was created. */
    readonly created_at: string
    /** True when the report already had a refund and that existing refund is returned unchanged — refunds are one-per-report and repeat calls are idempotent. */
    readonly already_refunded: boolean
}

/**
 * * `reingestion_started` - reingestion_started
 * * `already_running` - already_running
 */
export type SignalReportReingestionStatusStatusEnumApi =
    (typeof SignalReportReingestionStatusStatusEnumApi)[keyof typeof SignalReportReingestionStatusStatusEnumApi]

export const SignalReportReingestionStatusStatusEnumApi = {
    ReingestionStarted: 'reingestion_started',
    AlreadyRunning: 'already_running',
} as const

/**
 * Envelope the reingest action returns once it has kicked off the re-ingestion workflow.
 */
export interface SignalReportReingestionStatusApi {
    /** Whether this request started the re-ingestion or found one already running.
     *
     * * `reingestion_started` - reingestion_started
     * * `already_running` - already_running */
    status: SignalReportReingestionStatusStatusEnumApi
    /** Report being re-ingested. */
    report_id: string
}

export interface SignalReportRepositoryUpdateApi {
    /**
     * Repository the report's work targets, in 'owner/repo' format (case-insensitive). It must be a repository the project's GitHub integration can reach. Later implementation runs use it.
     * @minLength 1
     * @maxLength 140
     */
    repository: string
}

/**
 * * `add` - Add
 * * `remove` - Remove
 * * `replace` - Replace
 * * `confirm` - Confirm
 */
export type ReviewerEditActionEnumApi = (typeof ReviewerEditActionEnumApi)[keyof typeof ReviewerEditActionEnumApi]

export const ReviewerEditActionEnumApi = {
    Add: 'add',
    Remove: 'remove',
    Replace: 'replace',
    Confirm: 'confirm',
} as const

/**
 * Single entry in a PUT body for a `suggested_reviewers` artefact.
 *
 * Each entry must identify a reviewer by at least one of `github_login` or `user_uuid`. A
 * `user_uuid` only has to name an org member on this team — a member with no linked GitHub
 * account is stored by uuid and routes like any other reviewer.
 */
export interface SuggestedReviewerEntryWriteApi {
    /**
     * GitHub login (case-insensitive). Stored lowercased. Required unless `user_uuid` is given.
     * @maxLength 200
     */
    github_login?: string
    /** PostHog user UUID. Must be an org member on this team; a linked GitHub account is not required. Required unless `github_login` is given. If supplied together with `github_login`, the user's own identity wins. */
    user_uuid?: string
    /**
     * Optional human-readable display name. Not backfilled from GitHub by the server.
     * @maxLength 200
     */
    github_name?: string
    /**
     * Optional short evidence for why this reviewer was chosen. Omitted entries keep the prior reason for reviewers already on the report.
     * @maxLength 500
     * @nullable
     */
    reason?: string | null
}

/**
 * * `wrong_area` - Not their area
 * * `already_covered` - Someone else is on it
 * * `unavailable` - No bandwidth
 * * `other` - Other
 */
export type ReviewerRemovalReasonEnumApi =
    (typeof ReviewerRemovalReasonEnumApi)[keyof typeof ReviewerRemovalReasonEnumApi]

export const ReviewerRemovalReasonEnumApi = {
    WrongArea: 'wrong_area',
    AlreadyCovered: 'already_covered',
    Unavailable: 'unavailable',
    Other: 'other',
} as const

export interface SignalReportArtefactWriteApi {
    /** Add or remove only the supplied people, replace the list, or explicitly confirm it.
     *
     * * `add` - Add
     * * `remove` - Remove
     * * `replace` - Replace
     * * `confirm` - Confirm */
    action?: ReviewerEditActionEnumApi
    /** State from the last read. Required for replacement and confirmation when corrections are enabled. */
    expected_reviewers?: ReviewerStateApi
    /**
     * People to add, remove, or keep in a replacement. Send an empty list for confirmation.
     * @maxItems 10
     */
    content: SuggestedReviewerEntryWriteApi[]
    /**
     * Explicit add or remove targets. When supplied, content is only a fallback for older servers.
     * @maxItems 10
     */
    targets?: SuggestedReviewerEntryWriteApi[]
    /** Why the people in `targets` are removed. Remove action only. 'wrong_area': the work should not be on them, because it is outside their area, they moved off it, or someone else owns it. 'already_covered': another reviewer already covers the report. 'unavailable': they do not have bandwidth right now. The last two say nothing about ownership. 'other': explain in removal_note. Research and scouts read the reason when they pick reviewers for later reports.
     *
     * * `wrong_area` - Not their area
     * * `already_covered` - Someone else is on it
     * * `unavailable` - No bandwidth
     * * `other` - Other */
    removal_reason?: ReviewerRemovalReasonEnumApi
    /**
     * Optional context for the removal, such as the area the person does not work on. Remove action only.
     * @maxLength 500
     */
    removal_note?: string
}

/**
 * * `suggested_reviewers` - suggested_reviewers
 */
export type SignalReportSuggestedReviewersArtefactTypeEnumApi =
    (typeof SignalReportSuggestedReviewersArtefactTypeEnumApi)[keyof typeof SignalReportSuggestedReviewersArtefactTypeEnumApi]

export const SignalReportSuggestedReviewersArtefactTypeEnumApi = {
    SuggestedReviewers: 'suggested_reviewers',
} as const

/**
 * Commit evidence behind a suggested reviewer.
 */
export interface SuggestedReviewerCommitApi {
    /** Commit SHA. */
    sha: string
    /** Link to the commit. */
    url: string
    /** Why the commit makes this reviewer relevant. */
    reason: string
}

/**
 * One reviewer as the read path returns it: the stored entry plus read-time enrichment.
 *
 * `source_label`, `explanation` and `user` are computed on read, not stored, so a caller cannot
 * write them.
 */
export interface SuggestedReviewerEntryReadApi {
    /**
     * GitHub login, lowercased. Null when the reviewer has no linked account.
     * @nullable
     */
    github_login: string | null
    /**
     * PostHog user this entry routes to. Null on entries written before reviewers had one.
     * @nullable
     */
    user_uuid: string | null
    /**
     * Display name, when the writer supplied one.
     * @nullable
     */
    github_name: string | null
    /** Commits attributed to this reviewer. Empty when the pick came from elsewhere. */
    relevant_commits: SuggestedReviewerCommitApi[]
    /**
     * Why this reviewer was chosen.
     * @nullable
     */
    reason: string | null
    /** True when the scout owner guardrail added the entry rather than commit authorship. */
    is_skill_owner: boolean
    /** True when no evidence selected anyone and the report fell back to the project's default owner. The entry routes the report, but it is not ownership evidence. */
    is_default_owner: boolean
    /**
     * Scout skill whose run wrote the entry. Null when no scout did.
     * @nullable
     */
    source_skill: string | null
    /** Where the suggestion came from, for display. */
    source_label: string
    /**
     * One line of evidence for display. Null when there is none to show.
     * @nullable
     */
    explanation: string | null
    /** Resolved org member. Null when the entry resolves to nobody. */
    user: _UserApi | null
}

/**
 * The artefact, for a path that only ever returns a `suggested_reviewers` one.
 *
 * `content` is polymorphic on the base serializer, so a generated client types it as unknown.
 * Here the type is fixed, so the entry shape can be declared. Runtime output is unchanged —
 * `get_content` delegates to the base.
 */
export interface SignalReportSuggestedReviewersArtefactApi {
    /**
     * Work claim that produced this artefact.
     * @nullable
     */
    readonly claim_id: string | null
    /**
     * Shared PR record linked by this artefact.
     * @nullable
     */
    readonly pull_request_id: string | null
    readonly id: string
    /** Always `suggested_reviewers` on this path.
     *
     * * `suggested_reviewers` - suggested_reviewers */
    readonly type: SignalReportSuggestedReviewersArtefactTypeEnumApi
    readonly content: readonly SuggestedReviewerEntryReadApi[]
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** Actor kind. Legacy rows without attribution are returned as system. */
    readonly actor_kind: SignalActorKindEnumApi
    /**
     * MCP client name when an external agent produced the artefact.
     * @nullable
     */
    readonly actor_agent: string | null
    /** Authenticated user principal for user or external agent writes. Null for internal task and system writes. */
    readonly created_by: _UserApi | null
    /**
     * Internal task the artefact is attributed to. Null for user, external agent, and system writes.
     * @nullable
     */
    readonly task_id: string | null
}

export interface SignalReportLeaveReviewersApi {
    /** Why the user steps off. 'wrong_area': the work should not be on them, for example they moved off the area or left the team. 'already_covered': someone else is on it. 'unavailable': they do not have bandwidth right now. 'other': explain in removal_note. Research reads the reason when it picks reviewers for later reports.
     *
     * * `wrong_area` - Not their area
     * * `already_covered` - Someone else is on it
     * * `unavailable` - No bandwidth
     * * `other` - Other */
    removal_reason?: ReviewerRemovalReasonEnumApi
    /**
     * The user's own words for why, such as "I'm not on the payments team any more". Scouts read it when they route later reports.
     * @maxLength 500
     */
    removal_note?: string
}

/**
 * * `session_replay` - session_replay
 * * `llm_analytics` - llm_analytics
 * * `github` - github
 * * `linear` - linear
 * * `jira` - jira
 * * `zendesk` - zendesk
 * * `conversations` - conversations
 * * `error_tracking` - error_tracking
 * * `endpoints` - endpoints
 * * `pganalyze` - pganalyze
 * * `signals_scout` - signals_scout
 * * `signals_check` - signals_check
 * * `user_authored` - user_authored
 * * `logs` - logs
 * * `health_checks` - health_checks
 * * `replay_vision` - replay_vision
 * * `analytics` - analytics
 * * `slack` - slack
 * * `freshdesk` - freshdesk
 * * `freshservice` - freshservice
 * * `front` - front
 * * `gorgias` - gorgias
 * * `kustomer` - kustomer
 * * `dixa` - dixa
 * * `plain` - plain
 * * `gitlab` - gitlab
 * * `gitea` - gitea
 * * `shortcut` - shortcut
 * * `sentry` - sentry
 * * `rollbar` - rollbar
 * * `bugsnag` - bugsnag
 * * `honeybadger` - honeybadger
 * * `raygun` - raygun
 * * `datadog` - datadog
 * * `snyk` - snyk
 * * `sonarqube` - sonarqube
 * * `semgrep` - semgrep
 * * `rapid7_insightvm` - rapid7_insightvm
 * * `featurebase` - featurebase
 * * `frill` - frill
 * * `aha` - aha
 * * `uservoice` - uservoice
 * * `productboard` - productboard
 * * `canny` - canny
 * * `asknicely` - asknicely
 * * `retently` - retently
 * * `appfigures` - appfigures
 * * `appfollow` - appfollow
 * * `judgeme_reviews` - judgeme_reviews
 * * `intercom` - intercom
 * * `hubspot` - hubspot
 * * `engineering_analytics` - engineering_analytics
 * * `google_search_console` - google_search_console
 * * `bing_webmaster_tools` - bing_webmaster_tools
 * * `ahrefs` - ahrefs
 * * `semrush` - semrush
 * * `pagerduty` - pagerduty
 * * `opsgenie` - opsgenie
 * * `incident_io` - incident_io
 * * `firehydrant` - firehydrant
 * * `squadcast` - squadcast
 * * `servicenow` - servicenow
 * * `solarwinds_service_desk` - solarwinds_service_desk
 * * `grafana_irm` - grafana_irm
 * * `xmatters` - xmatters
 * * `betterstack` - betterstack
 * * `newrelic` - newrelic
 * * `trigger_dev` - trigger_dev
 * * `checkly` - checkly
 * * `roark` - roark
 * * `monte_carlo` - monte_carlo
 * * `bigeye` - bigeye
 * * `aws_security_hub` - aws_security_hub
 * * `aws_guardduty` - aws_guardduty
 * * `aws_inspector` - aws_inspector
 * * `microsoft_defender_cloud_apps` - microsoft_defender_cloud_apps
 * * `clickup` - clickup
 * * `wrike` - wrike
 * * `trello` - trello
 * * `bugherd` - bugherd
 * * `dynamics365` - dynamics365
 * * `zoho_crm` - zoho_crm
 * * `planhat` - planhat
 * * `trustpilot` - trustpilot
 * * `okendo` - okendo
 * * `sleekplan` - sleekplan
 * * `bettermode` - bettermode
 * * `discourse` - discourse
 * * `mintlify` - mintlify
 * * `langsmith` - langsmith
 * * `sprig` - sprig
 * * `gainsight_px` - gainsight_px
 * * `dynatrace` - dynatrace
 * * `statuspage` - statuspage
 * * `cronitor` - cronitor
 * * `instatus` - instatus
 * * `rootly` - rootly
 * * `zenduty` - zenduty
 * * `splunk_observability_cloud` - splunk_observability_cloud
 * * `uptimerobot` - uptimerobot
 * * `rootly_alerts` - rootly_alerts
 * * `incident_io_alerts` - incident_io_alerts
 * * `firehydrant_alerts` - firehydrant_alerts
 * * `grafana_irm_alert_groups` - grafana_irm_alert_groups
 * * `asana` - asana
 * * `monday` - monday
 * * `plane` - plane
 * * `azure_devops` - azure_devops
 * * `helpscout` - helpscout
 * * `decagon` - decagon
 * * `vitally` - vitally
 * * `intercom_tickets` - intercom_tickets
 * * `pylon` - pylon
 * * `usersnap` - usersnap
 * * `typeform` - typeform
 * * `qualtrics` - qualtrics
 * * `surveymonkey` - surveymonkey
 * * `formbricks` - formbricks
 * * `survicate` - survicate
 * * `surveysparrow` - surveysparrow
 * * `lacework` - lacework
 * * `orca_security` - orca_security
 * * `tenable_vulnerability_management` - tenable_vulnerability_management
 * * `google_play_console` - google_play_console
 * * `azure_application_insights` - azure_application_insights
 * * `appsignal` - appsignal
 * * `cursor` - cursor
 * * `github_dependabot` - github_dependabot
 * * `github_code_scanning` - github_code_scanning
 * * `github_secret_scanning` - github_secret_scanning
 * * `beamer` - beamer
 * * `beamer_nps` - beamer_nps
 * * `chameleon` - chameleon
 * * `etsy` - etsy
 * * `featurebase_surveys` - featurebase_surveys
 * * `g2` - g2
 * * `gumroad` - gumroad
 * * `trustpilot_product_reviews` - trustpilot_product_reviews
 * * `uservoice_nps` - uservoice_nps
 * * `vitally_nps` - vitally_nps
 * * `woocommerce` - woocommerce
 * * `yotpo` - yotpo
 * * `airbrake` - airbrake
 * * `amazon_cloudwatch` - amazon_cloudwatch
 * * `logicmonitor` - logicmonitor
 * * `mux` - mux
 * * `sonarcloud` - sonarcloud
 * * `checkmarx` - checkmarx
 * * `veracode` - veracode
 * * `veracode_sca` - veracode_sca
 * * `semgrep_sca` - semgrep_sca
 * * `gitguardian` - gitguardian
 * * `infisical` - infisical
 * * `aws_macie` - aws_macie
 * * `sentinelone` - sentinelone
 * * `jfrog_xray` - jfrog_xray
 * * `dynatrace_security` - dynatrace_security
 * * `app_store_connect` - app_store_connect
 * * `sentry_feedback` - sentry_feedback
 */
export type SignalSourceProductApi = (typeof SignalSourceProductApi)[keyof typeof SignalSourceProductApi]

export const SignalSourceProductApi = {
    SessionReplay: 'session_replay',
    LlmAnalytics: 'llm_analytics',
    Github: 'github',
    Linear: 'linear',
    Jira: 'jira',
    Zendesk: 'zendesk',
    Conversations: 'conversations',
    ErrorTracking: 'error_tracking',
    Endpoints: 'endpoints',
    Pganalyze: 'pganalyze',
    SignalsScout: 'signals_scout',
    SignalsCheck: 'signals_check',
    UserAuthored: 'user_authored',
    Logs: 'logs',
    HealthChecks: 'health_checks',
    ReplayVision: 'replay_vision',
    Analytics: 'analytics',
    Slack: 'slack',
    Freshdesk: 'freshdesk',
    Freshservice: 'freshservice',
    Front: 'front',
    Gorgias: 'gorgias',
    Kustomer: 'kustomer',
    Dixa: 'dixa',
    Plain: 'plain',
    Gitlab: 'gitlab',
    Gitea: 'gitea',
    Shortcut: 'shortcut',
    Sentry: 'sentry',
    Rollbar: 'rollbar',
    Bugsnag: 'bugsnag',
    Honeybadger: 'honeybadger',
    Raygun: 'raygun',
    Datadog: 'datadog',
    Snyk: 'snyk',
    Sonarqube: 'sonarqube',
    Semgrep: 'semgrep',
    Rapid7Insightvm: 'rapid7_insightvm',
    Featurebase: 'featurebase',
    Frill: 'frill',
    Aha: 'aha',
    Uservoice: 'uservoice',
    Productboard: 'productboard',
    Canny: 'canny',
    Asknicely: 'asknicely',
    Retently: 'retently',
    Appfigures: 'appfigures',
    Appfollow: 'appfollow',
    JudgemeReviews: 'judgeme_reviews',
    Intercom: 'intercom',
    Hubspot: 'hubspot',
    EngineeringAnalytics: 'engineering_analytics',
    GoogleSearchConsole: 'google_search_console',
    BingWebmasterTools: 'bing_webmaster_tools',
    Ahrefs: 'ahrefs',
    Semrush: 'semrush',
    Pagerduty: 'pagerduty',
    Opsgenie: 'opsgenie',
    IncidentIo: 'incident_io',
    Firehydrant: 'firehydrant',
    Squadcast: 'squadcast',
    Servicenow: 'servicenow',
    SolarwindsServiceDesk: 'solarwinds_service_desk',
    GrafanaIrm: 'grafana_irm',
    Xmatters: 'xmatters',
    Betterstack: 'betterstack',
    Newrelic: 'newrelic',
    TriggerDev: 'trigger_dev',
    Checkly: 'checkly',
    Roark: 'roark',
    MonteCarlo: 'monte_carlo',
    Bigeye: 'bigeye',
    AwsSecurityHub: 'aws_security_hub',
    AwsGuardduty: 'aws_guardduty',
    AwsInspector: 'aws_inspector',
    MicrosoftDefenderCloudApps: 'microsoft_defender_cloud_apps',
    Clickup: 'clickup',
    Wrike: 'wrike',
    Trello: 'trello',
    Bugherd: 'bugherd',
    Dynamics365: 'dynamics365',
    ZohoCrm: 'zoho_crm',
    Planhat: 'planhat',
    Trustpilot: 'trustpilot',
    Okendo: 'okendo',
    Sleekplan: 'sleekplan',
    Bettermode: 'bettermode',
    Discourse: 'discourse',
    Mintlify: 'mintlify',
    Langsmith: 'langsmith',
    Sprig: 'sprig',
    GainsightPx: 'gainsight_px',
    Dynatrace: 'dynatrace',
    Statuspage: 'statuspage',
    Cronitor: 'cronitor',
    Instatus: 'instatus',
    Rootly: 'rootly',
    Zenduty: 'zenduty',
    SplunkObservabilityCloud: 'splunk_observability_cloud',
    Uptimerobot: 'uptimerobot',
    RootlyAlerts: 'rootly_alerts',
    IncidentIoAlerts: 'incident_io_alerts',
    FirehydrantAlerts: 'firehydrant_alerts',
    GrafanaIrmAlertGroups: 'grafana_irm_alert_groups',
    Asana: 'asana',
    Monday: 'monday',
    Plane: 'plane',
    AzureDevops: 'azure_devops',
    Helpscout: 'helpscout',
    Decagon: 'decagon',
    Vitally: 'vitally',
    IntercomTickets: 'intercom_tickets',
    Pylon: 'pylon',
    Usersnap: 'usersnap',
    Typeform: 'typeform',
    Qualtrics: 'qualtrics',
    Surveymonkey: 'surveymonkey',
    Formbricks: 'formbricks',
    Survicate: 'survicate',
    Surveysparrow: 'surveysparrow',
    Lacework: 'lacework',
    OrcaSecurity: 'orca_security',
    TenableVulnerabilityManagement: 'tenable_vulnerability_management',
    GooglePlayConsole: 'google_play_console',
    AzureApplicationInsights: 'azure_application_insights',
    Appsignal: 'appsignal',
    Cursor: 'cursor',
    GithubDependabot: 'github_dependabot',
    GithubCodeScanning: 'github_code_scanning',
    GithubSecretScanning: 'github_secret_scanning',
    Beamer: 'beamer',
    BeamerNps: 'beamer_nps',
    Chameleon: 'chameleon',
    Etsy: 'etsy',
    FeaturebaseSurveys: 'featurebase_surveys',
    G2: 'g2',
    Gumroad: 'gumroad',
    TrustpilotProductReviews: 'trustpilot_product_reviews',
    UservoiceNps: 'uservoice_nps',
    VitallyNps: 'vitally_nps',
    Woocommerce: 'woocommerce',
    Yotpo: 'yotpo',
    Airbrake: 'airbrake',
    AmazonCloudwatch: 'amazon_cloudwatch',
    Logicmonitor: 'logicmonitor',
    Mux: 'mux',
    Sonarcloud: 'sonarcloud',
    Checkmarx: 'checkmarx',
    Veracode: 'veracode',
    VeracodeSca: 'veracode_sca',
    SemgrepSca: 'semgrep_sca',
    Gitguardian: 'gitguardian',
    Infisical: 'infisical',
    AwsMacie: 'aws_macie',
    Sentinelone: 'sentinelone',
    JfrogXray: 'jfrog_xray',
    DynatraceSecurity: 'dynatrace_security',
    AppStoreConnect: 'app_store_connect',
    SentryFeedback: 'sentry_feedback',
} as const

/**
 * * `session_analysis_cluster` - session_analysis_cluster
 * * `session_problem` - session_problem
 * * `evaluation` - evaluation
 * * `evaluation_report` - evaluation_report
 * * `issue` - issue
 * * `ticket` - ticket
 * * `issue_created` - issue_created
 * * `issue_reopened` - issue_reopened
 * * `issue_spiking` - issue_spiking
 * * `endpoint_execution_failed` - endpoint_execution_failed
 * * `endpoint_breakdown_limit_exceeded` - endpoint_breakdown_limit_exceeded
 * * `cross_source_issue` - cross_source_issue
 * * `alert_state_change` - alert_state_change
 * * `health_issue` - health_issue
 * * `scanner_finding` - scanner_finding
 * * `anomaly_investigation` - anomaly_investigation
 * * `alert_firing` - alert_firing
 * * `feedback` - feedback
 * * `review` - review
 * * `ci_flaky_check` - ci_flaky_check
 * * `ci_broken_default_branch` - ci_broken_default_branch
 * * `ci_duration_regression` - ci_duration_regression
 * * `search_opportunity` - search_opportunity
 * * `check_failed` - check_failed
 * * `monitoring_unresolved` - monitoring_unresolved
 * * `incident` - incident
 */
export type SignalSourceTypeApi = (typeof SignalSourceTypeApi)[keyof typeof SignalSourceTypeApi]

export const SignalSourceTypeApi = {
    SessionAnalysisCluster: 'session_analysis_cluster',
    SessionProblem: 'session_problem',
    Evaluation: 'evaluation',
    EvaluationReport: 'evaluation_report',
    Issue: 'issue',
    Ticket: 'ticket',
    IssueCreated: 'issue_created',
    IssueReopened: 'issue_reopened',
    IssueSpiking: 'issue_spiking',
    EndpointExecutionFailed: 'endpoint_execution_failed',
    EndpointBreakdownLimitExceeded: 'endpoint_breakdown_limit_exceeded',
    CrossSourceIssue: 'cross_source_issue',
    AlertStateChange: 'alert_state_change',
    HealthIssue: 'health_issue',
    ScannerFinding: 'scanner_finding',
    AnomalyInvestigation: 'anomaly_investigation',
    AlertFiring: 'alert_firing',
    Feedback: 'feedback',
    Review: 'review',
    CiFlakyCheck: 'ci_flaky_check',
    CiBrokenDefaultBranch: 'ci_broken_default_branch',
    CiDurationRegression: 'ci_duration_regression',
    SearchOpportunity: 'search_opportunity',
    CheckFailed: 'check_failed',
    MonitoringUnresolved: 'monitoring_unresolved',
    Incident: 'incident',
} as const

export type ProblemTypeEnumApi = (typeof ProblemTypeEnumApi)[keyof typeof ProblemTypeEnumApi]

export const ProblemTypeEnumApi = {
    Confusion: 'confusion',
    Abandonment: 'abandonment',
    BlockingException: 'blocking_exception',
    NonBlockingException: 'non_blocking_exception',
    Failure: 'failure',
} as const

export interface SessionProblemEventEntryApi {
    event: string
    timestamp: string
    current_url?: string | null
    event_type?: string | null
    interaction_text?: string | null
}

export interface SessionProblemSignalExtraApi {
    session_id: string
    segment_title: string
    start_time: string
    end_time: string
    problem_type: ProblemTypeEnumApi
    distinct_id: string
    session_start_time?: string | null
    session_end_time?: string | null
    session_duration?: number | null
    session_active_seconds?: number | null
    exported_asset_id?: number | null
    event_history?: SessionProblemEventEntryApi[] | null
}

export interface LlmEvalSignalExtraApi {
    evaluation_id: string
    target_event_id?: string | null
    target_event_type?: string | null
    trace_id: string
    model?: string | null
    provider?: string | null
}

export interface LlmEvalReportSignalExtraApi {
    evaluation_id: string
    evaluation_name: string
    evaluation_description: string
    report_id: string
    report_run_id: string
    period_start: string
    period_end: string
}

export interface ZendeskTicketSignalExtraApi {
    url: string
    type: string | null
    tags: string[]
    created_at: string
    priority: string | null
    status: string
}

export interface GithubIssueDependencyRefApi {
    repository: string
    number: number
}

export interface GithubIssueSignalExtraApi {
    html_url: string
    number: number
    labels: string[]
    created_at: string
    updated_at: string
    locked: boolean
    state: string
    author_login?: string | null
    author_association?: string | null
    depends_on_issues?: GithubIssueDependencyRefApi[]
}

export interface LinearIssueSignalExtraApi {
    url: string
    identifier: string
    number: number
    priority: number
    priority_label: string
    labels: string[]
    state_name: string | null
    state_type: string | null
    team_name: string | null
    created_at: string
    updated_at: string
}

export interface JiraIssueSignalExtraApi {
    key: string
    url: string | null
    status: string | null
    priority: string | null
    assignee: string | null
    labels: string[]
    created: string | null
    updated: string | null
}

export interface ConversationsTicketImageApi {
    url: string
    author: string
}

export interface ConversationsTicketSignalExtraApi {
    ticket_number: number
    channel_source: string
    channel_detail: string | null
    status: string
    priority: string | null
    created_at: string
    email_subject: string | null
    images?: ConversationsTicketImageApi[] | null
}

export interface ErrorTrackingSignalExtraApi {
    fingerprint: string
}

export interface PgAnalyzeIssueReferenceApi {
    kind?: string | null
    name?: string | null
    url?: string | null
    queryText?: string | null
}

export interface PgAnalyzeIssueSignalExtraApi {
    severity: string | null
    references: PgAnalyzeIssueReferenceApi[]
    database_id: string | null
    server_human_id: string | null
    server_name: string | null
    synced_at: string
}

export interface EndpointExecutionFailedSignalExtraApi {
    endpoint_name: string
    endpoint_version: number | null
    materialized: boolean
    saved_query_id: string | null
    error_class: string
    error_message: string
}

export interface EndpointBreakdownLimitExceededSignalExtraApi {
    endpoint_name: string
    breakdown_limit: number
}

export type ReportPriorityApi = (typeof ReportPriorityApi)[keyof typeof ReportPriorityApi]

export const ReportPriorityApi = {
    P0: 'P0',
    P1: 'P1',
    P2: 'P2',
    P3: 'P3',
    P4: 'P4',
} as const

export interface SignalsScoutEvidenceEntryApi {
    source_product: string
    entity_id?: string | null
    summary: string
}

export interface SignalsScoutTimeRangeApi {
    date_from: string
    date_to: string
}

export interface SignalsScoutSignalExtraApi {
    scout_run_id: string
    task_run_id: string
    task_id?: string | null
    finding_id: string
    skill_name: string
    skill_version: number
    severity?: ReportPriorityApi | null
    hypothesis?: string | null
    evidence: SignalsScoutEvidenceEntryApi[]
    dedupe_keys?: string[] | null
    tags?: string[] | null
    time_range?: SignalsScoutTimeRangeApi | null
    mcp_trace_id?: string | null
}

export interface CheckFailedSignalExtraApi {
    check_id: string
    report_id: string
    check_title: string
    explanation: string
    observed_value?: number | null
    baseline_value?: number | null
    threshold?: string | null
}

export interface MonitoringUnresolvedSignalExtraApi {
    /** Original Closed report whose implementation remains unverified. */
    report_id: string
    /** Monitoring attempt that durably requested this investigation. */
    attempt_id: string
}

export type LogsAlertStateChangeSignalExtraActionEnumApi =
    (typeof LogsAlertStateChangeSignalExtraActionEnumApi)[keyof typeof LogsAlertStateChangeSignalExtraActionEnumApi]

export const LogsAlertStateChangeSignalExtraActionEnumApi = {
    Firing: 'firing',
    Broken: 'broken',
} as const

export type LogsAlertStateChangeSignalExtraThresholdOperatorEnumApi =
    (typeof LogsAlertStateChangeSignalExtraThresholdOperatorEnumApi)[keyof typeof LogsAlertStateChangeSignalExtraThresholdOperatorEnumApi]

export const LogsAlertStateChangeSignalExtraThresholdOperatorEnumApi = {
    Above: 'above',
    Below: 'below',
} as const

export type LogsAlertStateChangeSignalExtraApiFilters = { [key: string]: unknown }

export type LogsAlertStateChangeSignalExtraApiGroupLabels = { [key: string]: string } | null

export interface LogsAlertStateChangeSignalExtraApi {
    alert_id: string
    alert_name: string
    action: LogsAlertStateChangeSignalExtraActionEnumApi
    threshold_count: number
    threshold_operator: LogsAlertStateChangeSignalExtraThresholdOperatorEnumApi
    window_minutes: number
    result_count: number | null
    consecutive_failures: number
    filters: LogsAlertStateChangeSignalExtraApiFilters
    url: string
    group_labels?: LogsAlertStateChangeSignalExtraApiGroupLabels
}

export interface ReplayVisionScannerFindingSignalExtraApi {
    scanner_id: string
    scanner_name: string
    scanner_type: string
    observation_id: string
    session_id: string
    confidence: number
    problem_type: string
    start_time: number
    end_time: number
    url: string
    exported_asset_id: number
    distinct_id?: string | null
    recording_start_time?: string | null
    recording_end_time?: string | null
    recording_duration?: number | null
    recording_active_seconds?: number | null
}

/**
 * * `true_positive` - true_positive
 * * `false_positive` - false_positive
 * * `inconclusive` - inconclusive
 */
export type InvestigationVerdictEnumApi = (typeof InvestigationVerdictEnumApi)[keyof typeof InvestigationVerdictEnumApi]

export const InvestigationVerdictEnumApi = {
    TruePositive: 'true_positive',
    FalsePositive: 'false_positive',
    Inconclusive: 'inconclusive',
} as const

export interface AnalyticsAnomalyInvestigationSignalExtraApi {
    alert_id: string
    alert_name: string
    insight_id: string
    detector_type: string
    verdict: InvestigationVerdictEnumApi
    url: string
    insight_name?: string | null
    insight_short_id?: string | null
    triggered_dates?: string[] | null
    notebook_short_id?: string | null
    alert_check_id?: string | null
    investigation_id?: string | null
    evaluation_key?: string | null
}

export interface AnalyticsAlertFiringSignalExtraApi {
    alert_id: string
    alert_name: string
    insight_id: string
    alert_check_id: string
    detector_type: string
    breaches: string[]
    episode_started_at: string
    url: string
    insight_name?: string | null
    insight_short_id?: string | null
    triggered_dates?: string[] | null
}

export type HealthCheckSignalExtraSeverityEnumApi =
    (typeof HealthCheckSignalExtraSeverityEnumApi)[keyof typeof HealthCheckSignalExtraSeverityEnumApi]

export const HealthCheckSignalExtraSeverityEnumApi = {
    Critical: 'critical',
    Warning: 'warning',
    Info: 'info',
} as const

export type HealthCheckSignalExtraApiPayload = { [key: string]: unknown }

export interface HealthCheckSignalExtraApi {
    kind: string
    severity: HealthCheckSignalExtraSeverityEnumApi
    issue_id: string
    title: string
    summary: string
    link: string
    url: string
    payload: HealthCheckSignalExtraApiPayload
}

/**
 * One immutable flaky observation: failed then passed on a later attempt of the same run,
 * so only non-determinism can explain the flip.
 */
export interface EngineeringAnalyticsCIFlakyCheckSignalExtraApi {
    repo_owner: string
    repo_name: string
    workflow_name: string
    job_name: string
    run_id: number
    head_sha: string
    failed_attempt: number
    passed_attempt: number
    flaky_count: number
    window_days: number
}

export interface EngineeringAnalyticsCIBrokenDefaultBranchSignalExtraApi {
    repo_owner: string
    repo_name: string
    workflow_name: string
    branch: string
    conclusive_success_rate: number
    conclusive_run_count: number
    latest_conclusion: string
    window_hours: number
}

export interface EngineeringAnalyticsCIDurationRegressionSignalExtraApi {
    repo_owner: string
    repo_name: string
    workflow_name: string
    current_p95_seconds: number
    baseline_p95_seconds: number
    pct_increase: number
    current_p50_seconds: number
    baseline_p50_seconds: number
    window_days: number
}

export interface FreshdeskTicketSignalExtraApi {
    status: string | null
    priority: string | null
    type: string | null
    tags: unknown[]
    created_at: string | null
}

export interface FreshserviceTicketSignalExtraApi {
    status: string | null
    priority: string | null
    type: string | null
    category: string | null
    tags: unknown[]
    created_at: string | null
}

export interface FrontConversationSignalExtraApi {
    status: string | null
    tags: unknown[]
    created_at: string | null
}

export interface GorgiasTicketSignalExtraApi {
    status: string | null
    priority: string | null
    channel: string | null
    tags: unknown[]
    created_datetime: string | null
}

export interface KustomerConversationSignalExtraApi {
    status: string | null
    priority: string | null
    tags: unknown[]
    created_at: string | null
}

export interface DixaConversationSignalExtraApi {
    status: string | null
    channel: string | null
    tags: unknown[]
    created_at: string | null
}

export interface PlainThreadSignalExtraApi {
    status: string | null
    priority: string | null
    labels: unknown[]
    created_at: string | null
}

export interface GitlabIssueSignalExtraApi {
    state: string | null
    labels: unknown[]
    iid: string | null
    project_id: string | null
    created_at: string | null
}

export interface GiteaIssueSignalExtraApi {
    state: string | null
    labels: unknown[]
    html_url: string | null
    number: string | null
    created_at: string | null
}

export interface ShortcutStorySignalExtraApi {
    story_type: string | null
    labels: unknown[]
    workflow_state_id: string | null
    created_at: string | null
}

export interface ClickupTaskSignalExtraApi {
    status_name: string | null
    status_type: string | null
    url: string | null
    date_created: string | null
}

export interface WrikeTaskSignalExtraApi {
    status: string | null
    importance: string | null
    permalink: string | null
    created_date: string | null
}

export interface TrelloCardSignalExtraApi {
    url: string | null
    id_board: string | null
    id_list: string | null
    created_at: string | null
}

export interface BugherdTaskSignalExtraApi {
    status: string | null
    priority: string | null
    site: string | null
    url: string | null
    tag_names: unknown[]
    created_at: string | null
}

export interface SentryIssueSignalExtraApi {
    level: string | null
    status: string | null
    permalink: string | null
    short_id: string | null
    first_seen: string | null
}

export interface RollbarItemSignalExtraApi {
    level: string | null
    status: string | null
    environment: string | null
    framework: string | null
    last_occurrence_timestamp: string | null
}

export interface BugsnagErrorSignalExtraApi {
    severity: string | null
    status: string | null
    context: string | null
    first_seen: string | null
    last_seen: string | null
}

export interface HoneybadgerFaultSignalExtraApi {
    environment: string | null
    component: string | null
    action: string | null
    tags: unknown[]
    url: string | null
    created_at: string | null
}

export interface RaygunErrorGroupSignalExtraApi {
    status: string | null
    application_url: string | null
    last_occurred_at: string | null
    created_at: string | null
}

export type DatadogSignalExtraKindEnumApi =
    (typeof DatadogSignalExtraKindEnumApi)[keyof typeof DatadogSignalExtraKindEnumApi]

export const DatadogSignalExtraKindEnumApi = {
    Incident: 'incident',
    ErrorTrackingIssue: 'error_tracking_issue',
    ErrorSpan: 'error_span',
    ErrorLog: 'error_log',
    MonitorAlert: 'monitor_alert',
} as const

export interface DatadogSignalExtraApi {
    kind: DatadogSignalExtraKindEnumApi
    severity?: string | null
    state?: string | null
    created?: string | null
    service?: string | null
    platform?: string | null
    file_path?: string | null
    function_name?: string | null
    error_type?: string | null
    resource_name?: string | null
    first_seen?: string | null
    last_seen?: string | null
    is_crash?: string | null
    window_total_count?: string | null
    window_impacted_users?: string | null
    occurrences?: string | null
    monitor_id?: string | null
    monitor_type?: string | null
    priority?: string | null
    alert_url?: string | null
}

export interface SnykScannerFindingSignalExtraApi {
    effective_severity_level: string | null
    status: string | null
    type: string | null
    created_at: string | null
}

export interface SonarqubeScannerFindingSignalExtraApi {
    severity: string | null
    type: string | null
    status: string | null
    component: string | null
    rule: string | null
    creation_date: string | null
}

export interface SemgrepScannerFindingSignalExtraApi {
    severity: string | null
    confidence: string | null
    status: string | null
    state: string | null
    created_at: string | null
}

export interface Rapid7InsightvmScannerFindingSignalExtraApi {
    severity: string | null
    cvss_v3_score: string | null
    published: string | null
    added: string | null
}

export interface FeaturebaseFeedbackSignalExtraApi {
    status: string | null
    tags: unknown[]
    upvotes: string | null
    created_at: string | null
}

export interface FrillFeedbackSignalExtraApi {
    status: string | null
    vote_count: string | null
    topics: unknown[]
    created_at: string | null
}

export interface AhaFeedbackSignalExtraApi {
    workflow_status: string | null
    score: string | null
    votes: string | null
    url: string | null
    created_at: string | null
}

export interface UservoiceFeedbackSignalExtraApi {
    state: string | null
    vote_count: string | null
    category_name: string | null
    created_at: string | null
}

export interface ProductboardFeedbackSignalExtraApi {
    state: string | null
    tags: unknown[]
    display_url: string | null
    created_at: string | null
}

export interface CannyFeedbackSignalExtraApi {
    status: string | null
    tags: unknown[]
    score: string | null
    vote_count: string | null
    url: string | null
    created: string | null
}

export interface AsknicelyFeedbackSignalExtraApi {
    score: string | null
    status: string | null
    question_type: string | null
    segment: string | null
    created: string | null
}

export interface RetentlyFeedbackSignalExtraApi {
    score: string | null
    rating_category: string | null
    feedback_topics: unknown[]
    resolved: string | null
    created_date: string | null
}

export interface UsersnapFeedbackSignalExtraApi {
    feedback_number: string | null
    public_link: string | null
    status_type: string | null
    priority: string | null
    created_at: string | null
    labels: unknown[]
}

export interface TypeformFeedbackSignalExtraApi {
    form_id: string | null
    submitted_at: string | null
}

export interface QualtricsFeedbackSignalExtraApi {
    survey_id: string | null
    recorded_date: string | null
    finished: string | null
}

export interface SurveymonkeyFeedbackSignalExtraApi {
    survey_id: string | null
    date_created: string | null
    response_status: string | null
}

export interface FormbricksFeedbackSignalExtraApi {
    survey_id: string | null
    finished: string | null
    created_at: string | null
}

export interface SurvicateFeedbackSignalExtraApi {
    survey_id: string | null
    collected_at: string | null
    url: string | null
}

export interface SurveysparrowFeedbackSignalExtraApi {
    survey_id: string | null
    completed: string | null
    completed_time: string | null
}

export interface AppfiguresReviewSignalExtraApi {
    stars: string | null
    version: string | null
    product: string | null
    date: string | null
}

export interface AppfollowReviewSignalExtraApi {
    rating: string | null
    store: string | null
    app_version: string | null
    date: string | null
}

export interface JudgemeReviewsReviewSignalExtraApi {
    rating: string | null
    product_title: string | null
    verified: string | null
    created_at: string | null
}

export interface IntercomTicketSignalExtraApi {
    state: string | null
    priority: string | null
    admin_assignee_id: string | null
    created_at: string | null
}

export interface HubspotTicketSignalExtraApi {
    hs_ticket_priority: string | null
    hs_pipeline_stage: string | null
    hs_ticket_category: string | null
    createdate: string | null
}

export interface Dynamics365TicketSignalExtraApi {
    ticketnumber: string | null
    prioritycode: string | null
    severitycode: string | null
    casetypecode: string | null
    statuscode: string | null
    createdon: string | null
}

export interface ZohoCrmTicketSignalExtraApi {
    case_number: string | null
    status: string | null
    priority: string | null
    type: string | null
    case_origin: string | null
    case_reason: string | null
    created_time: string | null
}

export interface GoogleSearchConsoleSearchOpportunitySignalExtraApi {
    page: string
    query: string
    date: string
    clicks: number
    impressions: number
    ctr: number
    position: number
}

export interface BingWebmasterToolsSearchOpportunitySignalExtraApi {
    site_url: string | null
    issue_flag: string | null
    issue: string | null
    affected_urls: string | null
    example_url: string | null
    inbound_links: string | null
}

export interface AhrefsSearchOpportunitySignalExtraApi {
    project_id: string | null
    issue_id: string | null
    issue_category: string | null
    issue_importance: string | null
    affected_urls: string | null
}

export interface SemrushSearchOpportunitySignalExtraApi {
    project_id: string | null
    issue_id: string | null
    affected_pages: string | null
    example_url: string | null
    audit_snapshot_id: string | null
}

export interface HelpscoutConversationSignalExtraApi {
    number: string | null
    status: string | null
    state: string | null
    type: string | null
    created_at: string | null
}

export interface DecagonConversationSignalExtraApi {
    csat_rating: string | null
    tags: unknown[]
    created_at: string | null
}

export interface VitallyConversationSignalExtraApi {
    external_url: string | null
    created_at: string | null
}

export interface IntercomTicketsTicketSignalExtraApi {
    ticket_id: string | null
    category: string | null
    ticket_state_category: string | null
    ticket_type_name: string | null
    created_at: string | null
}

export interface PylonTicketSignalExtraApi {
    number: string | null
    state: string | null
    type: string | null
    link: string | null
    created_at: string | null
}

export interface PagerdutyIncidentSignalExtraApi {
    status: string | null
    urgency: string | null
    html_url: string | null
    created_at: string | null
}

export interface OpsgenieAlertSignalExtraApi {
    status: string | null
    priority: string | null
    tags: unknown[]
    source: string | null
    created_at: string | null
}

export interface IncidentIoIncidentSignalExtraApi {
    severity_name: string | null
    status_name: string | null
    mode: string | null
    permalink: string | null
    created_at: string | null
}

export interface FirehydrantIncidentSignalExtraApi {
    severity: string | null
    priority: string | null
    current_milestone: string | null
    incident_url: string | null
    created_at: string | null
}

export interface SquadcastIncidentSignalExtraApi {
    status: string | null
    priority: string | null
    url: string | null
    created_at: string | null
}

export interface ServicenowIncidentSignalExtraApi {
    number: string | null
    state: string | null
    priority: string | null
    urgency: string | null
    impact: string | null
    category: string | null
    sys_created_on: string | null
}

export interface SolarwindsServiceDeskIncidentSignalExtraApi {
    number: string | null
    state: string | null
    priority: string | null
    category_name: string | null
    created_at: string | null
}

export interface GrafanaIrmIncidentSignalExtraApi {
    status: string | null
    severity_label: string | null
    created_time: string | null
}

export interface XmattersIncidentSignalExtraApi {
    incident_identifier: string | null
    severity: string | null
    status: string | null
    created_at: string | null
}

export interface LaceworkScannerFindingSignalExtraApi {
    alert_type: string | null
    severity: string | null
    status: string | null
    internet_exposure: string | null
    start_time: string | null
}

export interface OrcaSecurityScannerFindingSignalExtraApi {
    category: string | null
    risk_level: string | null
    orca_score: string | null
    status: string | null
    source: string | null
    created_at: string | null
}

export interface TenableVulnerabilityManagementScannerFindingSignalExtraApi {
    asset_uuid: string | null
    plugin_id: string | null
    port_number: string | null
    protocol: string | null
    plugin_cvss3_base_score: string | null
    severity: string | null
    state: string | null
    first_found: string | null
}

export interface BetterstackIncidentSignalExtraApi {
    url: string | null
    started_at: string | null
}

export interface AsanaIssueSignalExtraApi {
    url: string | null
    resource_subtype: string | null
    created_at: string | null
    projects: string[]
    tags: string[]
}

export interface MondayIssueSignalExtraApi {
    state: string | null
    group: string | null
    board_id: string | null
    created_at: string | null
}

export interface PlaneIssueSignalExtraApi {
    identifier: string | null
    sequence_id: string | null
    priority: string | null
    created_at: string | null
}

export interface AzureDevopsIssueSignalExtraApi {
    work_item_type: string | null
    state: string | null
    priority: string | null
    created_at: string | null
}

export interface MonteCarloAlertSignalExtraApi {
    type: string | null
    status: string | null
    severity: string | null
    priority: string | null
    url: string | null
    created_time: string | null
}

export interface BigeyeIssueSignalExtraApi {
    current_status: string | null
    priority: string | null
    opened_time_seconds: string | null
}

export interface DynatraceIncidentSignalExtraApi {
    display_id: string | null
    status: string | null
    severity_level: string | null
    impact_level: string | null
    start_time: string | null
    root_cause_entity: string | null
    affected_entities: string[]
}

export interface StatuspageIncidentSignalExtraApi {
    status: string | null
    impact: string | null
    shortlink: string | null
    created_at: string | null
}

export interface CronitorIncidentSignalExtraApi {
    severity: string | null
    state: string | null
    created: string | null
    started: string | null
}

export interface InstatusIncidentSignalExtraApi {
    status: string | null
    started: string | null
    components: string[]
}

export interface RootlyIncidentSignalExtraApi {
    status: string | null
    severity_name: string | null
    kind: string | null
    url: string | null
    created_at: string | null
}

export interface ZendutyIncidentSignalExtraApi {
    incident_number: string | null
    status: string | null
    urgency: string | null
    creation_date: string | null
}

export interface SplunkObservabilityCloudIncidentSignalExtraApi {
    severity: string | null
    anomaly_state: string | null
    triggered_at: string | null
}

export interface UptimerobotIncidentSignalExtraApi {
    status: string | null
    type: string | null
    started_at: string | null
}

export interface RootlyAlertsIncidentSignalExtraApi {
    status: string | null
    source: string | null
    url: string | null
    created_at: string | null
}

export interface IncidentIoAlertsIncidentSignalExtraApi {
    status: string | null
    alert_source_id: string | null
    created_at: string | null
}

export interface FirehydrantAlertsIncidentSignalExtraApi {
    status: string | null
    starts_at: string | null
}

export interface GrafanaIrmAlertGroupsIncidentSignalExtraApi {
    state: string | null
    alerts_count: string | null
    integration_id: string | null
    created_at: string | null
}

export interface GooglePlayConsoleIssueSignalExtraApi {
    issue_type: string | null
    code_location: string | null
    report_count: string | null
    affected_users: string | null
    first_version: string | null
    last_version: string | null
    last_report_time: string | null
    issue_url: string | null
}

export interface AzureApplicationInsightsIssueSignalExtraApi {
    problem_id: string | null
    exception_type: string | null
    role_name: string | null
    occurrences: string | null
    first_seen: string | null
    last_seen: string | null
}

export type AppsignalIssueSignalExtraApiKind =
    | (typeof AppsignalIssueSignalExtraApiKind)[keyof typeof AppsignalIssueSignalExtraApiKind]
    | null

export const AppsignalIssueSignalExtraApiKind = {
    PerformanceIncident: 'performance_incident',
    AnomalyIncident: 'anomaly_incident',
} as const

export interface AppsignalIssueSignalExtraApi {
    state: string | null
    severity: string | null
    namespace: string | null
    occurrence_count: string | null
    created_at: string | null
    last_occurred_at: string | null
    kind?: AppsignalIssueSignalExtraApiKind
    mean_duration_ms?: string | null
    alert_state?: string | null
    metric_name?: string | null
}

export interface CursorIssueSignalExtraApi {
    repo: string | null
    pr_number: string | null
    commit_sha: string | null
    bugs_found: string | null
    publication_status: string | null
    timestamp: string | null
}

export interface AppStoreConnectReviewSignalExtraApi {
    app_id: string | null
    rating: string | null
    territory: string | null
    created_date: string | null
}

export interface SentryFeedbackSignalExtraApi {
    project_slug: string | null
    event_id: string | null
    date_created: string | null
}

export interface SonarcloudScannerFindingSignalExtraApi {
    severity: string | null
    type: string | null
    status: string | null
    component: string | null
    rule: string | null
    creation_date: string | null
}

export interface CheckmarxScannerFindingSignalExtraApi {
    result_type: string | null
    finding_severity: string | null
    finding_state: string | null
    first_seen: string | null
    scans: string | null
}

export interface VeracodeScannerFindingSignalExtraApi {
    application_guid: string | null
    scan_type: string | null
    finding_severity: string | null
    violates_policy: string | null
    cwe_id: string | null
    finding_category: string | null
    finding_state: string | null
    resolution_status: string | null
    first_found_date: string | null
}

export interface VeracodeScaScannerFindingSignalExtraApi {
    cve_name: string | null
    component_filename: string | null
    component_version: string | null
    max_severity: string | null
    affected_applications: string | null
    first_seen: string | null
}

export interface SemgrepScaScannerFindingSignalExtraApi {
    vulnerability_identifier: string | null
    package_name: string | null
    ecosystem: string | null
    finding_severity: string | null
    reachability_state: string | null
    affected_findings: string | null
    first_seen: string | null
}

export interface GitguardianScannerFindingSignalExtraApi {
    severity: string | null
    validity: string | null
    status: string | null
    occurrences_count: string | null
    gitguardian_url: string | null
    date: string | null
}

export interface InfisicalScannerFindingSignalExtraApi {
    rule: string | null
    resource_name: string | null
    resource_type: string | null
    data_source_type: string | null
    severity: string | null
    status: string | null
    created_at: string | null
}

export interface AwsMacieScannerFindingSignalExtraApi {
    type: string | null
    category: string | null
    severity_level: string | null
    region: string | null
    created_at: string | null
}

export interface SentineloneScannerFindingSignalExtraApi {
    classification: string | null
    confidence_level: string | null
    analyst_verdict: string | null
    incident_status: string | null
    threat_mitigation_status: string | null
    detection_type: string | null
    created_at: string | null
}

export interface JfrogXrayScannerFindingSignalExtraApi {
    issue_id: string | null
    violation_severity: string | null
    violation_type: string | null
    violations: string | null
    first_seen: string | null
}

export interface DynatraceSecurityScannerFindingSignalExtraApi {
    display_id: string | null
    vulnerability_type: string | null
    status: string | null
    first_seen_timestamp: string | null
}

export interface TriggerDevErrorSignalExtraApi {
    task_identifier: string | null
    status: string | null
    count: string | null
    first_seen: string | null
    last_seen: string | null
}

export interface ChecklyErrorGroupSignalExtraApi {
    check_id: string | null
    error_hash: string | null
    first_seen: string | null
    last_seen: string | null
}

export interface RoarkIssueSignalExtraApi {
    severity: string | null
    status: string | null
    event_count: string | null
    created_at: string | null
}

export interface SleekplanFeedbackSignalExtraApi {
    status: string | null
    type: string | null
    total_up: string | null
    created: string | null
}

export interface BettermodeFeedbackSignalExtraApi {
    status: string | null
    url: string | null
    created_at: string | null
}

export interface DiscourseFeedbackSignalExtraApi {
    topic_id: string | null
    category_id: string | null
    created_at: string | null
}

export interface MintlifyFeedbackSignalExtraApi {
    path: string | null
    helpful: string | null
    status: string | null
    source: string | null
    created_at: string | null
}

export interface LangsmithFeedbackSignalExtraApi {
    key: string | null
    score: string | null
    value: string | null
    run_id: string | null
    trace_id: string | null
    created_at: string | null
}

export interface SprigFeedbackSignalExtraApi {
    question_type: string | null
    survey_id: string | null
    created_at: string | null
}

export interface GainsightPxFeedbackSignalExtraApi {
    score: string | null
    question_type: string | null
    content_type: string | null
    engagement_id: string | null
    date: string | null
}

export interface TrustpilotReviewSignalExtraApi {
    stars: string | null
    language: string | null
    status: string | null
    source: string | null
    created_at: string | null
}

export interface OkendoReviewSignalExtraApi {
    rating: string | null
    status: string | null
    product_name: string | null
    is_recommended: string | null
    date_created: string | null
}

export interface BeamerFeedbackSignalExtraApi {
    status: string | null
    category: string | null
    votes_count: string | null
    comments_count: string | null
    date: string | null
    permalink: string | null
}

export interface BeamerNpsFeedbackSignalExtraApi {
    score: string | null
    date: string | null
}

export interface ChameleonFeedbackSignalExtraApi {
    button_text: string | null
    survey_id: string | null
    created_at: string | null
}

export interface FeaturebaseSurveysFeedbackSignalExtraApi {
    survey_id: string | null
    created_at: string | null
}

export interface UservoiceNpsFeedbackSignalExtraApi {
    rating: string | null
    created_at: string | null
}

export interface VitallyNpsFeedbackSignalExtraApi {
    score: string | null
    nps_type: string | null
    created_at: string | null
}

export interface EtsyReviewSignalExtraApi {
    rating: string | null
    listing_id: string | null
    language: string | null
    created_timestamp: string | null
}

export interface G2ReviewSignalExtraApi {
    star_rating: string | null
    product_name: string | null
    url: string | null
    submitted_at: string | null
}

export interface GumroadReviewSignalExtraApi {
    rating: string | null
    product_id: string | null
    created_at: string | null
}

export interface TrustpilotProductReviewsReviewSignalExtraApi {
    stars: string | null
    language: string | null
    state: string | null
    product_name: string | null
    created_at: string | null
}

export interface WoocommerceReviewSignalExtraApi {
    rating: string | null
    status: string | null
    verified: string | null
    product_id: string | null
    date_created_gmt: string | null
}

export interface YotpoReviewSignalExtraApi {
    score: string | null
    sku: string | null
    deleted: string | null
    created_at: string | null
}

export interface AwsSecurityHubScannerFindingSignalExtraApi {
    severity_label: string | null
    compliance_status: string | null
    workflow_status: string | null
    record_state: string | null
    region: string | null
    created_at: string | null
}

export interface AwsGuarddutyScannerFindingSignalExtraApi {
    type: string | null
    severity: string | null
    region: string | null
    created_at: string | null
}

export interface AwsInspectorScannerFindingSignalExtraApi {
    type: string | null
    severity: string | null
    status: string | null
    fix_available: string | null
    exploit_available: string | null
    region: string | null
    first_observed_at: string | null
}

export interface MicrosoftDefenderCloudAppsScannerFindingSignalExtraApi {
    severity_value: string | null
    resolution_status_value: string | null
    timestamp: string | null
}

export interface GithubDependabotScannerFindingSignalExtraApi {
    number: string | null
    state: string | null
    severity: string | null
    ghsa_id: string | null
    cve_id: string | null
    package_ecosystem: string | null
    package_name: string | null
    vulnerable_version_range: string | null
    first_patched_version: string | null
    manifest_path: string | null
    dependency_scope: string | null
    html_url: string | null
    created_at: string | null
    repository: string | null
}

export interface GithubCodeScanningScannerFindingSignalExtraApi {
    number: string | null
    state: string | null
    rule_id: string | null
    rule_severity: string | null
    security_severity_level: string | null
    tool_name: string | null
    location_path: string | null
    location_start_line: string | null
    html_url: string | null
    created_at: string | null
    repository: string | null
}

export interface GithubSecretScanningScannerFindingSignalExtraApi {
    number: string | null
    state: string | null
    secret_type: string | null
    validity: string | null
    html_url: string | null
    created_at: string | null
    repository: string | null
}

export type NewrelicIssueSignalExtraKindEnumApi =
    (typeof NewrelicIssueSignalExtraKindEnumApi)[keyof typeof NewrelicIssueSignalExtraKindEnumApi]

export const NewrelicIssueSignalExtraKindEnumApi = {
    AlertIssue: 'alert_issue',
    JavascriptError: 'javascript_error',
    TransactionError: 'transaction_error',
} as const

export interface NewrelicIssueSignalExtraApi {
    kind: NewrelicIssueSignalExtraKindEnumApi
    issue_id?: string | null
    priority?: string | null
    activated_at?: string | null
    app_name?: string | null
    error_class?: string | null
    sample_transaction?: string | null
    occurrences?: string | null
    first_seen?: string | null
    last_seen?: string | null
}

export interface AmazonCloudwatchIncidentSignalExtraApi {
    alarm_name: string | null
    alarm_kind: string | null
    transitions: string | null
    first_seen: string | null
    last_seen: string | null
}

export interface LogicmonitorIncidentSignalExtraApi {
    severity: string | null
    acked: string | null
    monitor_object_name: string | null
    datasource: string | null
    instance_name: string | null
    data_point_name: string | null
    start_epoch: string | null
}

export interface AirbrakeIssueSignalExtraApi {
    project_id: string | null
    environment: string | null
    notice_total_count: string | null
    created_at: string | null
    last_notice_at: string | null
}

export interface MuxIssueSignalExtraApi {
    error_id: string | null
    error_code: string | null
    view_count: string | null
    view_share: string | null
    last_seen_at: string | null
}

export type SignalExtraApi =
    | SessionProblemSignalExtraApi
    | LlmEvalSignalExtraApi
    | LlmEvalReportSignalExtraApi
    | ZendeskTicketSignalExtraApi
    | GithubIssueSignalExtraApi
    | LinearIssueSignalExtraApi
    | JiraIssueSignalExtraApi
    | ConversationsTicketSignalExtraApi
    | ErrorTrackingSignalExtraApi
    | PgAnalyzeIssueSignalExtraApi
    | EndpointExecutionFailedSignalExtraApi
    | EndpointBreakdownLimitExceededSignalExtraApi
    | SignalsScoutSignalExtraApi
    | CheckFailedSignalExtraApi
    | MonitoringUnresolvedSignalExtraApi
    | LogsAlertStateChangeSignalExtraApi
    | ReplayVisionScannerFindingSignalExtraApi
    | AnalyticsAnomalyInvestigationSignalExtraApi
    | AnalyticsAlertFiringSignalExtraApi
    | HealthCheckSignalExtraApi
    | EngineeringAnalyticsCIFlakyCheckSignalExtraApi
    | EngineeringAnalyticsCIBrokenDefaultBranchSignalExtraApi
    | EngineeringAnalyticsCIDurationRegressionSignalExtraApi
    | FreshdeskTicketSignalExtraApi
    | FreshserviceTicketSignalExtraApi
    | FrontConversationSignalExtraApi
    | GorgiasTicketSignalExtraApi
    | KustomerConversationSignalExtraApi
    | DixaConversationSignalExtraApi
    | PlainThreadSignalExtraApi
    | GitlabIssueSignalExtraApi
    | GiteaIssueSignalExtraApi
    | ShortcutStorySignalExtraApi
    | ClickupTaskSignalExtraApi
    | WrikeTaskSignalExtraApi
    | TrelloCardSignalExtraApi
    | BugherdTaskSignalExtraApi
    | SentryIssueSignalExtraApi
    | RollbarItemSignalExtraApi
    | BugsnagErrorSignalExtraApi
    | HoneybadgerFaultSignalExtraApi
    | RaygunErrorGroupSignalExtraApi
    | DatadogSignalExtraApi
    | SnykScannerFindingSignalExtraApi
    | SonarqubeScannerFindingSignalExtraApi
    | SemgrepScannerFindingSignalExtraApi
    | Rapid7InsightvmScannerFindingSignalExtraApi
    | FeaturebaseFeedbackSignalExtraApi
    | FrillFeedbackSignalExtraApi
    | AhaFeedbackSignalExtraApi
    | UservoiceFeedbackSignalExtraApi
    | ProductboardFeedbackSignalExtraApi
    | CannyFeedbackSignalExtraApi
    | AsknicelyFeedbackSignalExtraApi
    | RetentlyFeedbackSignalExtraApi
    | UsersnapFeedbackSignalExtraApi
    | TypeformFeedbackSignalExtraApi
    | QualtricsFeedbackSignalExtraApi
    | SurveymonkeyFeedbackSignalExtraApi
    | FormbricksFeedbackSignalExtraApi
    | SurvicateFeedbackSignalExtraApi
    | SurveysparrowFeedbackSignalExtraApi
    | AppfiguresReviewSignalExtraApi
    | AppfollowReviewSignalExtraApi
    | JudgemeReviewsReviewSignalExtraApi
    | IntercomTicketSignalExtraApi
    | HubspotTicketSignalExtraApi
    | Dynamics365TicketSignalExtraApi
    | ZohoCrmTicketSignalExtraApi
    | GoogleSearchConsoleSearchOpportunitySignalExtraApi
    | BingWebmasterToolsSearchOpportunitySignalExtraApi
    | AhrefsSearchOpportunitySignalExtraApi
    | SemrushSearchOpportunitySignalExtraApi
    | HelpscoutConversationSignalExtraApi
    | DecagonConversationSignalExtraApi
    | VitallyConversationSignalExtraApi
    | IntercomTicketsTicketSignalExtraApi
    | PylonTicketSignalExtraApi
    | PagerdutyIncidentSignalExtraApi
    | OpsgenieAlertSignalExtraApi
    | IncidentIoIncidentSignalExtraApi
    | FirehydrantIncidentSignalExtraApi
    | SquadcastIncidentSignalExtraApi
    | ServicenowIncidentSignalExtraApi
    | SolarwindsServiceDeskIncidentSignalExtraApi
    | GrafanaIrmIncidentSignalExtraApi
    | XmattersIncidentSignalExtraApi
    | LaceworkScannerFindingSignalExtraApi
    | OrcaSecurityScannerFindingSignalExtraApi
    | TenableVulnerabilityManagementScannerFindingSignalExtraApi
    | BetterstackIncidentSignalExtraApi
    | AsanaIssueSignalExtraApi
    | MondayIssueSignalExtraApi
    | PlaneIssueSignalExtraApi
    | AzureDevopsIssueSignalExtraApi
    | MonteCarloAlertSignalExtraApi
    | BigeyeIssueSignalExtraApi
    | DynatraceIncidentSignalExtraApi
    | StatuspageIncidentSignalExtraApi
    | CronitorIncidentSignalExtraApi
    | InstatusIncidentSignalExtraApi
    | RootlyIncidentSignalExtraApi
    | ZendutyIncidentSignalExtraApi
    | SplunkObservabilityCloudIncidentSignalExtraApi
    | UptimerobotIncidentSignalExtraApi
    | RootlyAlertsIncidentSignalExtraApi
    | IncidentIoAlertsIncidentSignalExtraApi
    | FirehydrantAlertsIncidentSignalExtraApi
    | GrafanaIrmAlertGroupsIncidentSignalExtraApi
    | GooglePlayConsoleIssueSignalExtraApi
    | AzureApplicationInsightsIssueSignalExtraApi
    | AppsignalIssueSignalExtraApi
    | CursorIssueSignalExtraApi
    | AppStoreConnectReviewSignalExtraApi
    | SentryFeedbackSignalExtraApi
    | SonarcloudScannerFindingSignalExtraApi
    | CheckmarxScannerFindingSignalExtraApi
    | VeracodeScannerFindingSignalExtraApi
    | VeracodeScaScannerFindingSignalExtraApi
    | SemgrepScaScannerFindingSignalExtraApi
    | GitguardianScannerFindingSignalExtraApi
    | InfisicalScannerFindingSignalExtraApi
    | AwsMacieScannerFindingSignalExtraApi
    | SentineloneScannerFindingSignalExtraApi
    | JfrogXrayScannerFindingSignalExtraApi
    | DynatraceSecurityScannerFindingSignalExtraApi
    | TriggerDevErrorSignalExtraApi
    | ChecklyErrorGroupSignalExtraApi
    | RoarkIssueSignalExtraApi
    | SleekplanFeedbackSignalExtraApi
    | BettermodeFeedbackSignalExtraApi
    | DiscourseFeedbackSignalExtraApi
    | MintlifyFeedbackSignalExtraApi
    | LangsmithFeedbackSignalExtraApi
    | SprigFeedbackSignalExtraApi
    | GainsightPxFeedbackSignalExtraApi
    | TrustpilotReviewSignalExtraApi
    | OkendoReviewSignalExtraApi
    | BeamerFeedbackSignalExtraApi
    | BeamerNpsFeedbackSignalExtraApi
    | ChameleonFeedbackSignalExtraApi
    | FeaturebaseSurveysFeedbackSignalExtraApi
    | UservoiceNpsFeedbackSignalExtraApi
    | VitallyNpsFeedbackSignalExtraApi
    | EtsyReviewSignalExtraApi
    | G2ReviewSignalExtraApi
    | GumroadReviewSignalExtraApi
    | TrustpilotProductReviewsReviewSignalExtraApi
    | WoocommerceReviewSignalExtraApi
    | YotpoReviewSignalExtraApi
    | AwsSecurityHubScannerFindingSignalExtraApi
    | AwsGuarddutyScannerFindingSignalExtraApi
    | AwsInspectorScannerFindingSignalExtraApi
    | MicrosoftDefenderCloudAppsScannerFindingSignalExtraApi
    | GithubDependabotScannerFindingSignalExtraApi
    | GithubCodeScanningScannerFindingSignalExtraApi
    | GithubSecretScanningScannerFindingSignalExtraApi
    | NewrelicIssueSignalExtraApi
    | AmazonCloudwatchIncidentSignalExtraApi
    | LogicmonitorIncidentSignalExtraApi
    | AirbrakeIssueSignalExtraApi
    | MuxIssueSignalExtraApi

export interface SpecificityMetadataApi {
    /** Title of the PR the specificity gate evaluated. */
    pr_title: string
    /** Whether the report passed the PR-specificity gate. */
    specific_enough: boolean
    /** The gate's reasoning. */
    reason: string
}

export interface MatchedMetadataApi {
    /** Signal already in the report that this one matched. */
    parent_signal_id: string
    /** Query used to find the parent signal. */
    match_query: string
    /** Why the signals were judged to describe the same issue. */
    reason: string
    /** PR-specificity gate result, when the gate ran. */
    specificity?: SpecificityMetadataApi | null
}

export interface NoMatchMetadataApi {
    /** Why no existing report matched. */
    reason: string
    /** Candidate signals that were considered and rejected. */
    rejected_signal_ids: string[]
    /** PR-specificity gate result that caused a rejection, when present. */
    specificity_rejection?: SpecificityMetadataApi | null
}

export type SignalMatchMetadataApi = MatchedMetadataApi | NoMatchMetadataApi

export interface SignalNodeApi {
    /**
     * Accounted customer spend in USD cents, including fractional cents. May be partial; null for untracked signals.
     * @nullable
     */
    readonly total_spend: number | null
    /** Pipeline stages with generations whose spend could not be accounted for. Cleared when accounting recovers. */
    readonly spend_accounting_failed_stages: readonly string[]
    /** ClickHouse document id of the signal. */
    signal_id: string
    /** The signal's human-readable description. */
    content: string
    /** Product that emitted the signal.
     *
     * * `session_replay` - session_replay
     * * `llm_analytics` - llm_analytics
     * * `github` - github
     * * `linear` - linear
     * * `jira` - jira
     * * `zendesk` - zendesk
     * * `conversations` - conversations
     * * `error_tracking` - error_tracking
     * * `endpoints` - endpoints
     * * `pganalyze` - pganalyze
     * * `signals_scout` - signals_scout
     * * `signals_check` - signals_check
     * * `user_authored` - user_authored
     * * `logs` - logs
     * * `health_checks` - health_checks
     * * `replay_vision` - replay_vision
     * * `analytics` - analytics
     * * `slack` - slack
     * * `freshdesk` - freshdesk
     * * `freshservice` - freshservice
     * * `front` - front
     * * `gorgias` - gorgias
     * * `kustomer` - kustomer
     * * `dixa` - dixa
     * * `plain` - plain
     * * `gitlab` - gitlab
     * * `gitea` - gitea
     * * `shortcut` - shortcut
     * * `sentry` - sentry
     * * `rollbar` - rollbar
     * * `bugsnag` - bugsnag
     * * `honeybadger` - honeybadger
     * * `raygun` - raygun
     * * `datadog` - datadog
     * * `snyk` - snyk
     * * `sonarqube` - sonarqube
     * * `semgrep` - semgrep
     * * `rapid7_insightvm` - rapid7_insightvm
     * * `featurebase` - featurebase
     * * `frill` - frill
     * * `aha` - aha
     * * `uservoice` - uservoice
     * * `productboard` - productboard
     * * `canny` - canny
     * * `asknicely` - asknicely
     * * `retently` - retently
     * * `appfigures` - appfigures
     * * `appfollow` - appfollow
     * * `judgeme_reviews` - judgeme_reviews
     * * `intercom` - intercom
     * * `hubspot` - hubspot
     * * `engineering_analytics` - engineering_analytics
     * * `google_search_console` - google_search_console
     * * `bing_webmaster_tools` - bing_webmaster_tools
     * * `ahrefs` - ahrefs
     * * `semrush` - semrush
     * * `pagerduty` - pagerduty
     * * `opsgenie` - opsgenie
     * * `incident_io` - incident_io
     * * `firehydrant` - firehydrant
     * * `squadcast` - squadcast
     * * `servicenow` - servicenow
     * * `solarwinds_service_desk` - solarwinds_service_desk
     * * `grafana_irm` - grafana_irm
     * * `xmatters` - xmatters
     * * `betterstack` - betterstack
     * * `newrelic` - newrelic
     * * `trigger_dev` - trigger_dev
     * * `checkly` - checkly
     * * `roark` - roark
     * * `monte_carlo` - monte_carlo
     * * `bigeye` - bigeye
     * * `aws_security_hub` - aws_security_hub
     * * `aws_guardduty` - aws_guardduty
     * * `aws_inspector` - aws_inspector
     * * `microsoft_defender_cloud_apps` - microsoft_defender_cloud_apps
     * * `clickup` - clickup
     * * `wrike` - wrike
     * * `trello` - trello
     * * `bugherd` - bugherd
     * * `dynamics365` - dynamics365
     * * `zoho_crm` - zoho_crm
     * * `planhat` - planhat
     * * `trustpilot` - trustpilot
     * * `okendo` - okendo
     * * `sleekplan` - sleekplan
     * * `bettermode` - bettermode
     * * `discourse` - discourse
     * * `mintlify` - mintlify
     * * `langsmith` - langsmith
     * * `sprig` - sprig
     * * `gainsight_px` - gainsight_px
     * * `dynatrace` - dynatrace
     * * `statuspage` - statuspage
     * * `cronitor` - cronitor
     * * `instatus` - instatus
     * * `rootly` - rootly
     * * `zenduty` - zenduty
     * * `splunk_observability_cloud` - splunk_observability_cloud
     * * `uptimerobot` - uptimerobot
     * * `rootly_alerts` - rootly_alerts
     * * `incident_io_alerts` - incident_io_alerts
     * * `firehydrant_alerts` - firehydrant_alerts
     * * `grafana_irm_alert_groups` - grafana_irm_alert_groups
     * * `asana` - asana
     * * `monday` - monday
     * * `plane` - plane
     * * `azure_devops` - azure_devops
     * * `helpscout` - helpscout
     * * `decagon` - decagon
     * * `vitally` - vitally
     * * `intercom_tickets` - intercom_tickets
     * * `pylon` - pylon
     * * `usersnap` - usersnap
     * * `typeform` - typeform
     * * `qualtrics` - qualtrics
     * * `surveymonkey` - surveymonkey
     * * `formbricks` - formbricks
     * * `survicate` - survicate
     * * `surveysparrow` - surveysparrow
     * * `lacework` - lacework
     * * `orca_security` - orca_security
     * * `tenable_vulnerability_management` - tenable_vulnerability_management
     * * `google_play_console` - google_play_console
     * * `azure_application_insights` - azure_application_insights
     * * `appsignal` - appsignal
     * * `cursor` - cursor
     * * `github_dependabot` - github_dependabot
     * * `github_code_scanning` - github_code_scanning
     * * `github_secret_scanning` - github_secret_scanning
     * * `beamer` - beamer
     * * `beamer_nps` - beamer_nps
     * * `chameleon` - chameleon
     * * `etsy` - etsy
     * * `featurebase_surveys` - featurebase_surveys
     * * `g2` - g2
     * * `gumroad` - gumroad
     * * `trustpilot_product_reviews` - trustpilot_product_reviews
     * * `uservoice_nps` - uservoice_nps
     * * `vitally_nps` - vitally_nps
     * * `woocommerce` - woocommerce
     * * `yotpo` - yotpo
     * * `airbrake` - airbrake
     * * `amazon_cloudwatch` - amazon_cloudwatch
     * * `logicmonitor` - logicmonitor
     * * `mux` - mux
     * * `sonarcloud` - sonarcloud
     * * `checkmarx` - checkmarx
     * * `veracode` - veracode
     * * `veracode_sca` - veracode_sca
     * * `semgrep_sca` - semgrep_sca
     * * `gitguardian` - gitguardian
     * * `infisical` - infisical
     * * `aws_macie` - aws_macie
     * * `sentinelone` - sentinelone
     * * `jfrog_xray` - jfrog_xray
     * * `dynatrace_security` - dynatrace_security
     * * `app_store_connect` - app_store_connect
     * * `sentry_feedback` - sentry_feedback */
    source_product: SignalSourceProductApi
    /** Signal type within the source product.
     *
     * * `session_analysis_cluster` - session_analysis_cluster
     * * `session_problem` - session_problem
     * * `evaluation` - evaluation
     * * `evaluation_report` - evaluation_report
     * * `issue` - issue
     * * `ticket` - ticket
     * * `issue_created` - issue_created
     * * `issue_reopened` - issue_reopened
     * * `issue_spiking` - issue_spiking
     * * `endpoint_execution_failed` - endpoint_execution_failed
     * * `endpoint_breakdown_limit_exceeded` - endpoint_breakdown_limit_exceeded
     * * `cross_source_issue` - cross_source_issue
     * * `alert_state_change` - alert_state_change
     * * `health_issue` - health_issue
     * * `scanner_finding` - scanner_finding
     * * `anomaly_investigation` - anomaly_investigation
     * * `alert_firing` - alert_firing
     * * `feedback` - feedback
     * * `review` - review
     * * `ci_flaky_check` - ci_flaky_check
     * * `ci_broken_default_branch` - ci_broken_default_branch
     * * `ci_duration_regression` - ci_duration_regression
     * * `search_opportunity` - search_opportunity
     * * `check_failed` - check_failed
     * * `monitoring_unresolved` - monitoring_unresolved
     * * `incident` - incident */
    source_type: SignalSourceTypeApi
    /** Emitter-scoped id of the underlying object (issue, ticket, ...). */
    source_id: string
    /** Signal weight in [0, 1]; drives report ranking. */
    weight: number
    /** Emission timestamp. */
    timestamp: string
    /** Product-specific payload; shape depends on (source_product, source_type). */
    extra: SignalExtraApi
    /** Clustering match/no-match metadata, when present. */
    match_metadata?: SignalMatchMetadataApi | null
}

/**
 * Response body for GET /api/projects/:id/signals/reports/:id/signals/.
 */
export interface ReportSignalsResponseApi {
    /** The report these signals were clustered into. */
    report: SignalReportApi
    /** All signals contributing to the report. */
    signals: SignalNodeApi[]
}

export interface SpendAmountApi {
    /**
     * Recorded usage in USD cents, before billing exemptions; null when untracked.
     * @nullable
     */
    total_spend: number | null
    /** Whether usage is still settling or accounting is incomplete. */
    incomplete: boolean
}

export interface ReportSpendApi {
    /** Usage for the report's backing signals, research and repository selection. */
    generation: SpendAmountApi
    /** Usage for implementation tasks owned by the report. */
    implementation: SpendAmountApi
    /** Full usage of scout runs that authored this report. Shared with all other output of those runs. */
    shared_scout_runs: SpendAmountApi
    /** Whether a scout run authored this report directly. Such a report has no generation usage of its own. */
    scout_authored: boolean
}

/**
 * * `suppressed` - suppressed
 * * `potential` - potential
 * * `resolved` - resolved
 * * `monitoring` - monitoring
 * * `ready` - ready
 */
export type SignalReportStateEnumApi = (typeof SignalReportStateEnumApi)[keyof typeof SignalReportStateEnumApi]

export const SignalReportStateEnumApi = {
    Suppressed: 'suppressed',
    Potential: 'potential',
    Resolved: 'resolved',
    Monitoring: 'monitoring',
    Ready: 'ready',
} as const

/**
 * * `already_fixed` - Already fixed
 * * `report_unclear` - Report is unclear to me
 * * `analysis_wrong` - Agent's analysis is wrong
 * * `wrong_assignee` - Wrong assignee
 * * `wrong_repo` - Agent picked the wrong repository
 * * `wontfix_intentional` - Won't fix - intentional behavior
 * * `wontfix_irrelevant` - Not relevant to this project
 * * `fixed_outside_posthog` - Fixed outside PostHog
 * * `verified_manually` - Verified manually
 * * `no_action_needed` - No action needed
 * * `pr_merged` - PR was merged
 * * `other` - Something else…
 */
export type DismissalReasonEnumApi = (typeof DismissalReasonEnumApi)[keyof typeof DismissalReasonEnumApi]

export const DismissalReasonEnumApi = {
    AlreadyFixed: 'already_fixed',
    ReportUnclear: 'report_unclear',
    AnalysisWrong: 'analysis_wrong',
    WrongAssignee: 'wrong_assignee',
    WrongRepo: 'wrong_repo',
    WontfixIntentional: 'wontfix_intentional',
    WontfixIrrelevant: 'wontfix_irrelevant',
    FixedOutsidePosthog: 'fixed_outside_posthog',
    VerifiedManually: 'verified_manually',
    NoActionNeeded: 'no_action_needed',
    PrMerged: 'pr_merged',
    Other: 'other',
} as const

export interface SignalReportStateRequestApi {
    /** Target state for the report. Use 'suppressed' to dismiss the report from the inbox, 'potential' to snooze it or restore it from the archive, or 'resolved' when the report is finished. Resolving is allowed from ready, pending_input, failed, closed, or monitoring, or from a suppressed report that previously held one of those statuses or resolved. Resolving an already resolved report succeeds. Other statuses return 409 (skipped in bulk). Dismissing or resolving closes the report's open implementation PR, if it has one. Use 'monitoring' when implementation is complete and outcome verification is pending. Entry requires the organization rollout and snapshots this report's pending or active, unexpired checks. Without applicable checks the report resolves directly. Manual completion records caller attribution, stops remaining follow-up checks, and does not claim automatic verification or an evidence amendment. Use 'ready' to reopen a report in monitoring or closed. It returns to ready with its research, pull requests, and follow-up checks kept, and its Monitoring period ends. Completing implementation again starts a new period. Reopening is refused for other statuses and for refunded reports.
     *
     * * `suppressed` - suppressed
     * * `potential` - potential
     * * `resolved` - resolved
     * * `monitoring` - monitoring
     * * `ready` - ready */
    state: SignalReportStateEnumApi
    /** Optional canonical reason code recorded with the transition. Must be one of: already_fixed, report_unclear, analysis_wrong, wrong_assignee, wrong_repo, wontfix_intentional, wontfix_irrelevant, fixed_outside_posthog, verified_manually, no_action_needed, pr_merged, other — these match the inbox UI so the rationale renders as a labelled chip rather than a raw code. When the work this report asked for is done, the honest transition is state='resolved' with 'fixed_outside_posthog' (the fix landed without a pull request), 'pr_merged' (a pull request with the fix was merged but did not resolve the report on its own), or 'already_fixed' (it was fixed before the report was filed). Use 'no_action_needed' with state='resolved' when the report was useful but needs no implementation. A report that failed in processing resolves too, so a fix that landed is recorded as a fix rather than as a dismissal. These three codes claim the issue is gone, so a later signal about the same issue starts a fresh report linked to this one. Fixed reason codes require state='suppressed' or state='resolved', not 'potential'. The dismissal codes go with state='suppressed'. Only 'wontfix_intentional' and 'wontfix_irrelevant' say the issue itself is unwanted, so later matching signals join the dismissed report silently. Every other code leaves the issue open: the next matching signal starts a fresh report linked to this one, and further signals join that report. 'wrong_assignee' is accepted from older clients, but a report sent to the wrong person still holds work: remove the person from the report's reviewers with a removal_reason instead of suppressing it. 'wrong_repo' when the agent picked the wrong repository for this report, ideally with corrected_repository naming the right one. The report stays suppressed, but a later matching signal starts a fresh linked report with a new repository selection informed by the project's correction feedback, even when no corrected_repository was supplied. Use 'verified_manually' with state='resolved' to stop Monitoring after manual verification. It requires Monitoring to be enabled and a report with a Monitoring period, and records no automatic verification result or evidence amendment. Use 'other' together with a dismissal_note for anything that doesn't fit a code.
     *
     * * `already_fixed` - Already fixed
     * * `report_unclear` - Report is unclear to me
     * * `analysis_wrong` - Agent's analysis is wrong
     * * `wrong_assignee` - Wrong assignee
     * * `wrong_repo` - Agent picked the wrong repository
     * * `wontfix_intentional` - Won't fix - intentional behavior
     * * `wontfix_irrelevant` - Not relevant to this project
     * * `fixed_outside_posthog` - Fixed outside PostHog
     * * `verified_manually` - Verified manually
     * * `no_action_needed` - No action needed
     * * `pr_merged` - PR was merged
     * * `other` - Something else… */
    dismissal_reason?: DismissalReasonEnumApi
    /**
     * Optional free-form note explaining the dismissal. Capped at 4000 characters.
     * @maxLength 4000
     */
    dismissal_note?: string
    /**
     * Optional, only allowed with dismissal_reason='wrong_repo'. The repository this report should have targeted, in 'owner/repo' format (case-insensitive). It is recorded with the dismissal and fed into future repository selection for this project. When the repository is connected to the project, it also becomes the report's corrected repo selection, so restoring the report re-researches against it.
     * @minLength 1
     * @maxLength 140
     */
    corrected_repository?: string
    /**
     * Optional, only honored when state is 'potential'. Number of additional signals the report must accumulate before it is re-promoted into the pipeline — effectively snoozing it until then. Omit to let the report re-enter the pipeline on the next matching signal.
     * @minimum 1
     * @maximum 100000
     */
    snooze_for?: number
}

/**
 * * `video_segment` - Video Segment
 * * `safety_judgment` - Safety Judgment
 * * `actionability_judgment` - Actionability Judgment
 * * `priority_judgment` - Priority Judgment
 * * `signal_finding` - Signal Finding
 * * `repo_selection` - Repo Selection
 * * `suggested_reviewers` - Suggested Reviewers
 * * `reviewer_corrections` - Reviewer Corrections
 * * `pr_owner_assignment` - Pr Owner Assignment
 * * `channel_assignment` - Channel Assignment
 * * `dismissal` - Dismissal
 * * `code_reference` - Code Reference
 * * `commit` - Commit
 * * `task_run` - Task Run
 * * `note` - Note
 * * `scout_note_left` - Scout Note Left
 * * `title_change` - Title Change
 * * `summary_change` - Summary Change
 * * `code_review` - Code Review
 * * `related_to` - Related To
 * * `report_link` - Report Link
 * * `source_issue` - Source Issue
 * * `autostart_skip` - Autostart Skip
 * * `work_claim` - Work Claim
 * * `work_release` - Work Release
 * * `pull_request` - Pull Request
 * * `check_result` - Check Result
 * * `check_observation` - Check Observation
 * * `check_scheduled` - Check Scheduled
 * * `check_authoring` - Check Authoring
 * * `check_expired` - Check Expired
 * * `check_cancelled` - Check Cancelled
 * * `implementation_decision` - Implementation Decision
 * * `implementation_dispatch` - Implementation Dispatch
 * * `implementation_replacement` - Implementation Replacement
 * * `implementation_handover` - Implementation Handover
 * * `ranking_score` - Ranking Score
 * * `impact_measurement_plan` - Impact Measurement Plan
 * * `source_suggestion` - Source Suggestion
 */
export type SignalReportArtefactArtefactTypeEnumApi =
    (typeof SignalReportArtefactArtefactTypeEnumApi)[keyof typeof SignalReportArtefactArtefactTypeEnumApi]

export const SignalReportArtefactArtefactTypeEnumApi = {
    VideoSegment: 'video_segment',
    SafetyJudgment: 'safety_judgment',
    ActionabilityJudgment: 'actionability_judgment',
    PriorityJudgment: 'priority_judgment',
    SignalFinding: 'signal_finding',
    RepoSelection: 'repo_selection',
    SuggestedReviewers: 'suggested_reviewers',
    ReviewerCorrections: 'reviewer_corrections',
    PrOwnerAssignment: 'pr_owner_assignment',
    ChannelAssignment: 'channel_assignment',
    Dismissal: 'dismissal',
    CodeReference: 'code_reference',
    Commit: 'commit',
    TaskRun: 'task_run',
    Note: 'note',
    ScoutNoteLeft: 'scout_note_left',
    TitleChange: 'title_change',
    SummaryChange: 'summary_change',
    CodeReview: 'code_review',
    RelatedTo: 'related_to',
    ReportLink: 'report_link',
    SourceIssue: 'source_issue',
    AutostartSkip: 'autostart_skip',
    WorkClaim: 'work_claim',
    WorkRelease: 'work_release',
    PullRequest: 'pull_request',
    CheckResult: 'check_result',
    CheckObservation: 'check_observation',
    CheckScheduled: 'check_scheduled',
    CheckAuthoring: 'check_authoring',
    CheckExpired: 'check_expired',
    CheckCancelled: 'check_cancelled',
    ImplementationDecision: 'implementation_decision',
    ImplementationDispatch: 'implementation_dispatch',
    ImplementationReplacement: 'implementation_replacement',
    ImplementationHandover: 'implementation_handover',
    RankingScore: 'ranking_score',
    ImpactMeasurementPlan: 'impact_measurement_plan',
    SourceSuggestion: 'source_suggestion',
} as const

export type SignalReportArtefactApiContent = { [key: string]: unknown } | unknown[]

export interface SignalReportArtefactApi {
    /**
     * Work claim that produced this artefact.
     * @nullable
     */
    readonly claim_id: string | null
    /**
     * Shared PR record linked by this artefact.
     * @nullable
     */
    readonly pull_request_id: string | null
    readonly id: string
    readonly type: SignalReportArtefactArtefactTypeEnumApi
    readonly content: SignalReportArtefactApiContent
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
    /** Actor kind. Legacy rows without attribution are returned as system. */
    readonly actor_kind: SignalActorKindEnumApi
    /**
     * MCP client name when an external agent produced the artefact.
     * @nullable
     */
    readonly actor_agent: string | null
    /** Authenticated user principal for user or external agent writes. Null for internal task and system writes. */
    readonly created_by: _UserApi | null
    /**
     * Internal task the artefact is attributed to. Null for user, external agent, and system writes.
     * @nullable
     */
    readonly task_id: string | null
}

export interface PaginatedSignalReportArtefactListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SignalReportArtefactApi[]
}

/**
 * * `selected` - Selected
 * * `no_suitable_owner` - No suitable owner
 * * `lookup_failed` - Lookup failed
 */
export type ReviewerSelectionOutcomeEnumApi =
    (typeof ReviewerSelectionOutcomeEnumApi)[keyof typeof ReviewerSelectionOutcomeEnumApi]

export const ReviewerSelectionOutcomeEnumApi = {
    Selected: 'selected',
    NoSuitableOwner: 'no_suitable_owner',
    LookupFailed: 'lookup_failed',
} as const

/**
 * Body for appending an artefact to a report.
 *
 * Everything is append-only: log artefacts accumulate, status artefacts supersede the previous
 * version (latest-wins). The `content` shape depends on `artefact_type` and is validated
 * against the type's schema (see `products/signals/backend/artefact_schemas.py`).
 */
export interface SignalReportArtefactLogCreateApi {
    /** Report reviewer_assignment.state read before selection began. Required when reviewer corrections are enabled. */
    expected_reviewers?: ReviewerStateApi
    /** A successful selection, a deliberate empty result, or an unavailable lookup. Defaults to selected when omitted.
     *
     * * `selected` - Selected
     * * `no_suitable_owner` - No suitable owner
     * * `lookup_failed` - Lookup failed */
    reviewer_outcome?: ReviewerSelectionOutcomeEnumApi
    /**
     * Reason the reviewer lookup failed.
     * @maxLength 500
     */
    reviewer_retry_reason?: string
    /** Active claim to attribute this work to. Must belong to the caller and report. */
    claim_id?: string
    /** The artefact type. One of: actionability_judgment, channel_assignment, code_reference, commit, dismissal, note, priority_judgment, related_to, repo_selection, safety_judgment, signal_finding, source_suggestion, suggested_reviewers. Log types accumulate; status types (safety_judgment, actionability_judgment, priority_judgment, repo_selection, suggested_reviewers, channel_assignment, source_suggestion) are latest-wins — appending a new version supersedes the previous one as the report's canonical status. */
    artefact_type: string
    /** The artefact payload as a JSON object or array; shape depends on artefact_type and is validated against its schema. */
    content: unknown
}

/**
 * Response shape for the log-artefact create/update endpoints — echoes the stored row.
 */
export interface SignalReportArtefactWriteResponseApi {
    /** The artefact's unique id. */
    readonly id: string
    /**
     * Claim that produced this artefact.
     * @nullable
     */
    readonly claim_id: string | null
    /** The id of the report this artefact belongs to. */
    readonly report_id: string
    /** The artefact type. */
    readonly type: string
    /** The artefact payload, parsed from storage. */
    readonly content: unknown
    /** When the artefact was created. */
    readonly created_at: string
    /**
     * When the artefact was last written — set on creation and refreshed on each edit. Null only for rows created before this field existed.
     * @nullable
     */
    readonly updated_at: string | null
    /**
     * Task the artefact is attributed to, when an agent produced it. Null for user writes.
     * @nullable
     */
    readonly task_id: string | null
}

/**
 * Body for replacing the content of an existing artefact (addressed by id).
 *
 * Per-type schema validation happens in the view, which knows the artefact's type.
 */
export interface PatchedSignalReportArtefactLogUpdateApi {
    /** The new artefact payload as a JSON object or array, matching the artefact type's schema. */
    content?: unknown
}

/**
 * Response for the `commit` artefact diff endpoint.
 */
export interface CommitDiffResponseApi {
    /** Unified diff (patch) text from the linked pull request or branch comparison. */
    readonly diff: string
    /** True when the diff was too large to return in full and has been truncated. */
    readonly truncated: boolean
}

/**
 * * `pending` - Pending
 * * `active` - Active
 * * `passed` - Passed
 * * `failed` - Failed
 * * `errored` - Errored
 * * `inconclusive` - Inconclusive
 * * `expired` - Expired
 * * `cancelled` - Cancelled
 */
export type SignalReportCheckStatusEnumApi =
    (typeof SignalReportCheckStatusEnumApi)[keyof typeof SignalReportCheckStatusEnumApi]

export const SignalReportCheckStatusEnumApi = {
    Pending: 'pending',
    Active: 'active',
    Passed: 'passed',
    Failed: 'failed',
    Errored: 'errored',
    Inconclusive: 'inconclusive',
    Expired: 'expired',
    Cancelled: 'cancelled',
} as const

/**
 * How to draw this measurement; copied from a referenced metric.
 */
export type MetricThresholdConfigApiMetricKind =
    | (typeof MetricThresholdConfigApiMetricKind)[keyof typeof MetricThresholdConfigApiMetricKind]
    | null

export const MetricThresholdConfigApiMetricKind = {
    AffectedUsers: 'affected_users',
    AffectedSessions: 'affected_sessions',
    Occurrences: 'occurrences',
    ConversionRate: 'conversion_rate',
    ErrorRate: 'error_rate',
    Duration: 'duration',
    Revenue: 'revenue',
    Custom: 'custom',
} as const

/**
 * How to format measured values; copied from a referenced metric.
 */
export type MetricThresholdConfigApiValueFormat =
    | (typeof MetricThresholdConfigApiValueFormat)[keyof typeof MetricThresholdConfigApiValueFormat]
    | null

export const MetricThresholdConfigApiValueFormat = {
    Number: 'number',
    Count: 'count',
    Percentage: 'percentage',
    PercentageScaled: 'percentage_scaled',
    Duration: 'duration',
    Currency: 'currency',
} as const

/**
 * Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already.
 */
export type MetricThresholdConfigApiQuery = { [key: string]: unknown } | null

/**
 * A deterministic check: measure one number, compare it, record the verdict.
 *
 * The number comes either from a metric the report already shows (``metric_id``) or from a query
 * the author supplies. Both end up in the same runner, so a supplied query must satisfy the live
 * metric contract — the node allowlist, the bounded window, and the single-output-series rule.
 *
 * A caller names one source. When it names a metric, the create path copies that metric's query
 * into ``query`` before the row is stored, so the check keeps measuring what its author saw even if
 * the report's metric is later rewritten under the same id; ``metric_id`` stays as provenance.
 *
 * Unknown keys are refused rather than ignored, so a misspelled field name is reported instead of
 * being dropped in silence and stored as it arrived.
 */
export interface MetricThresholdConfigApi {
    /** Identifier of a metric on the report whose query this check measures. The metric's query is copied into `query` when the check is created. */
    metric_id?: string | null
    /** Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already. */
    query?: MetricThresholdConfigApiQuery
    /** Optional Monitoring measurement definition, available only with the organization's Monitoring rollout. Measurements cover Monitoring start through the observation time. Omit for existing whole-window checks. */
    monitoring?: MonitoringMetricConfigApi | null
    /** What the measured value must satisfy to pass. */
    comparison: CheckComparisonApi
    /** The value observed when the check was written, recorded on each result for context. */
    baseline_value?: number | null
    /** How to draw this measurement; copied from a referenced metric. */
    metric_kind?: MetricThresholdConfigApiMetricKind
    /** How to format measured values; copied from a referenced metric. */
    value_format?: MetricThresholdConfigApiValueFormat
    /** Optional value suffix. */
    unit?: string | null
}

/**
 * A check a scout run answers: re-probe the report's claim and record one verdict.
 *
 * The kind for a claim no single number settles. A resolved error-tracking report is the usual
 * case: "did the exception stop?" needs the issue looked up, its recent events read, and the
 * stack compared against what the fix changed, which is a run rather than a comparison.
 *
 * Everything here is prompt material a scout reads, so it is untrusted by construction: it renders
 * in the run block the agent is told to weigh, never in the instructions it is told to follow. The
 * verdict still comes back through `scout-check-record-result`, so instructions cannot widen what
 * a check run may write.
 *
 * ``skill_name`` names the lane. Most reports are pipeline-authored and have no scout behind them,
 * so it is optional: a check that names none runs on the fleet's follow-up scout
 * (see ``report_check_agent.FALLBACK_CHECK_SKILL_NAME``).
 */
export interface AgentCheckConfigApi {
    /**
     * What the run must establish, in the author's own words.
     * @maxLength 2000
     */
    instructions: string
    /** Scout skill that runs the check. Omit it to run on the fleet's follow-up scout, which is the right lane for a report no scout authored. */
    skill_name?: string | null
    /**
     * Concrete places to look, such as an issue id, a service name, or a query to repeat.
     * @maxItems 5
     */
    probe_hints?: string[]
}

export type SignalReportCheckConfigApi = MetricThresholdConfigApi | AgentCheckConfigApi

/**
 * * `scheduled` - Scheduled
 * * `due` - Due
 * * `window_ended` - Window ended
 * * `no_interim_measurements` - No interim measurements
 * * `waiting` - Waiting for scheduling
 * * `paused` - Paused during Monitoring
 * * `archived` - Archived
 * * `unavailable` - Timing unavailable
 * * `expiry_reached` - Expiry reached
 */
export type MonitoringCheckTimingStateEnumApi =
    (typeof MonitoringCheckTimingStateEnumApi)[keyof typeof MonitoringCheckTimingStateEnumApi]

export const MonitoringCheckTimingStateEnumApi = {
    Scheduled: 'scheduled',
    Due: 'due',
    WindowEnded: 'window_ended',
    NoInterimMeasurements: 'no_interim_measurements',
    Waiting: 'waiting',
    Paused: 'paused',
    Archived: 'archived',
    Unavailable: 'unavailable',
    ExpiryReached: 'expiry_reached',
} as const

/**
 * * `monitoring` - Monitoring
 * * `verifying` - Verifying
 * * `assessment_required` - Assessment required
 * * `verification_complete` - Verification complete
 */
export type FinalVerificationStateEnumApi =
    (typeof FinalVerificationStateEnumApi)[keyof typeof FinalVerificationStateEnumApi]

export const FinalVerificationStateEnumApi = {
    Monitoring: 'monitoring',
    Verifying: 'verifying',
    AssessmentRequired: 'assessment_required',
    VerificationComplete: 'verification_complete',
} as const

export interface MonitoringCheckTimingApi {
    /** Monitoring timing state. Final verification phases use paused for compatibility; read final_verification_state for their phase.
     *
     * * `scheduled` - Scheduled
     * * `due` - Due
     * * `window_ended` - Window ended
     * * `no_interim_measurements` - No interim measurements
     * * `waiting` - Waiting for scheduling
     * * `paused` - Paused during Monitoring
     * * `archived` - Archived
     * * `unavailable` - Timing unavailable
     * * `expiry_reached` - Expiry reached */
    state: MonitoringCheckTimingStateEnumApi
    /** Final verification phase when state is paused. Null for other timing states. Read the check outcome for its verdict.
     *
     * * `monitoring` - Monitoring
     * * `verifying` - Verifying
     * * `assessment_required` - Assessment required
     * * `verification_complete` - Verification complete */
    readonly final_verification_state?: FinalVerificationStateEnumApi | null
    /**
     * Original Monitoring start for this check's report.
     * @nullable
     */
    started_at: string | null
    /**
     * End of this check's soak window, independent of its target reference period and safety expiry.
     * @nullable
     */
    ends_at: string | null
    /**
     * Stored next interim attempt, only when it falls before the soak deadline and expiry. Null when no interim measurement is scheduled.
     * @nullable
     */
    next_measurement_at: string | null
}

/**
 * * `passed` - Passed
 * * `failed` - Failed
 * * `errored` - Errored
 * * `inconclusive` - Inconclusive
 */
export type SignalReportCheckOutcomeEnumApi =
    (typeof SignalReportCheckOutcomeEnumApi)[keyof typeof SignalReportCheckOutcomeEnumApi]

export const SignalReportCheckOutcomeEnumApi = {
    Passed: 'passed',
    Failed: 'failed',
    Errored: 'errored',
    Inconclusive: 'inconclusive',
} as const

/**
 * * `awaiting_data` - Awaiting Data
 * * `unmeasurable` - Unmeasurable
 * * `needs_manual_verification` - Needs Manual Verification
 * * `no_fix_to_measure` - No Fix To Measure
 */
export type SignalReportCheckInconclusiveReasonEnumApi =
    (typeof SignalReportCheckInconclusiveReasonEnumApi)[keyof typeof SignalReportCheckInconclusiveReasonEnumApi]

export const SignalReportCheckInconclusiveReasonEnumApi = {
    AwaitingData: 'awaiting_data',
    Unmeasurable: 'unmeasurable',
    NeedsManualVerification: 'needs_manual_verification',
    NoFixToMeasure: 'no_fix_to_measure',
} as const

export interface SignalReportCheckApi {
    readonly id: string
    /** Short label for the expectation, e.g. `Checkout 500s stay below 10 a day`. */
    readonly title: string
    /** Why the author set the check. */
    readonly rationale: string
    /** How the check is evaluated.
     *
     * * `metric_threshold` - Metric Threshold
     * * `agent` - Agent */
    readonly kind: SignalReportCheckKindEnumApi
    /** `pending` while the check waits for the report to resolve, `active` while it still runs; every other value is terminal.
     *
     * * `pending` - Pending
     * * `active` - Active
     * * `passed` - Passed
     * * `failed` - Failed
     * * `errored` - Errored
     * * `inconclusive` - Inconclusive
     * * `expired` - Expired
     * * `cancelled` - Cancelled */
    readonly status: SignalReportCheckStatusEnumApi
    /** What the check measures and what the result must satisfy; the shape depends on `kind`. `query` and `baseline_value` are null when you cannot read the data they describe. */
    config: SignalReportCheckConfigApi
    /** Server-derived timing for open checks on Monitoring reports, including archived Monitoring periods. Omitted when Monitoring is disabled or the check is outside that lane. */
    readonly monitoring_timing?: MonitoringCheckTimingApi | null
    /** @nullable */
    readonly approved_at: string | null
    /** Stored coordinator schedule, provisional while pending. During Monitoring this can be the observation-window end rather than another measurement; use `monitoring_timing` for interim timing. */
    readonly next_run_at: string
    /**
     * This check's observation window during Monitoring, in minutes. Otherwise the minimum wait after resolution; metric checks also wait for a full post-resolution query window. Null on legacy checks.
     * @nullable
     */
    readonly soak_minutes: number | null
    /**
     * Gap between interim Monitoring measurements or recurring verdicts. Null uses the Monitoring executor's default cadence, otherwise denotes a one-shot check.
     * @nullable
     */
    readonly run_interval_minutes: number | null
    /** Terminal evaluations still owed before the check retires as passed. Interim Monitoring observations do not consume this count. */
    readonly runs_remaining: number
    /** Horizon after which the check retires without running again. */
    readonly expires_at: string
    /**
     * When the check last ran; null before its first run.
     * @nullable
     */
    readonly last_run_at: string | null
    /** Verdict of the most recent run.
     *
     * * `passed` - Passed
     * * `failed` - Failed
     * * `errored` - Errored
     * * `inconclusive` - Inconclusive */
    readonly last_outcome: SignalReportCheckOutcomeEnumApi | null
    /** Why the most recent run could not settle the claim. Set only when `last_outcome` is `inconclusive`: `awaiting_data`, `unmeasurable`, `needs_manual_verification`, or `no_fix_to_measure`.
     *
     * * `awaiting_data` - Awaiting Data
     * * `unmeasurable` - Unmeasurable
     * * `needs_manual_verification` - Needs Manual Verification
     * * `no_fix_to_measure` - No Fix To Measure */
    readonly last_outcome_reason: SignalReportCheckInconclusiveReasonEnumApi | null
    /**
     * When the `agent` check's scout run started, cleared as soon as a verdict is recorded. A non-null value is what tells a reader the check is running rather than waiting, because dispatch also pushes `next_run_at` out to the result window. Always null on a `metric_threshold` check, which is measured in the tick that collects it.
     * @nullable
     */
    readonly dispatched_at: string | null
    /** Runs that could not be measured since the last clean one. */
    readonly consecutive_errors: number
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedSignalReportCheckListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SignalReportCheckApi[]
}

/**
 * How to draw this measurement; copied from a referenced metric.
 */
export type MetricThresholdReplacementConfigApiMetricKind =
    | (typeof MetricThresholdReplacementConfigApiMetricKind)[keyof typeof MetricThresholdReplacementConfigApiMetricKind]
    | null

export const MetricThresholdReplacementConfigApiMetricKind = {
    AffectedUsers: 'affected_users',
    AffectedSessions: 'affected_sessions',
    Occurrences: 'occurrences',
    ConversionRate: 'conversion_rate',
    ErrorRate: 'error_rate',
    Duration: 'duration',
    Revenue: 'revenue',
    Custom: 'custom',
} as const

/**
 * How to format measured values; copied from a referenced metric.
 */
export type MetricThresholdReplacementConfigApiValueFormat =
    | (typeof MetricThresholdReplacementConfigApiValueFormat)[keyof typeof MetricThresholdReplacementConfigApiValueFormat]
    | null

export const MetricThresholdReplacementConfigApiValueFormat = {
    Number: 'number',
    Count: 'count',
    Percentage: 'percentage',
    PercentageScaled: 'percentage_scaled',
    Duration: 'duration',
    Currency: 'currency',
} as const

/**
 * Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already.
 */
export type MetricThresholdReplacementConfigApiQuery = { [key: string]: unknown } | null

export interface MetricThresholdReplacementConfigApi {
    /** Identifier of a metric on the report whose query this check measures. The metric's query is copied into `query` when the check is created. */
    metric_id?: string | null
    /** Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already. */
    query?: MetricThresholdReplacementConfigApiQuery
    /** Monitoring definition for the replacement, including the target reference period and scaling policy. */
    monitoring: MonitoringMetricConfigApi
    /** What the measured value must satisfy to pass. */
    comparison: CheckComparisonApi
    /** The value observed when the check was written, recorded on each result for context. */
    baseline_value?: number | null
    /** How to draw this measurement; copied from a referenced metric. */
    metric_kind?: MetricThresholdReplacementConfigApiMetricKind
    /** How to format measured values; copied from a referenced metric. */
    value_format?: MetricThresholdReplacementConfigApiValueFormat
    /** Optional value suffix. */
    unit?: string | null
}

export interface SignalReportCheckReplacementApi {
    /**
     * Label for the new metric check.
     * @maxLength 200
     */
    title: string
    /**
     * Why this check is better.
     * @maxLength 2000
     */
    rationale?: string
    /** Metric threshold configuration, including a bounded query, comparison, and required Monitoring definition. */
    config: MetricThresholdReplacementConfigApi
    /**
     * Observation window in minutes from Monitoring start. Omission preserves the existing window, including zero. Replacing a check during Monitoring restarts the period for all open checks.
     * @minimum 0
     * @maximum 43200
     */
    soak_minutes?: number
    /**
     * Minutes between interim Monitoring measurements. Must be at least six hours and shorter than the observation window. Omit to use a quarter of the window, bounded to six hours through one day. Windows of six hours or less have no interim samples.
     * @minimum 360
     * @maximum 129600
     */
    run_interval_minutes?: number
    /**
     * Monitoring performs one terminal evaluation. Omit or set to 1; higher counts are not supported. Interim measurements do not consume this count.
     * @minimum 1
     * @maximum 1
     */
    runs_remaining?: number
}

export interface SignalReportBulkStateRequestApi {
    /** Target state for the report. Use 'suppressed' to dismiss the report from the inbox, 'potential' to snooze it or restore it from the archive, or 'resolved' when the report is finished. Resolving is allowed from ready, pending_input, failed, closed, or monitoring, or from a suppressed report that previously held one of those statuses or resolved. Resolving an already resolved report succeeds. Other statuses return 409 (skipped in bulk). Dismissing or resolving closes the report's open implementation PR, if it has one. Use 'monitoring' when implementation is complete and outcome verification is pending. Entry requires the organization rollout and snapshots this report's pending or active, unexpired checks. Without applicable checks the report resolves directly. Manual completion records caller attribution, stops remaining follow-up checks, and does not claim automatic verification or an evidence amendment. Use 'ready' to reopen a report in monitoring or closed. It returns to ready with its research, pull requests, and follow-up checks kept, and its Monitoring period ends. Completing implementation again starts a new period. Reopening is refused for other statuses and for refunded reports.
     *
     * * `suppressed` - suppressed
     * * `potential` - potential
     * * `resolved` - resolved
     * * `monitoring` - monitoring
     * * `ready` - ready */
    state: SignalReportStateEnumApi
    /** Optional canonical reason code recorded with the transition. Must be one of: already_fixed, report_unclear, analysis_wrong, wrong_assignee, wrong_repo, wontfix_intentional, wontfix_irrelevant, fixed_outside_posthog, verified_manually, no_action_needed, pr_merged, other — these match the inbox UI so the rationale renders as a labelled chip rather than a raw code. When the work this report asked for is done, the honest transition is state='resolved' with 'fixed_outside_posthog' (the fix landed without a pull request), 'pr_merged' (a pull request with the fix was merged but did not resolve the report on its own), or 'already_fixed' (it was fixed before the report was filed). Use 'no_action_needed' with state='resolved' when the report was useful but needs no implementation. A report that failed in processing resolves too, so a fix that landed is recorded as a fix rather than as a dismissal. These three codes claim the issue is gone, so a later signal about the same issue starts a fresh report linked to this one. Fixed reason codes require state='suppressed' or state='resolved', not 'potential'. The dismissal codes go with state='suppressed'. Only 'wontfix_intentional' and 'wontfix_irrelevant' say the issue itself is unwanted, so later matching signals join the dismissed report silently. Every other code leaves the issue open: the next matching signal starts a fresh report linked to this one, and further signals join that report. 'wrong_assignee' is accepted from older clients, but a report sent to the wrong person still holds work: remove the person from the report's reviewers with a removal_reason instead of suppressing it. 'wrong_repo' when the agent picked the wrong repository for this report, ideally with corrected_repository naming the right one. The report stays suppressed, but a later matching signal starts a fresh linked report with a new repository selection informed by the project's correction feedback, even when no corrected_repository was supplied. Use 'verified_manually' with state='resolved' to stop Monitoring after manual verification. It requires Monitoring to be enabled and a report with a Monitoring period, and records no automatic verification result or evidence amendment. Use 'other' together with a dismissal_note for anything that doesn't fit a code.
     *
     * * `already_fixed` - Already fixed
     * * `report_unclear` - Report is unclear to me
     * * `analysis_wrong` - Agent's analysis is wrong
     * * `wrong_assignee` - Wrong assignee
     * * `wrong_repo` - Agent picked the wrong repository
     * * `wontfix_intentional` - Won't fix - intentional behavior
     * * `wontfix_irrelevant` - Not relevant to this project
     * * `fixed_outside_posthog` - Fixed outside PostHog
     * * `verified_manually` - Verified manually
     * * `no_action_needed` - No action needed
     * * `pr_merged` - PR was merged
     * * `other` - Something else… */
    dismissal_reason?: DismissalReasonEnumApi
    /**
     * Optional free-form note explaining the dismissal. Capped at 4000 characters.
     * @maxLength 4000
     */
    dismissal_note?: string
    /**
     * Optional, only allowed with dismissal_reason='wrong_repo'. The repository this report should have targeted, in 'owner/repo' format (case-insensitive). It is recorded with the dismissal and fed into future repository selection for this project. When the repository is connected to the project, it also becomes the report's corrected repo selection, so restoring the report re-researches against it.
     * @minLength 1
     * @maxLength 140
     */
    corrected_repository?: string
    /**
     * Optional, only honored when state is 'potential'. Number of additional signals the report must accumulate before it is re-promoted into the pipeline — effectively snoozing it until then. Omit to let the report re-enter the pipeline on the next matching signal.
     * @minimum 1
     * @maximum 100000
     */
    snooze_for?: number
    /**
     * Report ids to transition to `state` in one call (1–100). Duplicates are de-duplicated; each id is processed independently so one disallowed transition does not block the rest. `dismissal_reason`, `dismissal_note`, `corrected_repository` and `snooze_for` apply to every id.
     * @maxItems 100
     */
    ids: string[]
}

export interface SignalReportBulkStateResultApi {
    /** The report id this result refers to. */
    id: string
    /** One of: transitioned, skipped, failed, not_found. transitioned: the state change was applied. skipped: the transition was not allowed from the report's current status (a 409 on the single-report endpoint). failed: the request data was invalid for this report. not_found: no report with this id is visible to you. */
    outcome: string
    /**
     * The report's status after the transition. Present only when outcome is 'transitioned'.
     * @nullable
     */
    status?: string | null
    /**
     * Human-readable explanation for non-transitioned outcomes (skipped / failed / not_found).
     * @nullable
     */
    detail?: string | null
}

export interface SignalReportBulkStateResponseApi {
    /** One result per requested id, in request order (after de-duplication). */
    results: SignalReportBulkStateResultApi[]
    /** Number of reports the call accepted. A report that already had the requested state counts here too, because a repeat dismiss or resolve still records its feedback. */
    transitioned_count: number
    /** Number of reports whose transition was not allowed. */
    skipped_count: number
    /** Number of reports that failed on invalid request data. */
    failed_count: number
    /** Number of requested ids not visible to the caller. */
    not_found_count: number
}

export interface SignalReportBulkClaimRequestApi {
    /**
     * Report ids to claim for the caller in one call (1–100). Duplicates are de-duplicated. Each id is claimed independently, so a report that cannot be claimed does not block the rest.
     * @minItems 1
     * @maxItems 100
     */
    ids: string[]
    /** Take over a report that an agent or an internal task holds. A report that a person holds directly is never taken over and comes back as a conflict. */
    takeover_agent_claims?: boolean
}

export interface SignalReportBulkClaimResultApi {
    /** The report id this result refers to. */
    id: string
    /** One of: claimed, conflict, not_found. claimed: the caller holds the claim, including when it already did. conflict: the claim was refused, because someone else holds the report or its status does not allow a claim (a 409 on the single-report endpoint). not_found: no report with this id is visible to you. */
    outcome: string
    /**
     * Human-readable explanation for a conflict or not_found outcome.
     * @nullable
     */
    detail?: string | null
}

export interface SignalReportBulkClaimResponseApi {
    /** One result per requested id, in request order (after de-duplication). */
    results: SignalReportBulkClaimResultApi[]
    /** Number of reports the caller now holds. */
    claimed_count: number
    /** Number of reports whose claim was refused. */
    conflict_count: number
    /** Number of requested ids not visible to the caller. */
    not_found_count: number
}

export interface SignalReportErrorTrackingIssueResponseApi {
    /** Ids of the inbox reports that reference the issue, most recently updated first, at most 10. A report references the issue when its signals came from the issue, when a scout cited the issue as evidence, or when its evidence or summary links the issue. Read one with inbox-reports-retrieve. An empty list means no report references the issue. */
    report_ids: string[]
}

/**
 * * `ready` - ready
 * * `unavailable` - unavailable
 */
export type PersonalRankingStatusEnumApi =
    (typeof PersonalRankingStatusEnumApi)[keyof typeof PersonalRankingStatusEnumApi]

export const PersonalRankingStatusEnumApi = {
    Ready: 'ready',
    Unavailable: 'unavailable',
} as const

/**
 * * `top` - top
 * * `worth_a_look` - worth_a_look
 * * `later` - later
 */
export type PersonalRankingTierEnumApi = (typeof PersonalRankingTierEnumApi)[keyof typeof PersonalRankingTierEnumApi]

export const PersonalRankingTierEnumApi = {
    Top: 'top',
    WorthALook: 'worth_a_look',
    Later: 'later',
} as const

/**
 * * `suggested_reviewer` - suggested_reviewer
 * * `claimed` - claimed
 * * `waiting_on_input` - waiting_on_input
 */
export type PersonalRankingNeedsYouEnumApi =
    (typeof PersonalRankingNeedsYouEnumApi)[keyof typeof PersonalRankingNeedsYouEnumApi]

export const PersonalRankingNeedsYouEnumApi = {
    SuggestedReviewer: 'suggested_reviewer',
    Claimed: 'claimed',
    WaitingOnInput: 'waiting_on_input',
} as const

export interface PersonalRankingMatchedApi {
    /**
     * The theme of your activity summary that the report matches, or null.
     * @nullable
     */
    theme: string | null
    /** Why the report needs you: you are a suggested reviewer, you claimed it, or it waits on your input. */
    needs_you: PersonalRankingNeedsYouEnumApi[]
}

/**
 * * `llm` - llm
 * * `model` - model
 */
export type PersonalRankingRankedByEnumApi =
    (typeof PersonalRankingRankedByEnumApi)[keyof typeof PersonalRankingRankedByEnumApi]

export const PersonalRankingRankedByEnumApi = {
    Llm: 'llm',
    Model: 'model',
} as const

export interface PersonalRankingReportApi {
    /** The report id. Pass it to inbox-reports-retrieve for the full report. */
    id: string
    /** The report title. */
    title: string
    /** The report status.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
    /** The report priority, P0 to P4, or null.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority: AutonomyPriorityEnumApi | null
    /** The state of the report's implementation pull request, or null when it has none.
     *
     * * `unknown` - Unknown
     * * `draft` - Draft
     * * `open` - Open
     * * `closed` - Closed
     * * `merged` - Merged */
    implementation_pr_state: SignalReportAssignmentPrStateEnumApi | null
    /** The ranking model's predictions for the report. */
    ranking: ReportRankingApi
}

export interface PersonalRankingEntryApi {
    /** The position in your list. 1 is the first. */
    rank: number
    /** top, worth_a_look or later.
     *
     * * `top` - top
     * * `worth_a_look` - worth_a_look
     * * `later` - later */
    tier: PersonalRankingTierEnumApi
    /** Why the report has this place in your list. */
    reason: string
    /**
     * A suggested next step for the top entries. Null for the others.
     * @nullable
     */
    next_step: string | null
    /** What in your work the report matches. */
    matched: PersonalRankingMatchedApi
    /** llm: the language model placed the report. model: it kept its place in the inbox order.
     *
     * * `llm` - llm
     * * `model` - model */
    ranked_by: PersonalRankingRankedByEnumApi
    /** A compact view of the report. */
    report: PersonalRankingReportApi
}

export interface PersonalRankingFoldApi {
    /** The report that the list leaves out. */
    report_id: string
    /** The report in the list that covers the same work. */
    into_report_id: string
    /** Why the two reports are about the same work. */
    reason: string
}

export interface PersonalRankingApi {
    /** ready: the list is in `results`. unavailable: personal ranking is off now, and `results` is empty.
     *
     * * `ready` - ready
     * * `unavailable` - unavailable */
    status: PersonalRankingStatusEnumApi
    /** True when the language model ranked the list with your activity summary. False when you have no summary yet or the build fell back to the inbox order. */
    personalized: boolean
    /** True when the list is a stored one. False when it is the inbox order fallback or the new list that `wait_seconds` waited for. */
    cached: boolean
    /** True when the list does not match your current inbox or focus. When `building` is true, a newer list is on the way. Otherwise a report in the list changed since the build, and the next scheduled build updates it. Pass `refresh` for a new list now. */
    stale: boolean
    /** True when a new list is being built in the background. Call again in a few seconds, or pass `wait_seconds`, to get it. */
    building: boolean
    /**
     * Why the list is in inbox order and not ranked by the language model. building: no list is stored yet and one is being built. rate_limited: no list is stored yet and a build limit was reached, either yours or the shared daily one. build_failed: no list is stored yet and the build could not start. no_activity_summary: you have no activity summary yet, so the model did not rank the list. llm_error, timeout, malformed_output, truncated_output, no_candidates or ai_not_approved: the stored build fell back. Null when the model ranked it.
     * @nullable
     */
    fallback_reason: string | null
    /**
     * When the list was built.
     * @nullable
     */
    generated_at: string | null
    /**
     * When a build or a check last compared the list with your full inbox. The list is current as at this time. Null when no list is stored.
     * @nullable
     */
    checked_at: string | null
    /**
     * How long the model call of the build took, in ms. Null when there was no model call.
     * @nullable
     */
    latency_ms: number | null
    /**
     * The version of your activity summary that the build read, or null.
     * @nullable
     */
    activity_summary_version: number | null
    /** How many reports the build considered. */
    candidates_considered: number
    /** How many reports the stored list ranks. `results` holds at most `limit` of them. */
    ranked_count: number
    /** Your reports, best first. A report that left your inbox since the build, for example a resolved one, is left out. */
    results: PersonalRankingEntryApi[]
    /** Reports the list leaves out because another report in it covers the same work. */
    folded: PersonalRankingFoldApi[]
}

export interface SignalReportForYouCountApi {
    /** Reports in the requesting person's own inbox: the total a list request with `view=for_you` returns. Cached for a few minutes, so it can trail the list. */
    count: number
}

/**
 * * `passing` - Passing
 * * `failing` - Failing
 * * `pending` - Pending
 * * `none` - No checks
 */
export type PullRequestCiStatusEnumApi = (typeof PullRequestCiStatusEnumApi)[keyof typeof PullRequestCiStatusEnumApi]

export const PullRequestCiStatusEnumApi = {
    Passing: 'passing',
    Failing: 'failing',
    Pending: 'pending',
    None: 'none',
} as const

/**
 * The CI rollup of one report's implementation pull request.
 */
export interface PullRequestCiStatusApi {
    /** Report whose implementation pull request this status describes. */
    readonly report_id: string
    /** Rollup of the pull request's checks on its head commit: 'passing' (nothing failed), 'failing', 'pending' (checks are still running), or 'none' (the head commit has no checks).
     *
     * * `passing` - Passing
     * * `failing` - Failing
     * * `pending` - Pending
     * * `none` - No checks */
    readonly ci_status: PullRequestCiStatusEnumApi
}

/**
 * Response for the batch PR CI status endpoint, for painting CI state onto a list of reports.
 */
export interface PullRequestCiStatusesResponseApi {
    /** One entry per requested report whose CI state resolved. Reports without an open implementation pull request, and reports GitHub could not answer for, are left out. */
    readonly statuses: readonly PullRequestCiStatusApi[]
}

/**
 * * `scored` - scored
 * * `unscored` - unscored
 * * `not_available` - not_available
 */
export type RankingOutcomesStatusEnumApi =
    (typeof RankingOutcomesStatusEnumApi)[keyof typeof RankingOutcomesStatusEnumApi]

export const RankingOutcomesStatusEnumApi = {
    Scored: 'scored',
    Unscored: 'unscored',
    NotAvailable: 'not_available',
} as const

export interface RankingOutcomeInfoApi {
    /** Name of the outcome in the `ranking` field's predictions.
     *
     * * `open` - Open
     * * `action` - Action
     * * `fix` - Fix */
    outcome: RankingOutcomeEnumApi
    /** Short label the inbox shows for the outcome. */
    label: string
    /** What the outcome predicts, in one sentence. */
    description: string
    /**
     * Days after scoring within which the outcome counts. Null when the served model did not save it.
     * @nullable
     */
    horizon_days: number | null
    /**
     * Name of the report set the outcome was trained on. Null when the served model did not save it.
     * @nullable
     */
    cohort: string | null
    /**
     * The outcome's base rate: a report's lift is its probability divided by this value. Null when the served model has no saved base rate for the outcome.
     * @nullable
     */
    base_rate: number | null
    /** True when the training run could read the outcome's holdout AUC. Treat other outcomes with caution. */
    readable: boolean
}

export interface RankingOutcomesResponseApi {
    /** scored: the served model has scored reports in this project. unscored: no readable score yet. not_available: you cannot see the ranking model's output.
     *
     * * `scored` - scored
     * * `unscored` - unscored
     * * `not_available` - not_available */
    status: RankingOutcomesStatusEnumApi
    /**
     * Key of the served model, as `<model_name>@<model_version>`, from the project's latest score.
     * @nullable
     */
    model: string | null
    /** One entry per public outcome, in the inbox order. */
    outcomes: RankingOutcomeInfoApi[]
}

export interface ReportReadStateRequestApi {
    /**
     * Reports to read or update, limited to the current project.
     * @maxItems 100
     */
    report_ids: string[]
    /** Set these reports read or unread for the current user. Omit to read their state. */
    read?: boolean
}

/**
 * Read state keyed by report UUID.
 */
export type ReportReadStateResponseApiStates = { [key: string]: boolean }

export interface ReportReadStateResponseApi {
    /** Read state keyed by report UUID. */
    states: ReportReadStateResponseApiStates
}

export interface SignalReportMetricRefreshRequestApi {
    /**
     * Reports on screen, in display order. Each report's row metric is refreshed before any report's supporting metrics. At most 20 ids per call.
     * @minItems 1
     * @maxItems 20
     */
    report_ids: string[]
}

export interface SignalReportMetricSnapshotsApi {
    /** Report id. */
    readonly id: string
    /** The report's metrics with their current snapshots, in display order. */
    readonly metrics: readonly ReportMetricListApi[]
}

export interface SignalReportMetricRefreshResponseApi {
    /** One entry per requested report the caller can read whose status is ready or pending_input, in request order. A report in any other status has no entry. A metric whose snapshot was fresh, whose query failed, or whose budget ran out keeps its previous snapshot; merge by metric_id. */
    readonly reports: readonly SignalReportMetricSnapshotsApi[]
}

export interface SignalReportRefundSummaryResponseApi {
    /** Number of credited-path refunds across the whole organization whose refunded PR run falls in the current billing period. Excluded-path refunds never reach billing usage, so they are deliberately absent. */
    credited_refund_count: number
    /** Total signals credits those refunds returned (1 credit = $0.01). Divide by the flat per-PR charge to get the number of PRs to subtract from billing usage. */
    credited_credits: number
    /** The organization's live billable signals credits for the current billing period, computed by the same rules as the nightly usage report — including PRs created today that billing hasn't recorded yet, and already excluding refund-excluded and billing-exempt reports. Take the max of this and billing's recorded usage for a live PR count that reacts to new PRs and same-day refunds immediately. */
    period_billable_credits: number
    /** Whether autonomous PR generation is currently paused for this project because the organization is over its self-driving credits quota. Read from the quota limiter, so it reflects the same state the pipeline gates enforce. */
    quota_limited: boolean
}

/**
 * * `keyword` - Keyword
 * * `semantic` - Semantic
 */
export type ReportMatchKindEnumApi = (typeof ReportMatchKindEnumApi)[keyof typeof ReportMatchKindEnumApi]

export const ReportMatchKindEnumApi = {
    Keyword: 'keyword',
    Semantic: 'semantic',
} as const

export interface SignalReportSearchHitApi {
    /** The report id. Pass it to inbox-reports-retrieve for the full report. */
    id: string
    /**
     * The report title.
     * @nullable
     */
    title: string | null
    /** The report status.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    status: SignalReportStatusEnumApi
    /** The report priority, P0 to P4, or null.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority: AutonomyPriorityEnumApi | null
    /** When the report last changed. */
    updated_at: string
    /** A short excerpt of the summary, around the first query word it holds, or the summary's opening when it holds none. */
    summary_snippet: string
    /**
     * The reason code from the latest dismissal of the report, or null.
     * @nullable
     */
    dismissal_reason: string | null
    /**
     * The note a person wrote with the latest dismissal, or null.
     * @nullable
     */
    dismissal_note: string | null
    /** How the report matched: `keyword`, `semantic`, or both. */
    match_kinds: ReportMatchKindEnumApi[]
    /** The reciprocal rank fusion score. Higher is a better match. Compare it only within one response. */
    score: number
}

export interface SignalReportSearchResponseApi {
    /** The matching reports, best match first. */
    results: SignalReportSearchHitApi[]
    /** False when the results come from keywords only: a `keyword` search, or a `hybrid` search whose semantic search failed. */
    semantic_available: boolean
}

export interface SignalReportSectionCountsApi {
    /** Ready reports with an implementation pull request. */
    pull_requests: number
    /** Ready reports without an implementation pull request. */
    reports: number
}

export interface SignalReportSourceMetadataRequestApi {
    /**
     * Reports to describe. At most 100 ids per call.
     * @minItems 1
     * @maxItems 100
     */
    report_ids: string[]
}

export interface SignalReportSourceMetadataApi {
    /** Report id. */
    readonly id: string
    /** Distinct source products contributing signals to this report. Empty when it has none yet. */
    readonly source_products: readonly string[]
    /**
     * skill_name slug of the scout that authored this report, when scout-authored; null otherwise.
     * @nullable
     */
    readonly scout_name: string | null
}

export interface SignalReportSourceMetadataResponseApi {
    /** One entry per requested id, in request order, duplicates removed. An id with no signals in this project, including one that is not a report here, gets empty values. */
    readonly reports: readonly SignalReportSourceMetadataApi[]
}

export interface SignalReportTagOptionsApi {
    /** The team's most-used report tags, most-used first, counted over its newest reports. Empty when no report has tags. */
    tags: string[]
}

/**
 * * `active` - Active
 * * `revoked` - Revoked
 */
export type SignalReviewerExclusionStatusEnumApi =
    (typeof SignalReviewerExclusionStatusEnumApi)[keyof typeof SignalReviewerExclusionStatusEnumApi]

export const SignalReviewerExclusionStatusEnumApi = {
    Active: 'active',
    Revoked: 'revoked',
} as const

export interface ReviewerExclusionApi {
    /** Identifier of the instruction. */
    readonly id: string
    /** Repository in `owner/name` form that the instruction covers. Empty covers every one. */
    readonly repository: string
    /** Path inside the repository that the instruction covers. Empty covers the repository. */
    readonly path_prefix: string
    /** Why the member stays off this area. */
    readonly instruction: string
    /** `active` instructions apply to automatic reviewer selection. `revoked` instructions do not.
     *
     * * `active` - Active
     * * `revoked` - Revoked */
    readonly status: SignalReviewerExclusionStatusEnumApi
    /** Increases by one at each change. */
    readonly revision: number
    /** When the member saved the instruction. */
    readonly created_at: string
    /** When the instruction last changed. */
    readonly updated_at: string
}

export interface ReviewerExclusionCreateApi {
    /**
     * Repository in `owner/name` form. Leave empty to cover every repository.
     * @maxLength 200
     */
    repository?: string
    /**
     * Path inside the repository, such as `src/billing`. Needs a repository.
     * @maxLength 500
     */
    path_prefix?: string
    /**
     * Why you stay off this area, for the people who read it later.
     * @maxLength 2000
     */
    instruction: string
    /** Optional report to take you off first. The report removal and the instruction save are separate steps. */
    report_id?: string
}

export interface ReviewerExclusionCreateResultApi {
    /** True only when the instruction is saved. Only then does it keep you off automatic selection. */
    instruction_saved: boolean
    /**
     * True when the report removal succeeded. Null when no report was given.
     * @nullable
     */
    report_removed: boolean | null
    /** The saved instruction, or null. */
    exclusion: ReviewerExclusionApi | null
    /** What happened, and what to do next. */
    detail: string
}

export interface ReviewerExclusionErrorApi {
    /** Why the request failed. */
    detail: string
}

export interface PatchedReviewerExclusionUpdateApi {
    /**
     * Repository in `owner/name` form. Leave empty to cover every repository.
     * @maxLength 200
     */
    repository?: string
    /**
     * Path inside the repository, such as `src/billing`. Needs a repository.
     * @maxLength 500
     */
    path_prefix?: string
    /**
     * New text for the instruction.
     * @maxLength 2000
     */
    instruction?: string
}

export interface LLMSkillFileInputApi {
    /**
     * File path relative to skill root, e.g. 'scripts/setup.sh' or 'references/guide.md'.
     * @maxLength 500
     */
    path: string
    /** Text content of the file. */
    content: string
    /**
     * MIME type of the file content.
     * @maxLength 100
     */
    content_type?: string
}

/**
 * * `read_only` - Read only
 * * `support_notes` - Support notes
 */
export type ToolPresetEnumApi = (typeof ToolPresetEnumApi)[keyof typeof ToolPresetEnumApi]

export const ToolPresetEnumApi = {
    ReadOnly: 'read_only',
    SupportNotes: 'support_notes',
} as const

export interface SignalScoutSlackDestinationApi {
    /**
     * ID of the Slack integration whose bot posts this scout's findings and reports.
     * @minimum 1
     */
    integration_id: number
    /**
     * Slack channel target in the channel picker's `channel_id|#channel-name` format. Null while choosing a channel; no messages are sent until a channel or user is set.
     * @maxLength 255
     * @nullable
     */
    channel?: string | null
    /**
     * Slack members to send output to as direct messages, each in `member_id|@display-name` format (a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the PostHog app; at most 5. Set either this or `channel`, not both. Useful for personal scouts where a DM beats a channel.
     * @minItems 1
     * @maxItems 5
     * @nullable
     * @items.maxLength 255
     * @items.pattern ^[UW][A-Z0-9]{4,}\s*(\|.*)?$
     */
    users?: string[] | null
    /** When true, post a report as a thread: a short lead in the channel and the rest split into replies at the summary's section labels, which can be Markdown headings or bold labels. Keeps a long summary from being clipped at Slack's section limit. On by default; set it false to post a single message, which can truncate a long summary. It does not change how findings post. */
    thread_reports?: boolean
}

export interface SignalScoutWebhookDestinationApi {
    /** Id of the CDP destination delivering this scout's reports. Set by the product that provisioned it, so it can find that destination again to update or remove it. */
    hog_function_id: string
}

export interface SignalScoutOutputDestinationsApi {
    /** Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery. */
    slack?: SignalScoutSlackDestinationApi | null
    /** The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle. */
    webhook?: SignalScoutWebhookDestinationApi | null
    /** Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value. */
    inbox?: boolean
}

/**
 * * `trusted` - Trusted domains only
 * * `full` - Full
 */
export type SignalScoutConfigNetworkAccessEnumApi =
    (typeof SignalScoutConfigNetworkAccessEnumApi)[keyof typeof SignalScoutConfigNetworkAccessEnumApi]

export const SignalScoutConfigNetworkAccessEnumApi = {
    Trusted: 'trusted',
    Full: 'full',
} as const

/**
 * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
 * @nullable
 */
export type SignalScoutConfigOptionsApiStructuredOutputSchema = { [key: string]: unknown } | null

/**
 * Schedule, enablement, and delivery options accepted while creating a scout.
 */
export interface SignalScoutConfigOptionsApi {
    /**
     * Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it.
     * @maxLength 200
     * @nullable
     */
    model?: string | null
    /**
     * ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    custom_image_id?: string | null
    /**
     * Free-form labels for grouping the fleet, e.g. `["revenue", "on-call"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
     * @nullable
     */
    structured_output_schema?: SignalScoutConfigOptionsApiStructuredOutputSchema
    /**
     * MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run.
     * @maxItems 100
     */
    mcp_gateway_server_ids?: string[]
    /**
     * GitHub repositories this scout clones into its sandbox, each in `organization/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run.
     * @maxItems 17
     */
    write_scopes?: string[]
    /**
     * Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run.
     * @maxItems 2
     */
    report_actions?: string[]
    /**
     * Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it.
     * @minimum 0
     * @maximum 20
     */
    max_report_actions_per_day?: number
    /**
     * Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.
     * @minimum 0
     * @maximum 32767
     * @nullable
     */
    max_messages_per_day?: number | null
    /** Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker. */
    lifecycle_locked?: boolean
    /**
     * Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.
     * @nullable
     */
    allowed_mcp_tools?: string[] | null
    /** Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.
     *
     * * `read_only` - Read only
     * * `support_notes` - Support notes */
    tool_preset?: ToolPresetEnumApi
    /**
     * Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 * {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`.
     * @maxLength 10000
     * @nullable
     */
    precheck_query?: string | null
    /** Whether this scout runs on its schedule. Defaults to true. */
    enabled?: boolean
    /** Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. Defaults to true. */
    emit?: boolean
    /**
     * Minutes between runs (30–43200). Defaults to 1440 (every 24 hours).
     * @minimum 30
     * @maximum 43200
     */
    run_interval_minutes?: number
    /** Destinations that receive each finding or report this scout emits. Empty by default. */
    output_destinations?: SignalScoutOutputDestinationsApi
    /** What the scout's sandbox can reach over the network while it runs. Defaults to `trusted`, the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers.
     *
     * * `trusted` - Trusted domains only
     * * `full` - Full */
    network_access?: SignalScoutConfigNetworkAccessEnumApi
    /** Exempt this scout from the inactivity pause, which otherwise switches off a scout that goes a fortnight without surfacing anything anyone engages with. Set it on watchdog scouts whose value is staying quiet. Defaults to false. */
    auto_pause_exempt?: boolean
    /**
     * Optional five-field cron expression, e.g. '30 9 * * *' (daily at 09:30), '0 9,17 * * *' (twice daily), or '0 9 * * 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart.
     * @maxLength 100
     * @nullable
     */
    run_cron_schedule?: string | null
}

/**
 * Create a runnable custom scout and its config in one atomic request.
 */
export interface SignalScoutCreateApi {
    /**
     * Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead.
     * @maxLength 200
     */
    display_name?: string
    /**
     * Optional skill name for the scout — its permanent identifier, containing only lowercase letters, numbers, and hyphens. Omit it and one is generated from `display_name` (`My APM scout` becomes `my-apm-scout`), with a numeric suffix when that name is taken. Pass it to pick the identifier yourself, or to keep a client written before display names working unchanged. The `signals-scout-` prefix is optional.
     * @maxLength 64
     */
    name?: string
    /**
     * Short description of the signal or behavior this scout investigates.
     * @maxLength 1024
     */
    description: string
    /** Complete markdown prompt executed on every scout run. Include any project-specific signal names, thresholds, investigation steps, and report criteria here. */
    body: string
    /** Optional reference files bundled with the scout prompt. */
    files?: LLMSkillFileInputApi[]
    /** Optional schedule, enablement, dry-run posture, and delivery settings. Defaults to an enabled, emitting scout on the daily interval with no external destination. */
    config?: SignalScoutConfigOptionsApi
    /**
     * Optional id of the suggestion this scout was created from. The suggestion then stops being offered on this project. An id this project's batch does not hold is ignored.
     * @maxLength 64
     */
    suggestion_id?: string
}

export interface SignalScoutSkillSummaryApi {
    readonly id: string
    readonly name: string
    readonly description: string
    readonly version: number
    /** Server-managed report tools granted to this scout. */
    readonly allowed_tools: readonly string[]
}

export type ScoutRoleEnumApi = (typeof ScoutRoleEnumApi)[keyof typeof ScoutRoleEnumApi]

export const ScoutRoleEnumApi = {
    Specialist: 'specialist',
    Operational: 'operational',
} as const

export type ScoutRunBillingEnumApi = (typeof ScoutRunBillingEnumApi)[keyof typeof ScoutRunBillingEnumApi]

export const ScoutRunBillingEnumApi = {
    Included: 'included',
    Billed: 'billed',
} as const

/**
 * * `announced` - announced
 * * `retired` - retired
 */
export type ScoutDeprecationPhaseEnumApi =
    (typeof ScoutDeprecationPhaseEnumApi)[keyof typeof ScoutDeprecationPhaseEnumApi]

export const ScoutDeprecationPhaseEnumApi = {
    Announced: 'announced',
    Retired: 'retired',
} as const

/**
 * What PostHog has said about retiring this scout, for the chip and the banner to render.
 */
export interface ScoutDeprecationApi {
    /** How far the retirement has got: `announced` while the scout still runs, `retired` once its sunset has passed. A retired scout is paused and does not run again.
     *
     * * `announced` - announced
     * * `retired` - retired */
    phase: ScoutDeprecationPhaseEnumApi
    /** Why PostHog is retiring the scout, written to be shown to a person as-is. */
    reason: string
    /** Skill name of the scout that takes over, or blank when nothing replaces it. */
    superseded_by: string
    /**
     * When the scout stops running. Null means the next fleet reconcile retires it.
     * @nullable
     */
    sunset_at: string | null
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
 * * `active` - Active
 * * `pending_pause` - Pending pause
 * * `paused_by_system` - Paused by system
 * * `paused_by_user` - Paused by user
 */
export type SignalScoutConfigStatusEnumApi =
    (typeof SignalScoutConfigStatusEnumApi)[keyof typeof SignalScoutConfigStatusEnumApi]

export const SignalScoutConfigStatusEnumApi = {
    Active: 'active',
    PendingPause: 'pending_pause',
    PausedBySystem: 'paused_by_system',
    PausedByUser: 'paused_by_user',
} as const

/**
 * * `no_output` - No output
 * * `ignored` - Ignored
 * * `repeated_failures` - Repeated failures
 * * `trial_scout_limit` - Free trial scout limit
 * * `retired` - Retired
 * * `background_removed` - Background removed
 */
export type SignalScoutConfigPauseReasonEnumApi =
    (typeof SignalScoutConfigPauseReasonEnumApi)[keyof typeof SignalScoutConfigPauseReasonEnumApi]

export const SignalScoutConfigPauseReasonEnumApi = {
    NoOutput: 'no_output',
    Ignored: 'ignored',
    RepeatedFailures: 'repeated_failures',
    TrialScoutLimit: 'trial_scout_limit',
    Retired: 'retired',
    BackgroundRemoved: 'background_removed',
} as const

/**
 * * `team` - Team
 * * `background` - Background
 */
export type SignalScoutConfigManagedByEnumApi =
    (typeof SignalScoutConfigManagedByEnumApi)[keyof typeof SignalScoutConfigManagedByEnumApi]

export const SignalScoutConfigManagedByEnumApi = {
    Team: 'team',
    Background: 'background',
} as const

/**
 * * `slack_dm` - Slack direct message
 * * `slack_channel` - Slack channel
 */
export type SignalScoutMessageDeliveryTargetTypeEnumApi =
    (typeof SignalScoutMessageDeliveryTargetTypeEnumApi)[keyof typeof SignalScoutMessageDeliveryTargetTypeEnumApi]

export const SignalScoutMessageDeliveryTargetTypeEnumApi = {
    SlackDm: 'slack_dm',
    SlackChannel: 'slack_channel',
} as const

export interface SignalScoutMessageTargetApi {
    type: SignalScoutMessageDeliveryTargetTypeEnumApi
    /**
     * Slack member ID, for `slack_dm`.
     * @maxLength 255
     */
    user?: string
    /**
     * Slack channel ID, for `slack_channel`. Never a shared channel.
     * @maxLength 255
     */
    channel?: string
}

export interface SignalScoutMessageRouteApi {
    /**
     * Slug the scout names to send on this route.
     * @maxLength 64
     * @pattern ^[a-z0-9]+(?:-[a-z0-9]+)*$
     */
    key: string
    /**
     * When the scout should send, shown in its run prompt.
     * @maxLength 300
     */
    when: string
    /**
     * @minItems 1
     * @maxItems 5
     */
    to: SignalScoutMessageTargetApi[]
}

/**
 * Output destinations plus message routes. Only the config create and update paths take routes, so the
 * scout and source-product create tools keep their schemas small.
 */
export interface SignalScoutRoutedOutputDestinationsApi {
    /** Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery. */
    slack?: SignalScoutSlackDestinationApi | null
    /** The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle. */
    webhook?: SignalScoutWebhookDestinationApi | null
    /** Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value. */
    inbox?: boolean
    /**
     * Routes the scout may message on, through `slack.integration_id`. Omit to keep, `[]` to clear.
     * @maxItems 10
     */
    messages?: SignalScoutMessageRouteApi[]
}

/**
 * * `day` - Day
 * * `week` - Week
 * * `month` - Month
 */
export type CalendarUnitEnumApi = (typeof CalendarUnitEnumApi)[keyof typeof CalendarUnitEnumApi]

export const CalendarUnitEnumApi = {
    Day: 'day',
    Week: 'week',
    Month: 'month',
} as const

export type ScoutPrecheckQuerySourceEnumApi =
    (typeof ScoutPrecheckQuerySourceEnumApi)[keyof typeof ScoutPrecheckQuerySourceEnumApi]

export const ScoutPrecheckQuerySourceEnumApi = {
    Config: 'config',
    SkillDefault: 'skill_default',
    Off: 'off',
} as const

/**
 * * `run` - Run
 * * `skip` - Skip
 * * `error` - Error
 */
export type SignalScoutConfigPrecheckOutcomeEnumApi =
    (typeof SignalScoutConfigPrecheckOutcomeEnumApi)[keyof typeof SignalScoutConfigPrecheckOutcomeEnumApi]

export const SignalScoutConfigPrecheckOutcomeEnumApi = {
    Run: 'run',
    Skip: 'skip',
    Error: 'error',
} as const

/**
 * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
 * @nullable
 */
export type SignalScoutConfigApiStructuredOutputSchema = { [key: string]: unknown } | null

/**
 * Read shape for a per-(team, skill) scout config.
 *
 * One row per scout skill on the team. The coordinator auto-creates a row
 * when it discovers a scout skill; this serializer lets agents tune the row.
 */
export interface SignalScoutConfigApi {
    readonly id: string
    /** The skill this config controls as a scout. Set at creation, not editable. */
    readonly skill_name: string
    /** Human-readable summary of what this scout investigates, sourced from the scout skill's `description` metadata. Use it for a quick steer on the scout's focus without loading the full skill body. Empty if the skill is not currently present on the team or carries no description. */
    readonly description: string
    /**
     * Name shown in the UI. Does not change the skill name. Leave blank to use the default name.
     * @maxLength 200
     */
    display_name?: string
    /** Where this scout came from: `canonical` for a scout PostHog ships and maintains (seeded from `products/signals/skills/`), or `custom` for one a team hand-authored on this project. Use it to badge built-in vs custom scouts instead of a hardcoded name list. Defaults to `custom` if the skill is not currently present on the team. */
    readonly scout_origin: ScoutOriginEnumApi
    /** What this scout is to the harness: `specialist` for one that watches a product surface, or `operational` for one PostHog ships to watch the self-driving system itself. An operational scout is exempt from the inactivity sweep and from the enabled-scout cap, and is not a scout a project should delete. Always `specialist` for a custom scout. */
    readonly scout_role: ScoutRoleEnumApi
    /** Whether this scout's runs cost the project credits: `included` for a scout PostHog runs at no charge, or `billed` for one whose runs are charged. A scout is `included` when it is a PostHog system scout, such as an operational one, and the project has not edited it. Editing an `included` scout makes it `billed`, like a custom scout. Pausing an `included` scout saves the project nothing, so do not pause one to cut cost. */
    readonly run_billing: ScoutRunBillingEnumApi
    /** Set when PostHog is retiring this scout, and null otherwise. Carries the phase, the reason to show, what replaces the scout, and when it stops running. Only a canonical scout the project has not edited is ever marked: a project's own copy keeps running and reads as null. */
    readonly deprecation: ScoutDeprecationApi | null
    /** Who answers for this scout, seed-creator first. Ownership is recorded on the scout's skill rather than on this config, so editing the skill or toggling the scout leaves it unchanged. Reports the scout files suggest these people as reviewers. Prefer this over `created_by`-style fields, which only say who last flipped a switch. Empty when nobody owns the scout, when the owners are no longer members with access to the project, or when the caller is a scout sandbox token: owners are member PII, and a scout reads them through the skill API instead. */
    readonly owners: readonly UserBasicApi[]
    /** Whether this scout runs on its schedule. Disabled scouts are skipped by the coordinator. Derived from `status`: true for `active` and `pending_pause`, false for the paused statuses. */
    readonly enabled: boolean
    /** Lifecycle status. `active`: runs on its schedule. `pending_pause`: still running, but flagged by the system to pause soon unless something changes (any config edit clears it). `paused_by_system`: paused automatically, see `pause_reason`; set `enabled=true` to resume. `paused_by_user`: switched off by a person and never resumed automatically.
     *
     * * `active` - Active
     * * `pending_pause` - Pending pause
     * * `paused_by_system` - Paused by system
     * * `paused_by_user` - Paused by user */
    readonly status: SignalScoutConfigStatusEnumApi
    /** Why the system paused (or warned) this scout: `no_output` (it emitted nothing over the evaluation window), `ignored` (no person engaged with its reports — no view, rating, note, dismissal, or resolution), `repeated_failures` (consecutive failed runs), `retired` (PostHog retired the scout), or `background_removed` (the background lane stopped managing the scout). Null unless `status` is `pending_pause` or `paused_by_system`.
     *
     * * `no_output` - No output
     * * `ignored` - Ignored
     * * `repeated_failures` - Repeated failures
     * * `trial_scout_limit` - Free trial scout limit
     * * `retired` - Retired
     * * `background_removed` - Background removed */
    readonly pause_reason: SignalScoutConfigPauseReasonEnumApi | null
    /** Who controls this scout now. `team`: a person set it up or has changed it. `background`: PostHog runs it in the background and no person has edited it yet. Any edit through this API changes `background` to `team`.
     *
     * * `team` - Team
     * * `background` - Background */
    readonly managed_by: SignalScoutConfigManagedByEnumApi
    /** Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. */
    readonly emit: boolean
    /**
     * Minutes between runs (30–43200). The scout runs once this interval has elapsed since its last run.
     * @minimum 30
     * @maximum 43200
     */
    readonly run_interval_minutes: number
    /**
     * Optional five-field cron expression evaluated in the project timezone, e.g. '30 9 * * *'. Takes precedence over `run_interval_minutes` when set. Null means the rolling interval schedule.
     * @nullable
     */
    readonly run_cron_schedule: string | null
    /** Destinations that receive each finding or report this scout emits. Empty when none is configured. */
    readonly output_destinations: SignalScoutRoutedOutputDestinationsApi
    /**
     * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
     * @nullable
     */
    readonly structured_output_schema: SignalScoutConfigApiStructuredOutputSchema
    /** What the scout's sandbox can reach over the network while it runs. `trusted` (the default) restricts runs to the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). `full` lets the scout reach any site, for skills that read external sources such as documentation or papers.
     *
     * * `trusted` - Trusted domains only
     * * `full` - Full */
    readonly network_access: SignalScoutConfigNetworkAccessEnumApi
    /**
     * Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it.
     * @nullable
     */
    readonly model: string | null
    /**
     * ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    readonly custom_image_id: string | null
    /**
     * MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run.
     * @maxItems 100
     */
    readonly mcp_gateway_server_ids: readonly string[]
    /**
     * GitHub repositories this scout clones into its sandbox, each in `organization/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run.
     * @maxItems 17
     */
    readonly write_scopes: readonly string[]
    /**
     * Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run.
     * @maxItems 2
     */
    readonly report_actions: readonly string[]
    /**
     * Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it.
     * @minimum 0
     * @maximum 20
     */
    readonly max_report_actions_per_day: number
    /**
     * Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.
     * @nullable
     */
    readonly max_messages_per_day: number | null
    /** The message limit this scout's runs apply in any 24 hours: `max_messages_per_day`, or the project default when it is null, capped at the project's ceiling. */
    readonly message_cap: number
    /** The project default message limit, which applies while `max_messages_per_day` is null. */
    readonly message_cap_default: number
    /** The highest `max_messages_per_day` this project allows. */
    readonly message_cap_ceiling: number
    /**
     * The most this scout may spend in its window, in USD. Null means no limit. The limit is soft: it is checked before each run starts, so one run can take the scout over it. Set it together with `spend_limit_window`, or set both to null.
     * @minimum 0.01
     * @exclusiveMaximum 100000000
     * @nullable
     */
    readonly spend_limit_usd: number | null
    /** The rolling window `spend_limit_usd` covers: `day` (the last 24 hours), `week` (the last 7 days), or `month` (the last 30 days). Set it together with `spend_limit_usd`, or set both to null.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    readonly spend_limit_window: CalendarUnitEnumApi | null
    /**
     * What this scout spent in its current spend limit window, in USD. Null when no limit is set, or when spend limits are not available on this project.
     * @nullable
     */
    readonly spend_in_window_usd: number | null
    /** Whether this scout is at or over its spend limit. While it is, no new run starts, whether scheduled, from Run now, or from a workflow. The scout stays enabled and runs again when earlier spend leaves the window, or when the limit is raised or removed. */
    readonly spend_limit_reached: boolean
    /**
     * The earliest time this scout's spend in its window drops below its limit if it spends nothing more, so runs can start again. An estimate, because a run in progress can still add cost. Null when the scout is under its limit, has none, or spend limits are not available on this project.
     * @nullable
     */
    readonly spend_limit_resumes_at: string | null
    /** Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker. */
    readonly lifecycle_locked: boolean
    /**
     * Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.
     * @nullable
     */
    readonly allowed_mcp_tools: readonly string[] | null
    /**
     * Preset used to select the saved tool list, custom for an explicit list, or null when unrestricted.
     * @nullable
     */
    readonly tool_preset: string | null
    /**
     * Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 * {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`.
     * @nullable
     */
    readonly precheck_query: string | null
    /** True turns off the pre-check, both `precheck_query` and the default the skill ships, so every scheduled run starts. False (the default) uses `precheck_query`, or the skill default when that is null. */
    readonly precheck_disabled: boolean
    /**
     * The pre-check query the next scheduled run uses: `precheck_query`, or the default the scout's skill ships. Null when no pre-check runs.
     * @nullable
     */
    readonly effective_precheck_query: string | null
    /** Where `effective_precheck_query` comes from: `config` (this scout's `precheck_query`), `skill_default` (the default its skill ships), or `off` (no pre-check runs). `skill_default` with a null `effective_precheck_query` means the scout runs a built-in check in code. */
    readonly precheck_query_source: ScoutPrecheckQuerySourceEnumApi
    /**
     * When a scheduled run last evaluated this scout's pre-check. A skipped run writes no run row, so this stays recent while `last_run_at` ages. Null if no pre-check has run.
     * @nullable
     */
    readonly last_precheck_at: string | null
    /** The outcome of the latest scheduled pre-check: `run` (the query found something new), `skip` (nothing new, so the run did not start), or `error` (the query failed and the run started). Null if no pre-check has run.
     *
     * * `run` - Run
     * * `skip` - Skip
     * * `error` - Error */
    readonly last_precheck_outcome: SignalScoutConfigPrecheckOutcomeEnumApi | null
    /**
     * How many rows the latest scheduled pre-check returned, at most 50. Null if no pre-check has run.
     * @nullable
     */
    readonly last_precheck_row_count: number | null
    /**
     * When the coordinator last dispatched this scout. Null if it has never run.
     * @nullable
     */
    readonly last_run_at: string | null
    /** How many of this scout's runs have failed in a row. Back to 0 after a successful run or any config edit. At the failure limit the scout pauses itself (`status` becomes `paused_by_system` with `pause_reason` `repeated_failures`) and retries about once a day; a successful retry resumes it, and so does setting `enabled=true`. */
    readonly consecutive_failure_count: number
    /**
     * When `status` last changed. For `pending_pause` this is when the warning was issued (an `ignored` warning pauses about a week later unless someone engages with the scout's reports — opening one counts; a `no_output` warning only flags the scout); for the paused statuses it is when the scout was paused. Null if the status never changed.
     * @nullable
     */
    readonly status_changed_at: string | null
    /** Who last moved `status`, when a person did it through this API. Null for a system transition such as an automatic pause, for a row whose status never changed, and for a caller that may not read member identities. Pair it with `status` to say who turned a scout off, instead of only when it went off. */
    readonly status_changed_by: UserBasicApi | null
    /** Whether this scout is exempt from the inactivity sweep, meaning both the `ignored` pause and the `no_output` quiet warning. Set it on watchdog scouts whose value is staying quiet. Only ever set explicitly: re-enabling a swept scout instead grants a fresh grace window before the sweep may judge it again. */
    readonly auto_pause_exempt: boolean
    /** Free-form labels for grouping the fleet, e.g. `["revenue", "on-call"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter. */
    tags?: string[]
    /**
     * The product that stood this scout up for one of its own objects. Null when a person created it.
     * @nullable
     */
    readonly source_product: string | null
    /**
     * Id of the owning object in `source_product`, e.g. a Replay Vision scanner id.
     * @nullable
     */
    readonly source_id: string | null
    /**
     * The Self-driving space this scout runs in, a space backed by a collection. Null when the scout runs project-wide. Not editable here: put a scout in a space with the space's scout endpoints.
     * @nullable
     */
    readonly space_id: string | null
    readonly created_at: string
    /** When this config last changed: an edit through this API, or a status change the system made such as an automatic pause. A scheduled run does not bump it — the coordinator stamps `last_run_at` with a direct write — so this reads as when the scout was last tuned rather than when it last ran. */
    readonly updated_at: string
}

export interface SignalScoutCreateResponseApi {
    /** True when this request created the missing scout skill or config; false when both already existed. */
    created: boolean
    skill: SignalScoutSkillSummaryApi
    config: SignalScoutConfigApi
}

/**
 * * `author_scout` - author_scout
 * * `fleet_overview` - fleet_overview
 * * `recent_signals` - recent_signals
 */
export type ChatTypeEnumApi = (typeof ChatTypeEnumApi)[keyof typeof ChatTypeEnumApi]

export const ChatTypeEnumApi = {
    AuthorScout: 'author_scout',
    FleetOverview: 'fleet_overview',
    RecentSignals: 'recent_signals',
} as const

export interface SlackScoutChatApi {
    /** Id of the Slack data warehouse source the scout reads. */
    source_id: string
    /**
     * Ids of the channels the scout reads, at most 20. Every channel must already have synced its message table.
     * @minItems 1
     * @maxItems 20
     * @items.maxLength 64
     */
    channel_ids: string[]
    /**
     * What the person typed in the form's 'What to look for' field, if anything.
     * @maxLength 4000
     */
    steer?: string
    /**
     * The scout name the person typed in the form, if any.
     * @maxLength 200
     */
    display_name?: string
    /**
     * The schedule picked in the form, as a five-field cron expression. Null for the daily default.
     * @maxLength 100
     * @nullable
     * @pattern ^[0-9*\/,\- ]+$
     */
    run_cron_schedule?: string | null
}

export interface ScoutChatTaskCreateApi {
    /** Which scout chat to start: `author_scout` (guided scout authoring), `fleet_overview` (health of the scout fleet), or `recent_signals` (walk through recently emitted signals). The prompt template is owned server-side.
     *
     * * `author_scout` - author_scout
     * * `fleet_overview` - fleet_overview
     * * `recent_signals` - recent_signals */
    chat_type: ChatTypeEnumApi
    /**
     * Optional id of a suggestion from this project's scout suggestion batch. The chat then opens on that draft instead of scanning from scratch. `author_scout` only.
     * @maxLength 64
     */
    suggestion_id?: string
    /**
     * Optional description, in the user's own words, of what the new scout should watch. The chat then opens on this request instead of asking from scratch. `author_scout` only, and not together with `suggestion_id`.
     * @maxLength 2000
     */
    user_prompt?: string
    /** Optional Slack source and channels from the Slack channel scout form. The chat then samples recent messages in those channels, drafts the scout with the user, and creates it with the Slack source as owner. `author_scout` only, and not together with `suggestion_id` or `user_prompt`. */
    slack_channels?: SlackScoutChatApi
}

export interface ScoutChatTaskApi {
    /** The created chat task. Open it on the task detail page to continue. */
    task_id: string
}

/**
 * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
 * @nullable
 */
export type SignalScoutConfigCreateApiStructuredOutputSchema = { [key: string]: unknown } | null

/**
 * Request body for registering a scout config without waiting for the coordinator tick.
 *
 * Upsert keyed on `skill_name`: if the coordinator (or a concurrent caller) already
 * registered the row, the provided tunables are applied to it instead.
 */
export interface SignalScoutConfigCreateApi {
    /**
     * Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it.
     * @maxLength 200
     * @nullable
     */
    model?: string | null
    /**
     * ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    custom_image_id?: string | null
    /**
     * Free-form labels for grouping the fleet, e.g. `["revenue", "on-call"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
     * @nullable
     */
    structured_output_schema?: SignalScoutConfigCreateApiStructuredOutputSchema
    /**
     * MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run.
     * @maxItems 100
     */
    mcp_gateway_server_ids?: string[]
    /**
     * GitHub repositories this scout clones into its sandbox, each in `organization/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run.
     * @maxItems 17
     */
    write_scopes?: string[]
    /**
     * Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run.
     * @maxItems 2
     */
    report_actions?: string[]
    /**
     * Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it.
     * @minimum 0
     * @maximum 20
     */
    max_report_actions_per_day?: number
    /**
     * Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.
     * @minimum 0
     * @maximum 32767
     * @nullable
     */
    max_messages_per_day?: number | null
    /** Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker. */
    lifecycle_locked?: boolean
    /**
     * Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.
     * @nullable
     */
    allowed_mcp_tools?: string[] | null
    /** Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.
     *
     * * `read_only` - Read only
     * * `support_notes` - Support notes */
    tool_preset?: ToolPresetEnumApi
    /**
     * Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 * {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`.
     * @maxLength 10000
     * @nullable
     */
    precheck_query?: string | null
    /** Whether this scout runs on its schedule. Defaults to true. */
    enabled?: boolean
    /** Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. Defaults to true. */
    emit?: boolean
    /**
     * Minutes between runs (30–43200). Defaults to 1440 (every 24 hours).
     * @minimum 30
     * @maximum 43200
     */
    run_interval_minutes?: number
    /** Destinations that receive each finding or report this scout emits. Empty by default. */
    output_destinations?: SignalScoutRoutedOutputDestinationsApi
    /** What the scout's sandbox can reach over the network while it runs. Defaults to `trusted`, the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers.
     *
     * * `trusted` - Trusted domains only
     * * `full` - Full */
    network_access?: SignalScoutConfigNetworkAccessEnumApi
    /** Exempt this scout from the inactivity pause, which otherwise switches off a scout that goes a fortnight without surfacing anything anyone engages with. Set it on watchdog scouts whose value is staying quiet. Defaults to false. */
    auto_pause_exempt?: boolean
    /**
     * Optional five-field cron expression, e.g. '30 9 * * *' (daily at 09:30), '0 9,17 * * *' (twice daily), or '0 9 * * 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart.
     * @maxLength 100
     * @nullable
     */
    run_cron_schedule?: string | null
    /**
     * Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead.
     * @maxLength 200
     */
    display_name?: string
    /**
     * The skill to register a config for. Any valid skill name works — the config row is what makes a skill a scout. The skill must already exist on this project — author it via the skills store first.
     * @maxLength 200
     */
    skill_name: string
}

/**
 * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
 * @nullable
 */
export type PatchedSignalScoutConfigUpdateApiStructuredOutputSchema = { [key: string]: unknown } | null

export interface SignalScoutSlackDestinationUpdateApi {
    /**
     * ID of the Slack integration whose bot posts this scout's findings and reports.
     * @minimum 1
     */
    integration_id: number
    /**
     * Slack channel target in the channel picker's `channel_id|#channel-name` format. Null while choosing a channel; no messages are sent until a channel or user is set.
     * @maxLength 255
     * @nullable
     */
    channel?: string | null
    /**
     * Slack members to send output to as direct messages, each in `member_id|@display-name` format (a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the PostHog app; at most 5. Set either this or `channel`, not both. Useful for personal scouts where a DM beats a channel.
     * @minItems 1
     * @maxItems 5
     * @nullable
     * @items.maxLength 255
     * @items.pattern ^[UW][A-Z0-9]{4,}\s*(\|.*)?$
     */
    users?: string[] | null
    /** When true, post a report as a thread: a short lead in the channel and the rest split into replies at the summary's section labels, which can be Markdown headings or bold labels. Keeps a long summary from being clipped at Slack's section limit. On by default; set it false to post a single message, which can truncate a long summary. It does not change how findings post. */
    thread_reports?: boolean
}

/**
 * Output destinations plus message routes. Only the config create and update paths take routes, so the
 * scout and source-product create tools keep their schemas small.
 */
export interface SignalScoutOutputDestinationsUpdateApi {
    /** Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery. */
    slack?: SignalScoutSlackDestinationUpdateApi | null
    /** The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle. */
    webhook?: SignalScoutWebhookDestinationApi | null
    /** Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value. */
    inbox?: boolean
    /**
     * Routes the scout may message on, through `slack.integration_id`. Omit to keep, `[]` to clear.
     * @maxItems 10
     */
    messages?: SignalScoutMessageRouteApi[]
}

/**
 * Editable display name, schedule, enablement, and emit posture for one scout config.
 */
export interface PatchedSignalScoutConfigUpdateApi {
    /**
     * Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead.
     * @maxLength 200
     */
    display_name?: string
    /** Whether this scout runs on its schedule. Disabled scouts are skipped by the coordinator. Turning this off records a user pause (`status` becomes `paused_by_user`, which the system never overrides); turning it on resumes the scout from any pause. Only a change of value is a lifecycle action: re-sending the current value leaves the existing status and its ownership untouched. */
    enabled?: boolean
    /** Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. */
    emit?: boolean
    /**
     * Minutes between runs (30–43200). Use 1440 for a daily schedule.
     * @minimum 30
     * @maximum 43200
     */
    run_interval_minutes?: number
    /**
     * Optional five-field cron expression, e.g. '30 9 * * *' (daily at 09:30), '0 9,17 * * *' (twice daily), or '0 9 * * 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart. Set null to return to the rolling interval schedule.
     * @maxLength 100
     * @nullable
     */
    run_cron_schedule?: string | null
    /** Destinations that receive each finding or report this scout emits. Pass an empty object to disable delivery. */
    output_destinations?: SignalScoutOutputDestinationsUpdateApi
    /**
     * Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{"type": "object", "properties": {"verdict": {"enum": ["good", "bad", "unsure"]}, "reason": {"type": "string"}}, "required": ["verdict", "reason"]}`). The root must be `"type": "object"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout's call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.
     * @nullable
     */
    structured_output_schema?: PatchedSignalScoutConfigUpdateApiStructuredOutputSchema
    /** What the scout's sandbox can reach over the network while it runs. `trusted` (the default) restricts runs to the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers. Applies from the scout's next run.
     *
     * * `trusted` - Trusted domains only
     * * `full` - Full */
    network_access?: SignalScoutConfigNetworkAccessEnumApi
    /**
     * Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it.
     * @maxLength 200
     * @nullable
     */
    model?: string | null
    /**
     * ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image.
     * @nullable
     */
    custom_image_id?: string | null
    /** Exempt this scout from the inactivity sweep, meaning both the `ignored` pause and the `no_output` quiet warning. Set it on watchdog scouts whose value is staying quiet. */
    auto_pause_exempt?: boolean
    /**
     * Free-form labels for grouping the fleet, e.g. `["revenue", "on-call"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run.
     * @maxItems 100
     */
    mcp_gateway_server_ids?: string[]
    /**
     * GitHub repositories this scout clones into its sandbox, each in `organization/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run.
     * @maxItems 10
     * @items.maxLength 255
     */
    repositories?: string[]
    /**
     * Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run.
     * @maxItems 17
     */
    write_scopes?: string[]
    /**
     * Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run.
     * @maxItems 2
     */
    report_actions?: string[]
    /**
     * Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it.
     * @minimum 0
     * @maximum 20
     */
    max_report_actions_per_day?: number
    /**
     * Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.
     * @minimum 0
     * @maximum 32767
     * @nullable
     */
    max_messages_per_day?: number | null
    /**
     * The most this scout may spend in its window, in USD. Null means no limit. The limit is soft: it is checked before each run starts, so one run can take the scout over it. Set it together with `spend_limit_window`, or set both to null.
     * @minimum 0.01
     * @exclusiveMaximum 100000000
     * @nullable
     */
    spend_limit_usd?: number | null
    /** The rolling window `spend_limit_usd` covers: `day` (the last 24 hours), `week` (the last 7 days), or `month` (the last 30 days). Set it together with `spend_limit_usd`, or set both to null.
     *
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month */
    spend_limit_window?: CalendarUnitEnumApi | null
    /**
     * Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 * {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`.
     * @maxLength 10000
     * @nullable
     */
    precheck_query?: string | null
    /** True turns off the pre-check, both `precheck_query` and the default the skill ships, so every scheduled run starts. False (the default) uses `precheck_query`, or the skill default when that is null. */
    precheck_disabled?: boolean
    /**
     * Optional id of the canonical scout suggestion this request turns on. It records that the scout came from that suggestion. An id this project's batch does not hold is ignored.
     * @maxLength 64
     */
    suggestion_id?: string
    /** Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker. */
    lifecycle_locked?: boolean
    /**
     * Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.
     * @nullable
     */
    allowed_mcp_tools?: string[] | null
    /** Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.
     *
     * * `read_only` - Read only
     * * `support_notes` - Support notes */
    tool_preset?: ToolPresetEnumApi
}

export interface SignalScoutPrecheckTestRequestApi {
    /**
     * HogQL `SELECT` to try, with the same `{since}`, `{now}` and `{interval_minutes}` placeholders a saved pre-check gets. Omit it, or pass null or blank, to try the scout's effective query: its own `precheck_query`, or the default its skill ships.
     * @maxLength 10000
     * @nullable
     */
    precheck_query?: string | null
}

/**
 * * `rows` - Rows
 * * `no_rows` - No Rows
 * * `false_value` - False Value
 * * `query_error` - Query Error
 */
export type ScoutPrecheckReasonEnumApi = (typeof ScoutPrecheckReasonEnumApi)[keyof typeof ScoutPrecheckReasonEnumApi]

export const ScoutPrecheckReasonEnumApi = {
    Rows: 'rows',
    NoRows: 'no_rows',
    FalseValue: 'false_value',
    QueryError: 'query_error',
} as const

export interface SignalScoutPrecheckTestApi {
    /** Whether a scheduled run that started now would run the scout. False means it would skip the run. */
    would_run: boolean
    /** Why: `rows` (the query found rows), `no_rows` (it found none, so the run is skipped), `false_value` (it returned one false value, so the run is skipped), or `query_error` (the query failed, so the run starts as if there were no pre-check).
     *
     * * `rows` - Rows
     * * `no_rows` - No Rows
     * * `false_value` - False Value
     * * `query_error` - Query Error */
    reason: ScoutPrecheckReasonEnumApi
    /** The value bound to `{since}`: the start of the last run that ran, or when the scout was created. */
    since: string
    /** The value bound to `{now}`. */
    now: string
    /** The value bound to `{interval_minutes}`: the scout's rolling interval, or for a cron schedule the gap in minutes between the fire times around now. */
    interval_minutes: number
    /** How many rows the query returned, at most 50. */
    row_count: number
    /** The column names of the result, in order. */
    columns: string[]
    /** The rows as the scout reads them: one JSON object per line, cut before the text passes the size limit. Empty when the query returned no rows or failed. */
    rows_text: string
    /**
     * Why the query failed, when it failed. A syntax or schema error is given as written; other failures read as a general message. Null when the query ran.
     * @nullable
     */
    error: string | null
    /** The member scheduled runs check the query as, when that is not you. The test runs with your access, so a table you can read can still fail on a scheduled run, and the run then starts as if there were no pre-check. Null when scheduled runs check it as you. */
    readonly acting_user: UserBasicApi | null
}

/**
 * Request body for an on-demand (`run now`) scout dispatch.
 *
 * Every field is optional: a plain trigger sends no body at all.
 */
export interface SignalScoutManualRunRequestApi {
    /**
     * Optional steering for this run only, such as 'focus on the checkout regression' or 'skip the staging traffic today'. The agent reads it alongside the scout's durable notes and weighs it the same way: it directs attention, it never forces a finding. Use it instead of leaving a scout note that would also steer every later scheduled run. The note is kept on the run for history and is never read by another run. Because the agent reads it verbatim while holding privileged tools, a run that carries one needs `llm_skill:write` on top of `signal_scout:write`, plus editor access to skills, the same bar as leaving a note.
     * @maxLength 1000
     */
    note?: string
}

/**
 * Response for an on-demand (`run now`) scout dispatch.
 *
 * The run executes asynchronously on the Temporal worker, so there is no `SignalScoutRun`
 * row yet at response time — the bridge row is created once the run's first turn starts.
 * Poll the scout's runs (`scout-runs-list`) to see the resulting run and its findings.
 */
export interface SignalScoutManualRunApi {
    /** The `signals-scout-*` skill that was dispatched. */
    skill_name: string
    /** Temporal workflow id for the dispatched run. The run executes asynchronously; poll the scout's runs to see the resulting run row, its status, and any emitted findings. */
    workflow_id: string
    /** True when a new run was dispatched. The endpoint returns 409 instead when a run for this scout is already in progress. */
    started: boolean
}

export type SignalScoutRunDetailApiMetadataReportActionStartsItem = {
    at?: string
    report_id?: string
    action?: string
}

export type SignalScoutRunDetailApiMetadataDerived = {
    has_emit_report: boolean
    has_edit_report: boolean
    has_self_improvement: boolean
    has_chart: boolean
    has_self_validation: boolean
    has_structured_output: boolean
    has_not_in_use_closeout: boolean
}

/**
 * Scout-owned per-run context, in two regions. Top-level keys are stamped by the runner at run start. Always present: `harness_prompt_version` (id of the harness prompt build the run was given), `report_channel` (which report tools the run held: `none`, `emit`, `edit`, or `both`), `skill_origin` (`canonical` or `custom`), `github_guidance` (whether the run got the GitHub evidence section), and `business_knowledge_maintained` (whether the run got the business-knowledge section: the product flag is on and the team's knowledge base looks maintained) — the provenance set that says which instructions the run actually got, so runs are only compared against runs of the same shape. Present only when the run departed from a default: `model`, `runtime_adapter`, and `reasoning_effort` (routing overrode the agent-server default), `network_access` (`full` when the scout's config lifted the trusted-domain network restriction for this run), `write_scopes` (the extra write access the run's token carried, when the scout was granted any), `report_actions` (the report actions the run could start, when the scout was granted any), `report_action_starts` (each report action the run started, with `at`, `report_id`, and `action`), and `triggered_by` (`manual` or `workflow` when the run was fired off-schedule; absent means the run came from the coordinator's schedule). The nested `derived` object is the harness's own map of boolean run dimensions, computed server-side at finalize: `has_emit_report`, `has_edit_report`, `has_self_improvement`, `has_chart`, `has_self_validation`, `has_structured_output`, and `has_not_in_use_closeout` (the run wrote a `not-in-use:` scratchpad entry and produced no report, finding, or structured output). Use `derived` to answer 'what kind of run was this?' instead of parsing the `summary` prose. Note the flags describe the reports the run authored as they stand now, so charts attached to someone else's report via an edit are not counted. A missing `derived` object is unknown, not all-false: the run predates the field, never finalized, or its stamp failed.
 */
export type SignalScoutRunDetailApiMetadata = {
    harness_prompt_version?: string
    report_channel?: string
    skill_origin?: string
    github_guidance?: boolean
    business_knowledge_maintained?: boolean
    model?: string
    runtime_adapter?: string
    reasoning_effort?: string
    service_tier?: string
    network_access?: string
    write_scopes?: string[]
    report_actions?: string[]
    report_action_starts?: SignalScoutRunDetailApiMetadataReportActionStartsItem[]
    triggered_by?: string
    run_note?: string
    derived?: SignalScoutRunDetailApiMetadataDerived
    [key: string]: unknown
}

/**
 * * `not_started` - not_started
 * * `queued` - queued
 * * `in_progress` - in_progress
 * * `completed` - completed
 * * `failed` - failed
 * * `cancelled` - cancelled
 */
export type RunStatusEnumApi = (typeof RunStatusEnumApi)[keyof typeof RunStatusEnumApi]

export const RunStatusEnumApi = {
    NotStarted: 'not_started',
    Queued: 'queued',
    InProgress: 'in_progress',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

/**
 * Full `SignalScoutRun` projection used by `get-run`. Same shape as the summary
 * minus `summary_lead`, which only shortens a list row; kept distinct so future detail-only
 * extensions (linked Signal rows, LLMA token-cost join) can land here without bloating the
 * list response.
 */
export interface SignalScoutRunDetailApi {
    /**
     * Accounted customer spend in USD cents, including fractional cents. May be partial; null for untracked runs.
     * @nullable
     */
    readonly total_spend: number | null
    /** UUID of the bridge row. */
    run_id: string
    /** Canonical skill name the run executed (e.g. `signals-scout-general`). */
    skill_name: string
    /** Skill version snapshotted at run start. */
    skill_version: number
    /** Status from the linked TaskRun.
     *
     * * `not_started` - not_started
     * * `queued` - queued
     * * `in_progress` - in_progress
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    status: RunStatusEnumApi
    /** ISO-8601 timestamp the bridge row was created — the field `date_from` / `date_to` filter and order on. Use this (not `started_at`) as the `date_to` cursor when walking past the 100-row cap, so runs created in the gap between a boundary run's TaskRun and its bridge row aren't skipped. */
    created_at: string
    /** ISO-8601 timestamp the TaskRun was created. */
    started_at: string
    /**
     * ISO-8601 timestamp the TaskRun completed; null while still running.
     * @nullable
     */
    completed_at: string | null
    /**
     * UUID of the Tasks `Task` the scout span ran inside.
     * @nullable
     */
    task_id?: string | null
    /**
     * UUID of the Tasks `TaskRun`. Pairs with `task_id` to deep-link.
     * @nullable
     */
    task_run_id?: string | null
    /**
     * Relative deep-link to the Tasks UI for this run, e.g. `/project/{team_id}/tasks/{task_id}?runId={task_run_id}`.
     * @nullable
     */
    task_url?: string | null
    /** One-paragraph close-out the scout wrote at end-of-run. Empty string for runs that errored before close-out. The dedupe key for non-emitting runs. */
    summary: string
    /**
     * Full `error_message` from the linked TaskRun, surfaced only for failed/cancelled runs (null otherwise, including on success). Use `failure_reason` for a concise scan-friendly summary.
     * @nullable
     */
    error?: string | null
    /**
     * Concise derived reason the run didn't complete cleanly — the first line of `error` (bounded), or a status-derived fallback. Null unless the run terminated failed/cancelled. Read this to see at a glance *why* a run emitted nothing without pulling full stack traces.
     * @nullable
     */
    failure_reason?: string | null
    /** Number of findings this run actually emitted to the inbox. 0 for runs that investigated but surfaced nothing, or ran dry-run / before AI approval. `> 0` means the run produced at least one `Signal`. */
    emitted_count: number
    /** The `finding_id`s behind `emitted_count`, in emit order. Each maps to a `Signal` with `source_id = run:<run_id>:finding:<finding_id>`. Empty for non-emitting runs. */
    emitted_finding_ids: string[]
    /** The `SignalReport` ids this run authored directly via the `emit_report` channel, in emit order. Separate from `emitted_finding_ids` (weak `emit_signal` findings) — a report-authoring scout writes a full report here instead. Empty for runs that authored no report. */
    emitted_report_ids: string[]
    /** The `SignalReport` ids this run mutated via the `edit_report` channel (rewrote title/summary and/or appended a note), deduped. Distinct from `emitted_report_ids`: edit can target any inbox report, so these are generally not reports the run authored. Empty for runs that edited no report. */
    edited_report_ids: string[]
    /** Messages this run sent through its scout's message routes. Queued, dry-run and dropped messages are not counted. */
    readonly sent_message_count: number
    /** Scout-owned per-run context, in two regions. Top-level keys are stamped by the runner at run start. Always present: `harness_prompt_version` (id of the harness prompt build the run was given), `report_channel` (which report tools the run held: `none`, `emit`, `edit`, or `both`), `skill_origin` (`canonical` or `custom`), `github_guidance` (whether the run got the GitHub evidence section), and `business_knowledge_maintained` (whether the run got the business-knowledge section: the product flag is on and the team's knowledge base looks maintained) — the provenance set that says which instructions the run actually got, so runs are only compared against runs of the same shape. Present only when the run departed from a default: `model`, `runtime_adapter`, and `reasoning_effort` (routing overrode the agent-server default), `network_access` (`full` when the scout's config lifted the trusted-domain network restriction for this run), `write_scopes` (the extra write access the run's token carried, when the scout was granted any), `report_actions` (the report actions the run could start, when the scout was granted any), `report_action_starts` (each report action the run started, with `at`, `report_id`, and `action`), and `triggered_by` (`manual` or `workflow` when the run was fired off-schedule; absent means the run came from the coordinator's schedule). The nested `derived` object is the harness's own map of boolean run dimensions, computed server-side at finalize: `has_emit_report`, `has_edit_report`, `has_self_improvement`, `has_chart`, `has_self_validation`, `has_structured_output`, and `has_not_in_use_closeout` (the run wrote a `not-in-use:` scratchpad entry and produced no report, finding, or structured output). Use `derived` to answer 'what kind of run was this?' instead of parsing the `summary` prose. Note the flags describe the reports the run authored as they stand now, so charts attached to someone else's report via an edit are not counted. A missing `derived` object is unknown, not all-false: the run predates the field, never finalized, or its stamp failed. */
    metadata: SignalScoutRunDetailApiMetadata
}

export interface ScoutTrialLaunchApi {
    /** Unique launch ID. Reuse it only when retrying this exact request. */
    launch_id: string
    /** Saved starting context from a previous launch in this comparison. */
    context_id?: string
    /**
     * Operator label for this variant.
     * @maxLength 100
     */
    variant?: string
    /**
     * Replacement skill body for this run. Supporting files and tool permissions stay pinned.
     * @maxLength 100000
     */
    skill_body?: string
    /**
     * Model identifier for this run.
     * @maxLength 200
     */
    model?: string
    /**
     * Reasoning effort supported by the selected model. Required when the saved source has no pinned effort.
     * @maxLength 20
     */
    reasoning_effort?: string
    /**
     * Common investigation note, saved before applying any variant overrides.
     * @maxLength 1000
     */
    note?: string
}

export interface ScoutTrialStartedApi {
    /** Retry-stable launch identity. */
    launch_id: string
    /** Starting context to reuse across variants and repetitions. */
    context_id: string
    /** Workflow dispatch identity. */
    workflow_id: string
    /** Resolved model identifier. */
    model: string
    /** Resolved reasoning effort. */
    reasoning_effort: string
    /** Operator label for this variant. */
    variant: string
}

export interface ScoutTrialComparisonVariantRequestApi {
    /** Stable variant identity within this comparison. */
    id: string
    /**
     * Variant name shown in the report.
     * @maxLength 100
     */
    label: string
    /**
     * Stable run IDs for this variant's repeats.
     * @minItems 1
     * @maxItems 20
     */
    launch_ids: string[]
    /**
     * Scout model to run.
     * @maxLength 200
     */
    model: string
    /**
     * Reasoning effort supported by this model.
     * @maxLength 20
     */
    reasoning_effort: string
    /**
     * Replacement scout instructions. Omit to use the saved source instructions.
     * @maxLength 100000
     */
    skill_body?: string
}

export interface ScoutTrialComparisonRequestApi {
    /** Stable comparison ID. Reuse for an exact request retry. */
    comparison_id: string
    /** Variant used as the comparison baseline. */
    baseline_variant_id: string
    /** Up to 20 variants, each with up to 20 scout runs. */
    variants: ScoutTrialComparisonVariantRequestApi[]
    /**
     * Shared investigation note.
     * @maxLength 1000
     */
    note?: string
    /**
     * Source version shown in the editor. Refuse a new trial if the instructions changed since setup.
     * @minimum 1
     */
    expected_skill_version?: number
}

export interface ScoutTrialComparisonVariantApi {
    /** Variant identity. */
    id: string
    /** Saved variant name. */
    label: string
    /** Scout runs in this variant. */
    launch_ids: string[]
    /** Saved scout model. */
    model: string
    /** Saved reasoning effort. */
    reasoning_effort: string
    /** Hash of the saved scout instructions. */
    skill_body_sha256: string
}

/**
 * * `not_started` - not_started
 * * `starting` - starting
 * * `running` - running
 * * `judging` - judging
 * * `completed` - completed
 * * `failed` - failed
 * * `unknown` - unknown
 */
export type ScoutTrialComparisonStatusEnumApi =
    (typeof ScoutTrialComparisonStatusEnumApi)[keyof typeof ScoutTrialComparisonStatusEnumApi]

export const ScoutTrialComparisonStatusEnumApi = {
    NotStarted: 'not_started',
    Starting: 'starting',
    Running: 'running',
    Judging: 'judging',
    Completed: 'completed',
    Failed: 'failed',
    Unknown: 'unknown',
} as const

export interface ScoutTrialEvaluationVariantApi {
    /** Stable identity for this variant, independent of its display label. */
    id: string
    /**
     * Name shown in the comparison report.
     * @maxLength 100
     */
    label: string
    /**
     * Trial launches forming this variant's repeats.
     * @minItems 1
     * @maxItems 20
     */
    launch_ids: string[]
}

/**
 * * `saved` - Saved
 */
export type TrialRubricSourceEnumApi = (typeof TrialRubricSourceEnumApi)[keyof typeof TrialRubricSourceEnumApi]

export const TrialRubricSourceEnumApi = {
    Saved: 'saved',
} as const

export interface ScoutTrialEvaluationRequestApi {
    /** Stable evaluation identity. Reuse for retries of this exact request. */
    evaluation_id: string
    /** Variant to use as the baseline for descriptive differences. */
    baseline_variant_id: string
    /** Up to 20 variant groups, each with up to 20 trial runs. */
    variants: ScoutTrialEvaluationVariantApi[]
    /** Judge every run against the scout's saved rubric, frozen when the trial starts.
     *
     * * `saved` - Saved */
    rubric_source: TrialRubricSourceEnumApi
}

/**
 * * `pending` - Pending
 * * `running` - Running
 * * `completed` - Completed
 * * `failed` - Failed
 * * `unknown` - Unknown
 * * `not_started` - Not Started
 */
export type TrialEvaluationStatusEnumApi =
    (typeof TrialEvaluationStatusEnumApi)[keyof typeof TrialEvaluationStatusEnumApi]

export const TrialEvaluationStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
    Unknown: 'unknown',
    NotStarted: 'not_started',
} as const

export type TrialComparisonOutcomeStatusEnumApi =
    (typeof TrialComparisonOutcomeStatusEnumApi)[keyof typeof TrialComparisonOutcomeStatusEnumApi]

export const TrialComparisonOutcomeStatusEnumApi = {
    Winner: 'winner',
    Tie: 'tie',
    Provisional: 'provisional',
    Inconclusive: 'inconclusive',
} as const

export interface TrialComparisonOutcomeApi {
    status: TrialComparisonOutcomeStatusEnumApi
    variant_ids?: string[]
    summary: string
}

export type ScoutRubricReportChannelApi = (typeof ScoutRubricReportChannelApi)[keyof typeof ScoutRubricReportChannelApi]

export const ScoutRubricReportChannelApi = {
    None: 'none',
    Emit: 'emit',
    Edit: 'edit',
    Both: 'both',
} as const

export interface ScoutRubricReferenceTextApi {
    path: string
    content_type: string
    content: string
}

export interface ScoutRubricReferenceLimitsApi {
    /** @minimum 0 */
    omitted_files: number
    truncated_files: string[]
}

export interface ScoutRubricReferenceContextApi {
    schema_version?: 1
    skill_id: string
    skill_name: string
    skill_version: number
    description: string
    instructions: string
    instructions_truncated: boolean
    report_channel: ScoutRubricReportChannelApi
    report_disposition_instructions: string
    reference_files: string[]
    reference_files_truncated: boolean
    reference_texts: ScoutRubricReferenceTextApi[]
    reference_limits: ScoutRubricReferenceLimitsApi
}

export interface TrialEvaluationCriterionApi {
    id: string
    title: string
    description: string
    pass_condition: string
    applicability: string
}

export interface TrialCriterionAggregateApi {
    criterion_id: string
    passed: number
    failed: number
    unknown: number
    not_applicable: number
    pass_rate: number | null
    coverage: number | null
    baseline_delta?: number | null
}

export interface TrialVariantAggregateApi {
    variant_id: string
    label: string
    is_baseline: boolean
    total_runs: number
    judged_runs: number
    excluded_runs: number
    judge_errors: number
    score: number | null
    coverage: number | null
    baseline_delta?: number | null
    criteria: TrialCriterionAggregateApi[]
}

export type TrialRunJudgmentStatusEnumApi =
    (typeof TrialRunJudgmentStatusEnumApi)[keyof typeof TrialRunJudgmentStatusEnumApi]

export const TrialRunJudgmentStatusEnumApi = {
    Judged: 'judged',
    Excluded: 'excluded',
    JudgeError: 'judge_error',
} as const

export type TrialCriterionVerdictVerdictEnumApi =
    (typeof TrialCriterionVerdictVerdictEnumApi)[keyof typeof TrialCriterionVerdictVerdictEnumApi]

export const TrialCriterionVerdictVerdictEnumApi = {
    Pass: 'pass',
    Fail: 'fail',
    Unknown: 'unknown',
    NotApplicable: 'not_applicable',
} as const

export interface TrialCriterionEvidenceApi {
    /** @maxLength 100 */
    source_id: string
    /**
     * @minLength 1
     * @maxLength 1000
     */
    quote: string
}

export interface TrialCriterionVerdictApi {
    /** @maxLength 100 */
    criterion_id: string
    verdict: TrialCriterionVerdictVerdictEnumApi
    /**
     * @minLength 1
     * @maxLength 2000
     */
    reason: string
    confidence: ConfidenceTierEnumApi
    /** @maxItems 6 */
    evidence: TrialCriterionEvidenceApi[]
}

export interface TrialRunJudgmentApi {
    launch_id: string
    variant_id: string
    status: TrialRunJudgmentStatusEnumApi
    score?: number | null
    coverage?: number | null
    summary: string
    criteria?: TrialCriterionVerdictApi[]
    error?: string | null
    input_tokens?: number | null
    output_tokens?: number | null
}

/**
 * * `claude` - claude
 * * `codex` - codex
 */
export type RuntimeAdapterEnumApi = (typeof RuntimeAdapterEnumApi)[keyof typeof RuntimeAdapterEnumApi]

export const RuntimeAdapterEnumApi = {
    Claude: 'claude',
    Codex: 'codex',
} as const

export type TrialEvidenceSourceKindEnumApi =
    (typeof TrialEvidenceSourceKindEnumApi)[keyof typeof TrialEvidenceSourceKindEnumApi]

export const TrialEvidenceSourceKindEnumApi = {
    Instructions: 'instructions',
    Context: 'context',
    Summary: 'summary',
    Report: 'report',
    Memory: 'memory',
    Trace: 'trace',
} as const

export interface TrialEvidenceFileApi {
    /**
     * @minLength 1
     * @maxLength 100
     */
    id: string
    kind: TrialEvidenceSourceKindEnumApi
    /**
     * @maxLength 120
     * @pattern ^[a-z0-9][a-z0-9_-]*\.(txt|jsonl)$
     */
    filename: string
    /** @pattern ^[0-9a-f]{64}$ */
    sha256: string
    /** @minimum 0 */
    size_bytes: number
}

export interface TrialEvidenceSourceApi {
    id: string
    kind: TrialEvidenceSourceKindEnumApi
    text: string
}

export interface TrialRunEvidenceApi {
    launch_id: string
    variant_id: string
    run_id: string | null
    task_id: string | null
    task_run_id: string | null
    execution_status: string
    exclusion_reason?: string | null
    model: string
    runtime_adapter: RuntimeAdapterEnumApi
    service_tier?: string | null
    reasoning_effort: string
    skill_body_sha256: string
    input_tokens?: number | null
    output_tokens?: number | null
    files?: TrialEvidenceFileApi[]
    sources?: TrialEvidenceSourceApi[]
    limitations?: string[]
}

export interface TrialComparisonReportApi {
    version?: 1
    evaluation_id: string
    context_id: string
    created_at: string
    completed_at: string
    summary: string
    outcome?: TrialComparisonOutcomeApi | null
    rubric_source: 'saved'
    rubric_revision: number
    rubric_reference_context?: ScoutRubricReferenceContextApi | null
    rubric_reference_generation_id?: string | null
    criteria: TrialEvaluationCriterionApi[]
    baseline_variant_id: string
    judge_model: string
    judge_prompt_version: string
    variants: TrialVariantAggregateApi[]
    runs: TrialRunJudgmentApi[]
    evidence: TrialRunEvidenceApi[]
    limitations: string[]
}

export interface ScoutTrialEvaluationApi {
    /** Immutable request for exact retries, including saved variant labels. */
    request: ScoutTrialEvaluationRequestApi
    /** Stable identity for this saved evaluation. */
    evaluation_id: string
    /** Starting context shared by every evaluated run. */
    context_id: string
    /** Evaluation workflow status.
     *
     * * `pending` - Pending
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed
     * * `unknown` - Unknown
     * * `not_started` - Not Started */
    status: TrialEvaluationStatusEnumApi
    /**
     * Sanitized execution error, separate from quality verdicts.
     * @nullable
     */
    error: string | null
    /** Saved comparison scores and their supporting evidence. */
    report: TrialComparisonReportApi | null
}

export interface ScoutTrialComparisonApi {
    /** Comparison and automatic evaluation identity. */
    comparison_id: string
    /** Source scout configuration. */
    config_id: string
    /** Frozen starting context shared by every run. */
    context_id: string
    /** Time the comparison was saved. */
    created_at: string
    /** Baseline variant identity. */
    baseline_variant_id: string
    /** Reviewed rubric revision frozen before the runs started. */
    rubric_revision: number
    /** Saved variant groups and runtime settings. */
    variants: ScoutTrialComparisonVariantApi[]
    /** Comparison lifecycle, including automatic judging.
     *
     * * `not_started` - not_started
     * * `starting` - starting
     * * `running` - running
     * * `judging` - judging
     * * `completed` - completed
     * * `failed` - failed
     * * `unknown` - unknown */
    status: ScoutTrialComparisonStatusEnumApi
    /** Whether this finished trial is hidden from the default history. */
    archived: boolean
    /**
     * Sanitized comparison error, if any.
     * @nullable
     */
    error: string | null
    /** Saved evaluation and report when available. */
    evaluation: ScoutTrialEvaluationApi | null
}

export interface ScoutTrialComparisonArchiveRequestApi {
    /** Saved comparison identity. */
    comparison_id: string
    /** Hide a finished trial from history, or restore it without rerunning it. */
    archived: boolean
}

export interface ScoutTrialComparisonHistoryApi {
    /** This operator's most recent saved comparisons. */
    results: ScoutTrialComparisonApi[]
    /** Whether more comparisons exist than the requested limit. */
    has_more: boolean
    /**
     * Cursor for the next page, or null on the last page.
     * @nullable
     */
    next_cursor: string | null
}

export interface ScoutTrialComparisonQueryApi {
    /** Saved comparison identity. */
    comparison_id: string
}

export interface ScoutTrialHistoryItemApi {
    /** Launch identity for result retrieval. */
    launch_id: string
    /** Saved starting context shared by comparison runs. */
    context_id: string
    /** Operator label for this variant. */
    variant: string
    /** Requested model identifier. */
    model: string
    /** Requested reasoning effort. */
    reasoning_effort: string
    /** Current underlying task execution status. */
    status: string
    /** Task execution creation time. */
    started_at: string
    /**
     * Task execution completion time.
     * @nullable
     */
    completed_at: string | null
    /** Scout run identity. */
    run_id: string
    /** Task identity for existing log and cancellation tools. */
    task_id: string
    /** Task execution identity for logs. */
    task_run_id: string
}

export interface ScoutTrialHistoryApi {
    /** Recent private runs started by this operator. */
    results: ScoutTrialHistoryItemApi[]
    /** Whether additional recent runs exceed the requested limit. */
    has_more: boolean
}

/**
 * * `overwrite` - Overwrite
 * * `forget` - Forget
 */
export type SignalScratchpadRevisionChangeEnumApi =
    (typeof SignalScratchpadRevisionChangeEnumApi)[keyof typeof SignalScratchpadRevisionChangeEnumApi]

export const SignalScratchpadRevisionChangeEnumApi = {
    Overwrite: 'overwrite',
    Forget: 'forget',
} as const

/**
 * The state a scratchpad entry held before one write replaced or deleted it.
 */
export interface ScratchpadRevisionApi {
    /** The entry's content before the change. */
    content: string
    /**
     * The entry's ISO-8601 expiry before the change, or null if it was durable.
     * @nullable
     */
    expires_at: string | null
    /** `overwrite` when a `remember` or the daily report-pointer sweep replaced this state, `forget` when a delete removed it.
     *
     * * `overwrite` - Overwrite
     * * `forget` - Forget */
    change: SignalScratchpadRevisionChangeEnumApi
    /** ISO-8601 time of the change. */
    changed_at: string
    /**
     * Scout run that made the change, or null when a pipeline stage or a person did.
     * @nullable
     */
    changed_by_run_id: string | null
    /**
     * Who made the change: the skill name of the scout run, the report-pipeline stage (`pipeline:report-research`, `pipeline:implementation`), or `system:report-pointer-sweep` when the daily sweep expired a `report:` pointer to a deleted report. Null when a person deleted the entry.
     * @nullable
     */
    changed_by_skill: string | null
    /**
     * Relative Tasks UI deep-link to the run that made the change, or null.
     * @nullable
     */
    changed_by_run_url: string | null
}

/**
 * The expiry a `remember` overruled when it wrote onto an expired entry.
 */
export interface ScratchpadRevivedExpiryApi {
    /** ISO-8601 expiry the entry had before this write replaced it. */
    expires_at: string
    /**
     * Who set that expiry: a scout skill name, a `pipeline:*` stage, or `system:report-pointer-sweep`. Null when the entry was created with the expiry or no saved version shows who set it.
     * @nullable
     */
    set_by_skill: string | null
    /**
     * ISO-8601 time the expiry was set, or null.
     * @nullable
     */
    set_at: string | null
}

/**
 * `SignalScratchpad` projection used by `search-memory` and `remember`.
 */
export interface ScratchpadEntryApi {
    /** Agent-chosen semantic key, unique per team. */
    key: string
    /** Prose content for prompt injection. Blank when the search projected it out (`keys_only=true`); truncated to a preview when `content_max_chars` was set, and starting at `content_offset` when one was passed. */
    content: string
    /**
     * Length of the whole entry body in characters, on a search that returns bodies. Null otherwise.
     * @nullable
     */
    content_total_length?: number | null
    /**
     * Where the rest of the body starts, in characters, when `content` stops before its end. Pass it as `content_offset` with the same `key` to read on. Null when `content` reaches the end of the body.
     * @nullable
     */
    content_next_offset?: number | null
    /**
     * ISO-8601 creation timestamp.
     * @nullable
     */
    created_at: string | null
    /**
     * ISO-8601 last-write timestamp.
     * @nullable
     */
    updated_at: string | null
    /**
     * ISO-8601 expiry, or null for a durable memory that stays until it's forgotten.
     * @nullable
     */
    expires_at?: string | null
    /**
     * Scout run that wrote this entry, or null when a report-pipeline stage or a human wrote it.
     * @nullable
     */
    created_by_run_id: string | null
    /**
     * Who created this entry: the canonical skill name of the scout that wrote it (e.g. `signals-scout-apm`), or the report-pipeline stage that did (`pipeline:report-research`, `pipeline:implementation`). Null if human-authored.
     * @nullable
     */
    created_by_skill?: string | null
    /**
     * Relative Tasks UI deep-link to the run that created this entry, or null if the run linkage isn't captured.
     * @nullable
     */
    created_by_run_url?: string | null
    /**
     * Earlier versions of this entry, newest first, when the search set `include_revisions`; null otherwise. For a key that was deleted, the entry has blank `content` and null `created_at`, and the newest revision is the deleted state.
     * @nullable
     */
    revisions?: ScratchpadRevisionApi[] | null
    /** True when an exact `key` search found the entry but its `expires_at` has passed. `content` is blank. Another writer or a time limit retired the entry on purpose, so read it with `include_expired=true` and weigh why before you rebuild it. The body stays readable until the janitor deletes the entry. */
    expired?: boolean
    /**
     * Exact `key` searches only. Who last changed the entry after its creator wrote it: a scout skill name, a `pipeline:*` stage, or `system:report-pointer-sweep`. When `expired` is true, it names who set the expiry. Null when no saved version shows a writer, and on every other search.
     * @nullable
     */
    last_changed_by_skill?: string | null
    /**
     * Exact `key` searches only. ISO-8601 time of the change `last_changed_by_skill` describes, or null when no saved version records one.
     * @nullable
     */
    last_changed_at?: string | null
    /** Set on a `remember` response when the write landed on an entry whose `expires_at` had passed. The write succeeded and replaced that expiry. Null otherwise. */
    revived_expiry?: ScratchpadRevivedExpiryApi | null
}

/**
 * Private memory replacements and deleted keys for this run.
 */
export type ScoutTrialResultApiMemory = { [key: string]: ScratchpadEntryApi | null }

export interface JsonValueApi {}

export type TrialReportApiDocument = { [key: string]: JsonValueApi }

export type TrialReportApiPayload = { [key: string]: JsonValueApi }

export type TrialReportApiEditsItem = { [key: string]: JsonValueApi }

export type TrialReportApiOperatorMetadata = { [key: string]: JsonValueApi }

export type TrialReportApiEvidenceItem = { [key: string]: JsonValueApi }

export type TrialReportApiArtefactsItem = { [key: string]: JsonValueApi }

export interface TrialReportApi {
    id: string
    source_report_id?: string | null
    document: TrialReportApiDocument
    payload?: TrialReportApiPayload
    edits?: TrialReportApiEditsItem[]
    operator_metadata?: TrialReportApiOperatorMetadata
    evidence?: TrialReportApiEvidenceItem[]
    artefacts?: TrialReportApiArtefactsItem[]
    content_revision_count?: number
    corroboration_count?: number
}

export interface ScoutTrialResultApi {
    /** Launch identity. */
    launch_id: string
    /** Saved starting context identity. */
    context_id: string
    /** Resolved model identifier. */
    model: string
    /** Resolved reasoning effort. */
    reasoning_effort: string
    /** Hash of the skill body delivered to this run. */
    skill_body_sha256: string
    /**
     * Private object-storage result reference, when exported.
     * @nullable
     */
    result_key: string | null
    /**
     * Whether the durable export needs a retry; inline results remain available.
     * @nullable
     */
    export_error: string | null
    /**
     * Execution start time.
     * @nullable
     */
    started_at: string | null
    /**
     * Execution completion time.
     * @nullable
     */
    completed_at: string | null
    /**
     * Scout run identity once the sandbox is prepared.
     * @nullable
     */
    run_id: string | null
    /**
     * Task identity for existing log and cancellation tools.
     * @nullable
     */
    task_id: string | null
    /**
     * Task execution identity for logs and usage.
     * @nullable
     */
    task_run_id: string | null
    /** Execution status, or pending while the workflow prepares the run. */
    status: string
    /**
     * Underlying task status; cancel an active task if its workflow failed.
     * @nullable
     */
    task_status: string | null
    /**
     * Setup or workflow failure, including failures before a task was created.
     * @nullable
     */
    error: string | null
    /** Scout close-out summary. */
    summary: string
    /**
     * Why this execution cannot be used for comparison.
     * @nullable
     */
    invalid_reason: string | null
    /** Privately captured report creations and edits. */
    reports: TrialReportApi[]
    /** Private memory replacements and deleted keys for this run. */
    memory: ScoutTrialResultApiMemory
    /**
     * Attributed model cost when available; null means unknown.
     * @nullable
     */
    cost_usd: number | null
    /**
     * Input tokens reported by the agent runtime.
     * @nullable
     */
    input_tokens: number | null
    /**
     * Output tokens reported by the agent runtime.
     * @nullable
     */
    output_tokens: number | null
}

export interface ScoutTrialModelChoiceApi {
    /** Model identifier supported by the scout harness and this account. */
    model: string
    /** Reasoning efforts supported by this model. */
    reasoning_efforts: string[]
}

export interface ScoutTrialSetupApi {
    /** Source scout configuration. */
    config_id: string
    /** Source scout skill name. */
    skill_name: string
    /** Source skill version shown in the comparison editor. */
    skill_version: number
    /** Source skill body before applying variant changes. */
    skill_body: string
    /** Whether deployment and source scout checks permit a comparison. */
    ready: boolean
    /**
     * Why a comparison cannot start yet.
     * @nullable
     */
    blocked_reason: string | null
    /**
     * Resolved source model before variant overrides.
     * @nullable
     */
    model: string | null
    /**
     * Resolved source effort; null requires an explicit selection before launching.
     * @nullable
     */
    reasoning_effort: string | null
    /** Available models and their supported efforts. */
    models: ScoutTrialModelChoiceApi[]
}

/**
 * One MCP tool, with what a scout would need to call it.
 */
export interface ScoutToolCatalogueEntryApi {
    /** The tool's permanent identifier, for example `insight-get`. This is the name a scout calls. */
    name: string
    /** The label people read, for example `Get insight`. */
    title: string
    /** One line on what the tool does. The tool's full description runs to several kilobytes on some tools, so it is not part of this listing. */
    summary: string
    /** The product area the tool belongs to, for example `Error tracking`. Use it to group the listing. */
    category: string
    /** The feature key the MCP server filters on, for example `error_tracking`. Narrower than `category`. */
    feature: string
    /** The API scopes a token must carry to call the tool. Empty for a tool that needs none. */
    required_scopes: string[]
    /** True when the tool only reads. A false value means the tool can change the project's data. */
    is_read_only: boolean
    /** True when the tool is hidden until the project consents to AI features. */
    requires_ai_consent: boolean
    /** True when a scout run can hold every scope the tool requires. A false value means no scout reaches the tool, whatever it is granted, so it cannot be configured for one. */
    holdable: boolean
    /** Required scopes the baseline `signals_scout` preset does not carry. On a holdable tool these are what the scout has to be granted, or the preset it has to opt into. On a tool that is not holdable they include every scope no scout can reach, and can also include scopes a person can grant. Compare them with `grantable_write_scopes` and `presets` to tell the two apart. */
    missing_scopes: string[]
    /**
     * Feature flag key that gates the tool, or null when the tool is always served. The flag resolves per project, so evaluate it for the project you are configuring before you offer the tool.
     * @nullable
     */
    feature_flag: string | null
    /**
     * How `feature_flag` gates the tool: `enable` (served only while the flag is on) or `disable` (served only while the flag is off). Null means the default, `enable`.
     * @nullable
     */
    feature_flag_behavior: string | null
    /**
     * Variant of `feature_flag` the tool needs, or null when any truthy value serves it.
     * @nullable
     */
    feature_flag_variant: string | null
    /**
     * A second flag key that hides the tool while it is on, independent of `feature_flag`. Usually null.
     * @nullable
     */
    hidden_when_flag_on: string | null
    /**
     * Plan feature the organization must have for the tool to be served, or null when the tool is free.
     * @nullable
     */
    feature_entitlement: string | null
}

export interface ScoutToolPresetApi {
    /** Preset identifier accepted when saving a scout config. */
    name: string
    /** Human-readable preset name. */
    label: string
    /** Exact tool names expanded on save. A preset with non-holdable tools cannot be saved. */
    tools: string[]
}

/**
 * A scope preset a scout run can be dispatched with.
 */
export interface ScoutScopePresetApi {
    /** The preset's name. `signals_scout` is what every scout holds; `signals_scout_reports` adds the report channel and is used only by a scout whose skill opted into it. */
    name: string
    /** Every scope a token minted from this preset carries, including the internal ones. */
    scopes: string[]
}

/**
 * The MCP tool catalogue, with the scout scope postures to read it against.
 */
export interface ScoutToolCatalogueApi {
    /** Every catalogued MCP tool, ordered by name. Tools that a successor has replaced are left out. */
    tools: ScoutToolCatalogueEntryApi[]
    /** Tool selections expanded and validated on save. */
    tool_presets: ScoutToolPresetApi[]
    /** Tools every scout run holds. Show these as always available, excluding them from saved selections. */
    readonly run_context_tools: readonly string[]
    /** The scope presets a scout run can be dispatched with, and the scopes each one resolves to. */
    presets: ScoutScopePresetApi[]
    /** The write scopes a person can grant to one scout from its settings. A scope outside this set can never be added to a scout's token. */
    grantable_write_scopes: string[]
}

/**
 * One team a member belongs to, from the project's synced team roster.
 */
export interface ScoutMemberTeamApi {
    /** Where the team is defined, for example `github`. Today every team comes from GitHub. */
    provider: string
    /** The team's slug, lowercased. For example `team-desktop`. */
    slug: string
    /** The team's display name. For example `Team Desktop`. */
    name: string
    /** True when this member maintains the team. Prefer maintainers when you pick reviewers for a team, and treat false as 'not known to maintain it': some rosters sync without roles. */
    is_maintainer: boolean
}

export interface ScoutMemberActivityObjectApi {
    /** The object type in snake case, such as `dashboard` or `feature_flag`. */
    type: string
    /** The latest name of the object. */
    name: string
}

/**
 * What one member worked on recently, from their activity summary.
 */
export interface ScoutMemberActivityApi {
    /**
     * One line about the member's recent work.
     * @nullable
     */
    headline: string | null
    /** The labels of the main threads of the member's recent work. */
    themes: string[]
    /** Up to 5 objects the member created or changed, the most edited first. */
    owned: ScoutMemberActivityObjectApi[]
    /** Up to 5 objects the member opened on several days, the most opened first. A member who only reads the work shows up here. A specific object here can support a reviewer pick when the pick's `reason` names it. */
    watched: ScoutMemberActivityObjectApi[]
    /**
     * When the summary was written.
     * @nullable
     */
    generated_at: string | null
    /** True when the summary waits for a rebuild in a newer format. Give a stale summary less weight. */
    stale: boolean
}

/**
 * One project member's routing identity, for picking a `suggested_reviewers` entry on a report.
 */
export interface ScoutMemberApi {
    /** The member's stable PostHog user UUID — the same id that appears as `created_by.uuid` on entities they own. A durable handle for this person across runs. */
    user_uuid: string
    /** The member's email — use to match a finding's owner by name/email. */
    email: string
    /** The member's first name (may be empty). */
    first_name: string
    /** The member's last name (may be empty). */
    last_name: string
    /**
     * The member's resolved GitHub login (lowercased), already resolved server-side. Null when the member has no linked GitHub account, which does not stop you routing to them: pass their `user_uuid` in `suggested_reviewers` and the report reaches them. A null login only means no draft PR can be opened as that person.
     * @nullable
     */
    github_login: string | null
    /** The teams this member is on, from the project's synced team roster. Empty when no roster is synced, or when the member has no linked GitHub account, since the roster is keyed on that login. The roster is a periodic snapshot, so it can lag the live team. */
    teams: ScoutMemberTeamApi[]
    /** What the member worked on recently. Use it as context to check against the report, not as proof: general activity is not evidence that the member owns the affected work. Filled only when the call passes `search` or `team` and returns at most 10 members. Null when the member has no ready summary, or when activity summaries are not available for this project. */
    activity?: ScoutMemberActivityApi | null
}

/**
 * * `queued` - Queued
 * * `sent` - Sent
 * * `dry_run` - Dry run
 * * `dropped` - Dropped
 */
export type SignalScoutMessageStatusEnumApi =
    (typeof SignalScoutMessageStatusEnumApi)[keyof typeof SignalScoutMessageStatusEnumApi]

export const SignalScoutMessageStatusEnumApi = {
    Queued: 'queued',
    Sent: 'sent',
    DryRun: 'dry_run',
    Dropped: 'dropped',
} as const

/**
 * * `flag_off` - Feature off
 * * `emit_off` - Emit off
 * * `route_removed` - Route removed
 * * `report_missing` - Report missing
 * * `report_hidden` - Report hidden
 * * `no_slack_integration` - No Slack integration
 * * `duplicate` - Duplicate
 * * `expired` - Expired
 * * `over_cap` - Over cap
 */
export type SignalScoutMessageDropReasonEnumApi =
    (typeof SignalScoutMessageDropReasonEnumApi)[keyof typeof SignalScoutMessageDropReasonEnumApi]

export const SignalScoutMessageDropReasonEnumApi = {
    FlagOff: 'flag_off',
    EmitOff: 'emit_off',
    RouteRemoved: 'route_removed',
    ReportMissing: 'report_missing',
    ReportHidden: 'report_hidden',
    NoSlackIntegration: 'no_slack_integration',
    Duplicate: 'duplicate',
    Expired: 'expired',
    OverCap: 'over_cap',
} as const

/**
 * * `pending` - Pending
 * * `sent` - Sent
 * * `failed` - Failed
 */
export type AnnouncementDeliveryStatusEnumApi =
    (typeof AnnouncementDeliveryStatusEnumApi)[keyof typeof AnnouncementDeliveryStatusEnumApi]

export const AnnouncementDeliveryStatusEnumApi = {
    Pending: 'pending',
    Sent: 'sent',
    Failed: 'failed',
} as const

/**
 * One Slack recipient of a sent scout message.
 */
export interface ScoutMessageDeliveryApi {
    /** `slack_dm` for a direct message to a member, `slack_channel` for a channel post.
     *
     * * `slack_dm` - Slack direct message
     * * `slack_channel` - Slack channel */
    target_type: SignalScoutMessageDeliveryTargetTypeEnumApi
    /** The Slack member or channel id the message was sent to. */
    target_id: string
    /** `pending`: waiting for the delivery task. `sent`: posted. `failed`: the post failed for good.
     *
     * * `pending` - Pending
     * * `sent` - Sent
     * * `failed` - Failed */
    status: AnnouncementDeliveryStatusEnumApi
    /**
     * Why the post failed, for example a Slack error code. Null unless `failed`.
     * @nullable
     */
    error_code: string | null
    /** When the delivery last changed status. */
    updated_at: string
}

/**
 * A `SignalScoutMessage` with its deliveries, as `scout-messages-list` returns it.
 */
export interface ScoutMessageApi {
    /** Id of the message. */
    message_id: string
    /** Id of the scout run that asked to send it. */
    run_id: string
    /** Skill name of the scout that asked to send it. */
    skill_name: string
    /**
     * Id of the report the message is about. Null on a dry run, which writes no report.
     * @nullable
     */
    report_id: string | null
    /** Key of the route the message was sent on. */
    route: string
    /**
     * The scout's stable id for the subject of the message. Null when the caller cannot read inbox reports, since the scout writes it and it can name the report's subject.
     * @nullable
     */
    dedupe_key: string | null
    /**
     * Plain-text title. Null when the caller cannot read inbox reports, since it describes a report.
     * @nullable
     */
    title: string | null
    /**
     * Markdown body. Null when the caller cannot read inbox reports, since it describes a report.
     * @nullable
     */
    body: string | null
    /** `queued`: waiting for its run to end. `sent`: posted. `dry_run`: recorded by a scout with `emit` off and never posted. `dropped`: not sent; see `drop_reason`.
     *
     * * `queued` - Queued
     * * `sent` - Sent
     * * `dry_run` - Dry run
     * * `dropped` - Dropped */
    status: SignalScoutMessageStatusEnumApi
    /** Why a `dropped` message was not sent. `flag_off`: messaging was turned off. `emit_off`: the owner turned `emit` off after it was queued. `route_removed`: the route is gone. `report_missing` / `report_hidden`: the report is gone or not shown in the inbox. `no_slack_integration`: the Slack integration is gone. `duplicate`: another run sent the same route and key. `expired`: left queued too long. `over_cap`: the scout's cap was spent at send time. Null otherwise.
     *
     * * `flag_off` - Feature off
     * * `emit_off` - Emit off
     * * `route_removed` - Route removed
     * * `report_missing` - Report missing
     * * `report_hidden` - Report hidden
     * * `no_slack_integration` - No Slack integration
     * * `duplicate` - Duplicate
     * * `expired` - Expired
     * * `over_cap` - Over cap */
    drop_reason: SignalScoutMessageDropReasonEnumApi | null
    /** When the scout asked to send the message. */
    created_at: string
    /**
     * When the message was sent. Null unless `sent`.
     * @nullable
     */
    sent_at: string | null
    /** One entry per Slack recipient of a sent message. Empty for any other status. */
    deliveries: ScoutMessageDeliveryApi[]
}

/**
 * A team's enforced scout caps and current usage.
 *
 * These are the values the coordinator actually applies at dispatch (resolved per-team override →
 * fleet-wide default → code constant), so the UI can show the real throttle rather than what a
 * user thinks they configured.
 */
export interface ScoutLimitsApi {
    /** Most scout runs the team can start in a single 30-minute coordinator tick. */
    max_runs_per_tick: number
    /**
     * Most scout runs the team can start per rolling 24 hours, or null when uncapped.
     * @nullable
     */
    max_runs_per_day: number | null
    /** Scout runs the team has started in the trailing 24 hours. */
    runs_today: number
    /**
     * Runs still allowed in the trailing 24h window (max_runs_per_day − runs_today), or null when uncapped.
     * @nullable
     */
    runs_remaining_today: number | null
    /** Most scouts the project can have switched on at once. Enabling another past this is rejected. */
    max_enabled_scouts: number
}

/**
 * Team-scoped scout metadata for the inbox / Code-app UIs: enrollment, the alpha banner, and
 * the enforced limits. Sourced from the `signals-scout` flag payload so the banner and caps can
 * change without a deploy to either app.
 */
export interface ScoutMetadataApi {
    /** Whether this project runs scouts. True when the project is in the signals-scout flag's enrollment set — either listed explicitly in guaranteed_team_ids or covered by the "*" wildcard (every project that turns scouts on) — and not in skip_team_ids. */
    enrolled: boolean
    /**
     * Free-form announcement banner to show above the scout UI (e.g. alpha run-limit notice), or null when unset.
     * @nullable
     */
    banner_message: string | null
    /** The team's enforced scout run caps and current usage. */
    limits: ScoutLimitsApi
}

/**
 * `SignalScoutNote` projection used by `notes-list` and `notes-create`.
 */
export interface ScoutNoteApi {
    /** Note UUID. Pass to `scout-notes-delete` to retire the note. */
    id: string
    /** Who the note is addressed to: a configured scout's skill name, a pipeline audience (`pipeline:*`, e.g. `pipeline:report-research`), or blank for a general note every scout sees. */
    skill_name: string
    /** The note's prose, read verbatim by the run that picks it up. */
    content: string
    /**
     * ISO-8601 creation timestamp.
     * @nullable
     */
    created_at: string | null
    /**
     * ISO-8601 expiry, or null for a note that stays active until deleted.
     * @nullable
     */
    expires_at: string | null
    /**
     * Display name of the user who left the note, or null when unavailable.
     * @nullable
     */
    created_by_name: string | null
    /** Where the note came from. `human`: left directly through this API. `report_note`: left through this API with `report_id` set, about the report its content names. `report_dismissal`: the note someone typed when they dismissed, snoozed, or restored one or more inbox reports. `report_discussion`: the question someone asked when they opened a discussion on a report. `report_feedback`: the note someone left when they rated a report useful or not. `report_reviewer_correction`: someone added or removed a suggested reviewer on a report, or a person or their agent claimed a report. The `scout-notes-list` tool description says how a scout reads each origin. */
    origin: string
}

/**
 * Request body for `notes-create`.
 */
export interface ScoutNoteCreateRequestApi {
    /**
     * The note's prose — feedback, a pointer, or a nudge for the scout(s) to weigh on their next runs (e.g. 'we shipped a new checkout on Tuesday, watch conversion closely', 'stop flagging the staging traffic spike'). Write it in Markdown; the run reads it verbatim.
     * @maxLength 10000
     */
    content: string
    /**
     * Address the note to one scout by its skill name (exact match against a configured scout on the project — check `scout-config-list` for the roster), or to one stage of the report pipeline by its reserved audience (`pipeline:report-research`); any other `pipeline:*` value is rejected. Use a pipeline audience for guidance about how reports get researched, judged, and routed rather than about what the scouts watch, so it reaches that stage and no scout. Omit or leave blank for a general note every scout sees.
     * @maxLength 200
     */
    skill_name?: string
    /**
     * Optional id of the inbox report this note is about. The note then names the report so a scout can fetch it, and the report's activity log records that the note was left. Requires edit access to inbox reports, and the report must belong to this project. The report reference shares the note's character budget, so `content` is capped at 9938 characters when this is set.
     * @nullable
     */
    report_id?: string | null
    /**
     * Optional ISO-8601 expiry. After this time the note drops out of the default list view, so time-boxed steering ('watch closely this week') retires itself. Omit for a note that stays active until deleted. Best-effort — a value that can't be parsed or is already in the past is dropped (the note stays active), not rejected, so the note is never lost.
     * @nullable
     */
    expires_at?: string | null
}

/**
 * `inventory.emit_eligibility` — whether the calling scout's findings and reports can reach the inbox.
 */
export interface EmitEligibilityApi {
    /** Whether the organization has approved AI data processing (an org-level gate on all scout emits). */
    ai_processing_approved: boolean
    /** Whether the `signals_scout` signal source is enabled for this team. */
    source_enabled: boolean
    /**
     * Whether the calling scout's own config can write, as opposed to running in dry-run (`emit=false`), where it investigates but everything it writes is discarded. Null when the read is not from a scout run, so no single scout's config applies.
     * @nullable
     */
    scout_emit_enabled: boolean | null
    /** True only when every gate passes, so this scout's findings and reports (both channels) actually reach the inbox. When False, every write is dropped or refused — quick-close instead of doing throwaway investigation. Read this one value: it accounts for the calling scout's own dry-run posture as well as the team-wide gates, and it is the same gate `emit-report` and `edit-report` apply at write time. */
    can_emit: boolean
    /**
     * Which gate blocks the write: `scout_emit_disabled`, `scout_config_missing`, `ai_processing_not_approved`, or `source_disabled`. Null when `can_emit` is True. Matches the `skipped_reason` `emit-report` returns for the same block.
     * @nullable
     */
    blocking_reason: string | null
    /**
     * One-line next step to unblock writes when `can_emit` is False; null when writes can flow.
     * @nullable
     */
    remediation: string | null
}

/**
 * One bucket in `inventory.existing_inbox_reports.by_status`.
 */
export interface InboxReportStatusBucketApi {
    /** Report status (e.g. `potential`, `candidate`, `ready`). */
    status: string
    /** Number of reports in this status (excludes deleted/suppressed). */
    count: number
}

/**
 * `inventory.existing_inbox_reports` — what's already been surfaced to the inbox.
 */
export interface ExistingInboxReportsApi {
    /** Total non-deleted, non-suppressed reports for this team. */
    total: number
    /** Per-status breakdown of inbox reports. */
    by_status: InboxReportStatusBucketApi[]
}

/**
 * The compact envelope returned ahead of the verbose `payload`.
 *
 * Both sections are repeated from `payload.inventory`. They lead the response because a
 * client that truncates a long tool result keeps the prefix, and these are the two things a
 * scout has to know before it does anything: whether its output can reach the inbox at all,
 * and what is already there. Read `summary` rather than digging for the same keys inside
 * `payload.inventory`, because it is the same data and it is guaranteed to be in the part you
 * received.
 */
export interface ProjectProfileSummaryApi {
    /** The delivery gate: whether scout findings can reach the inbox for this team, with a one-line `remediation` when they cannot. Check `can_emit` before investigating anything, because when it is False every emit is silently dropped. Null only for a stored profile built before this section existed, which the caller should treat as unknown rather than as permission to emit. */
    emit_eligibility: EmitEligibilityApi | null
    /** Counts of reports already in the inbox, grouped by status, which is what a new finding would be deduped against. Null for a stored profile built before this section existed. */
    existing_inbox_reports: ExistingInboxReportsApi | null
}

/**
 * `inventory.project_context` — free-form orientation about the project's product.
 */
export interface ProjectContextApi {
    /**
     * Human-set product description on the project (max 1000 chars). When present, the most direct "what does this team's product do" answer. `null` when unset.
     * @nullable
     */
    product_description: string | null
    /** Registered app URLs for this team (toolbar / replay). The team's actual product surface; complements `$pageview.$host` discovery via `read-data-schema`. */
    app_urls: string[]
}

/**
 * One row in `inventory.product_intents`.
 */
export interface ProductIntentEntryApi {
    /** Product key the team signaled intent to use. */
    product_type: string
    /**
     * ISO-8601 timestamp the team activated the product, or null if intent only.
     * @nullable
     */
    activated_at: string | null
    /**
     * ISO-8601 timestamp the intent was first recorded.
     * @nullable
     */
    created_at: string | null
}

/**
 * One row in `inventory.integrations`. Sensitive config is intentionally excluded.
 */
export interface IntegrationEntryApi {
    /** Integration kind (e.g. `slack`, `github`, `linear`). */
    kind: string
    /**
     * ISO-8601 timestamp the integration was connected.
     * @nullable
     */
    created_at: string | null
}

/**
 * One row in `inventory.external_data_sources`.
 */
export interface ExternalDataSourceEntryApi {
    /** Warehouse source type (e.g. `Stripe`, `Postgres`, `BigQuery`). */
    source_type: string
    /** Current sync status (`Running`, `Failed`, `Paused`, etc.). */
    status: string
    /** Schema prefix used by this source, if any. */
    prefix: string
    /**
     * ISO-8601 timestamp the source was connected.
     * @nullable
     */
    created_at: string | null
    /**
     * ISO-8601 timestamp of the most recent completed sync job, or null if this source has never completed a sync. Use this to tell a healthy source apart from one stuck in `Running` that has imported zero rows — `status` alone conflates the two.
     * @nullable
     */
    last_run_at: string | null
    /**
     * Newest schema-level sync error for this source, or null if no schema is erroring.
     * @nullable
     */
    latest_error: string | null
}

/**
 * One row in either bucket of `inventory.signal_source_configs`.
 */
export interface SignalSourceConfigEntryApi {
    /** Source product the config applies to. */
    source_product: string
    /** Source type within the product. */
    source_type: string
}

/**
 * `inventory.signal_source_configs` split into enabled and disabled buckets.
 */
export interface SignalSourceConfigsBucketsApi {
    /** Source configs the team has explicitly enabled. */
    enabled: SignalSourceConfigEntryApi[]
    /** Source configs the team has explicitly disabled (different from never wired up). */
    disabled: SignalSourceConfigEntryApi[]
}

/**
 * One scout in either bucket of `inventory.scout_fleet`.
 */
export interface ScoutFleetEntryApi {
    /** The skill this config schedules as a scout. */
    skill_name: string
    /** Minutes between runs when no cron schedule is set (default 1440, every 24 hours). */
    run_interval_minutes: number
    /**
     * Optional cron expression, evaluated in the project timezone. Takes precedence over the interval.
     * @nullable
     */
    run_cron_schedule: string | null
    /** Whether this scout's findings actually reach the inbox. False means dry-run: it runs and logs but emits nothing, so its silence says nothing about the surface it watches. */
    emit: boolean
    /**
     * ISO-8601 timestamp the coordinator last dispatched this scout, or null if it has never run.
     * @nullable
     */
    last_run_at: string | null
    /**
     * ISO-8601 timestamp this scout last produced output on either channel (a finding, or an authored/edited report), within `emitted_lookback_days`. Null means quiet for at least that window, not never.
     * @nullable
     */
    last_emitted_at: string | null
    /**
     * Why this scout is in the `disabled` bucket: `turned_off` (a person or seed posture set it off), `auto_paused` (the system paused it), or `skill_unavailable` (left on, but its skill was deleted, superseded, or withheld, so it never dispatches). Null for scouts that actually run.
     * @nullable
     */
    not_running_reason: string | null
    /**
     * The cause behind an `auto_paused` entry: `no_output`, `ignored`, or `repeated_failures`. Null for every other entry.
     * @nullable
     */
    pause_reason: string | null
}

/**
 * `inventory.scout_fleet` — the other scouts running on this project, split by enablement.
 */
export interface ScoutFleetApi {
    /** Scouts that actually run on this team: enabled, with a live skill the coordinator dispatches. */
    enabled: ScoutFleetEntryApi[]
    /** Scouts that do not run, each carrying a `not_running_reason` — turned off, or left on with a skill that can't dispatch. Different from a surface no scout ever covered. */
    disabled: ScoutFleetEntryApi[]
    /** The window `last_emitted_at` was resolved over, so a null reads as 'quiet', not 'never'. */
    emitted_lookback_days: number
}

/**
 * One row in `inventory.recent_activity.by_scope`.
 */
export interface ScopeActivityEntryApi {
    /** Activity-log scope (entity type), e.g. `FeatureFlag`, `Dashboard`, `Survey`. */
    scope: string
    /** Total activity-log entries for this scope in the window (write velocity). */
    edits: number
    /** Distinct users who edited this scope in the window. */
    users: number
    /**
     * ISO-8601 timestamp of the most recent edit in the window.
     * @nullable
     */
    last_edit: string | null
}

/**
 * `inventory.recent_activity` — per-scope counts off the activity log.
 */
export interface RecentActivityApi {
    /** Lookback window in days the per-scope counts cover. */
    window_days: number
    /** Per-scope activity rows, busiest scope first. Triage which entity type the team has worked in lately. */
    by_scope: ScopeActivityEntryApi[]
}

/**
 * One row in `inventory.recent_reviewer_corrections.corrections`.
 */
export interface ReviewerCorrectionEntryApi {
    /** UUID of the report whose reviewers a human edited. */
    report_id: string
    /**
     * Report title at the time of the edit.
     * @nullable
     */
    report_title: string | null
    /** GitHub logins on the report before the human edit (lowercased). */
    before: string[]
    /** GitHub logins on the report after the human edit (lowercased). */
    after: string[]
    /**
     * Why the editor removed reviewers: wrong_area, already_covered, unavailable, or other.
     * @nullable
     */
    removal_reason?: string | null
    /** The removed identities that `removal_reason` applies to. */
    removal_reason_reviewers?: string[]
    /**
     * ISO-8601 timestamp of the edit.
     * @nullable
     */
    at: string | null
}

/**
 * `inventory.recent_reviewer_corrections` — human edits to report reviewer lists.
 */
export interface RecentReviewerCorrectionsApi {
    /** Lookback window in days the corrections cover. */
    window_days: number
    /** Human reviewer edits, newest first. A human swapping a report's suggested reviewers is authoritative ownership precedent — route to who they chose. */
    corrections: ReviewerCorrectionEntryApi[]
}

/**
 * One row in `inventory.recent_dashboards`.
 */
export interface RecentDashboardEntryApi {
    /** Dashboard ID — pass to `dashboard-get` to pull the full payload. */
    id: number
    /** Dashboard name (may be blank if unnamed). */
    name: string
    /**
     * ISO-8601 timestamp of the most recent view in the PostHog UI.
     * @nullable
     */
    last_accessed_at: string | null
    /**
     * ISO-8601 timestamp of the most recent data refresh. Distinct from access — a dashboard can be refreshed without anyone viewing it.
     * @nullable
     */
    last_refresh: string | null
    /**
     * ISO-8601 timestamp the dashboard was created.
     * @nullable
     */
    created_at: string | null
}

/**
 * One row in `inventory.recent_surveys.recent`.
 */
export interface RecentSurveyEntryApi {
    /** Survey UUID — pass to `survey-get` for full question shape. */
    id: string
    /** Survey name (may be blank if unnamed). */
    name: string
    /** Survey mode: `popover`, `widget`, `external_survey`, or `api`. */
    type: string
    /** Derived status: `draft`, `running`, `stopped`, or `archived`. */
    status: string
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_surveys` — total + active count, plus the 5 most recently modified.
 */
export interface RecentSurveysApi {
    /** Total surveys on the team. */
    total_count: number
    /** Surveys that are live (not archived, started, and not yet ended). */
    active_count: number
    /** The 5 most recently updated surveys. */
    recent: RecentSurveyEntryApi[]
}

/**
 * One row in `inventory.recent_feature_flags.recent`.
 */
export interface RecentFeatureFlagEntryApi {
    /** Feature flag ID. */
    id: number
    /** Flag key used in code (`posthog.isFeatureEnabled('<key>')`). */
    key: string
    /** Human-set description; falls back to the key when blank. */
    name: string
    /** Whether the flag is currently evaluating (a user could be hitting it). */
    active: boolean
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_feature_flags` — total + active count, plus the 5 most recently modified.
 */
export interface RecentFeatureFlagsApi {
    /** Total non-deleted feature flags on the team. */
    total_count: number
    /** Flags currently evaluating (`active=true`). */
    active_count: number
    /** The 5 most recently updated non-deleted flags. */
    recent: RecentFeatureFlagEntryApi[]
}

/**
 * One row in `inventory.recent_experiments.recent`.
 */
export interface RecentExperimentEntryApi {
    /** Experiment ID. */
    id: number
    /** Experiment name. */
    name: string
    /** Derived status: `draft`, `running`, `stopped`, or `archived`. */
    status: string
    /**
     * Key of the experiment's feature flag — cross-ref into `recent_feature_flags`. Null if unlinked.
     * @nullable
     */
    feature_flag_key: string | null
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_experiments` — total + currently-running count, plus the 5 most recently modified.
 */
export interface RecentExperimentsApi {
    /** Total experiments on the team. */
    total_count: number
    /** Experiments currently running (started, not ended, not archived). */
    running_count: number
    /** The 5 most recently updated experiments. */
    recent: RecentExperimentEntryApi[]
}

/**
 * One row in `inventory.recent_alerts.recent`.
 */
export interface RecentAlertEntryApi {
    /** Alert configuration UUID. */
    id: string
    /** Alert name. */
    name: string
    /** Whether the alert is currently armed. */
    enabled: boolean
    /** Alert state (e.g. `not_firing`, `firing`). */
    state: string
    /**
     * How often the alert is evaluated (e.g. `daily`, `hourly`); null if unset.
     * @nullable
     */
    calculation_interval: string | null
    /**
     * ID of the insight the alert watches; null if none.
     * @nullable
     */
    insight_id: number | null
    /**
     * ISO-8601 creation timestamp.
     * @nullable
     */
    created_at: string | null
}

/**
 * `inventory.recent_alerts` — total + currently-enabled count, plus the 5 most recently created.
 */
export interface RecentAlertsApi {
    /** Total insight alerts on the team. */
    total_count: number
    /** Alerts currently armed (`enabled=true`). */
    enabled_count: number
    /** The 5 most recently created alerts. */
    recent: RecentAlertEntryApi[]
}

/**
 * One row in `inventory.recent_hog_functions.recent`.
 */
export interface RecentHogFunctionEntryApi {
    /** Hog function UUID. */
    id: string
    /** Hog function name. */
    name: string
    /**
     * Function type: `destination`, `transformation`, `site_app`, etc. Null if unset.
     * @nullable
     */
    type: string | null
    /**
     * Function kind sub-classifier; null if unset.
     * @nullable
     */
    kind: string | null
    /** Whether the function is currently enabled. */
    enabled: boolean
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_hog_functions` — total + enabled count, plus the 5 most recently modified.
 */
export interface RecentHogFunctionsApi {
    /** Total non-deleted hog functions on the team. */
    total_count: number
    /** Hog functions currently enabled (`enabled=true`). */
    enabled_count: number
    /** The 5 most recently updated hog functions. */
    recent: RecentHogFunctionEntryApi[]
}

/**
 * One row in `inventory.recent_hog_flows.recent`.
 */
export interface RecentHogFlowEntryApi {
    /** Hog flow UUID. */
    id: string
    /** Hog flow name. */
    name: string
    /** Flow lifecycle state (e.g. `draft`, `active`, `archived`). */
    status: string
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_hog_flows` — total + non-archived count, plus the 5 most recently modified.
 */
export interface RecentHogFlowsApi {
    /** Total hog flows on the team. */
    total_count: number
    /** Hog flows that are not archived. */
    active_count: number
    /** The 5 most recently updated hog flows. */
    recent: RecentHogFlowEntryApi[]
}

/**
 * One row in `inventory.recent_notebooks.recent`.
 */
export interface RecentNotebookEntryApi {
    /** Notebook short ID — pass to the notebooks API to open it. */
    short_id: string
    /** Notebook title (may be blank if untitled). */
    title: string
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    last_modified_at: string | null
}

/**
 * `inventory.recent_notebooks` — total + the 5 most recently modified.
 */
export interface RecentNotebooksApi {
    /** Total non-deleted notebooks on the team. */
    total_count: number
    /** The 5 most recently modified notebooks. */
    recent: RecentNotebookEntryApi[]
}

/**
 * One row in `inventory.recent_cohorts.recent`.
 */
export interface RecentCohortEntryApi {
    /** Cohort ID. */
    id: number
    /** Cohort name. */
    name: string
    /** True for a one-shot snapshot cohort; false for a dynamic-filter cohort. */
    is_static: boolean
    /**
     * Membership size when last calculated; null if never calculated.
     * @nullable
     */
    count: number | null
    /**
     * ISO-8601 creation timestamp.
     * @nullable
     */
    created_at: string | null
}

/**
 * `inventory.recent_cohorts` — total + the 5 most recently created.
 */
export interface RecentCohortsApi {
    /** Total non-deleted cohorts on the team. */
    total_count: number
    /** The 5 most recently created cohorts. */
    recent: RecentCohortEntryApi[]
}

/**
 * One row in `inventory.recent_actions.recent`.
 */
export interface RecentActionEntryApi {
    /** Action ID. */
    id: number
    /** Action name. */
    name: string
    /**
     * ISO-8601 last-modified timestamp.
     * @nullable
     */
    updated_at: string | null
}

/**
 * `inventory.recent_actions` — total + the 5 most recently modified.
 */
export interface RecentActionsApi {
    /** Total non-deleted actions on the team. */
    total_count: number
    /** The 5 most recently updated actions. */
    recent: RecentActionEntryApi[]
}

/**
 * One row in `inventory.top_events`.
 */
export interface TopEventEntryApi {
    /** Rolling lookback window (in days) that every count and timestamp on this row is measured over — these are windowed figures, NOT lifetime totals. A capture gap can collapse a real, high-volume project's in-window counts to near-zero, so a thin `count` here does not by itself mean the project is low-volume: rule out an ingestion gap (compare against a trailing baseline via a direct `execute-sql`) before closing out a surface as unused. */
    window_days: number
    /** Event name as captured. */
    event: string
    /** Number of occurrences within the last `window_days` (windowed, not lifetime). */
    count: number
    /** `uniq(person_id)` over the window — reach. Distinguishes a high-count event firing on one power user from one firing on many users. */
    distinct_users: number
    /** Count in just the last 24 hours. Compare to `count / window_days` to spot bursts: a ratio well above `1 / window_days` means the event is concentrated in the last day. */
    recent_24h_count: number
    /** `uniq(person_id)` over just the last 24 hours. A burst across many users is qualitatively different from one user in a loop. */
    recent_24h_users: number
    /**
     * ISO-8601 timestamp of the earliest occurrence within the `window_days` window. Compare to the window start to spot new event types: close to `now` ⇒ likely new or recently bursting; close to the window edge ⇒ has been around at least that long (the window can't tell you when the event *truly* first appeared).
     * @nullable
     */
    first_seen_in_window: string | null
    /**
     * ISO-8601 timestamp of the most recent occurrence within the `window_days` window.
     * @nullable
     */
    last_seen_in_window: string | null
}

/**
 * The deterministic inventory layer of a project profile.
 *
 * Read this to orient on the team's product mix, integrations, warehouse sources, signal
 * coverage, and existing inbox surface in one tool call. Distinct from `SignalScratchpad`:
 * profile is ground truth from authoritative tables; memory is agent inference.
 */
export interface ProjectProfileInventoryApi {
    /** Free-form orientation: human-set product description + registered app URLs. */
    project_context: ProjectContextApi
    /** Product keys this team has completed onboarding for, sorted alphabetically. */
    products_in_use: string[]
    /** Products the team signaled intent to use; useful for spotting stuck onboardings. */
    product_intents: ProductIntentEntryApi[]
    /** Connected integrations (kind + connection time only — config never surfaced). */
    integrations: IntegrationEntryApi[]
    /** Connected warehouse sources (excludes soft-deleted). */
    external_data_sources: ExternalDataSourceEntryApi[]
    /** Signal source configs split into enabled / disabled buckets. */
    signal_source_configs: SignalSourceConfigsBucketsApi
    /** Whether scout findings can actually reach the inbox for this team — the org-level AI data-processing consent gate and the `signals_scout` source toggle, plus a one-line remediation pointer. Read at cold start to quick-close before doing throwaway work. */
    emit_eligibility: EmitEligibilityApi
    /** The other scouts configured on this project, split into enabled / disabled, each with its cadence, dry-run posture, last run, and last emit. Read it to see who else is watching this project before investigating a surface a sibling already covers. */
    scout_fleet: ScoutFleetApi
    /** Counts of reports already in the inbox, grouped by status. */
    existing_inbox_reports: ExistingInboxReportsApi
    /** Per-scope counts off the activity log over the recent-activity window — cross-cutting orientation across every entity type (surveys, feature flags, experiments, dashboards, insights, cohorts, notebooks, actions, etc.). Each scope reports `edits` (total log entries), `users` (distinct user count), and `last_edit` (ISO-8601). Use to triage which scope a team has been working in lately before drilling down via the per-entity readers or `advanced-activity-logs-list`. */
    recent_activity: RecentActivityApi
    /** Recent human edits to report reviewer lists (before/after GitHub logins). The strongest ownership precedent available — check it before setting `suggested_reviewers` and fold what it shows into `reviewer:` memory keys. */
    recent_reviewer_corrections: RecentReviewerCorrectionsApi
    /** Up to 20 dashboards on this team sorted by `last_accessed_at` desc — what the team is currently looking at, not necessarily the most-trafficked. We don't have per-dashboard view counts in Postgres, only the timestamp of the most recent access. */
    recent_dashboards: RecentDashboardEntryApi[]
    /** Surveys orientation: total + active count, plus the 5 most recently updated surveys with id, name, type, status (draft / running / stopped / archived), and updated_at. */
    recent_surveys: RecentSurveysApi
    /** Feature flag orientation: total + active count, plus the 5 most recently updated non-deleted flags with id, key, name, active, and updated_at. */
    recent_feature_flags: RecentFeatureFlagsApi
    /** Experiment orientation: total + running count, plus the 5 most recently updated experiments. The feature_flag_key on each row lets the scout correlate experiments with the `recent_feature_flags` section. */
    recent_experiments: RecentExperimentsApi
    /** Alert orientation: total + enabled count, plus the 5 most recently created alerts with their state and threshold metadata. */
    recent_alerts: RecentAlertsApi
    /** Hog function orientation: total + enabled count, plus the 5 most recently updated destinations / transformations the team has wired up via the CDP pipelines. */
    recent_hog_functions: RecentHogFunctionsApi
    /** Hog flow orientation: total + non-archived count, plus the 5 most recently updated automation flows. */
    recent_hog_flows: RecentHogFlowsApi
    /** Notebook orientation: total + the 5 most recently modified notebooks — useful signal for what the team has been investigating. */
    recent_notebooks: RecentNotebooksApi
    /** Cohort orientation: total + the 5 most recently created cohorts on the team. */
    recent_cohorts: RecentCohortsApi
    /** Action orientation: total + the 5 most recently updated actions — useful to anchor agent reasoning about what the team treats as a meaningful interaction. */
    recent_actions: RecentActionsApi
    /**
     * Top ~50 events by count over a recent rolling window (each row carries `window_days`), with first/last seen timestamps within that window. These are WINDOWED counts, not lifetime totals: a capture gap can collapse a real, high-volume project's counts to near-zero here, so rule out an ingestion gap (compare against a trailing baseline via a direct `execute-sql`) before reading thinness as a genuinely low-volume project. `null` if the underlying ClickHouse query failed or timed out (distinct from `[]`, which means the team has no captures in the window). Use the gap between `first_seen_in_window` and `now` to spot new event types or recent bursts.
     * @nullable
     */
    top_events: TopEventEntryApi[] | null
}

/**
 * Top-level `payload` shape on a `SignalProjectProfile` row.
 *
 * Carries `inventory` only.
 */
export interface ProjectProfilePayloadApi {
    /** Deterministic snapshot of what's true about the project. */
    inventory: ProjectProfileInventoryApi
}

/**
 * Wire shape for the project profile returned by `signals-scout-harness-project-profile-list`.
 *
 * Read this once at the start of a run (after `skill-get`) to orient on the team. Cache
 * is per-team with a soft TTL (`PROFILE_TTL`). The internal scout token gets a fresh
 * profile, built on a stale cache or `force_refresh=true`. Other callers get the newest
 * stored profile, with `stale=true` when it is past `expires_at`.
 *
 * `summary` leads the response and `payload` trails it: the inventory runs to tens of
 * kilobytes, so a client that truncates a long tool result would otherwise cut off the emit
 * gate the scout has to read before doing any work.
 */
export interface ProjectProfileApi {
    /** Compact envelope repeating the emit gate and the inbox report counts from `payload.inventory`. Declared first so it survives a truncated response. */
    summary: ProjectProfileSummaryApi
    /** UUID of the `SignalProjectProfile` row. */
    profile_id: string
    /** ISO-8601 timestamp the profile was built. */
    computed_at: string
    /** ISO-8601 timestamp after which the profile is considered stale. */
    expires_at: string
    /** True when the profile is past `expires_at`. Only read-only callers get a stale profile. Read `computed_at` to see how old it is, and verify a detail live when its age matters. */
    stale: boolean
    /** Schema version of the inventory builder. Bumps invalidate older cached rows. */
    source_version: string
    /** Structured profile content. v1 has `inventory` only. Omitted when `summary_only=true`. */
    payload?: ProjectProfilePayloadApi
}

/**
 * * `authored` - Authored
 * * `edited` - Edited
 */
export type ReportInvolvementEnumApi = (typeof ReportInvolvementEnumApi)[keyof typeof ReportInvolvementEnumApi]

export const ReportInvolvementEnumApi = {
    Authored: 'authored',
    Edited: 'edited',
} as const

/**
 * * `inbox` - Inbox
 * * `slack` - Slack
 */
export type DiscussionSourceEnumApi = (typeof DiscussionSourceEnumApi)[keyof typeof DiscussionSourceEnumApi]

export const DiscussionSourceEnumApi = {
    Inbox: 'inbox',
    Slack: 'slack',
} as const

/**
 * The project member who started a discussion.
 */
export interface ScoutDiscussionStarterApi {
    /** The member's stable PostHog user UUID, the same `user_uuid` `scout-members-list` returns. */
    user_uuid: string
    /** The member's first name (may be empty). */
    first_name: string
    /** The member's last name (may be empty). */
    last_name: string
}

/**
 * One discussion a person opened on a report your scout emitted or edited.
 */
export interface ScoutReportDiscussionApi {
    /** The report the discussion is about. */
    report_id: string
    /** The report's title, truncated. */
    report_title: string
    /** `authored` when your scout emitted the report, `edited` when it only edited it.
     *
     * * `authored` - Authored
     * * `edited` - Edited */
    involvement: ReportInvolvementEnumApi
    /** `inbox` when the discussion started from Ask AI in the inbox, `slack` when it started from a reply in the report's Slack thread.
     *
     * * `inbox` - Inbox
     * * `slack` - Slack */
    source: DiscussionSourceEnumApi
    /** The discussion task. */
    task_id: string
    /** When the discussion started. */
    created_at: string
    /** When the discussion last changed, for example when a run wrote its summary. Rows sort by it, newest first. */
    active_at: string
    /**
     * Status of the discussion's latest run, for example `in_progress` or `completed`. Null before it runs.
     * @nullable
     */
    status: string | null
    /**
     * The latest run's summary of the conversation and its outcome. Null when no run has written one yet, or when the summary could have been written by someone who may not steer scouts on this project. For a `slack` discussion, other people in the public thread can shape the summary, so it is returned when the person who started the discussion may steer scouts.
     * @nullable
     */
    task_summary: string | null
    /**
     * For a `slack` discussion, the message that started it, in the person's own words. Null when that person may not steer scouts on this project, or started a later Slack discussion on the same report. Always null for an `inbox` discussion, because a scout note carried its question.
     * @nullable
     */
    question: string | null
    /** The member who opened the discussion: who opened Ask AI on an `inbox` discussion, or whose message started a `slack` discussion. Not the author of `task_summary`: any project member can rewrite an `inbox` summary, and others in a Slack thread can shape a `slack` one. Null when the discussion has no creator, or when the creator no longer has access to this project. */
    started_by: ScoutDiscussionStarterApi | null
}

/**
 * * `default` - Default
 * * `custom` - Custom
 */
export type ScoutRubricSourceEnumApi = (typeof ScoutRubricSourceEnumApi)[keyof typeof ScoutRubricSourceEnumApi]

export const ScoutRubricSourceEnumApi = {
    Default: 'default',
    Custom: 'custom',
} as const

export interface ScoutRubricCriterionApi {
    /**
     * Stable criterion identifier.
     * @maxLength 80
     * @pattern ^[a-z][a-z0-9_-]{0,79}$
     */
    id: string
    /**
     * Short name for the criterion.
     * @maxLength 120
     */
    title: string
    /**
     * What this criterion measures.
     * @maxLength 1000
     */
    description: string
    /**
     * The evidence needed to pass this criterion.
     * @maxLength 2000
     */
    pass_condition: string
    /**
     * When this criterion applies or cannot be assessed.
     * @maxLength 1000
     */
    applicability: string
    /** Whether future evaluations should use this criterion. */
    enabled: boolean
    /** Shared default or scout-specific criterion.
     *
     * * `default` - Default
     * * `custom` - Custom */
    source: ScoutRubricSourceEnumApi
}

/**
 * * `queued` - Queued
 * * `running` - Running
 * * `completed` - Completed
 * * `failed` - Failed
 */
export type ScoutRubricGenerationStatusEnumApi =
    (typeof ScoutRubricGenerationStatusEnumApi)[keyof typeof ScoutRubricGenerationStatusEnumApi]

export const ScoutRubricGenerationStatusEnumApi = {
    Queued: 'queued',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

/**
 * * `none` - None
 * * `emit` - Emit
 * * `edit` - Edit
 * * `both` - Both
 */
export type ScoutRubricReportChannelEnumApi =
    (typeof ScoutRubricReportChannelEnumApi)[keyof typeof ScoutRubricReportChannelEnumApi]

export const ScoutRubricReportChannelEnumApi = {
    None: 'none',
    Emit: 'emit',
    Edit: 'edit',
    Both: 'both',
} as const

export interface ScoutRubricReferenceTextDocumentApi {
    /** Path of the captured reference file. */
    path: string
    /** Content type of the captured reference file. */
    content_type: string
    /** Saved reference text used for judging. */
    content: string
}

export interface ScoutRubricReferenceLimitsDocumentApi {
    /**
     * Number of files missing from the saved reference.
     * @minimum 0
     */
    omitted_files: number
    /** Paths of files truncated in the saved reference. */
    truncated_files: string[]
}

export interface ScoutRubricReferenceContextDocumentApi {
    /** Version of the saved reference-context format. */
    schema_version: number
    /** Exact skill record used for generation. */
    skill_id: string
    /** Name of the skill used for generation. */
    skill_name: string
    /** Skill version used for generation. */
    skill_version: number
    /** Scout description captured for this reference. */
    description: string
    /** Saved scout instructions used for judging. */
    instructions: string
    /** Whether the saved instructions were truncated. */
    instructions_truncated: boolean
    /** Report capabilities used to select the source rules.
     *
     * * `none` - None
     * * `emit` - Emit
     * * `edit` - Edit
     * * `both` - Both */
    report_channel: ScoutRubricReportChannelEnumApi
    /** Report-disposition rules captured for this reference. */
    report_disposition_instructions: string
    /** Reference-file inventory captured for this reference. */
    reference_files: string[]
    /** Whether the reference-file inventory was truncated. */
    reference_files_truncated: boolean
    /** Saved reference texts used for judging. */
    reference_texts: ScoutRubricReferenceTextDocumentApi[]
    /** Missing or truncated text in the saved reference. */
    reference_limits: ScoutRubricReferenceLimitsDocumentApi
}

export interface ScoutRubricGenerationApi {
    /** Identifier for this generation attempt. */
    id: string
    /** Background generation status.
     *
     * * `queued` - Queued
     * * `running` - Running
     * * `completed` - Completed
     * * `failed` - Failed */
    status: ScoutRubricGenerationStatusEnumApi
    /** When generation was requested. */
    requested_at: string
    /**
     * Optional priorities supplied for this generation only.
     * @maxLength 2000
     */
    context: string
    /**
     * When generation completed or failed.
     * @nullable
     */
    completed_at: string | null
    /**
     * Task performing the investigation, once created.
     * @nullable
     */
    task_id: string | null
    /**
     * Task run performing the investigation, once created.
     * @nullable
     */
    task_run_id: string | null
    /**
     * Failure message and suggested next step.
     * @nullable
     */
    error: string | null
    /** Draft criteria awaiting review and explicit saving. */
    suggestions: ScoutRubricCriterionApi[]
    /** Investigation summary and limitations. */
    summary: string
    /** Immutable governing source captured for this generation. */
    readonly reference_context: ScoutRubricReferenceContextDocumentApi | null
}

export interface ScoutRubricDocumentApi {
    /** Scout config that owns this rubric. */
    config_id: string
    /** Scout skill name. */
    skill_name: string
    /**
     * Saved rubric revision. Zero means it has not been saved.
     * @minimum 0
     */
    revision: number
    /** Saved criteria, or enabled defaults before the first save. */
    criteria: ScoutRubricCriterionApi[]
    /** Latest background generation, if any. */
    generation: ScoutRubricGenerationApi | null
    /** Governing source explicitly adopted for the saved rubric. */
    readonly reference_context: ScoutRubricReferenceContextDocumentApi | null
    /**
     * Generation whose governing source was adopted for the saved rubric.
     * @nullable
     */
    readonly reference_generation_id: string | null
}

export interface ScoutRubricSaveApi {
    /**
     * Revision read by the editor; stale saves return 409.
     * @minimum 0
     */
    revision: number
    /** Complete set of criteria to save. */
    criteria: ScoutRubricCriterionApi[]
    /**
     * Use this completed generation's governing source for the whole saved rubric. Omit to keep its source.
     * @nullable
     */
    adopt_generation_id?: string | null
}

export interface ScoutRubricGenerateApi {
    /**
     * Optional priorities for this generation. Suggestions still cover the scout's full job.
     * @maxLength 2000
     */
    context?: string
}

export type SignalScoutRunSummaryApiMetadataReportActionStartsItem = {
    at?: string
    report_id?: string
    action?: string
}

export type SignalScoutRunSummaryApiMetadataDerived = {
    has_emit_report: boolean
    has_edit_report: boolean
    has_self_improvement: boolean
    has_chart: boolean
    has_self_validation: boolean
    has_structured_output: boolean
    has_not_in_use_closeout: boolean
}

/**
 * Scout-owned per-run context, in two regions. Top-level keys are stamped by the runner at run start. Always present: `harness_prompt_version` (id of the harness prompt build the run was given), `report_channel` (which report tools the run held: `none`, `emit`, `edit`, or `both`), `skill_origin` (`canonical` or `custom`), `github_guidance` (whether the run got the GitHub evidence section), and `business_knowledge_maintained` (whether the run got the business-knowledge section: the product flag is on and the team's knowledge base looks maintained) — the provenance set that says which instructions the run actually got, so runs are only compared against runs of the same shape. Present only when the run departed from a default: `model`, `runtime_adapter`, and `reasoning_effort` (routing overrode the agent-server default), `network_access` (`full` when the scout's config lifted the trusted-domain network restriction for this run), `write_scopes` (the extra write access the run's token carried, when the scout was granted any), `report_actions` (the report actions the run could start, when the scout was granted any), `report_action_starts` (each report action the run started, with `at`, `report_id`, and `action`), and `triggered_by` (`manual` or `workflow` when the run was fired off-schedule; absent means the run came from the coordinator's schedule). The nested `derived` object is the harness's own map of boolean run dimensions, computed server-side at finalize: `has_emit_report`, `has_edit_report`, `has_self_improvement`, `has_chart`, `has_self_validation`, `has_structured_output`, and `has_not_in_use_closeout` (the run wrote a `not-in-use:` scratchpad entry and produced no report, finding, or structured output). Use `derived` to answer 'what kind of run was this?' instead of parsing the `summary` prose. Note the flags describe the reports the run authored as they stand now, so charts attached to someone else's report via an edit are not counted. A missing `derived` object is unknown, not all-false: the run predates the field, never finalized, or its stamp failed.
 */
export type SignalScoutRunSummaryApiMetadata = {
    harness_prompt_version?: string
    report_channel?: string
    skill_origin?: string
    github_guidance?: boolean
    business_knowledge_maintained?: boolean
    model?: string
    runtime_adapter?: string
    reasoning_effort?: string
    service_tier?: string
    network_access?: string
    write_scopes?: string[]
    report_actions?: string[]
    report_action_starts?: SignalScoutRunSummaryApiMetadataReportActionStartsItem[]
    triggered_by?: string
    run_note?: string
    derived?: SignalScoutRunSummaryApiMetadataDerived
    [key: string]: unknown
}

/**
 * Lightweight projection of a `SignalScoutRun` row used by `search-recent-runs`.
 *
 * Status and timestamps flow from the linked `tasks.TaskRun`.
 */
export interface SignalScoutRunSummaryApi {
    /**
     * Accounted customer spend in USD cents, including fractional cents. May be partial; null for untracked runs.
     * @nullable
     */
    readonly total_spend: number | null
    /** UUID of the bridge row. */
    run_id: string
    /** Canonical skill name the run executed (e.g. `signals-scout-general`). */
    skill_name: string
    /** Skill version snapshotted at run start. */
    skill_version: number
    /** Status from the linked TaskRun.
     *
     * * `not_started` - not_started
     * * `queued` - queued
     * * `in_progress` - in_progress
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    status: RunStatusEnumApi
    /** ISO-8601 timestamp the bridge row was created — the field `date_from` / `date_to` filter and order on. Use this (not `started_at`) as the `date_to` cursor when walking past the 100-row cap, so runs created in the gap between a boundary run's TaskRun and its bridge row aren't skipped. */
    created_at: string
    /** ISO-8601 timestamp the TaskRun was created. */
    started_at: string
    /**
     * ISO-8601 timestamp the TaskRun completed; null while still running.
     * @nullable
     */
    completed_at: string | null
    /**
     * UUID of the Tasks `Task` the scout span ran inside.
     * @nullable
     */
    task_id?: string | null
    /**
     * UUID of the Tasks `TaskRun`. Pairs with `task_id` to deep-link.
     * @nullable
     */
    task_run_id?: string | null
    /**
     * Relative deep-link to the Tasks UI for this run, e.g. `/project/{team_id}/tasks/{task_id}?runId={task_run_id}`.
     * @nullable
     */
    task_url?: string | null
    /** One-paragraph close-out the scout wrote at end-of-run. Empty string for runs that errored before close-out. The dedupe key for non-emitting runs. */
    summary: string
    /** The start of `summary` on one line, at most 600 characters, ending in `…` when the summary is longer. Read the whole summary with the run detail. */
    readonly summary_lead: string
    /**
     * Full `error_message` from the linked TaskRun, surfaced only for failed/cancelled runs (null otherwise, including on success). Use `failure_reason` for a concise scan-friendly summary.
     * @nullable
     */
    error?: string | null
    /**
     * Concise derived reason the run didn't complete cleanly — the first line of `error` (bounded), or a status-derived fallback. Null unless the run terminated failed/cancelled. Read this to see at a glance *why* a run emitted nothing without pulling full stack traces.
     * @nullable
     */
    failure_reason?: string | null
    /** Number of findings this run actually emitted to the inbox. 0 for runs that investigated but surfaced nothing, or ran dry-run / before AI approval. `> 0` means the run produced at least one `Signal`. */
    emitted_count: number
    /** The `finding_id`s behind `emitted_count`, in emit order. Each maps to a `Signal` with `source_id = run:<run_id>:finding:<finding_id>`. Empty for non-emitting runs. */
    emitted_finding_ids: string[]
    /** The `SignalReport` ids this run authored directly via the `emit_report` channel, in emit order. Separate from `emitted_finding_ids` (weak `emit_signal` findings) — a report-authoring scout writes a full report here instead. Empty for runs that authored no report. */
    emitted_report_ids: string[]
    /** The `SignalReport` ids this run mutated via the `edit_report` channel (rewrote title/summary and/or appended a note), deduped. Distinct from `emitted_report_ids`: edit can target any inbox report, so these are generally not reports the run authored. Empty for runs that edited no report. */
    edited_report_ids: string[]
    /** Messages this run sent through its scout's message routes. Queued, dry-run and dropped messages are not counted. */
    readonly sent_message_count: number
    /** Scout-owned per-run context, in two regions. Top-level keys are stamped by the runner at run start. Always present: `harness_prompt_version` (id of the harness prompt build the run was given), `report_channel` (which report tools the run held: `none`, `emit`, `edit`, or `both`), `skill_origin` (`canonical` or `custom`), `github_guidance` (whether the run got the GitHub evidence section), and `business_knowledge_maintained` (whether the run got the business-knowledge section: the product flag is on and the team's knowledge base looks maintained) — the provenance set that says which instructions the run actually got, so runs are only compared against runs of the same shape. Present only when the run departed from a default: `model`, `runtime_adapter`, and `reasoning_effort` (routing overrode the agent-server default), `network_access` (`full` when the scout's config lifted the trusted-domain network restriction for this run), `write_scopes` (the extra write access the run's token carried, when the scout was granted any), `report_actions` (the report actions the run could start, when the scout was granted any), `report_action_starts` (each report action the run started, with `at`, `report_id`, and `action`), and `triggered_by` (`manual` or `workflow` when the run was fired off-schedule; absent means the run came from the coordinator's schedule). The nested `derived` object is the harness's own map of boolean run dimensions, computed server-side at finalize: `has_emit_report`, `has_edit_report`, `has_self_improvement`, `has_chart`, `has_self_validation`, `has_structured_output`, and `has_not_in_use_closeout` (the run wrote a `not-in-use:` scratchpad entry and produced no report, finding, or structured output). Use `derived` to answer 'what kind of run was this?' instead of parsing the `summary` prose. Note the flags describe the reports the run authored as they stand now, so charts attached to someone else's report via an edit are not counted. A missing `derived` object is unknown, not all-false: the run predates the field, never finalized, or its stamp failed. */
    metadata: SignalScoutRunSummaryApiMetadata
}

/**
 * Request body for `scout-check-record-result`: the verdict on one dispatched report check.
 */
export interface RecordCheckResultRequestApi {
    /** The check this run was dispatched to answer, as given in the run note. */
    check_id: string
    /** `passed` when the evidence meets the check's stated bar and the expectation holds, `failed` when the evidence meets the bar and the expectation does not hold. `inconclusive` when your tools worked but the evidence cannot settle the question; give a `reason`. `errored` only when a tool, query, or model call failed. Reserve `failed` for a conclusion, not a suspicion.
     *
     * * `passed` - Passed
     * * `failed` - Failed
     * * `errored` - Errored
     * * `inconclusive` - Inconclusive */
    outcome: SignalReportCheckOutcomeEnumApi
    /** Required with `inconclusive`, and refused with any other outcome. `awaiting_data`: the data can still arrive (a rollout lag, a soak not complete, too few samples so far). `unmeasurable`: the data the check needs is not captured. `needs_manual_verification`: only a person or another environment can verify it. `no_fix_to_measure`: nothing was changed to fix the claim, so no window after a fix exists. A report resolved without a pull request still has a window that starts when it resolved.
     *
     * * `awaiting_data` - Awaiting Data
     * * `unmeasurable` - Unmeasurable
     * * `needs_manual_verification` - Needs Manual Verification
     * * `no_fix_to_measure` - No Fix To Measure */
    reason?: SignalReportCheckInconclusiveReasonEnumApi | null
    /**
     * One or two sentences on what you looked at and what it showed. This is what a person reads on the report, so write it for them, with the numbers or entities you checked.
     * @maxLength 1000
     */
    explanation: string
    /**
     * The number you measured, when the check came down to one. Leave it out otherwise.
     * @nullable
     */
    observed_value?: number | null
}

/**
 * Outcome of an accepted `scout-check-record-result` call.
 */
export interface RecordCheckResultResponseApi {
    /** The check that was closed. */
    check_id: string
    /** The verdict that was recorded. */
    outcome: string
    /** The check's status after the verdict. `active` means a recurring check re-armed for its next run; anything else is terminal. */
    check_status: string
    /** Evaluations the check still owes after this one. */
    runs_remaining: number
}

/**
 * Request body for `edit-report`. Can target ANY of the team's inbox reports, not just scout-authored ones.
 */
export interface EditReportRequestApi {
    /** Report reviewer_assignment.state read before selection began. Required when reviewer corrections are enabled. */
    expected_reviewers?: ReviewerStateApi
    /** A successful selection, a deliberate empty result, or an unavailable lookup. Defaults to selected when omitted.
     *
     * * `selected` - Selected
     * * `no_suitable_owner` - No suitable owner
     * * `lookup_failed` - Lookup failed */
    reviewer_outcome?: ReviewerSelectionOutcomeEnumApi
    /**
     * Reason the reviewer lookup failed.
     * @maxLength 500
     */
    reviewer_retry_reason?: string
    /**
     * Why no suitable owner exists, with `reviewer_outcome: no_suitable_owner`. Required to clear a report that already has suggested reviewers: without it the current reviewers stay and the response carries a warning. The reason is recorded in the report's work log.
     * @maxLength 500
     */
    reviewer_outcome_reason?: string
    /** Id of the report to edit (must belong to this project). */
    report_id: string
    /**
     * Optional new title. Conventional-commit style (`type(scope): description`) renders with type/scope styling. The pipeline may later re-research and overwrite it.
     * @maxLength 300
     * @nullable
     */
    title?: string | null
    /**
     * Optional new summary. Markdown is supported (headings, lists, code, links; images are not rendered); lead with one plain declarative sentence — it becomes the inbox card headline. A heading, or a bold label on a line of its own with a blank line above it, marks a section that a threaded Slack delivery splits into its own reply. The pipeline may later re-research and overwrite it.
     * @maxLength 20000
     * @nullable
     */
    summary?: string | null
    /**
     * Optional free-form note to append to the report's work log, attributed to this scout. Prefer it over rewriting a report you did not author: a note is additive and keeps the audit trail.
     * @maxLength 10000
     * @nullable
     */
    append_note?: string | null
    /** Set only when `append_note` confirms the finding with no new information. The first four confirmations stay in the work log as entries; later ones only raise the report's corroboration count. Other notes always stay in the work log. */
    corroboration_only?: boolean
    /**
     * Optional observations to add to the report's evidence rail, each becoming a bound signal attributed to this scout — adds to the report's evidence rather than replacing it. Use this for a new observation a reader should be able to check, and `append_note` for commentary (the owning team knows, a deploy fixed it). The report's signal count and weight move with the appended rows. Emit plus every append share a cap of 50 signals per report.
     * @maxItems 50
     * @nullable
     */
    append_evidence?: ReportEvidenceApi[] | null
    /**
     * Optional reviewers to set on the report (each a `github_login` and/or `user_uuid`), replacing any existing list. Use this to route a report that surfaced with no reviewer — it re-runs autostart, so a report that was missing a qualifying reviewer can now open a draft PR. An empty list clears automatic reviewers when correction rules are enabled. Pins, exclusions, and confirmed lists are preserved. Pass expected_reviewers from the report reviewer_assignment.state read before selection.
     * @maxItems 10
     */
    suggested_reviewers?: SuggestedReviewerApi[]
    /**
     * Optional repository to point the report at, as `owner/repo` — the fix for a report that surfaced against the wrong codebase, so you correct it in place instead of filing a duplicate. It replaces the report's current target and re-runs autostart, so a report that had no repository to open a PR against can now open a draft PR. Omit the field to leave the target as it is, and pass the `NO_REPO` sentinel for a report where nothing under version control could change. The response's `repository` reads the target back from the report, and the call fails when the target you named did not land.
     * @nullable
     */
    repository?: string | null
    /**
     * The full set of charts the report should show. Replaces the report's charts rather than adding to them, the way `summary` replaces the summary — so read the report first and send every chart you want kept. Omit the field (or send null) to leave the report's existing charts untouched, and send an empty list to take them all down.
     * @maxItems 20
     * @nullable
     */
    charts?: ReportChartApi[] | null
    /**
     * The report's full impact-metric set, at most 6. Omit it or send null to keep the current set, send an empty list to clear it, or send the complete replacement. Mark one metric `primary` for the key observation and the rest `supporting`, for users, sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode sources, with at most 1000 estimated longitudinal points. An affected-users metric counts distinct people through one series with `math: dau`; never sum its buckets. A `value`/`value_at` snapshot is only an optional cached fallback, and a metric without a query is invalid.
     * @maxItems 6
     * @nullable
     */
    metrics?: ReportMetricWriteApi[] | null
    /**
     * The full set of follow-up prompts (questions or next-step actions) the report should offer above its `Ask AI` box. Replaces the report's prompts rather than adding to them, so send every one you want kept. Omit the field (or send null) to leave them untouched, and send an empty list to take them down, which is what you want once a rewrite has left them pointing at the old report. The report stores at most 3 unique prompts of up to 200 characters each. A prompt past those bounds is left out, not cut, and the rest of the report is stored. `quality_hints` says which bound left a prompt out. When every prompt you send is left out, the stored prompts stay as they were.
     * @maxItems 10
     * @nullable
     * @items.maxLength 2000
     */
    suggested_prompts?: string[] | null
    /**
     * Typed, directed links from this report to others, recording how the work relates. Use `depends_on` when you split one finding into a stack and the second report's fix cannot land until the first one's does, so the order is recorded rather than left to a reader of the diffs. Additive: links join what the report already has rather than replacing them, and only this report gets a row, so link from the side the sentence starts at. Links of the same kind must stay acyclic and every report must be in this project.
     * @maxItems 10
     */
    links?: ReportLinkWriteApi[]
    /**
     * The GitHub issues this report is about, when the finding came from an issue tracker. Pass the issue whenever the report is about one, so the report links back to it: a GitHub issue signal for the same issue then joins this report instead of opening a second one. When the project turned on GitHub issue comments, the issue gets one comment that links the report once its GitHub source ingests the issue. At most 5 per call. Additive: issues join the ones the report already names, and an issue it already names is skipped. Only a newly added issue gets a comment.
     * @maxItems 5
     */
    source_issues?: SourceIssueWriteApi[]
    /**
     * GitHub pull request URLs (`https://github.com/<owner>/<repo>/pull/<number>`) that fix what this report describes, when you found a fix that a person or another agent already opened. A linked pull request is the report's implementation: the report resolves on its own when every linked pull request is closed or merged and at least one merged, and a merged pull request resolves it at once. Additive: a pull request the report already links is skipped. Linking does not claim the report and does not change the pull request itself (no labels, reviewers, or ready-for-review). Link only a pull request whose diff targets this report's cause. The edit refuses a pull request outside the report's repository, one GitHub cannot read, and one closed without merging. At most 5 per call.
     * @maxItems 5
     * @items.maxLength 2048
     */
    pull_requests?: string[]
    /**
     * The report's full set of slug tags, at most 10. Replaces the report's tags rather than adding to them, so send every tag you want kept. Omit the field (or send null) to leave them untouched, and send an empty list to remove them. Reuse a slug the project already uses before you coin a new one.
     * @maxItems 10
     * @nullable
     */
    tags?: string[] | null
    /** Set this only when your rewrite changes what the fix should be: a different root cause, a different file or layer, a materially wider or narrower scope. More evidence for the same fix is not a reason, because the report's open pull request already implements it: put that in `append_note`. Setting it true records a replacement decision for a ready report. Policy and eligibility checks gate the replacement. The existing pull request closes only after a successful, verified replacement. Technical failures retry automatically; policy blocks wait for a new edit or research trigger. Only honored alongside a `title` or `summary` that actually changes, and only within the first four content revisions, including revisions that did not request replacement. When the flag is not applied, `warnings` says why. */
    supersedes_implementation?: boolean
    /** Optional new actionability call, for when new evidence changed your judgment. Replaces the report's actionability decision and re-runs autostart: `immediately_actionable` can open a draft PR, `requires_human_input` and `not_actionable` stop autostart from opening one. The report's inbox status does not change. Send it with `actionability_explanation`, and with `already_addressed` when the issue is handled, since the three replace the decision as one unit.
     *
     * * `immediately_actionable` - immediately_actionable
     * * `requires_human_input` - requires_human_input
     * * `not_actionable` - not_actionable */
    actionability?: ActionabilityEnumApi | null
    /**
     * 2-3 sentence evidence-grounded justification for `actionability`. Required when you set it.
     * @nullable
     */
    actionability_explanation?: string | null
    /**
     * Whether the issue is already handled: fixed, or with a fix in flight. Part of the actionability decision, so it requires `actionability` and `actionability_explanation` too; omitted means false. Set it when a fix lands or starts, so autostart does not open a duplicate PR.
     * @nullable
     */
    already_addressed?: boolean | null
    /** Optional new priority (`P0`-`P4`), for when the issue escalated or eased. Replaces the report's priority and re-runs autostart, which needs a priority to open a draft PR. Requires `priority_explanation`.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    priority?: AutonomyPriorityEnumApi | null
    /**
     * 2-3 sentence justification for `priority`. Required when `priority` is set.
     * @nullable
     */
    priority_explanation?: string | null
}

export interface EditReportWarningApi {
    /** The request field the edit did not apply. */
    field: string
    /** Why the field was not applied. The rest of the edit landed. */
    message: string
}

export interface EditReportResponseApi {
    /** Id of the edited report. */
    report_id: string
    /** Which presentation fields changed (e.g. `title`, `summary`); empty if only a note was appended. */
    updated_fields: string[]
    /** Whether the edit included a note. True for a collapsed corroboration too, where the report's count moves and no work-log entry is written. Read `corroboration_collapsed` to tell the two apart. */
    note_appended: boolean
    /** How many observations this edit added to the report's evidence rail; 0 if none. */
    evidence_appended: number
    /** How many typed report-to-report links this edit wrote; 0 if none. */
    links_appended: number
    /** How many source issues this edit added that the report did not name yet; 0 if none. */
    source_issues_appended: number
    /** How many pull requests this edit linked that the report did not link yet; 0 if none. */
    pull_requests_linked: number
    /** Whether the report's suggested reviewers were replaced. */
    reviewers_set: boolean
    /** Whether the report's repository was replaced (true for a cleared target too). */
    repository_set: boolean
    /**
     * The repository the report points at now, read back from the report rather than echoed from the request; null when the report has no target. Compare it with the `repository` you sent to confirm the correction landed.
     * @nullable
     */
    repository: string | null
    /**
     * How many charts the report now shows, or null if the edit left its charts as they were (the field omitted, or a re-send of what was already stored). 0 means the edit took the report's charts down.
     * @nullable
     */
    charts_set: number | null
    /**
     * How many impact metrics the report now shows, or null when untouched/unchanged. 0 means the edit removed every metric.
     * @nullable
     */
    metrics_set: number | null
    /**
     * How many prompts the report now suggests, or null if the edit left them as they were (the field omitted, or a re-send of what was already stored). 0 means the edit took the report's suggested prompts down.
     * @nullable
     */
    suggested_prompts_set: number | null
    /**
     * How many tags the report now carries, or null if the edit left them as they were (the field omitted, or a re-send of what was already stored). 0 means the edit removed the report's tags.
     * @nullable
     */
    tags_set: number | null
    /** Whether this edit actually rewrote the report's title or summary. False for a note, a reviewer change, or a re-send of the text the report already had. */
    is_content_revision: boolean
    /** How many times a scout has rewritten this report's title or summary, counting this edit. */
    content_revision_count: number
    /** Whether the edit recorded that the report's pull request should be replaced. False when you did not ask for it, when the edit changed no content, or when the report has already been rewritten too many times. */
    supersedes_implementation: boolean
    /** Which work decisions the edit replaced (`actionability`, `priority`). Empty when you set none, or re-sent the decisions the report already held. */
    decision_fields_set: string[]
    /** Request fields the edit did not apply, each with the reason. Empty when every field applied. */
    warnings: EditReportWarningApi[]
    /** Quality checks the title, summary, or suggested prompts matched. A `repair` hint means what was stored differs from what you sent: escape the JSON one time only next time, and keep suggested prompts within their bounds. A `hint` means the text was stored as sent: correct it with edit_report if the hint applies. Empty when no check matched. */
    quality_hints: ReportQualityHintApi[]
    /** Whether your note raised the report's corroboration count instead of landing as its own entry. Only notes marked corroboration_only can collapse; free-form notes remain in the work log. */
    corroboration_collapsed: boolean
}

/**
 * One finding a scout run emitted to the inbox — the persisted, queryable record of
 * *what* the run surfaced, returned by `scout-runs-emissions-list`. The emitted text
 * lives in `description`; `source_id` is the join key (`run:<run_id>:finding:<finding_id>`)
 * back into the underlying signal store.
 */
export interface SignalScoutEmissionApi {
    readonly id: string
    /** UUID of the `SignalScoutRun` that emitted this finding. */
    run_id: string
    /** Stable id the finding was emitted under; matches an entry in the run's `emitted_finding_ids`. */
    finding_id: string
    /** The emitted finding prose — the signal's `description` as surfaced to the inbox. */
    description: string
    /** Optional severity tag — one of P0, P1, P2, P3, P4 — or null if the run didn't set one.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    severity: AutonomyPriorityEnumApi | null
    /** Slug tags the scout attached to this finding (lowercase kebab-case, e.g. `cost-spike`). Empty list when the run set none. */
    tags: string[]
    /** Deterministic `run:<run_id>:finding:<finding_id>` — the join key into the underlying signal store. */
    source_id: string
    /** ISO-8601 timestamp the finding was emitted. */
    emitted_at: string
}

/**
 * Minimal inbox `SignalReport` projection for the scout reverse lookup — just enough
 * for the scout UI to render a clickable chip and deep-link into the inbox, which loads
 * the full report itself.
 */
export interface LinkedSignalReportApi {
    /** UUID of the linked `SignalReport`. */
    id: string
    /**
     * LLM-generated report title, or null if the report hasn't been summarised yet.
     * @nullable
     */
    title: string | null
    /** Current report status (e.g. `potential`, `ready`, `resolved`). */
    status: string
}

/**
 * One finding the run emitted, paired with the inbox report (if any) its signal grouped into.
 *
 * Best-effort reverse of the report -> signals link: `report` is null when the finding hasn't
 * grouped into a report yet, was de-duplicated away, or its signal was deleted.
 */
export interface ScoutEmissionReportLinkApi {
    /** Stable id the finding was emitted under. */
    finding_id: string
    /** Deterministic `run:<run_id>:finding:<finding_id>` join key into the signal store. */
    source_id: string
    /** The inbox report this finding linked to, or null if none could be resolved. */
    report: LinkedSignalReportApi | null
}

/**
 * One citation attached to a finding. Mirrors `SignalsScoutEvidenceEntry`.
 */
export interface EvidenceEntryApi {
    /** Source the citation came from (`error_tracking`, `session_replay`, `logs`, ...). */
    source_product: string
    /** One-sentence prose about why this evidence supports the finding. */
    summary: string
    /**
     * Optional ID of the cited entity (issue id, recording id, log query id).
     * @nullable
     */
    entity_id?: string | null
}

export interface TimeRangeApi {
    /** ISO-8601 inclusive lower bound for the finding's window. */
    date_from: string
    /** ISO-8601 inclusive upper bound for the finding's window. */
    date_to: string
}

/**
 * Request body for `emit-finding`. Run attribution is taken from the URL path.
 */
export interface EmitFindingRequestApi {
    /**
     * Canonical evidence-bundle prose. Becomes the signal's `description`.
     * @maxLength 50000
     */
    description: string
    /**
     * Citations supporting the finding. Capped at 20 entries.
     * @maxItems 20
     */
    evidence: EvidenceEntryApi[]
    /**
     * Optional one-line hypothesis the finding tests.
     * @nullable
     */
    hypothesis?: string | null
    /** Optional severity tag — one of P0, P1, P2, P3, P4. Informational only.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    severity?: AutonomyPriorityEnumApi | null
    /** Optional keys for downstream dedupe (e.g. `error_tracking_issue:<id>`). */
    dedupe_keys?: string[]
    /**
     * Optional category tags as lowercase kebab-case slugs (e.g. `cost-spike`, `silent-failure`), max 10. Reuse the vocabulary in your `tags:<domain>:taxonomy` scratchpad entry when a tag fits; coin a new slug when a genuinely new category emerges. Near-miss formats are normalized to slugs; persisted in the signal's `extra.tags` and on the emission row.
     * @maxItems 10
     * @items.maxLength 50
     */
    tags?: string[]
    /** Optional time window the finding refers to. */
    time_range?: TimeRangeApi | null
    /**
     * Optional MCP trace id for cross-system debugging.
     * @nullable
     */
    mcp_trace_id?: string | null
    /**
     * Stable id for this finding, baked into the signal's source_id for traceability. NOT a dedupe key — re-emitting the same id creates another signal.
     * @maxLength 100
     * @nullable
     */
    finding_id?: string | null
}

export interface EmitFindingResponseApi {
    /** Stable id for the finding (echoed back from request, or generated). */
    finding_id: string
    /** Whether `emit_signal` was actually fired. */
    emitted: boolean
    /**
     * `ai_processing_not_approved` | `source_disabled` | null when emitted normally.
     * @nullable
     */
    skipped_reason: string | null
    /**
     * One-line, actionable next step when `skipped_reason` is set and the block is fixable (e.g. an org admin must approve AI data processing). Null when emitted normally or the skip isn't something the scout can act on.
     * @nullable
     */
    remediation: string | null
}

/**
 * * `desktop` - desktop
 * * `mobile` - mobile
 */
export type FormFactorEnumApi = (typeof FormFactorEnumApi)[keyof typeof FormFactorEnumApi]

export const FormFactorEnumApi = {
    Desktop: 'desktop',
    Mobile: 'mobile',
} as const

/**
 * Request body for `scout-lighthouse-audit`: one page, one device profile.
 */
export interface LighthouseAuditRequestApi {
    /**
     * The page to audit. Must be an https url on an allowed host — public PostHog pages only. Pages behind a login cannot be audited: the browser signs in to nothing, so it would measure the login screen and report its numbers as the page's. A url that redirects off the allowed hosts is rejected for the same reason.
     * @maxLength 2000
     */
    url: string
    /** Which device profile to emulate. Desktop and mobile produce different numbers, so audit the one whose field data you are explaining.
     *
     * * `desktop` - desktop
     * * `mobile` - mobile */
    form_factor?: FormFactorEnumApi
}

/**
 * Lab metrics from this run: `lcp_ms`, `fcp_ms`, `cls`, `tbt_ms`, `speed_index_ms`, `tti_ms`. One throttled cold load, not a p75 over real users — use it to explain a field finding, never to replace one.
 */
export type LighthouseAuditResponseApiMetrics = { [key: string]: number }

/**
 * The element the browser chose as the Largest Contentful Paint.
 */
export interface LcpElementApi {
    /**
     * CSS selector for the element.
     * @nullable
     */
    selector: string | null
    /**
     * The element's opening tag, truncated by Lighthouse.
     * @nullable
     */
    snippet: string | null
    /**
     * Human-readable label, usually the alt or text.
     * @nullable
     */
    node_label: string | null
}

/**
 * One phase of the LCP timeline, which is where the time actually went.
 */
export interface LcpPhaseApi {
    /** Lighthouse's own label for this subpart of the LCP, e.g. 'Time to first byte' or 'Element render delay'. Passed through verbatim, so the exact wording follows the Lighthouse version. */
    phase: string
    /**
     * Milliseconds spent in this phase.
     * @nullable
     */
    timing_ms: number | null
    /**
     * This subpart's share of the total LCP, e.g. '62%'.
     * @nullable
     */
    percent: string | null
}

/**
 * A failing check or a savings estimate from the audit.
 */
export interface AuditOpportunityApi {
    /** Lighthouse audit id, for example `prioritize-lcp-image`. */
    audit_id: string
    /** Lighthouse's own title for the check. */
    title: string
    /**
     * Estimated milliseconds this would save. Null for a pass/fail check with no estimate.
     * @nullable
     */
    savings_ms: number | null
}

/**
 * The audit, reduced to what a web vitals finding cites.
 *
 * The full Lighthouse report runs to a few hundred KB of detail no finding ever quotes, so the
 * response carries the metrics, the LCP element and its phase breakdown, and the ranked
 * opportunities, and drops the rest.
 */
export interface LighthouseAuditResponseApi {
    /** The url that was audited. */
    requested_url: string
    /**
     * Where the browser ended up after redirects.
     * @nullable
     */
    final_url: string | null
    /** The device profile the audit emulated. */
    form_factor: string
    /**
     * The Lighthouse version that produced this report. Audit ids move between major versions, so cite it when an expected field came back empty.
     * @nullable
     */
    lighthouse_version: string | null
    /**
     * Lighthouse performance score out of 100 for this run.
     * @nullable
     */
    performance_score: number | null
    /** Lab metrics from this run: `lcp_ms`, `fcp_ms`, `cls`, `tbt_ms`, `speed_index_ms`, `tti_ms`. One throttled cold load, not a p75 over real users — use it to explain a field finding, never to replace one. */
    metrics: LighthouseAuditResponseApiMetrics
    /** The element the browser chose as the LCP, or null when Lighthouse could not name one. */
    lcp_element: LcpElementApi | null
    /** Where the LCP time went, phase by phase. Empty when the report omits the breakdown. */
    lcp_phases: LcpPhaseApi[]
    /** LCP-specific checks this page failed, such as an unprioritized or lazy-loaded hero image. */
    lcp_checks_failed: AuditOpportunityApi[]
    /** Ranked savings estimates across the whole page, largest first. */
    opportunities: AuditOpportunityApi[]
    /** How many audits this run may still spend. Each run gets 5. */
    audits_remaining: number
}

/**
 * * `sufficient` - Sufficient
 * * `insufficient` - Insufficient
 * * `unsupported` - Unsupported
 * * `errored` - Errored
 */
export type SignalReportMonitoringResultEvidenceStatusEnumApi =
    (typeof SignalReportMonitoringResultEvidenceStatusEnumApi)[keyof typeof SignalReportMonitoringResultEvidenceStatusEnumApi]

export const SignalReportMonitoringResultEvidenceStatusEnumApi = {
    Sufficient: 'sufficient',
    Insufficient: 'insufficient',
    Unsupported: 'unsupported',
    Errored: 'errored',
} as const

export interface SubmitMonitoringResultRequestApi {
    /** Whether the fixed-window evidence is sufficient, insufficient, unsupported, or errored.
     *
     * * `sufficient` - Sufficient
     * * `insufficient` - Insufficient
     * * `unsupported` - Unsupported
     * * `errored` - Errored */
    evidence_status: SignalReportMonitoringResultEvidenceStatusEnumApi
    /**
     * Explain why the evidence supports this qualification. Must not be blank.
     * @minLength 1
     * @maxLength 2000
     */
    evidence_reason: string
    /**
     * Whether the authored expectation holds: a boolean for sufficient evidence, null for unsupported or errored evidence.
     * @nullable
     */
    expectation_matches: boolean | null
    /**
     * Explain the conclusion using evidence from the assignment's fixed window.
     * @minLength 1
     * @maxLength 16000
     */
    explanation: string
    /**
     * Evidence references supporting the conclusion, or an empty list when none are available.
     * @maxItems 50
     * @items.minLength 1
     */
    evidence_refs: string[]
}

export interface SubmitMonitoringResultResponseApi {
    /** True when the result is stored, including an identical retry. */
    accepted: boolean
    /** The immutable Monitoring result's identifier. */
    result_id: string
    /** The recorded verdict; this does not change the report's status.
     *
     * * `passed` - Passed
     * * `failed` - Failed
     * * `errored` - Errored
     * * `inconclusive` - Inconclusive */
    outcome: SignalReportCheckOutcomeEnumApi
}

/**
 * The record itself, as a JSON object. Must validate against the scout config's `structured_output_schema` (shown in the run prompt); any invalid record fails the whole call with nothing written.
 */
export type StructuredOutputRecordApiPayload = { [key: string]: unknown }

/**
 * One record submitted through `scout-record-output`.
 */
export interface StructuredOutputRecordApi {
    /** The record itself, as a JSON object. Must validate against the scout config's `structured_output_schema` (shown in the run prompt); any invalid record fails the whole call with nothing written. */
    payload: StructuredOutputRecordApiPayload
    /**
     * Optional key naming what this record is about — a report id, URL, account key — so per-entity lookups don't need to parse `payload`. Omit for a run-level record.
     * @maxLength 200
     * @nullable
     */
    subject?: string | null
}

/**
 * Request body for `scout-record-output`: a batch of schema-validated records.
 */
export interface RecordStructuredOutputRequestApi {
    /**
     * Records to record, each validated against the scout config's `structured_output_schema`. All-or-nothing: if any record fails validation, nothing is written and the error names the failing records. Capped at 100 per call; batch per-entity judgments rather than calling once per record.
     * @minItems 1
     * @maxItems 100
     */
    records: StructuredOutputRecordApi[]
}

/**
 * Outcome of an accepted `scout-record-output` call.
 */
export interface RecordStructuredOutputResponseApi {
    /** How many records were recorded (all of them, or none). */
    recorded_count: number
    /** Deterministic event ids of the recorded `$scout_structured_output` events, in submission order. Stable across a resubmission of the identical batch, which is what makes retrying a failed delivery safe. */
    record_ids: string[]
}

/**
 * Request body for `scout-report-check-cancel`.
 */
export interface CancelReportCheckRequestApi {
    /** The check to stop. Its recorded results stay on the report. */
    check_id: string
}

/**
 * One check as a scout run reads it back.
 */
export interface ScoutCheckSummaryApi {
    /** The check. */
    check_id: string
    /** The report it is attached to. */
    report_id: string
    /** The expectation the check states. */
    title: string
    /** `metric_threshold` (the coordinator measures it) or `agent` (a run does). */
    kind: string
    /** `pending` while the check waits for the report to resolve, `active` while it still runs; every other value is terminal. */
    status: string
    /** When the check next runs. Provisional while it is `pending`. */
    next_run_at: string
    /**
     * Verdict of the most recent run; null before the first.
     * @nullable
     */
    last_outcome: string | null
    /**
     * Why the most recent run was `inconclusive`: `awaiting_data`, `unmeasurable`, `needs_manual_verification`, or `no_fix_to_measure`. Null on any other outcome.
     * @nullable
     */
    last_outcome_reason: string | null
    /** Where the check is in its run cycle. `waiting_on_report`: pending, no fix to measure yet. `paused`: active, but its report is suppressed or its horizon passed, so nothing runs it. `scheduled`: active, not due yet. `due`: due now, so a run on the check's scout may record the verdict. `queued`: a run was dispatched and has not started. `running`: the dispatched run started and has time left. `stale`: the dispatched run recorded nothing in its window, so the coordinator dispatches again. Any other value is the terminal status. */
    run_state: string
    /** True while an `agent` check waits on a dispatched run to record its verdict. */
    waiting_on_run: boolean
    /**
     * The scout run the coordinator dispatched for the check, once it started. Null while queued.
     * @nullable
     */
    dispatched_run_id: string | null
    /**
     * When the coordinator last dispatched a run for the check. Null when no run waits.
     * @nullable
     */
    dispatched_at: string | null
}

/**
 * Request body for `scout-report-check-create`: one forward-looking check on a report.
 *
 * The REST body plus the report it attaches to. Subclassed rather than restated so the schedule
 * bounds a scout writes under are the ones the endpoint enforces, with no second copy to drift.
 */
export interface CreateReportCheckRequestApi {
    /**
     * Short label for the expectation, e.g. `Checkout 500s stay below 10 a day`.
     * @maxLength 200
     */
    title: string
    /**
     * Why the check is worth running.
     * @maxLength 2000
     */
    rationale?: string
    /** How the check is evaluated.
     *
     * * `metric_threshold` - Metric Threshold
     * * `agent` - Agent */
    kind: SignalReportCheckKindEnumApi
    /** What the check measures and what the result must satisfy; the shape depends on `kind`. */
    config: SignalReportCheckConfigApi
    /** When to first evaluate the check. Must be in the future and within 90 days. Defaults to 7 days from now. */
    next_run_at?: string
    /**
     * Gap between runs for a recurring check, between 360 and 129600 minutes. Omit for a one-shot check.
     * @minimum 360
     * @maximum 129600
     * @nullable
     */
    run_interval_minutes?: number | null
    /**
     * How many times to evaluate the check, at most 10. Defaults to 1.
     * @minimum 1
     * @maximum 10
     */
    runs_remaining?: number
    /** Horizon after which the check retires unrun. Defaults to 30 days after the last scheduled run, or the 90-day horizon if that comes first. */
    expires_at?: string
    /** The report the check attaches to. */
    report_id: string
}

/**
 * Request body for `scout-send-message`: one message on an owner-set route.
 */
export interface SendScoutMessageRequestApi {
    /**
     * Key of the route to send on, from the scout config's `output_destinations.messages`. The route decides who receives the message; the scout never names a recipient.
     * @maxLength 64
     */
    route: string
    /**
     * Id of the report this message is about. Required unless the scout is on a dry run. The report must belong to this project and must have been written or edited by this run.
     * @maxLength 64
     * @nullable
     */
    report_id?: string | null
    /**
     * Short plain-text title. At most 80 characters.
     * @maxLength 80
     */
    title: string
    /**
     * Markdown body with the links the reader needs. At most 500 characters. A link whose label looks like an address on another host is shown as the bare URL.
     * @maxLength 500
     */
    body: string
    /**
     * Stable id for the subject of the message, for example `pr-12345`. A message whose route and key were sent in the last 30 days is refused as a duplicate. A second call in the same run with the same route and key replaces the queued message.
     * @maxLength 200
     */
    dedupe_key: string
}

/**
 * * `queued` - Queued
 * * `replaced` - Replaced
 * * `duplicate` - Duplicate
 * * `over_cap` - Over Cap
 * * `dry_run` - Dry Run
 */
export type SendMessageOutcomeEnumApi = (typeof SendMessageOutcomeEnumApi)[keyof typeof SendMessageOutcomeEnumApi]

export const SendMessageOutcomeEnumApi = {
    Queued: 'queued',
    Replaced: 'replaced',
    Duplicate: 'duplicate',
    OverCap: 'over_cap',
    DryRun: 'dry_run',
} as const

/**
 * Outcome of a `scout-send-message` call.
 */
export interface SendScoutMessageResponseApi {
    /** `queued`: saved and sent when the run ends. `replaced`: this run already queued a message on this route and key, and it now holds this content. `duplicate`: the route and key were sent in the last 30 days, so nothing was queued. `over_cap`: the scout reached its message limit, so nothing was queued. `dry_run`: recorded for review and never sent.
     *
     * * `queued` - Queued
     * * `replaced` - Replaced
     * * `duplicate` - Duplicate
     * * `over_cap` - Over Cap
     * * `dry_run` - Dry Run */
    outcome: SendMessageOutcomeEnumApi
    /**
     * Id of the queued message, or null when nothing was queued.
     * @nullable
     */
    message_id: string | null
    /** On `duplicate`: the keys recently sent on this route, newest first. Empty otherwise. */
    recent_dedupe_keys: string[]
}

/**
 * Request body for the batched emissions / emission-reports lookups: the set of run UUIDs to
 * resolve in one call. Collapses the findings UI's old per-run fan-out (one request — and for the
 * reports lookup, one ClickHouse round-trip — per emitted run) into a single request.
 */
export interface ScoutRunIdsBatchRequestApi {
    /**
     * UUIDs of the `SignalScoutRun` rows to resolve in one batch. Run ids belonging to another team are silently ignored (they contribute no rows) rather than failing the whole request. Capped at 200 ids per call.
     * @maxItems 200
     */
    run_ids: string[]
}

/**
 * Fleet-wide tally of recent scout output — legacy `emit_signal` findings plus reports
 * authored/edited via the report channel. Backs the "Scout findings" callout so it renders
 * from one cheap query instead of the client walking the whole paginated runs window.
 */
export interface FleetFindingsSummaryApi {
    /** Total findings the fleet emitted in the window — the sum of each run's `emitted_count`, over the most recent 120 runs that produced output. */
    count: number
    /** Number of distinct scouts (skills) that produced output in the window — emitted a finding, or authored/edited an inbox report that survives the 50-report cap (a report-only scout whose touched reports all fell outside the cap is not counted, matching the findings page's scout filter). */
    scout_count: number
    /** Number of distinct inbox reports scouts authored via `emit_report`, deduped across runs, over the same most-recent-120-output-runs set as `count`, capped to the 50 most recently touched reports (the same slice the findings page lists). */
    authored_report_count: number
    /** Number of distinct inbox reports scouts edited via `edit_report`, deduped across runs, over the same most-recent-120-output-runs set as `count`, capped to the 50 most recently touched reports (the same slice the findings page lists) and excluding reports also authored within that set (authoring supersedes an edit; a report whose authoring run falls outside the cap counts as edited). */
    edited_report_count: number
    /** Number of scout runs created in the window, whether or not they produced output. Unlike the report tallies it is not capped, so it is the fleet's activity over the same span the output counts describe. */
    run_count: number
    /**
     * ISO-8601 timestamp of the most recent output run (TaskRun completion, falling back to run creation), or null when nothing was produced in the window.
     * @nullable
     */
    latest_at: string | null
}

/**
 * Request body for `remember`.
 */
export interface RememberRequestApi {
    /**
     * Short stable ID for what you're tracking, e.g. `noise:<fingerprint>`; max 300 chars, the note goes in `content`. Unique per team; re-using a key overwrites the entry. Never embed a date, timestamp, or run id (that mints a new row every run). For run state, use one fixed key and keep the timestamp in `content`.
     * @maxLength 300
     */
    key: string
    /**
     * Markdown to write. Future prompts read it verbatim and people read it directly, so structured Markdown (headings, bullets, inline code for ids) is easier to skim than a wall of prose.
     * @maxLength 50000
     */
    content: string
    /**
     * Run that authored this memory; persisted as `created_by_run_id` for lineage. Best-effort — a `run_id` that is unparseable, or that isn't a run on this project, is dropped rather than rejected, so the memory write is never lost. Omit it and the lineage still lands: a write from a scout sandbox is attributed to that sandbox's own run. A report-pipeline caller is attributed by its stage and does not pass one.
     * @nullable
     */
    run_id?: string | null
    /**
     * Optional ISO-8601 expiry for a memory that's only true for a while (a cooldown, a window you're watching). After this time the entry drops out of searches, so you don't have to come back and forget it. Omit for a durable memory — every write sets the whole entry, so omitting it on a later write clears an expiry set earlier. Best-effort — a value that can't be parsed or is already in the past is dropped (the memory stays durable), not rejected, so the memory write is never lost.
     * @nullable
     */
    expires_at?: string | null
    /** Optional precondition: the `updated_at` you read for this key from `scout-scratchpad-search`, sent back unchanged. The write happens only when the stored entry still has this `updated_at`. When the entry changed since you read it, or no entry has this key, nothing is written and the call returns 409 with the entry's current `updated_at`. Read the entry again and decide. Omit it to overwrite unconditionally. A value that can't be parsed is rejected, not dropped. */
    if_updated_at?: string
}

export interface RememberConflictApi {
    /** Why nothing was written. */
    detail: string
    /**
     * The stored entry's current ISO-8601 `updated_at`, or null when no entry has this key.
     * @nullable
     */
    updated_at: string | null
}

/**
 * Request body for `forget`.
 */
export interface ForgetRequestApi {
    /**
     * Memory key to delete.
     * @maxLength 300
     */
    key: string
}

export interface ForgetResponseApi {
    /** Whether a row was actually removed (false if the key didn't exist). */
    deleted: boolean
}

export interface SpaceGoalInsightApi {
    /** Short ID of the saved insight. */
    readonly short_id: string
    /** Name of the insight. */
    readonly name: string
    /** Link to the insight in PostHog. */
    readonly url: string
}

export interface SpaceGoalApi {
    /** Identifier of the goal. */
    readonly id: string
    /** What the space is trying to achieve. */
    readonly text: string
    /** Place in the space's list of goals, from 0. */
    readonly position: number
    /** The saved insight that shows the goal. Null when the goal has none, or when you cannot view it. */
    readonly insight: SpaceGoalInsightApi | null
}

/**
 * * `proposed` - Proposed
 * * `draft` - Draft
 * * `ready` - Ready
 * * `building` - Building
 * * `done` - Done
 * * `dismissed` - Dismissed
 */
export type SignalSpaceSpecStateEnumApi = (typeof SignalSpaceSpecStateEnumApi)[keyof typeof SignalSpaceSpecStateEnumApi]

export const SignalSpaceSpecStateEnumApi = {
    Proposed: 'proposed',
    Draft: 'draft',
    Ready: 'ready',
    Building: 'building',
    Done: 'done',
    Dismissed: 'dismissed',
} as const

export interface ScoutSpaceOpenSpecApi {
    /** Identifier of the spec. */
    readonly id: string
    /** Title of the spec. */
    readonly title: string
    /** State of the spec.
     *
     * * `proposed` - Proposed
     * * `draft` - Draft
     * * `ready` - Ready
     * * `building` - Building
     * * `done` - Done
     * * `dismissed` - Dismissed */
    readonly state: SignalSpaceSpecStateEnumApi
}

export interface ScoutSpaceApi {
    /** Identifier of the space. */
    readonly id: string
    /** Name of the space. */
    readonly name: string
    /** What Self-driving handles in the space. */
    readonly description: string
    /** The space's goals, in order. */
    readonly goals: readonly SpaceGoalApi[]
    /** The whole context document, as markdown. */
    readonly context_markdown: string
    /** Version of the context document. Send it as `base_version` when you write. */
    readonly context_version: number
    /** The space's specs that are proposed, draft, ready or building. */
    readonly open_specs: readonly ScoutSpaceOpenSpecApi[]
}

export interface SpaceErrorApi {
    /** Kind of error, such as `validation_error`. */
    type: string
    /** Machine-readable reason, such as `folder_exists` or `context_conflict`. */
    code: string
    /** What went wrong. */
    detail: string
    /**
     * The request field the error is about, when there is one.
     * @nullable
     */
    attr: string | null
}

export interface ScoutSpaceGoalDraftApi {
    /**
     * What the space is trying to achieve, in a sentence.
     * @maxLength 500
     */
    text: string
    /**
     * Short ID of a saved insight that shows the goal. Give one only when you confirmed it exists.
     * @maxLength 12
     * @nullable
     */
    insight_short_id?: string | null
}

export interface PatchedScoutSpaceUpdateApi {
    /**
     * What Self-driving should handle in the space.
     * @maxLength 2000
     */
    description?: string
    /**
     * The space's goals, in order. Replaces the whole list.
     * @maxItems 10
     */
    goals?: ScoutSpaceGoalDraftApi[]
}

export interface SpaceContextUpdateApi {
    /** The whole new document, as markdown. At most 100000 bytes. */
    markdown: string
    /**
     * The `version` you read. The write is refused when the document changed after it.
     * @minimum 0
     */
    base_version: number
}

export interface SpaceContextApi {
    /** Short ID of the notebook that holds the context document. */
    readonly notebook_short_id: string
    /** The whole context document, as markdown. */
    readonly markdown: string
    /** Version of the document. Send it as `base_version` when you write. */
    readonly version: number
    /** When the document last changed. */
    readonly updated_at: string
    /** Who last changed the document. Null when a scout did. */
    readonly updated_by: UserBasicApi | null
}

export interface SpaceConflictExtraApi {
    /** The document's version now. Read the document again, then send this as `base_version`. */
    current_version: number
}

export interface SpaceConflictErrorApi {
    /** Kind of error, such as `validation_error`. */
    type: string
    /** Machine-readable reason, such as `folder_exists` or `context_conflict`. */
    code: string
    /** What went wrong. */
    detail: string
    /**
     * The request field the error is about, when there is one.
     * @nullable
     */
    attr: string | null
    /** What a retry needs. */
    extra: SpaceConflictExtraApi
}

export interface SpaceReportsAddApi {
    /**
     * Reports to put in the space. A report that is already in the space stays as it is.
     * @minItems 1
     * @maxItems 100
     */
    report_ids: string[]
}

export interface ScoutSpaceScoutDraftApi {
    /**
     * Name of the new scout.
     * @maxLength 200
     */
    display_name: string
    /**
     * What the scout looks at and what it reports, limited to the space's area.
     * @maxLength 20000
     */
    instructions: string
    /**
     * Tags for the new scout.
     * @maxItems 10
     * @items.maxLength 50
     */
    tags?: string[]
}

export interface ScoutSpaceSetupApi {
    /**
     * Name of the space to create.
     * @maxLength 100
     */
    name: string
    /**
     * What Self-driving should handle in the space.
     * @maxLength 2000
     */
    description: string
    /**
     * One to three goals for the space, in order.
     * @minItems 1
     * @maxItems 3
     */
    goals: ScoutSpaceGoalDraftApi[]
    /** The context document, as markdown. State only what you verified. Put what you could not determine under “Open questions”. */
    context_markdown: string
    /**
     * Skill names of existing scouts to put in the space.
     * @maxItems 50
     * @items.maxLength 200
     */
    attach_scouts?: string[]
    /**
     * Up to three new scouts to create in the space.
     * @maxItems 3
     */
    create_scouts?: ScoutSpaceScoutDraftApi[]
    /**
     * Recent reports whose content clearly belongs in the space.
     * @maxItems 50
     */
    report_ids?: string[]
}

export interface SpaceCountsApi {
    /** Reports in the space that are not resolved, closed, failed or dismissed. */
    readonly open_reports: number
    /** Scouts that run in the space. */
    readonly scouts: number
    /** Specs in the space that are proposed, draft, ready or building. */
    readonly open_specs: number
}

export interface SpaceApi {
    /** Identifier of the space. */
    readonly id: string
    /** Name of the space, which is the name of its collection. */
    readonly name: string
    /** What Self-driving handles in the space. Scouts that run in the space read it. */
    readonly description: string
    /** Identifier of the collection, a top-level folder of the file system. */
    readonly collection_id: string
    /** File system path of the collection. */
    readonly collection_path: string
    /**
     * Short ID of the notebook that holds the space's context document. Null when it was deleted.
     * @nullable
     */
    readonly context_notebook_short_id: string | null
    /** The space's goals, in order. */
    readonly goals: readonly SpaceGoalApi[]
    /** How much the space holds. */
    readonly counts: SpaceCountsApi
    /** Who created the space. */
    readonly created_by: UserBasicApi | null
    /** When the space was created. */
    readonly created_at: string
    /** When the space's name or description changed. */
    readonly updated_at: string
}

export interface ScoutSpaceSpecProposeApi {
    /**
     * Title of the spec.
     * @maxLength 200
     */
    title: string
    /** The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to their pages in PostHog. At most 100000 bytes. */
    body_markdown: string
    /**
     * The reports that point at the same missing capability or the same cause.
     * @maxItems 50
     */
    evidence_report_ids?: string[]
}

/**
 * * `person` - Person
 * * `scout` - Scout
 */
export type SpaceSpecProposerKindEnumApi =
    (typeof SpaceSpecProposerKindEnumApi)[keyof typeof SpaceSpecProposerKindEnumApi]

export const SpaceSpecProposerKindEnumApi = {
    Person: 'person',
    Scout: 'scout',
} as const

export interface SpaceSpecProposerApi {
    /** Whether a person or a scout wrote the spec.
     *
     * * `person` - Person
     * * `scout` - Scout */
    readonly kind: SpaceSpecProposerKindEnumApi
    /** The person's name, or the scout's skill name. */
    readonly name: string
}

export interface SpaceSpecEvidenceApi {
    /** Identifier of the cited report. */
    readonly report_id: string
    /**
     * Title of the cited report.
     * @nullable
     */
    readonly title: string | null
    /** Status of the cited report.
     *
     * * `potential` - Potential
     * * `candidate` - Candidate
     * * `in_progress` - In Progress
     * * `pending_input` - Pending Input
     * * `ready` - Ready
     * * `monitoring` - Monitoring
     * * `resolved` - Resolved
     * * `closed` - Closed
     * * `failed` - Failed
     * * `deleted` - Deleted
     * * `suppressed` - Suppressed */
    readonly status: SignalReportStatusEnumApi
}

export interface SpaceSpecApi {
    /** Identifier of the spec. */
    readonly id: string
    /** Title of the spec. */
    readonly title: string
    /** `proposed` when a scout wrote it and no person accepted it yet. `draft` while a person works on it. `ready` when an agent can build it. Then `building` and `done`. `dismissed` when a person turned it down.
     *
     * * `proposed` - Proposed
     * * `draft` - Draft
     * * `ready` - Ready
     * * `building` - Building
     * * `done` - Done
     * * `dismissed` - Dismissed */
    readonly state: SignalSpaceSpecStateEnumApi
    /** The person who owns the spec. */
    readonly owner: UserBasicApi | null
    /** Who wrote the spec. */
    readonly proposed_by: SpaceSpecProposerApi
    /** The reports that the spec cites as evidence. */
    readonly evidence: readonly SpaceSpecEvidenceApi[]
    /** Number of reports the spec cites. */
    readonly evidence_count: number
    /** Short ID of the notebook that holds the spec's body. */
    readonly notebook_short_id: string
    /** Version of the body. Send it as `base_version` when you write the body. */
    readonly body_version: number
    /** When the spec was created. */
    readonly created_at: string
    /** When the spec's state or evidence changed. */
    readonly updated_at: string
}

export interface PatchedScoutSpaceSpecUpdateApi {
    /** The whole new body, as markdown. Needs `base_version`. At most 100000 bytes. */
    body_markdown?: string
    /**
     * The `body_version` you read. A body write is refused when the body changed after it.
     * @minimum 0
     */
    base_version?: number
    /**
     * The reports that the spec cites as evidence. Replaces the current list.
     * @maxItems 50
     */
    evidence_report_ids?: string[]
}

/**
 * * `fresh` - Fresh
 * * `stale` - Stale
 * * `failed` - Failed
 * * `empty` - Empty
 * * `low_activity` - Low activity
 */
export type SignalScoutSuggestionSetStatusEnumApi =
    (typeof SignalScoutSuggestionSetStatusEnumApi)[keyof typeof SignalScoutSuggestionSetStatusEnumApi]

export const SignalScoutSuggestionSetStatusEnumApi = {
    Fresh: 'fresh',
    Stale: 'stale',
    Failed: 'failed',
    Empty: 'empty',
    LowActivity: 'low_activity',
} as const

export interface ScoutSuggestionSetApi {
    /** `fresh`: current batch. `stale`: the fleet changed since it was generated, or the batch aged past the refresh window. `failed`: the last refresh failed (items are the prior batch, if any). `empty`: nothing to suggest yet. `low_activity`: the project was too quiet to scan, so nothing was generated.
     *
     * * `fresh` - Fresh
     * * `stale` - Stale
     * * `failed` - Failed
     * * `empty` - Empty
     * * `low_activity` - Low activity */
    status: SignalScoutSuggestionSetStatusEnumApi
    /**
     * When the current batch was generated; null before the first run.
     * @nullable
     */
    generated_at: string | null
    /** The model that produced the batch, when pinned. */
    model: string
    /** Skill names that were enabled when the batch was generated. */
    fleet_snapshot: string[]
    /** Suggestions not yet dismissed or created, best first. Up to 5. */
    items: ScoutSuggestionItemApi[]
}

export interface ScoutSuggestionRefreshApi {
    /** The dispatched refresh workflow id. */
    workflow_id: string
}

/**
 * * `problems` - Problems and requests
 * * `highlights` - Highlights and announcements
 * * `unanswered_questions` - Unanswered questions
 * * `custom` - Custom
 */
export type SlackScoutGoalEnumApi = (typeof SlackScoutGoalEnumApi)[keyof typeof SlackScoutGoalEnumApi]

export const SlackScoutGoalEnumApi = {
    Problems: 'problems',
    Highlights: 'highlights',
    UnansweredQuestions: 'unanswered_questions',
    Custom: 'custom',
} as const

export interface SlackChannelScoutCreateApi {
    /**
     * Name shown wherever people identify this scout. The scout's skill name is generated from it.
     * @maxLength 200
     */
    display_name: string
    /** Id of the Slack data warehouse source to read. */
    source_id: string
    /**
     * Ids of the channels to read, at most 20. Every channel must already have synced its message table.
     * @minItems 1
     * @maxItems 20
     * @items.maxLength 64
     */
    channel_ids: string[]
    /** What the scout reports. 'problems': bug reports, repeated requests, and complaints. 'highlights': announcements, decisions, and changes people should know about, where one message can be a report. 'unanswered_questions': questions with no reply after 24 hours, grouped by topic. 'custom': only what `steer` describes, so `steer` is required.
     *
     * * `problems` - Problems and requests
     * * `highlights` - Highlights and announcements
     * * `unanswered_questions` - Unanswered questions
     * * `custom` - Custom */
    goal?: SlackScoutGoalEnumApi
    /**
     * What the scout looks for in the messages, in plain words. With a preset goal it narrows the goal, and blank uses the goal's default focus. Required when `goal` is 'custom' and `instructions` is blank. Ignored when `instructions` is set.
     * @maxLength 4000
     */
    steer?: string
    /**
     * Optional drafted instructions, in markdown, that replace the default 'What to look for' and 'Each run' sections of the scout. Write what to look for in the messages, how to group them, and when to file a report. Do not list the channel tables: the scout text always lists them, and always keeps the rule against copying Slack user ids, names, or emails into a report. Blank uses the default sections.
     * @maxLength 20000
     */
    instructions?: string
    /**
     * Optional one-sentence summary of what the scout reports, shown in the scout list. Blank uses a default that names the channels.
     * @maxLength 1000
     */
    description?: string
    /**
     * Optional five-field cron expression evaluated in the project timezone, e.g. '0 9 * * 1-5'. Occurrences must be at least 30 minutes apart. Omit for the daily default.
     * @maxLength 100
     * @nullable
     */
    run_cron_schedule?: string | null
}

export interface SlackChannelScoutCreateResponseApi {
    /** True when this request created the scout. */
    created: boolean
    /** The new scout's skill name, its permanent identifier. Its config records the Slack source as owner. */
    skill_name: string
}

export interface SlackScoutChannelApi {
    /** The Slack channel id, which is also the name of its warehouse schema. */
    id: string
    /** The channel name, without the leading #. */
    name: string
    /**
     * HogQL name of the channel's message table. Null until the channel's first sync writes the table.
     * @nullable
     */
    table_name: string | null
}

export interface SlackScoutChannelSourceApi {
    /** Id of the Slack data warehouse source. */
    id: string
    /** Name that tells the project's Slack sources apart: the source's table prefix, or the date it was connected when it has no prefix. */
    label: string
    /** Channels the source syncs, ordered by name. */
    channels: SlackScoutChannelApi[]
}

export interface SlackScoutChannelSourcesApi {
    /** The project's Slack data warehouse sources. Empty when the project has not connected Slack. */
    sources: SlackScoutChannelSourceApi[]
}

export type SignalSourceSyncStatusEnumApi =
    (typeof SignalSourceSyncStatusEnumApi)[keyof typeof SignalSourceSyncStatusEnumApi]

export const SignalSourceSyncStatusEnumApi = {
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

/**
 * * `ok` - ok
 * * `failing` - failing
 */
export type SourceFilterRunStateEnumApi = (typeof SourceFilterRunStateEnumApi)[keyof typeof SourceFilterRunStateEnumApi]

export const SourceFilterRunStateEnumApi = {
    Ok: 'ok',
    Failing: 'failing',
} as const

export interface SourceFilterRunStatusApi {
    /** `failing` when the last fetch of this source's records failed because of its saved filter or the query it builds. Nothing from the source reaches the inbox until a fetch succeeds, and the next successful fetch reads the missed records again. `ok` otherwise.
     *
     * * `ok` - ok
     * * `failing` - failing */
    state: SourceFilterRunStateEnumApi
    /**
     * Why the last fetch failed, such as `unknown_field`, `type`, `catalog_missing` or `query_failed`. Null unless `state` is `failing`.
     * @nullable
     */
    error_code: string | null
    /**
     * A readable explanation of the failure, or the error type for a failed query. It never carries record values. Null unless `state` is `failing`.
     * @nullable
     */
    error_message: string | null
    /**
     * When the most recent failure happened. Null unless `state` is `failing`.
     * @nullable
     */
    failed_at: string | null
    /**
     * Records created since this time wait to be read again once a fetch succeeds. Null when none wait.
     * @nullable
     */
    unread_since: string | null
    /**
     * When a fetch of this source last succeeded with the filter. Null if never.
     * @nullable
     */
    last_success_at: string | null
    /** Records in the last successful fetch that the filter excluded because a field it reads held a value that could not be read. */
    malformed_count: number
}

/**
 * Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys.
 */
export type SignalSourceConfigApiConfig = { [key: string]: unknown }

/**
 * Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config.
 */
export type SignalSourceConfigApiConfigSet = { [key: string]: unknown }

export interface SignalSourceConfigApi {
    readonly id: string
    source_product: SignalSourceProductEnumApi
    source_type: SignalSourceConfigSourceTypeEnumApi
    enabled?: boolean
    /** Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys. */
    config?: SignalSourceConfigApiConfig
    /** Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config. */
    config_set?: SignalSourceConfigApiConfigSet
    /** Top-level config keys to remove atomically on update. Missing keys are ignored. Cannot overlap config_set or be combined with config. */
    config_remove?: string[]
    readonly created_at: string
    readonly updated_at: string
    /** Sync state of the warehouse import behind this source: `running`, `failed`, or `completed`. Null for a source that imports nothing from the warehouse, for an import that has never synced, and when the sync state could not be read. */
    readonly status: SignalSourceSyncStatusEnumApi | null
    /** How emission last went for this source's saved `hogql_filter`. Null when the source has no saved filter, or before the first fetch with it. */
    readonly filter_status: SourceFilterRunStatusApi | null
}

export interface PaginatedSignalSourceConfigListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SignalSourceConfigApi[]
}

/**
 * Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys.
 */
export type PatchedSignalSourceConfigApiConfig = { [key: string]: unknown }

/**
 * Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config.
 */
export type PatchedSignalSourceConfigApiConfigSet = { [key: string]: unknown }

export interface PatchedSignalSourceConfigApi {
    readonly id?: string
    source_product?: SignalSourceProductEnumApi
    source_type?: SignalSourceConfigSourceTypeEnumApi
    enabled?: boolean
    /** Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys. */
    config?: PatchedSignalSourceConfigApiConfig
    /** Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config. */
    config_set?: PatchedSignalSourceConfigApiConfigSet
    /** Top-level config keys to remove atomically on update. Missing keys are ignored. Cannot overlap config_set or be combined with config. */
    config_remove?: string[]
    readonly created_at?: string
    readonly updated_at?: string
    /** Sync state of the warehouse import behind this source: `running`, `failed`, or `completed`. Null for a source that imports nothing from the warehouse, for an import that has never synced, and when the sync state could not be read. */
    readonly status?: SignalSourceSyncStatusEnumApi | null
    /** How emission last went for this source's saved `hogql_filter`. Null when the source has no saved filter, or before the first fetch with it. */
    readonly filter_status?: SourceFilterRunStatusApi | null
}

export interface AlertPatternPreviewRequestApi {
    /**
     * Allow patterns to try, as they would be saved in `config.alert_allow_patterns`.
     * @maxItems 100
     * @items.maxLength 1000
     */
    alert_allow_patterns?: string[]
    /**
     * Block patterns to try, as they would be saved in `config.alert_block_patterns`.
     * @maxItems 100
     * @items.maxLength 1000
     */
    alert_block_patterns?: string[]
}

/**
 * * `passed` - passed
 * * `blocked` - blocked
 * * `not_allowed` - not_allowed
 */
export type AlertPatternPreviewOutcomeEnumApi =
    (typeof AlertPatternPreviewOutcomeEnumApi)[keyof typeof AlertPatternPreviewOutcomeEnumApi]

export const AlertPatternPreviewOutcomeEnumApi = {
    Passed: 'passed',
    Blocked: 'blocked',
    NotAllowed: 'not_allowed',
} as const

export interface AlertPatternPreviewAlertApi {
    /** The alert's id. */
    id: string
    /** The alert's name. Empty when the alert has no name. */
    name: string
    /**
     * The insight's name, or its derived name when it has none.
     * @nullable
     */
    insight_name: string | null
    /** Short id of the insight the alert watches. */
    insight_short_id: string
    /** `passed` when the patterns let the alert through, `blocked` when it matches a block pattern, and `not_allowed` when allow patterns are set and it matches none of them.
     *
     * * `passed` - passed
     * * `blocked` - blocked
     * * `not_allowed` - not_allowed */
    outcome: AlertPatternPreviewOutcomeEnumApi
}

export interface AlertPatternPreviewResponseApi {
    /**
     * Why the allow patterns could not be saved, or null when they are valid.
     * @nullable
     */
    alert_allow_patterns_error: string | null
    /**
     * Why the block patterns could not be saved, or null when they are valid.
     * @nullable
     */
    alert_block_patterns_error: string | null
    /** The project's enabled alerts on insights you can view, newest first, each with what the patterns do to it. Empty while either pattern list has an error. */
    alerts: AlertPatternPreviewAlertApi[]
    /** True when the project has more enabled alerts than `alerts` lists. */
    has_more: boolean
}

/**
 * * `string` - string
 * * `integer` - integer
 * * `number` - number
 * * `boolean` - boolean
 * * `datetime` - datetime
 * * `array<string>` - array<string>
 * * `array<integer>` - array<integer>
 * * `array<number>` - array<number>
 * * `array<boolean>` - array<boolean>
 */
export type SignalFilterFieldTypeEnumApi =
    (typeof SignalFilterFieldTypeEnumApi)[keyof typeof SignalFilterFieldTypeEnumApi]

export const SignalFilterFieldTypeEnumApi = {
    String: 'string',
    Integer: 'integer',
    Number: 'number',
    Boolean: 'boolean',
    Datetime: 'datetime',
    ArrayString: 'array<string>',
    ArrayInteger: 'array<integer>',
    ArrayNumber: 'array<number>',
    ArrayBoolean: 'array<boolean>',
} as const

export interface SourceFilterCatalogFieldApi {
    /** Name to use for this field in a filter expression. */
    name: string
    /** Type of the field's value. Compare it with values of the same type.
     *
     * * `string` - string
     * * `integer` - integer
     * * `number` - number
     * * `boolean` - boolean
     * * `datetime` - datetime
     * * `array<string>` - array<string>
     * * `array<integer>` - array<integer>
     * * `array<number>` - array<number>
     * * `array<boolean>` - array<boolean> */
    type: SignalFilterFieldTypeEnumApi
    /** What the field holds, and its value when the record has none (null, or an empty array). */
    description: string
}

export interface SourceFilterCatalogApi {
    /** Source product the filter applies to, for example `linear`. */
    source_product: string
    /** Source type the filter applies to, for example `issue`. */
    source_type: string
    /** Catalog version a filter saved now is pinned to. A saved filter keeps the meaning of its version. */
    catalog_version: number
    /** Fields a filter expression can use. */
    filter_fields: SourceFilterCatalogFieldApi[]
    /** Example expressions that are valid for this source. */
    starter_expressions: string[]
    /** True when `inbox-source-filter-preview` can show this source's recent records. When false, a filter can still be saved, but the preview returns an error. */
    preview_supported: boolean
}

export interface SourceFilterCatalogListApi {
    /** One entry per source whose filter this project can set. A source that is missing does not take a filter. */
    results: SourceFilterCatalogApi[]
}

export interface SourceFilterPreviewRequestApi {
    /**
     * Source product of the filter, as listed by `inbox-source-filter-catalogs-list`.
     * @maxLength 100
     */
    source_product: string
    /**
     * Source type of the filter, as listed by `inbox-source-filter-catalogs-list`.
     * @maxLength 100
     */
    source_type: string
    /**
     * Filter expression to try, as it would be saved in `config.hogql_filter`: a boolean expression over the fields `inbox-source-filter-catalogs-list` returns, for example `project_name = 'Core' AND assignee_id IS NULL`. An empty expression lets every record through.
     * @maxLength 16384
     */
    expression: string
    /**
     * The source's record allowlist as it would be saved, to preview it before saving. For Linear issues, these are the Linear team ids saved in `config.linear_team_ids`. Omit it or pass null to use the saved allowlist, pass an empty list to read every team, or pass a list of non-empty ids (at most 100) to read only those. Sources without an allowlist ignore it.
     * @maxItems 100
     * @nullable
     * @items.maxLength 255
     */
    scope_ids?: string[] | null
}

/**
 * * `ok` - ok
 * * `invalid_expression` - invalid_expression
 * * `not_connected` - not_connected
 * * `not_synced` - not_synced
 * * `access_denied` - access_denied
 * * `incompatible_table` - incompatible_table
 * * `query_failed` - query_failed
 */
export type SourceFilterPreviewStatusEnumApi =
    (typeof SourceFilterPreviewStatusEnumApi)[keyof typeof SourceFilterPreviewStatusEnumApi]

export const SourceFilterPreviewStatusEnumApi = {
    Ok: 'ok',
    InvalidExpression: 'invalid_expression',
    NotConnected: 'not_connected',
    NotSynced: 'not_synced',
    AccessDenied: 'access_denied',
    IncompatibleTable: 'incompatible_table',
    QueryFailed: 'query_failed',
} as const

/**
 * Each catalog field's value for this record. A malformed value reads as null, or an empty array.
 */
export type SourceFilterPreviewRecordApiFieldValues = { [key: string]: string | number | string[] | null }

export interface SourceFilterPreviewRecordApi {
    /** The record's id in the source. */
    id: string
    /**
     * Short identifier people use for the record.
     * @nullable
     */
    identifier: string | null
    /**
     * The record's title.
     * @nullable
     */
    title: string | null
    /**
     * Link to the record in the source.
     * @nullable
     */
    url: string | null
    /**
     * When the record was created, as emission reads it.
     * @nullable
     */
    created_at: string | null
    /** True when a field the expression uses holds a value that cannot be read, so the record never passes. */
    malformed: boolean
    /** Each catalog field's value for this record. A malformed value reads as null, or an empty array. */
    field_values: SourceFilterPreviewRecordApiFieldValues
    /**
     * For an excluded record, the conditions of the expression that the record does not pass, as written in the expression and in expression order. The conditions are the operands of a top-level AND, or the whole expression when it is one condition. A condition that reads a malformed value fails. Null for records that pass, and for every record when the expression's top level is OR or the expression has more than 8 conditions.
     * @nullable
     */
    failed_conditions: string[] | null
}

export interface SourceFilterPreviewResponseApi {
    /**
     * Machine-readable reason the expression is invalid, for example `syntax`, `unknown_field`, `type`, `boolean_required` or `expression_limit`. Null when the expression is valid.
     * @nullable
     */
    error_code: string | null
    /**
     * 0-based character offset in `expression` where the invalid part starts. Null when the expression is valid, or when the error has no position, for example an expression that is too long.
     * @nullable
     */
    error_start: number | null
    /**
     * 0-based character offset in `expression` just after the invalid part, so the part is `expression[error_start:error_end]`. Equal to `error_start` when the error is at one point, for example an expression that ends too early. Null when `error_start` is null.
     * @nullable
     */
    error_end: number | null
    /** `ok` when the counts and records are filled in. `invalid_expression` when the expression cannot be saved. `not_connected` when the project has no syncing import for the source. `not_synced` when the import has not finished a first sync. `access_denied` when you cannot read the source's warehouse table. `incompatible_table` when the table does not have the columns the filter fields read. `query_failed` when the preview query did not run.
     *
     * * `ok` - ok
     * * `invalid_expression` - invalid_expression
     * * `not_connected` - not_connected
     * * `not_synced` - not_synced
     * * `access_denied` - access_denied
     * * `incompatible_table` - incompatible_table
     * * `query_failed` - query_failed */
    status: SourceFilterPreviewStatusEnumApi
    /**
     * Why the status is not `ok`, when there is a reason.
     * @nullable
     */
    error: string | null
    /** Catalog version the expression was checked against. */
    catalog_version: number
    /** The preview reads records created in this many past days. */
    lookback_days: number
    /** Records in the window that emission would read before the filter. Leaves out records that never become signals, such as Linear issues without a description. 0 unless `status` is `ok`. */
    total_count: number
    /** Records in the window that pass the filter. */
    passing_count: number
    /** Records in the window that the filter excludes. */
    excluded_count: number
    /** Excluded records that hold a value the filter cannot read. Included in `excluded_count`. */
    malformed_count: number
    /** The newest records that pass the filter, at most 10. */
    passing: SourceFilterPreviewRecordApi[]
    /** The newest records that the filter excludes, at most 10. */
    excluded: SourceFilterPreviewRecordApi[]
    /** Synced warehouse tables of the source that the preview did not read. The preview reads at most 20 tables, the most recently synced first, so the counts and records leave out the rest. 0 when it read every table, and 0 unless `status` is `ok`. */
    skipped_table_count: number
}

export interface SourceFilterExpressionRequestApi {
    /**
     * Source product of the filter, as listed by `inbox-source-filter-catalogs-list`.
     * @maxLength 100
     */
    source_product: string
    /**
     * Source type of the filter, as listed by `inbox-source-filter-catalogs-list`.
     * @maxLength 100
     */
    source_type: string
    /**
     * Filter expression to try, as it would be saved in `config.hogql_filter`: a boolean expression over the fields `inbox-source-filter-catalogs-list` returns, for example `project_name = 'Core' AND assignee_id IS NULL`. An empty expression lets every record through.
     * @maxLength 16384
     */
    expression: string
    /**
     * The source's record allowlist as it would be saved, to preview it before saving. For Linear issues, these are the Linear team ids saved in `config.linear_team_ids`. Omit it or pass null to use the saved allowlist, pass an empty list to read every team, or pass a list of non-empty ids (at most 100) to read only those. Sources without an allowlist ignore it.
     * @maxItems 100
     * @nullable
     * @items.maxLength 255
     */
    scope_ids?: string[] | null
}

export interface SourceFilterValidateResponseApi {
    /**
     * Machine-readable reason the expression is invalid, for example `syntax`, `unknown_field`, `type`, `boolean_required` or `expression_limit`. Null when the expression is valid.
     * @nullable
     */
    error_code: string | null
    /**
     * 0-based character offset in `expression` where the invalid part starts. Null when the expression is valid, or when the error has no position, for example an expression that is too long.
     * @nullable
     */
    error_start: number | null
    /**
     * 0-based character offset in `expression` just after the invalid part, so the part is `expression[error_start:error_end]`. Equal to `error_start` when the error is at one point, for example an expression that ends too early. Null when `error_start` is null.
     * @nullable
     */
    error_end: number | null
    /** True when the expression can be saved as the source's filter. */
    valid: boolean
    /** Catalog version the expression was checked against. */
    catalog_version: number
    /**
     * Why the expression is invalid, as a message for people. Null when it is valid.
     * @nullable
     */
    error: string | null
}

export interface SourceSpendApi {
    /** Product that emitted the signals. */
    source_product: string
    /** Type of signals emitted by the source. */
    source_type: string
    /** Number of signals received in the last 30 days. */
    signal_count: number
    /** Accumulated processing usage on these signals, including later processing. */
    spend: SpendAmountApi
}

export interface PaginatedSpaceListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SpaceApi[]
}

export interface SpaceCreateApi {
    /**
     * Name of the space. Creates a new collection with this name. Give either `name` or `collection_id`.
     * @maxLength 100
     */
    name?: string
    /** An existing collection to make into a space. It must be a top-level folder with no space yet. */
    collection_id?: string
    /**
     * What Self-driving should handle in the space.
     * @maxLength 2000
     */
    description?: string
}

export interface PatchedSpaceUpdateApi {
    /**
     * New name of the space. Renames the collection and moves every file in it.
     * @maxLength 100
     */
    name?: string
    /**
     * What Self-driving should handle in the space.
     * @maxLength 2000
     */
    description?: string
}

/**
 * * `learned` - Learned
 * * `other` - Other
 */
export type SpaceMemoryKindEnumApi = (typeof SpaceMemoryKindEnumApi)[keyof typeof SpaceMemoryKindEnumApi]

export const SpaceMemoryKindEnumApi = {
    Learned: 'learned',
    Other: 'other',
} as const

export interface SpaceMemoryEntryApi {
    /** Key of the scratchpad entry. */
    readonly key: string
    /** What the scout wrote. */
    readonly content: string
    /** `learned` for an entry whose key starts with `learned:`. `other` for every other entry.
     *
     * * `learned` - Learned
     * * `other` - Other */
    readonly kind: SpaceMemoryKindEnumApi
    /**
     * Skill name of the scout whose run wrote the entry.
     * @nullable
     */
    readonly scout_name: string | null
    /** When the entry last changed. */
    readonly updated_at: string
}

export interface PaginatedSpaceMemoryEntryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SpaceMemoryEntryApi[]
}

export interface SpaceGoalCreateApi {
    /**
     * What the space is trying to achieve, in a sentence.
     * @maxLength 500
     */
    text: string
    /**
     * Short ID of a saved insight that shows the goal.
     * @maxLength 12
     * @nullable
     */
    insight_short_id?: string | null
    /**
     * Place in the list, from 0. The goals after it move down. Omit to add the goal at the end.
     * @minimum 0
     */
    position?: number
}

export interface PatchedSpaceGoalUpdateApi {
    /**
     * New text of the goal.
     * @maxLength 500
     */
    text?: string
    /**
     * Short ID of a saved insight that shows the goal. Send null to remove the insight.
     * @maxLength 12
     * @nullable
     */
    insight_short_id?: string | null
    /**
     * New place in the list, from 0. The other goals move to make room.
     * @minimum 0
     */
    position?: number
}

export interface SpaceScoutsAddApi {
    /**
     * Scouts to put in the space. A scout runs in one space, so a scout in another space moves here.
     * @minItems 1
     * @maxItems 50
     */
    scout_ids: string[]
}

export interface PaginatedSpaceSpecListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SpaceSpecApi[]
}

export interface SpaceSpecCreateApi {
    /**
     * Title of the spec.
     * @maxLength 200
     */
    title: string
    /** The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to their pages in PostHog. At most 100000 bytes. */
    body_markdown: string
    /**
     * Reports that the spec cites as evidence. They need not be in the space.
     * @maxItems 50
     */
    evidence_report_ids?: string[]
    /**
     * ID of the organization member who owns the spec.
     * @nullable
     */
    owner_id?: number | null
}

export interface SpaceSpecDetailApi {
    /** Identifier of the spec. */
    readonly id: string
    /** Title of the spec. */
    readonly title: string
    /** `proposed` when a scout wrote it and no person accepted it yet. `draft` while a person works on it. `ready` when an agent can build it. Then `building` and `done`. `dismissed` when a person turned it down.
     *
     * * `proposed` - Proposed
     * * `draft` - Draft
     * * `ready` - Ready
     * * `building` - Building
     * * `done` - Done
     * * `dismissed` - Dismissed */
    readonly state: SignalSpaceSpecStateEnumApi
    /** The person who owns the spec. */
    readonly owner: UserBasicApi | null
    /** Who wrote the spec. */
    readonly proposed_by: SpaceSpecProposerApi
    /** The reports that the spec cites as evidence. */
    readonly evidence: readonly SpaceSpecEvidenceApi[]
    /** Number of reports the spec cites. */
    readonly evidence_count: number
    /** Short ID of the notebook that holds the spec's body. */
    readonly notebook_short_id: string
    /** Version of the body. Send it as `base_version` when you write the body. */
    readonly body_version: number
    /** When the spec was created. */
    readonly created_at: string
    /** When the spec's state or evidence changed. */
    readonly updated_at: string
    /** The body of the spec, as markdown. It cites insights, flags and other entities as markdown links to their pages in PostHog. */
    readonly body_markdown: string
}

export interface PatchedSpaceSpecUpdateApi {
    /**
     * New title of the spec.
     * @maxLength 200
     */
    title?: string
    /** The whole new body, as markdown. Needs `base_version`. At most 100000 bytes. */
    body_markdown?: string
    /**
     * The `body_version` you read. A body write is refused when the body changed after it.
     * @minimum 0
     */
    base_version?: number
    /** New state. The allowed moves are `proposed` to `draft` or `dismissed`, `draft` to `ready` or `dismissed`, `ready` to `draft`, `building` or `done`, `building` to `ready` or `done`, and `dismissed` to `draft`.
     *
     * * `proposed` - Proposed
     * * `draft` - Draft
     * * `ready` - Ready
     * * `building` - Building
     * * `done` - Done
     * * `dismissed` - Dismissed */
    state?: SignalSpaceSpecStateEnumApi
    /**
     * The reports that the spec cites as evidence. Replaces the current list.
     * @maxItems 50
     */
    evidence_report_ids?: string[]
    /**
     * ID of the organization member who owns the spec. Send null to remove the owner.
     * @nullable
     */
    owner_id?: number | null
}

/**
 * * `none` - None
 * * `running` - Running
 * * `done` - Done
 * * `failed` - Failed
 */
export type SpaceSetupStatusEnumApi = (typeof SpaceSetupStatusEnumApi)[keyof typeof SpaceSetupStatusEnumApi]

export const SpaceSetupStatusEnumApi = {
    None: 'none',
    Running: 'running',
    Done: 'done',
    Failed: 'failed',
} as const

export interface SpaceSetupStatusApi {
    /** `none` when you asked for no setup. `running` while the scout works. `done` when the space exists. `failed` when the run ended without a space.
     *
     * * `none` - None
     * * `running` - Running
     * * `done` - Done
     * * `failed` - Failed */
    readonly status: SpaceSetupStatusEnumApi
    /**
     * Identifier of the scout run that does the setup.
     * @nullable
     */
    readonly run_id: string | null
    /**
     * Identifier of the space the setup created. Set when `done`.
     * @nullable
     */
    readonly space_id: string | null
}

export interface ScoutSpendApi {
    /** Name of the scout skill. */
    skill_name: string
    /** Accumulated usage for this scout's runs in the period. */
    spend: SpendAmountApi
    /**
     * Average recorded usage per tracked scout run in USD cents; null when no runs were tracked.
     * @nullable
     */
    average_spend: number | null
}

export interface SpendOverviewApi {
    /** Inclusive start of the rolling 30-day run window. */
    period_start: string
    /** Exclusive end of the rolling 30-day run window. */
    period_end: string
    /** Usage for each scout with runs in the period. */
    scouts: ScoutSpendApi[]
    /** Total scout run usage in the period. */
    scout_spend: SpendAmountApi
}

/**
 * * `not_claimed` - Not claimed
 * * `active` - Active
 * * `exhausted` - Exhausted
 */
export type TrialGrantStatusEnumApi = (typeof TrialGrantStatusEnumApi)[keyof typeof TrialGrantStatusEnumApi]

export const TrialGrantStatusEnumApi = {
    NotClaimed: 'not_claimed',
    Active: 'active',
    Exhausted: 'exhausted',
} as const

/**
 * * `continue_paid` - Continue under existing paid authorization
 * * `add_payment_method` - Add a payment method
 * * `increase_limit` - Increase the Self-driving spending limit
 * * `enable_self_driving` - Enable paid Self-driving
 * * `unavailable` - Billing status unavailable
 */
export type TrialContinuationEnumApi = (typeof TrialContinuationEnumApi)[keyof typeof TrialContinuationEnumApi]

export const TrialContinuationEnumApi = {
    ContinuePaid: 'continue_paid',
    AddPaymentMethod: 'add_payment_method',
    IncreaseLimit: 'increase_limit',
    EnableSelfDriving: 'enable_self_driving',
    Unavailable: 'unavailable',
} as const

export interface SelfDrivingTrialStatusApi {
    /** Whether the one-time trial rollout is enabled for this organization. */
    enabled: boolean
    /** Whether the current rollout check succeeded. */
    flag_confirmed: boolean
    /** Effective trial policy version. */
    policy_version: number
    /** Whether the legacy reports-only trial still prevents implementation for this project. */
    legacy_pr_restricted: boolean
    /** Whether the current Self-driving plan has no recurring free allowance. */
    billing_ready: boolean
    /** Whether this project can explicitly claim its lifetime grant. */
    eligible: boolean
    /** Whether the current user has project-management permission to activate. */
    can_activate: boolean
    /** Unclaimed lifetime project grants in the organization. */
    organization_grants_remaining: number
    /**
     * Lifetime project grant, shared with its environments.
     * @nullable
     */
    grant_id: string | null
    /** The project's lifetime trial state.
     *
     * * `not_claimed` - Not claimed
     * * `active` - Active
     * * `exhausted` - Exhausted */
    grant_status: TrialGrantStatusEnumApi
    /** Why the trial completed: cost_limit or report_limit. */
    exhaustion_reason: string
    /** Qualifying reports delivered since the claim, including hidden or deleted reports. */
    reports_delivered: number
    /** Admitted reports that have not yet qualified as delivered. */
    reports_in_progress: number
    /** Report limit for admitting new work; accepted pipelines may finish beyond it. */
    report_limit: number
    /** One-time allowance in millionths of a US dollar. */
    allowance_microusd: number
    /** Settled and known running costs, capped at the trial allowance. */
    used_microusd: number
    /** Whether the shared trial and billing limits block new work. */
    new_work_paused: boolean
    /** Enabled scouts across this project's environments. */
    enabled_scouts: number
    /** Maximum enabled scouts allowed for the project. */
    scout_limit: number
    /** Number of scouts paused when the trial starts. */
    scouts_to_pause: number
    /** What happens to new work after the trial.
     *
     * * `continue_paid` - Continue under existing paid authorization
     * * `add_payment_method` - Add a payment method
     * * `increase_limit` - Increase the Self-driving spending limit
     * * `enable_self_driving` - Enable paid Self-driving
     * * `unavailable` - Billing status unavailable */
    paid_continuation: TrialContinuationEnumApi
}

export interface MonthlySourceUsageApi {
    /**
     * Recorded finalized usage in credits, including exempt usage. Decimal string preserving fractional credits.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    total_credits: string
    /**
     * Subset of total_credits marked billing-exempt; not an invoice adjustment or grant balance.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    exempt_credits: string
    /** Whether accounting is missing, failed, or still settling. */
    incomplete: boolean
    /**
     * Product that emitted the signal. Null means attribution is unavailable; usage is retained.
     * @nullable
     */
    source_product: string | null
    /**
     * Signal type within the source product.
     * @nullable
     */
    source_type: string | null
    /**
     * Credits for processing this source's signals.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    processing_credits: string
    /**
     * Research and repository-selection credits attributed to their triggering signals.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    research_credits: string
    /**
     * Implementation credits attributed to each report's current triggering signal.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    implementation_credits: string
}

export interface MonthlyScoutUsageApi {
    /**
     * Recorded finalized usage in credits, including exempt usage. Decimal string preserving fractional credits.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    total_credits: string
    /**
     * Subset of total_credits marked billing-exempt; not an invoice adjustment or grant balance.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    exempt_credits: string
    /** Whether accounting is missing, failed, or still settling. */
    incomplete: boolean
    /**
     * Scout configuration UUID, if it still exists.
     * @nullable
     */
    scout_config_id: string | null
    /** Scout skill name. */
    skill_name: string
    /** Scout display name, falling back to its skill name. */
    display_name: string
    /** Number of tracked scout runs whose spend finalized in this month, including runs with no reports. */
    run_count: number
    /** Distinct report IDs emitted by these runs. Reports can be shared across scouts; do not sum this as a project report count. */
    reports_produced: number
}

export interface UsagePricingApi {
    /** Currency of the recorded usage value: USD. */
    currency: string
    /**
     * Multiply credits by this value to get recorded usage in USD, before billing exemptions, grants, discounts, or invoice rounding.
     * @pattern ^-?\d{0,4}(?:\.\d{0,8})?$
     */
    usd_per_credit: string
}

export interface MonthlyUsageApi {
    /**
     * Recorded finalized usage in credits, including exempt usage. Decimal string preserving fractional credits.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    total_credits: string
    /**
     * Subset of total_credits marked billing-exempt; not an invoice adjustment or grant balance.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    exempt_credits: string
    /** Whether accounting is missing, failed, or still settling. */
    incomplete: boolean
    /** Canonical project that owns these spend records. A child environment resolves to its parent, which the caller must also be allowed to read. */
    project_id: number
    /** Inclusive start of the UTC calendar month. */
    period_start: string
    /** Exclusive end of the UTC calendar month. */
    period_end: string
    /** Time this summary was computed. The current month is partial. */
    as_of: string
    /**
     * Recorded credits for unfinalized work created in this month, excluded from total_credits. This is not the full outstanding balance from earlier months.
     * @pattern ^-?\d{0,20}(?:\.\d{0,4})?$
     */
    unsettled_credits: string
    /** Public scout runs created in this month with no spend record. Their unknown costs are not counted as zero. */
    untracked_scout_run_count: number
    /** Whether any source attribution is missing. Unattributed credits remain in sources and total_credits. */
    attribution_incomplete: boolean
    /** Signal processing, research, and implementation grouped by source. Excludes scout execution costs. */
    sources: MonthlySourceUsageApi[]
    /** Scout execution costs, excluding downstream report work, which appears in sources. The sources and scouts totals sum to total_credits. */
    scouts: MonthlyScoutUsageApi[]
    /** Server-provided denomination for converting recorded credits to USD. This summary is not an invoice. */
    pricing: UsagePricingApi
}

export interface SignalUserAutonomyConfigApi {
    readonly id: string
    readonly user: _UserApi
    autostart_priority?: AutonomyPriorityEnumApi | BlankEnumApi | null
    /**
     * ID of the Slack Integration to deliver inbox-item notifications through, or null when notifications are disabled.
     * @nullable
     */
    readonly slack_notification_integration_id: number | null
    /**
     * Where the reviewer ping goes, in the same `id|name` shape PostHog uses elsewhere (only the id is required): a channel (`C0123ABC456|#alerts`), or a workspace member (`U0123ABC456|@sam`) who is sent a direct message. Null disables Slack notifications.
     * @maxLength 255
     * @nullable
     */
    slack_notification_channel?: string | null
    /** Minimum report priority that triggers a Slack notification. P0 is highest. Null means notify on every priority. When set, reports without a priority judgment do not notify.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    slack_notification_min_priority?: AutonomyPriorityEnumApi | BlankEnumApi | null
    /** Whether to add this user as a GitHub assignee on implementation pull requests for reports that suggest them as reviewer. Off by default. Assignment is additive, so turning it off never removes an assignee from a pull request that already has one. */
    github_assign_on_pull_request?: boolean
    /**
     * Whether implementation pull requests for reports that suggest this user as reviewer open ready for review instead of draft, so the full CI matrix starts right away. Null follows the project's default_open_pull_request_ready. Applies only when the pull request is created; a pull request somebody converts back to draft stays draft.
     * @nullable
     */
    github_open_pull_request_ready?: boolean | null
    readonly created_at: string
    readonly updated_at: string
}

export interface SignalUserAutonomyConfigCreateApi {
    autostart_priority?: AutonomyPriorityEnumApi | null
    /**
     * Primary key of a Slack `Integration` row in one of the caller's teams. Pair with `slack_notification_channel` to enable notifications; pass null on either to disable them.
     * @nullable
     */
    slack_notification_integration_id?: number | null
    /**
     * `channel_id|#channel-name` target, the same convention used by Insight Alerts, or a `member_id|@display-name` target (`U0123ABC456|@sam`) to send the ping as a direct message. A member target is checked against the workspace on save.
     * @maxLength 255
     * @nullable
     */
    slack_notification_channel?: string | null
    /** Set true to send the ping as a direct message from the PostHog app. The caller's own member id is resolved in the connected workspace and stored in `slack_notification_channel`, so nothing has to be picked. Rejected when the workspace has no eligible account for the caller, and cannot be combined with `slack_notification_channel`. */
    slack_notification_direct_message?: boolean
    /** P0 is highest. Null = notify for every priority. When set, reports without a priority judgment do not notify.
     *
     * * `P0` - P0
     * * `P1` - P1
     * * `P2` - P2
     * * `P3` - P3
     * * `P4` - P4 */
    slack_notification_min_priority?: AutonomyPriorityEnumApi | null
    /** Add this user as a GitHub assignee on implementation pull requests for reports that suggest them as reviewer. Off by default. Turning it off stops future assignment and never removes an existing assignee. */
    github_assign_on_pull_request?: boolean
    /**
     * Open implementation pull requests for reports that suggest this user as reviewer ready for review instead of draft, so the full CI matrix runs without anybody clicking Ready. Null follows the project default. A ready pull request runs the full matrix on every push.
     * @nullable
     */
    github_open_pull_request_ready?: boolean | null
}

export type SignalsActivitySummaryVersionsRetrieveParams = {
    /**
     * The most versions to return, newest first. Capped at the number of versions kept.
     * @minimum 1
     */
    limit?: number
    /**
     * Return only this version, with its full profile. Returns 404 when the version does not exist.
     * @minimum 1
     */
    version?: number
}

export type SignalsActivitySummaryMembersSearchParams = {
    /**
     * Only members with a theme or an object seen in this many days.
     * @minimum 1
     * @maximum 365
     */
    active_since_days?: number
    /**
     * Members to leave out, such as people you already checked.
     */
    exclude_user_uuids?: string[]
    /**
     * Add the one-page markdown profile to each result. Set it only for the people you want to read.
     */
    include_profile?: boolean
    /**
     * The most results to return, best match first.
     * @minimum 1
     * @maximum 25
     */
    limit?: number
    /**
     * Only members who work in this mode, overall or on one of their themes.
     *
     * * `building` - Building
     * * `analyzing` - Analyzing
     * * `monitoring` - Monitoring
     * * `investigating` - Investigating
     * * `operating` - Operating
     * * `experimenting` - Experimenting
     * @minLength 1
     */
    mode?: SignalsActivitySummaryMembersSearchMode
    /**
     * Only members who changed or often open this object. Requires `object_type`. Use the short id for an insight, a notebook or a replay playlist (the id in its URL, such as `aBc123Xy`), and the numeric or UUID primary key for every other type.
     * @minLength 1
     * @maxLength 64
     */
    object_id?: string
    /**
     * With `object_type` or `object_id`: `owned` matches members who changed the object, `watched` members who opened it on many days, and `any` both.
     *
     * * `any` - Any
     * * `owned` - Owned
     * * `watched` - Watched
     * @minLength 1
     */
    object_relation?: SignalsActivitySummaryMembersSearchObjectRelation
    /**
     * Only members who changed or often open an object of this type, such as `insight`, `dashboard`, `feature_flag`, `experiment`, `notebook` or `hog_function`. Combine with `object_id` for one object.
     * @minLength 1
     * @maxLength 64
     */
    object_type?: string
    /**
     * The number of results to skip, for the next page. Compare with `total`.
     * @minimum 0
     * @maximum 500
     */
    offset?: number
    /**
     * Only members who work in or visit this product.
     *
     * * `product_analytics` - Product Analytics
     * * `dashboards` - Dashboards
     * * `web_analytics` - Web Analytics
     * * `session_replay` - Session Replay
     * * `heatmaps` - Heatmaps
     * * `error_tracking` - Error Tracking
     * * `experiments` - Experiments
     * * `feature_flags` - Feature Flags
     * * `early_access_features` - Early Access Features
     * * `surveys` - Surveys
     * * `product_tours` - Product Tours
     * * `notebooks` - Notebooks
     * * `cohorts` - Cohorts
     * * `persons` - Persons
     * * `data_management` - Data Management
     * * `data_warehouse` - Data Warehouse
     * * `data_pipelines` - Data Pipelines
     * * `workflows` - Workflows
     * * `ai_observability` - Ai Observability
     * * `mcp_analytics` - Mcp Analytics
     * * `logs` - Logs
     * * `tracing` - Tracing
     * * `endpoints` - Endpoints
     * * `revenue_analytics` - Revenue Analytics
     * * `customer_analytics` - Customer Analytics
     * * `inbox` - Inbox
     * * `canvases` - Canvases
     * * `support` - Support
     * @minLength 1
     */
    product?: SignalsActivitySummaryMembersSearchProduct
    /**
     * Natural language or keywords, such as an object name, a topic or a product area. Without a query, the search lists members with a summary, the newest summary first.
     * @maxLength 500
     */
    query?: string
    /**
     * `hybrid` merges the keyword and semantic rankings. `semantic` ranks by meaning only, and returns 503 when the vector search fails. `keyword` matches query terms in the profile, the headline, the theme labels and the names of owned and watched objects.
     *
     * * `hybrid` - Hybrid
     * * `semantic` - Semantic
     * * `keyword` - Keyword
     * @minLength 1
     */
    search_mode?: SignalsActivitySummaryMembersSearchSearchMode
    /**
     * Only these members. With no query, this reads their summaries directly.
     * @maxItems 25
     */
    user_uuids?: string[]
}

export type SignalsActivitySummaryMembersSearchMode =
    (typeof SignalsActivitySummaryMembersSearchMode)[keyof typeof SignalsActivitySummaryMembersSearchMode]

export const SignalsActivitySummaryMembersSearchMode = {
    Building: 'building',
    Analyzing: 'analyzing',
    Monitoring: 'monitoring',
    Investigating: 'investigating',
    Operating: 'operating',
    Experimenting: 'experimenting',
} as const

export type SignalsActivitySummaryMembersSearchObjectRelation =
    (typeof SignalsActivitySummaryMembersSearchObjectRelation)[keyof typeof SignalsActivitySummaryMembersSearchObjectRelation]

export const SignalsActivitySummaryMembersSearchObjectRelation = {
    Any: 'any',
    Owned: 'owned',
    Watched: 'watched',
} as const

export type SignalsActivitySummaryMembersSearchProduct =
    (typeof SignalsActivitySummaryMembersSearchProduct)[keyof typeof SignalsActivitySummaryMembersSearchProduct]

export const SignalsActivitySummaryMembersSearchProduct = {
    ProductAnalytics: 'product_analytics',
    Dashboards: 'dashboards',
    WebAnalytics: 'web_analytics',
    SessionReplay: 'session_replay',
    Heatmaps: 'heatmaps',
    ErrorTracking: 'error_tracking',
    Experiments: 'experiments',
    FeatureFlags: 'feature_flags',
    EarlyAccessFeatures: 'early_access_features',
    Surveys: 'surveys',
    ProductTours: 'product_tours',
    Notebooks: 'notebooks',
    Cohorts: 'cohorts',
    Persons: 'persons',
    DataManagement: 'data_management',
    DataWarehouse: 'data_warehouse',
    DataPipelines: 'data_pipelines',
    Workflows: 'workflows',
    AiObservability: 'ai_observability',
    McpAnalytics: 'mcp_analytics',
    Logs: 'logs',
    Tracing: 'tracing',
    Endpoints: 'endpoints',
    RevenueAnalytics: 'revenue_analytics',
    CustomerAnalytics: 'customer_analytics',
    Inbox: 'inbox',
    Canvases: 'canvases',
    Support: 'support',
} as const

export type SignalsActivitySummaryMembersSearchSearchMode =
    (typeof SignalsActivitySummaryMembersSearchSearchMode)[keyof typeof SignalsActivitySummaryMembersSearchSearchMode]

export const SignalsActivitySummaryMembersSearchSearchMode = {
    Hybrid: 'hybrid',
    Semantic: 'semantic',
    Keyword: 'keyword',
} as const

export type SignalsAnomaliesInsightRetrieveParams = {
    /**
     * Earliest bucket start in the range. A relative date such as `-30d`, or an ISO 8601 date.
     * @minLength 1
     */
    date_from?: string
    /**
     * Latest bucket start in the range. A relative date or an ISO 8601 date. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * Return the buckets of each series. Set false for the per-series summary only.
     */
    include_buckets?: boolean
    /**
     * Include warm-up buckets: scored rows with a null score and flag, written while the detector still lacks history. When false, a warm-up bucket shows as `scored: false`.
     */
    include_warmup?: boolean
    /**
     * The insight, by numeric id.
     */
    insight_id: number
    /**
     * Only this series, by the `series_key` of an anomaly search row.
     * @minLength 1
     */
    series_key?: string
}

export type SignalsAnomaliesSearchRetrieveParams = {
    /**
     * Only the series of the insights on this dashboard, by numeric id.
     */
    dashboard_id?: number
    /**
     * Earliest bucket start in the range. A relative date such as `-7d` or `-24h`, or an ISO 8601 date.
     * @minLength 1
     */
    date_from?: string
    /**
     * Latest bucket start in the range. A relative date or an ISO 8601 date. Defaults to now.
     * @minLength 1
     */
    date_to?: string
    /**
     * `series` returns one row per series in `series`. `insight` returns one row per insight in `insights`.
     *
     * * `series` - Series
     * * `insight` - Insight
     * @minLength 1
     */
    group_by?: SignalsAnomaliesSearchRetrieveGroupBy
    /**
     * Add `points` to each series row: its scored buckets in the chart window of its interval, oldest first. The chart window ends at `date_to` and does not follow `date_from`: 7 days for `hour`, 14 days for `day`, 26 weeks for `week` and 24 months for `month`. Costs one more query. Has no effect with `group_by: insight`.
     */
    include_points?: boolean
    /**
     * Only the series of this insight, by numeric id.
     */
    insight_id?: number
    /**
     * Only series with this interval.
     *
     * * `hour` - Hour
     * * `day` - Day
     * * `week` - Week
     * * `month` - Month
     * @minLength 1
     */
    interval?: SignalsAnomaliesSearchRetrieveInterval
    /**
     * The most rows to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Rows to skip in the sorted result. Pass the previous `offset` plus `limit` when `has_more` is true.
     * @minimum 0
     * @maximum 10000
     */
    offset?: number
    /**
     * Only series, or insights, with at least one flagged bucket in the range. Set false to also list quiet ones.
     */
    only_flagged?: boolean
    /**
     * `unusual` puts flagged series first, and among them the series that flagged the smallest share of the scored buckets in the chart window of its interval, because a flag on a series that rarely flags is the surprising one. A series with fewer than 10 scored buckets in its chart window sorts after the series with a share. The chart window ends at `date_to` and does not follow `date_from`. `recent` puts the series whose newest flagged bucket ended last first, whatever its interval, so an hour flagged this morning sorts above a day flagged yesterday. Series whose flagged buckets ended at the same time sort as `unusual`. With `group_by: insight`, each insight sorts by its first series.
     *
     * * `unusual` - Unusual
     * * `recent` - Recent
     * @minLength 1
     */
    order?: SignalsAnomaliesSearchRetrieveOrder
    /**
     * Only insights whose name contains this text, ignoring case.
     * @maxLength 200
     */
    search?: string
    /**
     * Only the insights the caller viewed in this many days: insights they opened, and insights on the dashboards they opened, with the tiles those dashboards have now. Views count only in the web app, not through the API or an MCP tool. Without it the search covers every insight in the project. When the caller viewed no insight in the window, the search covers every insight and `viewed_scope_empty` is true.
     *
     * * `7` - 7
     * * `14` - 14
     * * `30` - 30
     * * `45` - 45
     * * `90` - 90
     */
    viewed_within_days?: SignalsAnomaliesSearchRetrieveViewedWithinDays
}

export type SignalsAnomaliesSearchRetrieveGroupBy =
    (typeof SignalsAnomaliesSearchRetrieveGroupBy)[keyof typeof SignalsAnomaliesSearchRetrieveGroupBy]

export const SignalsAnomaliesSearchRetrieveGroupBy = {
    Series: 'series',
    Insight: 'insight',
} as const

export type SignalsAnomaliesSearchRetrieveInterval =
    (typeof SignalsAnomaliesSearchRetrieveInterval)[keyof typeof SignalsAnomaliesSearchRetrieveInterval]

export const SignalsAnomaliesSearchRetrieveInterval = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
    Month: 'month',
} as const

export type SignalsAnomaliesSearchRetrieveOrder =
    (typeof SignalsAnomaliesSearchRetrieveOrder)[keyof typeof SignalsAnomaliesSearchRetrieveOrder]

export const SignalsAnomaliesSearchRetrieveOrder = {
    Unusual: 'unusual',
    Recent: 'recent',
} as const

export type SignalsAnomaliesSearchRetrieveViewedWithinDays =
    (typeof SignalsAnomaliesSearchRetrieveViewedWithinDays)[keyof typeof SignalsAnomaliesSearchRetrieveViewedWithinDays]

export const SignalsAnomaliesSearchRetrieveViewedWithinDays = {
    Number7: 7,
    Number14: 14,
    Number30: 30,
    Number45: 45,
    Number90: 90,
} as const

export type SignalsProcessingListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type SignalsReportsListParams = {
    /**
     * Comma-separated actionability judgments to include. Valid values: immediately_actionable, requires_human_input, not_actionable. Reports without a judgment are excluded.
     */
    actionability?: string
    /**
     * Filter by whether the latest actionability judgment says the issue is already being handled. False also includes older reports where that judgment did not record a value.
     */
    already_addressed?: boolean
    /**
     * 'me' returns reports claimed by exactly the requesting actor: the user, the internal task, or the MCP agent. 'mine' returns every report the requesting user claimed: their own claims and claims by MCP agents acting for them. Internal task claims are not included.
     */
    assignee?: SignalsReportsListAssignee
    /**
     * Narrow to reports assigned to one space (channel). Absent or empty means all reports regardless of assignment.
     */
    channel_id?: string
    /**
     * Comma-separated ways the requesting user is connected to a report; a report matching any of them is kept. 'assigned': the user claimed it, themselves or through their MCP agents, as with assignee=mine. 'suggested_reviewer': it names the user as a suggested reviewer, as with scope=for_me.
     */
    connected?: string
    /**
     * Return the filtered total with an empty results page. Skips report ordering, serialization, and decorative metadata lookups. Defaults to false.
     */
    count_only?: boolean
    /**
     * ISO 8601 datetime. Keeps reports created at or after this time.
     */
    created_after?: string
    /**
     * ISO 8601 datetime. Keeps reports created before this time. Use it for reports older than a cutoff, instead of reading every page.
     */
    created_before?: string
    /**
     * Report ids to leave out of the results and counts, for example the reports a client already shows, as repeated parameters or comma-separated. The other reports keep their order. At most 100.
     * @maxItems 100
     */
    exclude?: string[]
    /**
     * Put the reports `view=for_you` returns before every other report, each part in the requested order. Lets a client that shows a For you group page through it before the rest. Defaults to false.
     */
    for_you_first?: boolean
    /**
     * Filter reports by whether an implementation pull request is attached. 'true' keeps only reports with a PR; 'false' keeps only those without. Pair with count_only=true to return only the filtered total.
     */
    has_implementation_pr?: boolean
    /**
     * When true, the list includes reports in every status with no default exclusions applied — currently that adds suppressed (dismissed) reports, which are otherwise hidden. Use it to see the full inbox state (e.g. deduplicating before creating a report) and read each row's status (plus dismissal_reason/dismissal_note on dismissed rows) before acting. Deleted reports are terminal and never returned. Defaults to false, which keeps the existing default exclusions. Ignored when an explicit 'status' filter is set — that filter alone decides which statuses are returned.
     */
    include_all_statuses?: boolean
    /**
     * Fill `source_products` and `scout_name` on each row. These come from ClickHouse, so pass false to skip that lookup and get the page from Postgres only: rows then carry an empty `source_products` and a null `scout_name`. Load them after with `source_metadata`. Defaults to true.
     */
    include_source_metadata?: boolean
    /**
     * Include reports kept out of the shared inbox. A report is kept out when the scout that authored it turned off its `inbox` output destination. Defaults to false. Fetching a report by id always works, whatever this value is.
     */
    include_unlisted?: boolean
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * 'true' keeps only the reports that need the requesting user: the ones waiting on their input (pending_input and naming them as a suggested reviewer) and the ones they claimed, themselves or through their MCP agents. 'false' leaves those out. Combine with sort=personal to order them by the user's personal ranking.
     */
    needs_you?: boolean
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Comma-separated ordering clauses. Each clause is a field name optionally prefixed with '-' for descending. Allowed fields: status, is_suggested_reviewer, signal_count, total_weight, priority, created_at, updated_at, id, ranking_open, ranking_action, ranking_fix. Defaults to '-is_suggested_reviewer,status,-updated_at'. Each ranking_<outcome> field sorts by the served ranking model's probability for that public outcome, with unscored reports last in either direction. Read inbox-ranking-outcomes-list for what each outcome means. The ranking fields need staff or the inbox model sort rollout: other users get a 400.
     */
    ordering?: string
    /**
     * Keep only the steps of this plan report, in plan order: the same reports, in the same order, as `plan.steps` on the plan report. Archived steps are included without `include_all_statuses`. Other filters still apply. A report with no steps returns an empty page.
     */
    plan?: string
    /**
     * Requires task_id. When true, keeps only the reports that the task's pull requests and commits link to: its source report, the reports the task attached a pull request to, and its pipeline, legacy and assignment associations. A report that the task only claimed is kept only when the task has no other report.
     */
    pr_targets?: boolean
    /**
     * Comma-separated list of priorities to include. Valid values: P0, P1, P2, P3, P4. Reports without a priority assignment are excluded when this filter is set.
     */
    priority?: string
    /**
     * For sort=recommended and sort=personal when the ranker is personal: the ranking_id of the first page. Pass it on later pages, so a new personal ranking does not reorder them. When that ranking no longer exists, the latest one applies.
     */
    ranking_id?: string
    /**
     * Comma-separated <outcome>:<lift> pairs, e.g. fix:2,open:1.5. Keeps reports whose served ranking lift is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_lift?: string
    /**
     * Comma-separated <outcome>:<probability> pairs, e.g. fix:0.3. Keeps reports whose served ranking probability is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_probability?: string
    /**
     * Reviewer scope: for_me, entire_project, or teammate. Pass teammate_uuid with teammate.
     */
    scope?: string
    /**
     * Comma-separated list of scout skill_name slugs (e.g. signals-scout-error-tracking). Reports are kept if at least one of their contributing signals was authored by one of these scouts. Combines with source_product as an AND.
     */
    scout?: string
    /**
     * Scout skill_name prefix (e.g. signals-scout-customer-analytics). Reports are kept if at least one of their contributing signals was authored by a scout whose skill_name starts with this prefix — new scouts in the family match without callers listing every name. Combines with the other filters as an AND.
     */
    scout_prefix?: string
    /**
     * Case-insensitive substring match against report title and summary.
     */
    search?: string
    /**
     * Inbox sort preset: priority, recommended, personal, last_updated, newest, or oldest. Ignored when ordering is supplied. recommended and personal put the reports of a stored personal ranking first, by rank, then the reports it folded, then every other report in priority order. With scope=teammate they read the teammate's stored ranking, else yours. They only read the stored ranking and never start a build. With no stored personal ranking, or a teammate outside the organization, they give the priority order. The response's ranker field names the order used, and its ranking_pill field says whether to show score pills.
     */
    sort?: string
    /**
     * Comma-separated list of source record ids. Reports are kept if at least one of their contributing signals came from one of these records — e.g. pass a support ticket's UUID to see what the inbox already found for that ticket. Requires exactly one source_product, since a source id is only unique within its product.
     */
    source_id?: string
    /**
     * Comma-separated list of source products to include. Reports are kept if at least one of their contributing signals comes from one of these products (e.g. error_tracking, session_replay).
     */
    source_product?: string
    /**
     * Narrow to the reports in one Self-driving space, a space backed by a collection. This is not a task channel: use `channel_id` for that. Absent or empty means every report.
     */
    space_id?: string
    /**
     * Comma-separated list of statuses to include. Valid values: potential, candidate, in_progress, pending_input, ready, monitoring, resolved, closed, failed, suppressed. Defaults to all statuses except suppressed.
     */
    status?: string
    /**
     * Comma-separated list of PostHog user UUIDs. Reports are kept if their suggested reviewers include any of the given users.
     */
    suggested_reviewers?: string
    /**
     * Keep only reports that carry at least one of these tags, as repeated parameters or comma-separated, for example `billing,on-call`. Values are normalized the same way stored tags are, so `On Call` matches `on-call`. At most 10. Omit for reports with any tags or none.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Only reports associated with this task (via the report's task associations).
     */
    task_id?: string
    /**
     * PostHog user UUID used when scope=teammate.
     */
    teammate_uuid?: string
    /**
     * Filter by whether the report has no active claim and no draft, open, or unknown PR. True returns the reports with no work in progress. Suggested reviewers do not count as a claim. Resolved reports are never unclaimed. A suppressed report can be unclaimed, but it cannot be claimed until it is restored.
     */
    unclaimed?: boolean
    /**
     * Filter by the current user's report read state.
     */
    unread?: boolean
    /**
     * When true and priority is omitted, include priorities at or above the requesting user's personal PR-generation threshold, falling back to the project threshold.
     */
    use_priority_preference?: boolean
    /**
     * Apply an inbox view: actionable, for_you, needs_input, needs_decision, monitoring, monitoring_recent, resolved, closed, dismissed, held_back, not_actionable, or all. Each view applies the corresponding status, actionability, and implementation-PR filters. monitoring holds the reports whose outcome is being verified after implementation. monitoring_recent adds the resolved and closed reports whose Monitoring ended in the last 14 days, each with its `monitoring_outcome` and the final state of every check. for_you holds the open, actionable reports that wait for the requesting user's input, that they claimed, or that name them as a suggested reviewer. needs_decision also includes failed reports without a judgment. dismissed and held_back split the suppressed reports: dismissed holds the ones a person or agent dismissed, merged, or whose pull request closed without merging; held_back holds the ones the safety or actionability judge suppressed before anyone saw them. Each row's suppression_source says which.
     */
    view?: string
}

export type SignalsReportsListAssignee = (typeof SignalsReportsListAssignee)[keyof typeof SignalsReportsListAssignee]

export const SignalsReportsListAssignee = {
    Me: 'me',
    Mine: 'mine',
} as const

export type SignalsReportsPlanStepsDestroyParams = {
    /**
     * Optional one-line note on why. Recorded on the links this call writes, or on the work-log note it leaves. Capped at 500 characters.
     * @maxLength 500
     */
    reason?: string
}

export type SignalsReportPrChecksParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrCommentsParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrReviewCommentsCreateParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrReviewCommentUpdateParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrReviewCommentDestroyParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrReviewCommentReactionsCreateParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportPrReviewCommentReactionDestroyParams = {
    /**
     * Select a PR from the report's pull_requests collection. Omit for the compatibility primary PR (unfinished first).
     */
    pull_request_id?: string
}

export type SignalsReportArtefactsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Comma-separated artefact types to return, for example `signal_finding,note`. Omit it to return every type. `signal_finding` holds the evidence behind the report, `note` holds free-form notes such as the `## Verification plan`, and `task_run` records research and implementation runs. Values match the `type` of the returned artefacts. `count` and pagination cover only the matching artefacts. An unknown type returns 400 with the accepted values.
     */
    type?: string
}

export type SignalsReportChecksListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type SignalsReportsAvailableReviewersRetrieveParams = {
    /**
     * Case-insensitive filter on name or email. Use search to find members outside the first 100 results.
     */
    query?: string
}

export type SignalsReportsAvailableReviewersRetrieve200 = {
    [key: string]: {
        /** Member's full name. */
        name: string
        /** Member's email address. */
        email: string
    }
}

export type SignalsReportsForErrorTrackingIssueParams = {
    /**
     * Id of an error tracking issue in this project.
     */
    issue_id: string
}

export type SignalsReportsForMeRetrieveParams = {
    /**
     * Free text about what to put first, such as `error tracking` or `billing reports`. A request with focus always starts a new build, and an unfocused request never reuses it. Pass `wait_seconds` to wait for it.
     * @maxLength 2000
     */
    focus?: string
    /**
     * The most reports to return, best first. Defaults to 25. Values above the configured maximum (50) use the maximum.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * The oldest `checked_at` you accept. When the stored list is older, the request reads every candidate report, which can take some seconds, and starts a build if your inbox changed. Leave it out to get the stored list quickly. A new report then joins the list at the next scheduled build.
     * @minimum 0
     * @maximum 10080
     */
    max_age_minutes?: number
    /**
     * Start a new build even when the stored one is current. The build runs in the background, so the response has `building: true`. Pass `wait_seconds` to wait for it.
     */
    refresh?: boolean
    /**
     * When the request starts a build or one is running, wait for its list until this many seconds after the request started. Defaults to 0, which does not wait. A build usually takes 10 to 60 seconds.
     * @minimum 0
     * @maximum 30
     */
    wait_seconds?: number
}

export type SignalsReportsPrCiStatusesParams = {
    /**
     * Comma-separated report UUIDs to resolve CI state for, at most 100 per request.
     */
    report_ids: string
}

export type SignalsReportsSearchParams = {
    /**
     * ISO 8601 datetime. Keeps reports created at or after this time. Defaults to 30 days ago. Pass an earlier time to search older reports.
     */
    created_after?: string
    /**
     * Include reports kept out of the shared inbox. A report is kept out when the scout that authored it turned off its `inbox` output destination. Defaults to false.
     */
    include_unlisted?: boolean
    /**
     * The most results to return, best match first.
     * @minimum 1
     * @maximum 25
     */
    limit?: number
    /**
     * What to look for: natural language, such as a description of the issue, or an exact string, such as an error message or an entity name.
     * @minLength 1
     * @maxLength 1000
     */
    query: string
    /**
     * `hybrid` merges the keyword and semantic rankings. `semantic` ranks by meaning only, and returns 503 when the semantic search fails. `keyword` requires every query word in the title or the summary. Words such as `a` or `is` are too short to look up, so the keyword search leaves them out.
     *
     * * `hybrid` - Hybrid
     * * `semantic` - Semantic
     * * `keyword` - Keyword
     * @minLength 1
     */
    search_mode?: SignalsReportsSearchSearchMode
    /**
     * Comma-separated statuses to include. Valid values: potential, candidate, in_progress, pending_input, ready, monitoring, resolved, failed, suppressed. Defaults to every status, dismissed reports included.
     * @minLength 1
     */
    status?: string
}

export type SignalsReportsSearchSearchMode =
    (typeof SignalsReportsSearchSearchMode)[keyof typeof SignalsReportsSearchSearchMode]

export const SignalsReportsSearchSearchMode = {
    Hybrid: 'hybrid',
    Semantic: 'semantic',
    Keyword: 'keyword',
} as const

export type SignalsReportsSectionCountsRetrieveParams = {
    /**
     * Comma-separated actionability judgments to include. Valid values: immediately_actionable, requires_human_input, not_actionable. Reports without a judgment are excluded.
     */
    actionability?: string
    /**
     * Filter by whether the latest actionability judgment says the issue is already being handled. False also includes older reports where that judgment did not record a value.
     */
    already_addressed?: boolean
    /**
     * 'me' returns reports claimed by exactly the requesting actor: the user, the internal task, or the MCP agent. 'mine' returns every report the requesting user claimed: their own claims and claims by MCP agents acting for them. Internal task claims are not included.
     */
    assignee?: SignalsReportsSectionCountsRetrieveAssignee
    /**
     * Narrow to reports assigned to one space (channel). Absent or empty means all reports regardless of assignment.
     */
    channel_id?: string
    /**
     * Comma-separated ways the requesting user is connected to a report; a report matching any of them is kept. 'assigned': the user claimed it, themselves or through their MCP agents, as with assignee=mine. 'suggested_reviewer': it names the user as a suggested reviewer, as with scope=for_me.
     */
    connected?: string
    /**
     * ISO 8601 datetime. Keeps reports created at or after this time.
     */
    created_after?: string
    /**
     * ISO 8601 datetime. Keeps reports created before this time. Use it for reports older than a cutoff, instead of reading every page.
     */
    created_before?: string
    /**
     * Report ids to leave out of the results and counts, for example the reports a client already shows, as repeated parameters or comma-separated. The other reports keep their order. At most 100.
     * @maxItems 100
     */
    exclude?: string[]
    /**
     * Include reports kept out of the shared inbox. A report is kept out when the scout that authored it turned off its `inbox` output destination. Defaults to false. Fetching a report by id always works, whatever this value is.
     */
    include_unlisted?: boolean
    /**
     * 'true' keeps only the reports that need the requesting user: the ones waiting on their input (pending_input and naming them as a suggested reviewer) and the ones they claimed, themselves or through their MCP agents. 'false' leaves those out. Combine with sort=personal to order them by the user's personal ranking.
     */
    needs_you?: boolean
    /**
     * Requires task_id. When true, keeps only the reports that the task's pull requests and commits link to: its source report, the reports the task attached a pull request to, and its pipeline, legacy and assignment associations. A report that the task only claimed is kept only when the task has no other report.
     */
    pr_targets?: boolean
    /**
     * Comma-separated list of priorities to include. Valid values: P0, P1, P2, P3, P4. Reports without a priority assignment are excluded when this filter is set.
     */
    priority?: string
    /**
     * Comma-separated <outcome>:<lift> pairs, e.g. fix:2,open:1.5. Keeps reports whose served ranking lift is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_lift?: string
    /**
     * Comma-separated <outcome>:<probability> pairs, e.g. fix:0.3. Keeps reports whose served ranking probability is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_probability?: string
    /**
     * Reviewer scope: for_me, entire_project, or teammate. Pass teammate_uuid with teammate.
     */
    scope?: string
    /**
     * Comma-separated list of scout skill_name slugs (e.g. signals-scout-error-tracking). Reports are kept if at least one of their contributing signals was authored by one of these scouts. Combines with source_product as an AND.
     */
    scout?: string
    /**
     * Scout skill_name prefix (e.g. signals-scout-customer-analytics). Reports are kept if at least one of their contributing signals was authored by a scout whose skill_name starts with this prefix — new scouts in the family match without callers listing every name. Combines with the other filters as an AND.
     */
    scout_prefix?: string
    /**
     * Case-insensitive substring match against report title and summary.
     */
    search?: string
    /**
     * Comma-separated list of source record ids. Reports are kept if at least one of their contributing signals came from one of these records — e.g. pass a support ticket's UUID to see what the inbox already found for that ticket. Requires exactly one source_product, since a source id is only unique within its product.
     */
    source_id?: string
    /**
     * Comma-separated list of source products to include. Reports are kept if at least one of their contributing signals comes from one of these products (e.g. error_tracking, session_replay).
     */
    source_product?: string
    /**
     * Narrow to the reports in one Self-driving space, a space backed by a collection. This is not a task channel: use `channel_id` for that. Absent or empty means every report.
     */
    space_id?: string
    /**
     * Comma-separated list of PostHog user UUIDs. Reports are kept if their suggested reviewers include any of the given users.
     */
    suggested_reviewers?: string
    /**
     * Keep only reports that carry at least one of these tags, as repeated parameters or comma-separated, for example `billing,on-call`. Values are normalized the same way stored tags are, so `On Call` matches `on-call`. At most 10. Omit for reports with any tags or none.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Only reports associated with this task (via the report's task associations).
     */
    task_id?: string
    /**
     * PostHog user UUID used when scope=teammate.
     */
    teammate_uuid?: string
    /**
     * Filter by whether the report has no active claim and no draft, open, or unknown PR. True returns the reports with no work in progress. Suggested reviewers do not count as a claim. Resolved reports are never unclaimed. A suppressed report can be unclaimed, but it cannot be claimed until it is restored.
     */
    unclaimed?: boolean
    /**
     * Filter by the current user's report read state.
     */
    unread?: boolean
    /**
     * When true and priority is omitted, include priorities at or above the requesting user's personal PR-generation threshold, falling back to the project threshold.
     */
    use_priority_preference?: boolean
}

export type SignalsReportsSectionCountsRetrieveAssignee =
    (typeof SignalsReportsSectionCountsRetrieveAssignee)[keyof typeof SignalsReportsSectionCountsRetrieveAssignee]

export const SignalsReportsSectionCountsRetrieveAssignee = {
    Me: 'me',
    Mine: 'mine',
} as const

export type SignalsScoutConfigListParams = {
    /**
     * Case-insensitive substring filter over a scout's display name and its skill name. A scout matches on either, so a person who knows the label and a caller who knows the identifier both find it. Omit for the whole fleet.
     * @minLength 1
     */
    search?: string
    /**
     * Returns only the scouts another product stood up for one of its own objects, e.g. `slack` for Slack channel scouts or `replay_vision` for Replay Vision scanner scouts. Omit for the whole fleet.
     * @minLength 1
     */
    source_product?: string
    /**
     * Returns only the scouts that run in this Self-driving space, a space backed by a collection. Omit for the whole fleet.
     */
    space_id?: string
    /**
     * Comma-separated tags, e.g. `revenue,on-call`. Returns the scouts carrying at least one of them. Values are normalized the same way stored tags are, so `On Call` matches `on-call`. Omit for the whole fleet.
     * @minLength 1
     */
    tags?: string
}

export type SignalsScoutConfigTrialComparisonHistoryParams = {
    /**
     * Cursor returned by the previous history page. Omit to read the newest trials.
     * @minLength 1
     * @pattern ^[0-9]{19}-[0-9a-f-]{36}\.json$
     */
    cursor?: string
    /**
     * Include archived trials in the history.
     */
    include_archived?: boolean
    /**
     * Maximum number of recent private runs to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type SignalsScoutConfigTrialComparisonRetrieveParams = {
    /**
     * Saved comparison identity.
     */
    comparison_id: string
}

export type SignalsScoutConfigTrialEvaluationRetrieveParams = {
    /**
     * Saved evaluation identity to inspect without starting a judge.
     */
    evaluation_id: string
}

export type SignalsScoutConfigTrialHistoryParams = {
    /**
     * Maximum number of recent private runs to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type SignalsScoutConfigTrialResultParams = {
    /**
     * Launch identity returned by the trial action.
     */
    launch_id: string
}

export type SignalsScoutConfigTrialSetupParams = {
    /**
     * Saved comparison context to inspect instead of the current source skill.
     */
    context_id?: string
}

export type SignalsScoutConfigSyncParams = {
    /**
     * Which surface asked for the materialization, recorded on the `signals_scout_fleet_synced` analytics event so a fleet a person's tab-open delivered is separable from one the coordinator was going to deliver anyway. The onboarding surface creates new configs disabled until the user activates them. Omitted means unknown.
     *
     * * `roster` - roster
     * * `desktop` - desktop
     * * `wizard` - wizard
     * * `onboarding` - onboarding
     * @minLength 1
     */
    surface?: SignalsScoutConfigSyncSurface
}

export type SignalsScoutConfigSyncSurface =
    (typeof SignalsScoutConfigSyncSurface)[keyof typeof SignalsScoutConfigSyncSurface]

export const SignalsScoutConfigSyncSurface = {
    Roster: 'roster',
    Desktop: 'desktop',
    Wizard: 'wizard',
    Onboarding: 'onboarding',
} as const

export type SignalsScoutMembersListParams = {
    /**
     * Case-insensitive substring filter over member email and first/last name. Use it to narrow a large project's roster to the owner you're trying to match instead of pulling every member.
     * @minLength 1
     */
    search?: string
    /**
     * Team slug (case-insensitive, no `@org/` prefix), for example `team-desktop`. Narrows the roster to the members on that team, maintainers first, so a slug from a scout note, CODEOWNERS, or an owners file resolves to people you can route to. Returns an error, not an empty list, when the project has no synced team roster or the roster holds no rows for the slug. Rosters sync team by team, so a slug with no rows usually means that team is not synced here, not that it does not exist.
     * @minLength 1
     */
    team?: string
}

export type SignalsScoutMessagesListParams = {
    /**
     * ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound.
     */
    date_from?: string
    /**
     * ISO-8601 exclusive upper bound on `created_at`. Pass the `created_at` of the oldest message from the prior page to walk back past the result cap.
     */
    date_to?: string
    /**
     * Max messages to return (default 50, hard cap 200).
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Return only the messages about this report.
     */
    report_id?: string
    /**
     * Return only the messages on this route key, from the scout config's `output_destinations.messages`.
     * @minLength 1
     * @maxLength 64
     */
    route?: string
    /**
     * Return only the messages of this scout run.
     */
    run_id?: string
    /**
     * Return only the messages of this scout, by its skill name.
     * @minLength 1
     * @maxLength 200
     */
    skill_name?: string
    /**
     * Return only the messages with this status. `queued`: waiting for its run to end. `sent`: posted. `dry_run`: recorded by a scout with `emit` off and never posted. `dropped`: not sent; see `drop_reason`.
     *
     * * `queued` - Queued
     * * `sent` - Sent
     * * `dry_run` - Dry run
     * * `dropped` - Dropped
     * @minLength 1
     */
    status?: SignalsScoutMessagesListStatus
    /**
     * Return only the messages whose title or body contains this text, case-insensitively. Refused with a 403 when the caller cannot read inbox reports.
     * @minLength 1
     * @maxLength 200
     */
    text?: string
}

export type SignalsScoutMessagesListStatus =
    (typeof SignalsScoutMessagesListStatus)[keyof typeof SignalsScoutMessagesListStatus]

export const SignalsScoutMessagesListStatus = {
    Queued: 'queued',
    Sent: 'sent',
    DryRun: 'dry_run',
    Dropped: 'dropped',
} as const

export type SignalsScoutNotesListParams = {
    /**
     * Truncate each note's `content` to the first N characters (a preview). Omit for the full body — use this on wide scans so stacked notes can't dominate your context.
     * @minimum 0
     */
    content_max_chars?: number
    /**
     * ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound.
     */
    date_from?: string
    /**
     * ISO-8601 exclusive upper bound on `created_at`. Pass the `created_at` of the oldest note from the prior page to walk back past the result cap.
     */
    date_to?: string
    /**
     * Include notes whose `expires_at` has passed. Off by default so time-boxed steering retires itself.
     */
    include_expired?: boolean
    /**
     * Only meaningful with `skill_name`: when false, exclude the general fleet-wide notes and return the target's own notes only.
     */
    include_general?: boolean
    /**
     * Max rows to return (default 20, hard cap 500).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Return only the standing notes, which have no `expires_at`. Pair it with `date_from` to re-read the standing notes of a recent window that the newest-first cap would hide.
     */
    only_without_expiry?: boolean
    /**
     * Return the notes addressed to this target plus the general (blank-target) notes for the whole fleet. Pass a configured scout's skill name or a pipeline audience (`pipeline:report-research`). Omit to browse every note on the project.
     * @minLength 1
     */
    skill_name?: string
    /**
     * Return only the notes whose content contains this text, case-insensitively. Pass an entity (an error id, a flag key, a page path, an event name) to find the notes about it, including older ones the newest-first cap would hide.
     * @minLength 1
     * @maxLength 200
     */
    text?: string
}

export type SignalsScoutProjectProfileGetParams = {
    /**
     * When true, skip the cache and rebuild the profile from authoritative sources before responding. Use after seeding events, importing data, or any other change the caller knows just landed but hasn't surfaced through natural cache expiry yet. Honored only for the internal scout token — public read callers get the cached profile regardless. Concurrent forced rebuilds are serialized by the team-keyed advisory lock — at most one extra `build_inventory` per simultaneous request.
     */
    force_refresh?: boolean
    /**
     * The run whose scout's write posture `emit_eligibility` should answer for. A scout sandbox never needs this: its token is bound to the task that dispatched the run, and that binding is what the endpoint reads, so it wins over any value passed here. Pass it to inspect one scout's effective eligibility from outside a run — a run id from another project is ignored.
     * @nullable
     */
    run_id?: string | null
    /**
     * When true, respond with the cache metadata and the `summary` envelope only, and omit `payload` entirely. Use it when you need the emit gate and the inbox counts but not the full inventory. The full profile runs to tens of kilobytes, which a client can truncate. Costs nothing extra: the profile is read or built the same way either way.
     */
    summary_only?: boolean
}

export type SignalsScoutReportDiscussionsListParams = {
    /**
     * Maximum rows to return, newest first. Defaults to 20.
     * @minimum 1
     * @maximum 50
     */
    limit?: number
    /**
     * Narrow to discussions on one report. Returns nothing for a report your scout never emitted or edited.
     */
    report_id?: string
    /**
     * Only discussions started or updated at or after this time, so a discussion that began earlier but concluded since is included. Defaults to 14 days ago. Pass the `completed_at` of your newest completed run to read only what changed since then.
     */
    since?: string
}

export type SignalsScoutRunsListParams = {
    /**
     * The `run_id` of the oldest run from the prior page. Requires `date_to`. With it, runs created at exactly `date_to` are kept when their id sorts below this one, so runs that share a timestamp at a page boundary are not skipped.
     */
    before_id?: string
    /**
     * ISO-8601 inclusive lower bound on `created_at`. Omit to skip the lower bound.
     */
    date_from?: string
    /**
     * ISO-8601 exclusive upper bound on `created_at`. Pass to walk back past the result cap on subsequent calls (cursor-style: set to the `created_at` of the oldest run from the prior page, and `before_id` to its `run_id`).
     */
    date_to?: string
    /**
     * Filter by output. `true` returns only runs that emitted at least one finding, authored a report, or edited a report; `false` returns only runs that did none of those. Omit for both.
     * @nullable
     */
    emitted?: boolean | null
    /**
     * Leave out the runs of this scout skill (e.g. your own `skill_name`), before `limit` applies. Use it on a fleet-wide `text` search, so your own runs don't fill the page.
     * @minLength 1
     */
    exclude_skill_name?: string
    /**
     * Max rows to return (default 20, hard cap 100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Exact-match filter on the scout skill (e.g. `signals-scout-errors`). Narrows the run dump to a single scout — the primary scoping path when a specialist dedupes against its own past runs. Omit to span every scout on the team.
     * @minLength 1
     */
    skill_name?: string
    /**
     * Exact-match filter on the skill version. Pair with `skill_name` to pin one version; omit for all.
     * @minimum 1
     */
    skill_version?: number
    /**
     * Keep runs in one state: `completed`, `failed` (failed or cancelled), `running`, or `queued` (queued or not started). Omit for every state.
     *
     * * `completed` - Completed
     * * `failed` - Failed or cancelled
     * * `running` - Running
     * * `queued` - Queued or not started
     * @minLength 1
     */
    status?: SignalsScoutRunsListStatus
    /**
     * Case-insensitive substring match on the scout's end-of-run `summary`. Omit to skip the filter.
     * @minLength 1
     */
    text?: string
    /**
     * `true` returns only runs that authored or edited an inbox report; `false` returns only runs that did neither. Omit for both.
     * @nullable
     */
    touched_report?: boolean | null
}

export type SignalsScoutRunsListStatus = (typeof SignalsScoutRunsListStatus)[keyof typeof SignalsScoutRunsListStatus]

export const SignalsScoutRunsListStatus = {
    Completed: 'completed',
    Failed: 'failed',
    Running: 'running',
    Queued: 'queued',
} as const

export type SignalsScoutReportChecksListParams = {
    /**
     * The report whose checks to list.
     */
    report_id: string
}

export type SignalsScoutRunsRecentEmissionsParams = {
    /**
     * ISO-8601 inclusive lower bound on `emitted_at`. Omit to skip the lower bound.
     */
    date_from?: string
    /**
     * ISO-8601 exclusive upper bound on `emitted_at`. Pass to walk back past the result cap on subsequent calls (cursor-style: set to the `emitted_at` of the oldest emission from the prior page).
     */
    date_to?: string
    /**
     * Max rows to return (default 50, hard cap 200).
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Exact-match filter on the emitting scout's skill (e.g. `signals-scout-errors`). Narrows to findings one specialist surfaced; omit to span every scout on the team.
     * @minLength 1
     */
    skill_name?: string
}

export type SignalsScoutRunsFindingsSummaryParams = {
    /**
     * Lookback window in hours over runs' `created_at` (default 72, hard cap 168).
     * @minimum 1
     * @maximum 168
     */
    window_hours?: number
}

export type SignalsScoutRunsRecentPerScoutParams = {
    /**
     * Floor for the staleness guard on `created_at`, in days (default 30, hard cap 365). Runs older than the guard are excluded even when a scout has fewer than `per_scout_limit` newer ones, so a scout that stopped running doesn't report its last runs as current. Each scout's own cadence extends its guard to cover 3 runs' worth of its schedule, so a slow scout on a monthly cron or a 30-day interval keeps its history.
     * @minimum 1
     * @maximum 365
     */
    max_age_days?: number
    /**
     * How many of each scout's most recent runs to return (default 100, hard cap 100). The count is per scout, so a scout's history depth does not depend on how often the rest of the fleet runs.
     * @minimum 1
     * @maximum 100
     */
    per_scout_limit?: number
    /**
     * Return only this scout's runs. Omit to cover every configured scout. A single-scout page passes it so it does not wait on the probes of the rest of the fleet.
     * @minLength 1
     * @maxLength 255
     */
    skill_name?: string
}

export type SignalsScoutReportCheckListParams = {
    /**
     * The report whose checks to list.
     */
    report_id: string
}

export type SignalsScoutScratchpadSearchParams = {
    /**
     * Truncate each entry's `content` to the first N characters (a preview). Omit for the full body. Ignored when `keys_only=true`.
     * @minimum 0
     */
    content_max_chars?: number
    /**
     * Start each entry's `content` at this character. Use it with `key` to read a long entry in parts: pass the `content_next_offset` of the previous read. Combines with `content_max_chars`. Earlier versions from `include_revisions` are not paged.
     * @minimum 0
     * @maximum 50000
     */
    content_offset?: number
    /**
     * ISO-8601 inclusive lower bound on `updated_at`. Omit to skip the lower bound.
     */
    date_from?: string
    /**
     * ISO-8601 exclusive upper bound on `updated_at`. Pass to walk back past the result cap on subsequent calls (cursor-style: set to the `updated_at` of the oldest entry from the prior page).
     */
    date_to?: string
    /**
     * Include entries whose `expires_at` has passed. Off by default so a time-boxed memory retires itself; turn it on to audit what the fleet remembered and when it lapsed.
     */
    include_expired?: boolean
    /**
     * With `key`, also return the entry's earlier versions, newest first: what each `remember` that changed it replaced, and what a `forget` deleted, with who changed it and when. Versions are kept for two weeks, at most 10 per key. Works for a deleted key too. To restore one, `remember` its content.
     */
    include_revisions?: boolean
    /**
     * Exact key match — returns the single entry with this key, or nothing. Use this to re-read a known entry; `text` searches key *and* content, so it can push the row you asked for past the limit. An entry hidden only by its expiry comes back with `expired=true` and a blank `content`, and every entry it returns carries `last_changed_by_skill` / `last_changed_at`.
     * @minLength 1
     */
    key?: string
    /**
     * Return only the entries whose key starts with this prefix, case-sensitive, with `%` and `_` matched literally. Use it to read one family of keys, such as `followup:<skill-name>:`; unlike `text`, it ignores what entry bodies say. Combines with every other filter.
     */
    key_prefix?: string
    /**
     * When true, blank each entry's `content` and return only keys + metadata. Use to scan which memories exist without pulling their (potentially large) bodies, then re-query the ones worth a full read. Takes precedence over `content_max_chars`.
     */
    keys_only?: boolean
    /**
     * Max rows to return (default 20, hard cap 1000).
     * @minimum 1
     * @maximum 1000
     */
    limit?: number
    /**
     * Return only the entries this writer created, matched against `created_by_skill` (a scout skill name or a `pipeline:*` identity). Omit to return entries from every writer.
     */
    skill_name?: string
    /**
     * ILIKE substring match against `content` and `key`. Must contain 3 letters or digits in a row, or 2 next to a symbol such as `ai_` or `pr:`. Omit to return the most recent entries.
     */
    text?: string
}

export type SignalsScoutSpaceRetrieveParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpacePartialUpdateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpaceContextUpdateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpaceReportsCreateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpaceSetupCreateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpaceSpecsCreateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsScoutSpaceSpecsPartialUpdateParams = {
    /**
     * Identifier of your scout run. The space is the one your scout runs in.
     */
    run_id: string
}

export type SignalsSourceConfigsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type SignalsSpacesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type SignalsSpacesMemoryListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type SignalsSpacesReportsListParams = {
    /**
     * Comma-separated actionability judgments to include. Valid values: immediately_actionable, requires_human_input, not_actionable. Reports without a judgment are excluded.
     */
    actionability?: string
    /**
     * Filter by whether the latest actionability judgment says the issue is already being handled. False also includes older reports where that judgment did not record a value.
     */
    already_addressed?: boolean
    /**
     * 'me' returns reports claimed by exactly the requesting actor: the user, the internal task, or the MCP agent. 'mine' returns every report the requesting user claimed: their own claims and claims by MCP agents acting for them. Internal task claims are not included.
     */
    assignee?: SignalsSpacesReportsListAssignee
    /**
     * Narrow to reports assigned to one space (channel). Absent or empty means all reports regardless of assignment.
     */
    channel_id?: string
    /**
     * Comma-separated ways the requesting user is connected to a report; a report matching any of them is kept. 'assigned': the user claimed it, themselves or through their MCP agents, as with assignee=mine. 'suggested_reviewer': it names the user as a suggested reviewer, as with scope=for_me.
     */
    connected?: string
    /**
     * Return the filtered total with an empty results page. Skips report ordering, serialization, and decorative metadata lookups. Defaults to false.
     */
    count_only?: boolean
    /**
     * ISO 8601 datetime. Keeps reports created at or after this time.
     */
    created_after?: string
    /**
     * ISO 8601 datetime. Keeps reports created before this time. Use it for reports older than a cutoff, instead of reading every page.
     */
    created_before?: string
    /**
     * Report ids to leave out of the results and counts, for example the reports a client already shows, as repeated parameters or comma-separated. The other reports keep their order. At most 100.
     * @maxItems 100
     */
    exclude?: string[]
    /**
     * Put the reports `view=for_you` returns before every other report, each part in the requested order. Lets a client that shows a For you group page through it before the rest. Defaults to false.
     */
    for_you_first?: boolean
    /**
     * Filter reports by whether an implementation pull request is attached. 'true' keeps only reports with a PR; 'false' keeps only those without. Pair with count_only=true to return only the filtered total.
     */
    has_implementation_pr?: boolean
    /**
     * When true, the list includes reports in every status with no default exclusions applied — currently that adds suppressed (dismissed) reports, which are otherwise hidden. Use it to see the full inbox state (e.g. deduplicating before creating a report) and read each row's status (plus dismissal_reason/dismissal_note on dismissed rows) before acting. Deleted reports are terminal and never returned. Defaults to false, which keeps the existing default exclusions. Ignored when an explicit 'status' filter is set — that filter alone decides which statuses are returned.
     */
    include_all_statuses?: boolean
    /**
     * Fill `source_products` and `scout_name` on each row. These come from ClickHouse, so pass false to skip that lookup and get the page from Postgres only: rows then carry an empty `source_products` and a null `scout_name`. Load them after with `source_metadata`. Defaults to true.
     */
    include_source_metadata?: boolean
    /**
     * Include reports kept out of the shared inbox. A report is kept out when the scout that authored it turned off its `inbox` output destination. Defaults to false. Fetching a report by id always works, whatever this value is.
     */
    include_unlisted?: boolean
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * 'true' keeps only the reports that need the requesting user: the ones waiting on their input (pending_input and naming them as a suggested reviewer) and the ones they claimed, themselves or through their MCP agents. 'false' leaves those out. Combine with sort=personal to order them by the user's personal ranking.
     */
    needs_you?: boolean
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Comma-separated ordering clauses. Each clause is a field name optionally prefixed with '-' for descending. Allowed fields: status, is_suggested_reviewer, signal_count, total_weight, priority, created_at, updated_at, id, ranking_open, ranking_action, ranking_fix. Defaults to '-is_suggested_reviewer,status,-updated_at'. Each ranking_<outcome> field sorts by the served ranking model's probability for that public outcome, with unscored reports last in either direction. Read inbox-ranking-outcomes-list for what each outcome means. The ranking fields need staff or the inbox model sort rollout: other users get a 400.
     */
    ordering?: string
    /**
     * Keep only the steps of this plan report, in plan order: the same reports, in the same order, as `plan.steps` on the plan report. Archived steps are included without `include_all_statuses`. Other filters still apply. A report with no steps returns an empty page.
     */
    plan?: string
    /**
     * Requires task_id. When true, keeps only the reports that the task's pull requests and commits link to: its source report, the reports the task attached a pull request to, and its pipeline, legacy and assignment associations. A report that the task only claimed is kept only when the task has no other report.
     */
    pr_targets?: boolean
    /**
     * Comma-separated list of priorities to include. Valid values: P0, P1, P2, P3, P4. Reports without a priority assignment are excluded when this filter is set.
     */
    priority?: string
    /**
     * For sort=recommended and sort=personal when the ranker is personal: the ranking_id of the first page. Pass it on later pages, so a new personal ranking does not reorder them. When that ranking no longer exists, the latest one applies.
     */
    ranking_id?: string
    /**
     * Comma-separated <outcome>:<lift> pairs, e.g. fix:2,open:1.5. Keeps reports whose served ranking lift is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_lift?: string
    /**
     * Comma-separated <outcome>:<probability> pairs, e.g. fix:0.3. Keeps reports whose served ranking probability is at least the value for every named outcome. Outcomes: open, action, fix. Read inbox-ranking-outcomes-list for what each outcome means. A report edited after its last score matches on that score. Unscored reports never match. Needs staff or the inbox model sort rollout: other users get a 400.
     */
    ranking_min_probability?: string
    /**
     * Reviewer scope: for_me, entire_project, or teammate. Pass teammate_uuid with teammate.
     */
    scope?: string
    /**
     * Comma-separated list of scout skill_name slugs (e.g. signals-scout-error-tracking). Reports are kept if at least one of their contributing signals was authored by one of these scouts. Combines with source_product as an AND.
     */
    scout?: string
    /**
     * Scout skill_name prefix (e.g. signals-scout-customer-analytics). Reports are kept if at least one of their contributing signals was authored by a scout whose skill_name starts with this prefix — new scouts in the family match without callers listing every name. Combines with the other filters as an AND.
     */
    scout_prefix?: string
    /**
     * Case-insensitive substring match against report title and summary.
     */
    search?: string
    /**
     * Inbox sort preset: priority, recommended, personal, last_updated, newest, or oldest. Ignored when ordering is supplied. recommended and personal put the reports of a stored personal ranking first, by rank, then the reports it folded, then every other report in priority order. With scope=teammate they read the teammate's stored ranking, else yours. They only read the stored ranking and never start a build. With no stored personal ranking, or a teammate outside the organization, they give the priority order. The response's ranker field names the order used, and its ranking_pill field says whether to show score pills.
     */
    sort?: string
    /**
     * Comma-separated list of source record ids. Reports are kept if at least one of their contributing signals came from one of these records — e.g. pass a support ticket's UUID to see what the inbox already found for that ticket. Requires exactly one source_product, since a source id is only unique within its product.
     */
    source_id?: string
    /**
     * Comma-separated list of source products to include. Reports are kept if at least one of their contributing signals comes from one of these products (e.g. error_tracking, session_replay).
     */
    source_product?: string
    /**
     * Comma-separated list of statuses to include. Valid values: potential, candidate, in_progress, pending_input, ready, monitoring, resolved, closed, failed, suppressed. Defaults to all statuses except suppressed.
     */
    status?: string
    /**
     * Comma-separated list of PostHog user UUIDs. Reports are kept if their suggested reviewers include any of the given users.
     */
    suggested_reviewers?: string
    /**
     * Keep only reports that carry at least one of these tags, as repeated parameters or comma-separated, for example `billing,on-call`. Values are normalized the same way stored tags are, so `On Call` matches `on-call`. At most 10. Omit for reports with any tags or none.
     * @maxItems 10
     */
    tags?: string[]
    /**
     * Only reports associated with this task (via the report's task associations).
     */
    task_id?: string
    /**
     * PostHog user UUID used when scope=teammate.
     */
    teammate_uuid?: string
    /**
     * Filter by whether the report has no active claim and no draft, open, or unknown PR. True returns the reports with no work in progress. Suggested reviewers do not count as a claim. Resolved reports are never unclaimed. A suppressed report can be unclaimed, but it cannot be claimed until it is restored.
     */
    unclaimed?: boolean
    /**
     * Filter by the current user's report read state.
     */
    unread?: boolean
    /**
     * When true and priority is omitted, include priorities at or above the requesting user's personal PR-generation threshold, falling back to the project threshold.
     */
    use_priority_preference?: boolean
    /**
     * Apply an inbox view: actionable, for_you, needs_input, needs_decision, monitoring, monitoring_recent, resolved, closed, dismissed, held_back, not_actionable, or all. Each view applies the corresponding status, actionability, and implementation-PR filters. monitoring holds the reports whose outcome is being verified after implementation. monitoring_recent adds the resolved and closed reports whose Monitoring ended in the last 14 days, each with its `monitoring_outcome` and the final state of every check. for_you holds the open, actionable reports that wait for the requesting user's input, that they claimed, or that name them as a suggested reviewer. needs_decision also includes failed reports without a judgment. dismissed and held_back split the suppressed reports: dismissed holds the ones a person or agent dismissed, merged, or whose pull request closed without merging; held_back holds the ones the safety or actionability judge suppressed before anyone saw them. Each row's suppression_source says which.
     */
    view?: string
}

export type SignalsSpacesReportsListAssignee =
    (typeof SignalsSpacesReportsListAssignee)[keyof typeof SignalsSpacesReportsListAssignee]

export const SignalsSpacesReportsListAssignee = {
    Me: 'me',
    Mine: 'mine',
} as const

export type SignalsSpacesSpecsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Only list the specs in this state.
     *
     * * `proposed` - Proposed
     * * `draft` - Draft
     * * `ready` - Ready
     * * `building` - Building
     * * `done` - Done
     * * `dismissed` - Dismissed
     * @minLength 1
     */
    state?: SignalsSpacesSpecsListState
}

export type SignalsSpacesSpecsListState = (typeof SignalsSpacesSpecsListState)[keyof typeof SignalsSpacesSpecsListState]

export const SignalsSpacesSpecsListState = {
    Proposed: 'proposed',
    Draft: 'draft',
    Ready: 'ready',
    Building: 'building',
    Done: 'done',
    Dismissed: 'dismissed',
} as const

export type SignalsMonthlyUsageParams = {
    /**
     * UTC calendar month in YYYY-MM format, from 2026-10 onward and entirely within the last three calendar months. Defaults to the current month. Usage is grouped by finalization time.
     * @minLength 1
     * @pattern ^[0-9]{4}-(0[1-9]|1[0-2])$
     */
    month?: string
}
