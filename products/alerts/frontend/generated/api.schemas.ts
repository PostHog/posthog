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

export interface InsightsThresholdBoundsApi {
    /** Alert fires when the value drops below this number. */
    lower?: number | null
    /** Alert fires when the value exceeds this number. */
    upper?: number | null
}

export type InsightThresholdTypeApi = (typeof InsightThresholdTypeApi)[keyof typeof InsightThresholdTypeApi]

export const InsightThresholdTypeApi = {
    Absolute: 'absolute',
    Percentage: 'percentage',
} as const

export interface InsightThresholdApi {
    bounds?: InsightsThresholdBoundsApi | null
    /** Whether bounds are compared as absolute values or as percentage change from the previous interval. */
    type: InsightThresholdTypeApi
}

export interface ThresholdApi {
    readonly id: string
    readonly created_at: string
    /**
     * Optional name for the threshold.
     * @maxLength 255
     */
    name?: string
    /** Threshold bounds and type. Includes bounds (lower/upper floats) and type (absolute or percentage). For threshold-based alerts (no detector_config), at least one of lower or upper must be set. */
    configuration: InsightThresholdApi
}

export type AlertConditionTypeApi = (typeof AlertConditionTypeApi)[keyof typeof AlertConditionTypeApi]

export const AlertConditionTypeApi = {
    AbsoluteValue: 'absolute_value',
    RelativeIncrease: 'relative_increase',
    RelativeDecrease: 'relative_decrease',
} as const

export interface AlertConditionApi {
    type: AlertConditionTypeApi
}

/**
 * * `Firing` - Firing
 * * `Not firing` - Not firing
 * * `Errored` - Errored
 * * `Snoozed` - Snoozed
 */
export type AlertCheckStateEnumApi = (typeof AlertCheckStateEnumApi)[keyof typeof AlertCheckStateEnumApi]

export const AlertCheckStateEnumApi = {
    Firing: 'Firing',
    NotFiring: 'Not firing',
    Errored: 'Errored',
    Snoozed: 'Snoozed',
} as const

/**
 * * `pending` - pending
 * * `running` - running
 * * `done` - done
 * * `failed` - failed
 * * `skipped` - skipped
 */
export type InvestigationStatusEnumApi = (typeof InvestigationStatusEnumApi)[keyof typeof InvestigationStatusEnumApi]

export const InvestigationStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    Done: 'done',
    Failed: 'failed',
    Skipped: 'skipped',
} as const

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

export interface AlertDeliveryApi {
    /** Delivery channel: 'email' or 'hog_function' (destinations). */
    channel: string
    /** Email address, or destination name, that received the notification. */
    target: string
    /**
     * Hog function ID, for destination deliveries. Null for email.
     * @nullable
     */
    target_id?: string | null
    /**
     * Destination template: 'slack', 'discord', 'webhook', or 'teams'. Null for email.
     * @nullable
     */
    template?: string | null
    /** Delivery status. Always 'accepted', for a confirmed send. */
    status: string
    /**
     * When the delivery was recorded.
     * @nullable
     */
    at: string | null
    /** Ready-to-display description of the delivery, e.g. 'Email: a@example.com' or 'Slack #eng-alerts'. */
    display_label: string
}

/**
 * @nullable
 */
export type AlertCheckApiError = { [key: string]: string } | null

export interface AlertCheckApi {
    readonly id: string
    readonly created_at: string
    /** @nullable */
    readonly calculated_value: number | null
    readonly state: AlertCheckStateEnumApi
    /** @nullable */
    readonly error: AlertCheckApiError
    readonly targets_notified: boolean
    readonly anomaly_scores: unknown
    readonly triggered_points: unknown
    readonly triggered_dates: unknown
    /** @nullable */
    readonly interval: string | null
    readonly triggered_metadata: unknown
    readonly investigation_status: InvestigationStatusEnumApi | null
    readonly investigation_verdict: InvestigationVerdictEnumApi | null
    /** @nullable */
    readonly investigation_summary: string | null
    /**
     * Short ID of the Notebook produced by the investigation agent, when the agent ran for this check.
     * @nullable
     */
    readonly investigation_notebook_short_id: string | null
    /** @nullable */
    readonly notification_sent_at: string | null
    readonly notification_suppressed_by_agent: boolean
    /**
     * Destinations that accepted this check's notification, one record per destination (channel, target, status, at). Null when no delivery receipt was recorded, which covers checks that notified nobody and checks predating delivery receipts.
     * @nullable
     */
    readonly deliveries: readonly AlertDeliveryApi[] | null
}

export type TrendsAlertConfigApiType = (typeof TrendsAlertConfigApiType)[keyof typeof TrendsAlertConfigApiType]

export const TrendsAlertConfigApiType = {
    TrendsAlertConfig: 'TrendsAlertConfig',
} as const

export interface TrendsAlertConfigApi {
    /** When true, evaluate the current (still incomplete) time interval in addition to completed ones. */
    check_ongoing_interval?: boolean | null
    /** Zero-based index of the series in the insight's query to monitor. */
    series_index: number
    type: TrendsAlertConfigApiType
}

export type HogQLAlertEvaluationApi = (typeof HogQLAlertEvaluationApi)[keyof typeof HogQLAlertEvaluationApi]

export const HogQLAlertEvaluationApi = {
    LastRow: 'last_row',
    FirstRow: 'first_row',
    AnyRow: 'any_row',
} as const

export type HogQLAlertConfigApiType = (typeof HogQLAlertConfigApiType)[keyof typeof HogQLAlertConfigApiType]

export const HogQLAlertConfigApiType = {
    HogQLAlertConfig: 'HogQLAlertConfig',
} as const

export interface HogQLAlertConfigApi {
    /** Name of the result column to evaluate. When unset, the single numeric column is used (an error if the result has more than one numeric column). */
    column?: string | null
    /** How to read the result rows — an explicit choice, no implicit default. */
    evaluation: HogQLAlertEvaluationApi
    /** Column whose value labels the evaluated row(s) in breach messages: every row in `any_row` mode, or the single evaluated row in `last_row`/`first_row`. When unset, the first non-evaluated column is used, falling back to the row number (any_row) or the value column name (last_row/first_row). */
    label_column?: string | null
    type: HogQLAlertConfigApiType
}

export type FunnelConversionMetricApi = (typeof FunnelConversionMetricApi)[keyof typeof FunnelConversionMetricApi]

export const FunnelConversionMetricApi = {
    ConversionFromStart: 'conversion_from_start',
    ConversionFromPrevious: 'conversion_from_previous',
} as const

export type FunnelsAlertConfigApiType = (typeof FunnelsAlertConfigApiType)[keyof typeof FunnelsAlertConfigApiType]

export const FunnelsAlertConfigApiType = {
    FunnelsAlertConfig: 'FunnelsAlertConfig',
} as const

export interface FunnelsAlertConfigApi {
    /** When true, evaluate the current (still in-progress) period; by default only completed periods are used. */
    check_ongoing_interval?: boolean | null
    /** Zero-based step index to evaluate. Null = the last step (overall conversion). */
    funnel_step?: number | null
    metric: FunnelConversionMetricApi
    type: FunnelsAlertConfigApiType
}

export type MetricsAlertConfigApiType = (typeof MetricsAlertConfigApiType)[keyof typeof MetricsAlertConfigApiType]

export const MetricsAlertConfigApiType = {
    MetricsAlertConfig: 'MetricsAlertConfig',
} as const

export interface MetricsDashboardVariableSelectionApi {
    all?: boolean | null
    /** The selected values. Empty when `all` is true: All stands for every option of the variable. */
    values: string[]
}

/**
 * Values for the `$name` variables in the insight's query.
 */
export type MetricsAlertConfigApiVariables = { [key: string]: MetricsDashboardVariableSelectionApi } | null

export interface MetricsAlertConfigApi {
    /** When true, anchor on the trailing (possibly still accumulating) bucket instead of the last complete one. */
    check_ongoing_interval?: boolean | null
    type: MetricsAlertConfigApiType
    /** Values for the `$name` variables in the insight's query. */
    variables?: MetricsAlertConfigApiVariables
}

/**
 * Per-insight-kind alert config, discriminated by ``type`` — keeps the OpenAPI (and the
 * generated frontend types and MCP tool schemas) in sync with every kind alerts support.
 */
export type AlertConfigUnionApi =
    | TrendsAlertConfigApi
    | HogQLAlertConfigApi
    | FunnelsAlertConfigApi
    | MetricsAlertConfigApi

export interface PreprocessingConfigApi {
    /** Order of differencing. 0 = raw values, 1 = first-order diffs (default: 0) */
    diffs_n?: number | null
    /** Number of lag features. 0 = none, >0 = include n lagged values (default: 0) */
    lags_n?: number | null
    /** Moving average window size. 0 = no smoothing, >1 = smooth over n points (default: 0) */
    smooth_n?: number | null
}

export type ZScoreDetectorConfigApiType = (typeof ZScoreDetectorConfigApiType)[keyof typeof ZScoreDetectorConfigApiType]

export const ZScoreDetectorConfigApiType = {
    Zscore: 'zscore',
} as const

export interface ZScoreDetectorConfigApi {
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold [0-1]. Points above this probability are flagged (default: 0.9) */
    threshold?: number | null
    type: ZScoreDetectorConfigApiType
    /** Rolling window size for calculating mean/std (default: 30) */
    window?: number | null
}

export type MADDetectorConfigApiType = (typeof MADDetectorConfigApiType)[keyof typeof MADDetectorConfigApiType]

export const MADDetectorConfigApiType = {
    Mad: 'mad',
} as const

export interface MADDetectorConfigApi {
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold [0-1]. Points above this probability are flagged (default: 0.9) */
    threshold?: number | null
    type: MADDetectorConfigApiType
    /** Rolling window size for calculating median/MAD (default: 30) */
    window?: number | null
}

export type IQRDetectorConfigApiType = (typeof IQRDetectorConfigApiType)[keyof typeof IQRDetectorConfigApiType]

export const IQRDetectorConfigApiType = {
    Iqr: 'iqr',
} as const

export interface IQRDetectorConfigApi {
    /** IQR multiplier for fence calculation (default: 1.5, use 3.0 for far outliers) */
    multiplier?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    type: IQRDetectorConfigApiType
    /** Rolling window size for calculating quartiles (default: 30) */
    window?: number | null
}

export type ThresholdDetectorConfigApiType =
    (typeof ThresholdDetectorConfigApiType)[keyof typeof ThresholdDetectorConfigApiType]

export const ThresholdDetectorConfigApiType = {
    Threshold: 'threshold',
} as const

export interface ThresholdDetectorConfigApi {
    /** Lower bound - values below this are anomalies */
    lower_bound?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    type: ThresholdDetectorConfigApiType
    /** Upper bound - values above this are anomalies */
    upper_bound?: number | null
}

export type ECODDetectorConfigApiType = (typeof ECODDetectorConfigApiType)[keyof typeof ECODDetectorConfigApiType]

export const ECODDetectorConfigApiType = {
    Ecod: 'ecod',
} as const

export interface ECODDetectorConfigApi {
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: ECODDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type COPODDetectorConfigApiType = (typeof COPODDetectorConfigApiType)[keyof typeof COPODDetectorConfigApiType]

export const COPODDetectorConfigApiType = {
    Copod: 'copod',
} as const

export interface COPODDetectorConfigApi {
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: COPODDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type IsolationForestDetectorConfigApiType =
    (typeof IsolationForestDetectorConfigApiType)[keyof typeof IsolationForestDetectorConfigApiType]

export const IsolationForestDetectorConfigApiType = {
    IsolationForest: 'isolation_forest',
} as const

export interface IsolationForestDetectorConfigApi {
    /** Number of trees in the forest (default: 100) */
    n_estimators?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: IsolationForestDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type MethodApi = (typeof MethodApi)[keyof typeof MethodApi]

export const MethodApi = {
    Largest: 'largest',
    Mean: 'mean',
    Median: 'median',
} as const

export type KNNDetectorConfigApiType = (typeof KNNDetectorConfigApiType)[keyof typeof KNNDetectorConfigApiType]

export const KNNDetectorConfigApiType = {
    Knn: 'knn',
} as const

export interface KNNDetectorConfigApi {
    /** Distance method: 'largest', 'mean', 'median' (default: 'largest') */
    method?: MethodApi | null
    /** Number of neighbors to consider (default: 5) */
    n_neighbors?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: KNNDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type HBOSDetectorConfigApiType = (typeof HBOSDetectorConfigApiType)[keyof typeof HBOSDetectorConfigApiType]

export const HBOSDetectorConfigApiType = {
    Hbos: 'hbos',
} as const

export interface HBOSDetectorConfigApi {
    /** Number of histogram bins (default: 10) */
    n_bins?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: HBOSDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type LOFDetectorConfigApiType = (typeof LOFDetectorConfigApiType)[keyof typeof LOFDetectorConfigApiType]

export const LOFDetectorConfigApiType = {
    Lof: 'lof',
} as const

export interface LOFDetectorConfigApi {
    /** Number of neighbors for LOF (default: 20) */
    n_neighbors?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: LOFDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type OCSVMDetectorConfigApiType = (typeof OCSVMDetectorConfigApiType)[keyof typeof OCSVMDetectorConfigApiType]

export const OCSVMDetectorConfigApiType = {
    Ocsvm: 'ocsvm',
} as const

export interface OCSVMDetectorConfigApi {
    /** SVM kernel type (default: "rbf") */
    kernel?: string | null
    /** Upper bound on training errors fraction (default: 0.1) */
    nu?: number | null
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: OCSVMDetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type PCADetectorConfigApiType = (typeof PCADetectorConfigApiType)[keyof typeof PCADetectorConfigApiType]

export const PCADetectorConfigApiType = {
    Pca: 'pca',
} as const

export interface PCADetectorConfigApi {
    /** Preprocessing transforms applied before detection */
    preprocessing?: PreprocessingConfigApi | null
    /** Anomaly probability threshold (default: 0.9) */
    threshold?: number | null
    type: PCADetectorConfigApiType
    /** Rolling window size — how many historical data points to train on (default: based on calculation interval) */
    window?: number | null
}

export type EnsembleOperatorApi = (typeof EnsembleOperatorApi)[keyof typeof EnsembleOperatorApi]

export const EnsembleOperatorApi = {
    And: 'and',
    Or: 'or',
} as const

export type EnsembleDetectorConfigApiType =
    (typeof EnsembleDetectorConfigApiType)[keyof typeof EnsembleDetectorConfigApiType]

export const EnsembleDetectorConfigApiType = {
    Ensemble: 'ensemble',
} as const

export interface EnsembleDetectorConfigApi {
    /** Sub-detector configurations (minimum 2) */
    detectors: (
        | ZScoreDetectorConfigApi
        | MADDetectorConfigApi
        | IQRDetectorConfigApi
        | ThresholdDetectorConfigApi
        | ECODDetectorConfigApi
        | COPODDetectorConfigApi
        | IsolationForestDetectorConfigApi
        | KNNDetectorConfigApi
        | HBOSDetectorConfigApi
        | LOFDetectorConfigApi
        | OCSVMDetectorConfigApi
        | PCADetectorConfigApi
    )[]
    /** How to combine sub-detector results */
    operator: EnsembleOperatorApi
    type: EnsembleDetectorConfigApiType
}

export type LLMDetectorModelApi = (typeof LLMDetectorModelApi)[keyof typeof LLMDetectorModelApi]

export const LLMDetectorModelApi = {
    ClaudeHaiku55: 'claude-haiku-5-5',
    Gpt6Luna: 'gpt-6-luna',
} as const

export type LLMDetectorConfigApiType = (typeof LLMDetectorConfigApiType)[keyof typeof LLMDetectorConfigApiType]

export const LLMDetectorConfigApiType = {
    Llm: 'llm',
} as const

export interface LLMDetectorConfigApi {
    /** What counts as unusual or interesting for this metric, in your own words. Optional. */
    instructions?: string | null
    /** The model that judges each check: claude-haiku-5-5 or gpt-6-luna. Optional. When it is not set, the alert uses claude-haiku-5-5. */
    model?: LLMDetectorModelApi | null
    type: LLMDetectorConfigApiType
}

export interface ForecastSideRuleApi {
    /** The value is at least this far from the expected value, in the series' units */
    min_absolute_change?: number | null
    /** The value is at least this fraction away from the expected value. 1 = 100% */
    min_relative_change?: number | null
    /** The value is beyond this forecast quantile. Above: 0.55 to 0.95 in steps of 0.05, or 0.99. Below: 0.01, or 0.05 to 0.45 in steps of 0.05. */
    quantile?: number | null
}

export type ForecastDetectorConfigApiType =
    (typeof ForecastDetectorConfigApiType)[keyof typeof ForecastDetectorConfigApiType]

export const ForecastDetectorConfigApiType = {
    Forecast: 'forecast',
} as const

export interface ForecastDetectorConfigApi {
    /** Rule for a value higher than expected. Omit to ignore that side. */
    above?: ForecastSideRuleApi | null
    /** Rule for a value lower than expected. Omit to ignore that side. */
    below?: ForecastSideRuleApi | null
    type: ForecastDetectorConfigApiType
}

/**
 * Detector configuration types
 */
export type DetectorConfigApi =
    | EnsembleDetectorConfigApi
    | ZScoreDetectorConfigApi
    | MADDetectorConfigApi
    | IQRDetectorConfigApi
    | ThresholdDetectorConfigApi
    | ECODDetectorConfigApi
    | COPODDetectorConfigApi
    | IsolationForestDetectorConfigApi
    | KNNDetectorConfigApi
    | HBOSDetectorConfigApi
    | LOFDetectorConfigApi
    | OCSVMDetectorConfigApi
    | PCADetectorConfigApi
    | LLMDetectorConfigApi
    | ForecastDetectorConfigApi

/**
 * * `real_time` - real_time
 * * `every_15_minutes` - every_15_minutes
 * * `hourly` - hourly
 * * `daily` - daily
 * * `weekly` - weekly
 * * `monthly` - monthly
 */
export type CalculationIntervalEnumApi = (typeof CalculationIntervalEnumApi)[keyof typeof CalculationIntervalEnumApi]

export const CalculationIntervalEnumApi = {
    RealTime: 'real_time',
    Every15Minutes: 'every_15_minutes',
    Hourly: 'hourly',
    Daily: 'daily',
    Weekly: 'weekly',
    Monthly: 'monthly',
} as const

export interface AlertScheduleRestrictionWindowApi {
    /** Start time HH:MM (24-hour, project timezone). Inclusive. Each window must span ≥ 30 minutes on the local daily timeline (half-open [start, end)). */
    start: string
    /** End time HH:MM (24-hour). Exclusive (half-open interval). Each window must span ≥ 30 minutes locally. */
    end: string
}

export interface AlertScheduleRestrictionApi {
    /** Blocked local time windows when the alert must not run. Overlapping or identical windows are merged when saved. At most five windows before normalization; empty array clears quiet hours. */
    blocked_windows: AlertScheduleRestrictionWindowApi[]
}

/**
 * * `notify` - Notify
 * * `suppress` - Suppress
 */
export type AlertInvestigationInconclusiveActionEnumApi =
    (typeof AlertInvestigationInconclusiveActionEnumApi)[keyof typeof AlertInvestigationInconclusiveActionEnumApi]

export const AlertInvestigationInconclusiveActionEnumApi = {
    Notify: 'notify',
    Suppress: 'suppress',
} as const

export type SearchMatchTypeEnumApi = (typeof SearchMatchTypeEnumApi)[keyof typeof SearchMatchTypeEnumApi]

export const SearchMatchTypeEnumApi = {
    Exact: 'exact',
    Similar: 'similar',
} as const

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import.
 */
export type AlertApiManagedVia = { [key: string]: string }

export interface AlertApi {
    readonly id: string
    readonly created_by: UserBasicApi
    readonly created_at: string
    /** Insight ID monitored by this alert. Note: Response returns full InsightBasicSerializer object. */
    insight: number
    /** Short ID of the insight monitored by this alert. */
    readonly insight_short_id: string
    /** Display name of the insight monitored by this alert. */
    readonly insight_display_name: string
    /**
     * Whether this alert can use the AI detector, judged for the person who created it, since scheduled checks run as the creator. Only computed when retrieving a single alert; null elsewhere.
     * @nullable
     */
    readonly llm_detector_available: boolean | null
    /** Whether this alert can open PagerDuty incidents. Add one with destinations/pagerduty. */
    readonly pagerduty_available: boolean
    /** How many active notification destinations the alert sends to, such as Slack channels and webhooks, each counted once. Subscribed users are not included. */
    readonly destination_count: number
    /**
     * Human-readable name for the alert.
     * @maxLength 255
     */
    name?: string
    /** User IDs to subscribe to this alert. Note: Response returns full UserBasicSerializer object. */
    subscribed_users: number[]
    /** Threshold configuration with bounds and type for evaluating the alert. */
    threshold: ThresholdApi
    /** Alert condition type. Determines how the value is evaluated: absolute_value, relative_increase, or relative_decrease. */
    condition?: AlertConditionApi | null
    /** Current alert state: Firing, Not firing, Errored, or Snoozed. */
    readonly state: string
    /** Whether the alert is actively being evaluated. */
    enabled?: boolean
    /** @nullable */
    readonly last_notified_at: string | null
    /** @nullable */
    readonly last_checked_at: string | null
    /**
     * Local time that starts alert checks in HH:MM format. Updating this value recalculates the next check. Set null to remove the custom start time.
     * @nullable
     */
    schedule_start_time?: string | null
    /** @nullable */
    readonly next_check_at: string | null
    /** Alert check results. By default returns the last 5. Use checks_date_from and checks_date_to (e.g. '-24h', '-7d') to get checks within a time window, checks_limit to cap how many are returned (default 5, max 500), and checks_offset to skip the newest N checks for pagination (0-based). Newest checks first. Only populated on retrieve. */
    readonly checks: readonly AlertCheckApi[]
    /**
     * Total alert checks matching the retrieve filters (date window). Only set on alert retrieve; omitted otherwise.
     * @nullable
     */
    readonly checks_total: number | null
    /** Per-insight-kind alert configuration, discriminated by `type`. TrendsAlertConfig: series_index (which series to monitor) and check_ongoing_interval (whether to check the current incomplete interval). HogQLAlertConfig (SQL insights): column (which result column to evaluate, defaults to the single numeric column), evaluation ('last_row' checks the latest value of an oldest->newest query, 'first_row' checks the first value of a newest->oldest query, 'any_row' fires if any row breaches), and label_column (names the evaluated row(s) in breach messages, in every evaluation mode). FunnelsAlertConfig (funnel insights): funnel_step (the step to monitor, null for the overall last step), metric ('conversion_from_start' or 'conversion_from_previous'), and check_ongoing_interval (historical-trend funnels: also evaluate the current in-progress period). Steps funnels support only absolute_value conditions; historical-trend funnels also support relative_increase/relative_decrease (compared against the prior period). */
    config?: AlertConfigUnionApi | null
    detector_config?: DetectorConfigApi | null
    /**
     * Skip this many completed insight intervals after excluding the ongoing interval (0-100, default 0). Time-series Trends only. A positive delay requires check_ongoing_interval=false. Uses the insight interval, not the check frequency. Allows late data to arrive, but also delays detection of real problems.
     * @minimum 0
     * @maximum 100
     */
    evaluation_delay_intervals?: number
    /** How often the alert is checked: real time (Scale+), every 15 minutes (Boost+), hourly, daily, weekly, or monthly.
     *
     * * `real_time` - real_time
     * * `every_15_minutes` - every_15_minutes
     * * `hourly` - hourly
     * * `daily` - daily
     * * `weekly` - weekly
     * * `monthly` - monthly */
    calculation_interval?: CalculationIntervalEnumApi
    /**
     * Snooze the alert until this time. Pass a relative date string (e.g. '2h', '1d') or null to unsnooze.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * Skip alert evaluation on weekends (Saturday and Sunday, local to project timezone).
     * @nullable
     */
    skip_weekend?: boolean | null
    /** Blocked local time windows (HH:MM in the project timezone). Interval is half-open [start, end): start inclusive, end exclusive. Use blocked_windows array of {start, end}. Null disables. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * The last calculated value from the most recent alert check.
     * @nullable
     */
    readonly last_value: number | null
    /** When enabled, an investigation agent runs on each check where the alert fires, up to three times per firing episode, and writes findings to a Notebook linked from the alert check. An episode is the run of consecutive firing checks since the last check that did not fire. A later investigation of the same episode that reaches a different verdict sends one follow-up notification, unless investigation_inconclusive_action suppresses it. Only effective for detector-based (anomaly) alerts. */
    investigation_agent_enabled?: boolean
    /** When enabled (and investigation_agent_enabled is on), the first fire of an episode is held until the investigation agent produces a verdict, and that notification is suppressed when the verdict is false_positive (and optionally when inconclusive). Later fires of the same episode notify without waiting. A safety-net task force-fires after a few minutes if the investigation stalls. */
    investigation_gates_notifications?: boolean
    /** How to handle an 'inconclusive' verdict: whether gated notifications fire and whether the investigation surfaces in the Signals inbox. 'notify' is the safe default — an agent that can't be sure is itself useful signal. False positives never reach the inbox regardless of this setting.
     *
     * * `notify` - Notify
     * * `suppress` - Suppress */
    investigation_inconclusive_action?: AlertInvestigationInconclusiveActionEnumApi
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`. */
    readonly search_match_type: SearchMatchTypeEnumApi | null
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import. */
    readonly managed_via: AlertApiManagedVia
}

export interface PaginatedAlertListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: AlertApi[]
}

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import.
 */
export type PatchedAlertApiManagedVia = { [key: string]: string }

export interface PatchedAlertApi {
    readonly id?: string
    readonly created_by?: UserBasicApi
    readonly created_at?: string
    /** Insight ID monitored by this alert. Note: Response returns full InsightBasicSerializer object. */
    insight?: number
    /** Short ID of the insight monitored by this alert. */
    readonly insight_short_id?: string
    /** Display name of the insight monitored by this alert. */
    readonly insight_display_name?: string
    /**
     * Whether this alert can use the AI detector, judged for the person who created it, since scheduled checks run as the creator. Only computed when retrieving a single alert; null elsewhere.
     * @nullable
     */
    readonly llm_detector_available?: boolean | null
    /** Whether this alert can open PagerDuty incidents. Add one with destinations/pagerduty. */
    readonly pagerduty_available?: boolean
    /** How many active notification destinations the alert sends to, such as Slack channels and webhooks, each counted once. Subscribed users are not included. */
    readonly destination_count?: number
    /**
     * Human-readable name for the alert.
     * @maxLength 255
     */
    name?: string
    /** User IDs to subscribe to this alert. Note: Response returns full UserBasicSerializer object. */
    subscribed_users?: number[]
    /** Threshold configuration with bounds and type for evaluating the alert. */
    threshold?: ThresholdApi
    /** Alert condition type. Determines how the value is evaluated: absolute_value, relative_increase, or relative_decrease. */
    condition?: AlertConditionApi | null
    /** Current alert state: Firing, Not firing, Errored, or Snoozed. */
    readonly state?: string
    /** Whether the alert is actively being evaluated. */
    enabled?: boolean
    /** @nullable */
    readonly last_notified_at?: string | null
    /** @nullable */
    readonly last_checked_at?: string | null
    /**
     * Local time that starts alert checks in HH:MM format. Updating this value recalculates the next check. Set null to remove the custom start time.
     * @nullable
     */
    schedule_start_time?: string | null
    /** @nullable */
    readonly next_check_at?: string | null
    /** Alert check results. By default returns the last 5. Use checks_date_from and checks_date_to (e.g. '-24h', '-7d') to get checks within a time window, checks_limit to cap how many are returned (default 5, max 500), and checks_offset to skip the newest N checks for pagination (0-based). Newest checks first. Only populated on retrieve. */
    readonly checks?: readonly AlertCheckApi[]
    /**
     * Total alert checks matching the retrieve filters (date window). Only set on alert retrieve; omitted otherwise.
     * @nullable
     */
    readonly checks_total?: number | null
    /** Per-insight-kind alert configuration, discriminated by `type`. TrendsAlertConfig: series_index (which series to monitor) and check_ongoing_interval (whether to check the current incomplete interval). HogQLAlertConfig (SQL insights): column (which result column to evaluate, defaults to the single numeric column), evaluation ('last_row' checks the latest value of an oldest->newest query, 'first_row' checks the first value of a newest->oldest query, 'any_row' fires if any row breaches), and label_column (names the evaluated row(s) in breach messages, in every evaluation mode). FunnelsAlertConfig (funnel insights): funnel_step (the step to monitor, null for the overall last step), metric ('conversion_from_start' or 'conversion_from_previous'), and check_ongoing_interval (historical-trend funnels: also evaluate the current in-progress period). Steps funnels support only absolute_value conditions; historical-trend funnels also support relative_increase/relative_decrease (compared against the prior period). */
    config?: AlertConfigUnionApi | null
    detector_config?: DetectorConfigApi | null
    /**
     * Skip this many completed insight intervals after excluding the ongoing interval (0-100, default 0). Time-series Trends only. A positive delay requires check_ongoing_interval=false. Uses the insight interval, not the check frequency. Allows late data to arrive, but also delays detection of real problems.
     * @minimum 0
     * @maximum 100
     */
    evaluation_delay_intervals?: number
    /** How often the alert is checked: real time (Scale+), every 15 minutes (Boost+), hourly, daily, weekly, or monthly.
     *
     * * `real_time` - real_time
     * * `every_15_minutes` - every_15_minutes
     * * `hourly` - hourly
     * * `daily` - daily
     * * `weekly` - weekly
     * * `monthly` - monthly */
    calculation_interval?: CalculationIntervalEnumApi
    /**
     * Snooze the alert until this time. Pass a relative date string (e.g. '2h', '1d') or null to unsnooze.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * Skip alert evaluation on weekends (Saturday and Sunday, local to project timezone).
     * @nullable
     */
    skip_weekend?: boolean | null
    /** Blocked local time windows (HH:MM in the project timezone). Interval is half-open [start, end): start inclusive, end exclusive. Use blocked_windows array of {start, end}. Null disables. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * The last calculated value from the most recent alert check.
     * @nullable
     */
    readonly last_value?: number | null
    /** When enabled, an investigation agent runs on each check where the alert fires, up to three times per firing episode, and writes findings to a Notebook linked from the alert check. An episode is the run of consecutive firing checks since the last check that did not fire. A later investigation of the same episode that reaches a different verdict sends one follow-up notification, unless investigation_inconclusive_action suppresses it. Only effective for detector-based (anomaly) alerts. */
    investigation_agent_enabled?: boolean
    /** When enabled (and investigation_agent_enabled is on), the first fire of an episode is held until the investigation agent produces a verdict, and that notification is suppressed when the verdict is false_positive (and optionally when inconclusive). Later fires of the same episode notify without waiting. A safety-net task force-fires after a few minutes if the investigation stalls. */
    investigation_gates_notifications?: boolean
    /** How to handle an 'inconclusive' verdict: whether gated notifications fire and whether the investigation surfaces in the Signals inbox. 'notify' is the safe default — an agent that can't be sure is itself useful signal. False positives never reach the inbox regardless of this setting.
     *
     * * `notify` - Notify
     * * `suppress` - Suppress */
    investigation_inconclusive_action?: AlertInvestigationInconclusiveActionEnumApi
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of a searched field) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`. */
    readonly search_match_type?: SearchMatchTypeEnumApi | null
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. A Terraform provider older than 1.1.6 also stamps an alert when a plan imports it, even if nobody applies that import. */
    readonly managed_via?: PatchedAlertApiManagedVia
}

/**
 * * `slack` - Slack
 * * `discord` - Discord
 * * `webhook` - Webhook
 * * `teams` - Microsoft Teams
 * * `pagerduty` - PagerDuty
 * * `incident_io` - incident.io
 * * `email` - Email
 * * `in_app` - In-app notification
 */
export type DestinationTypeEnumApi = (typeof DestinationTypeEnumApi)[keyof typeof DestinationTypeEnumApi]

export const DestinationTypeEnumApi = {
    Slack: 'slack',
    Discord: 'discord',
    Webhook: 'webhook',
    Teams: 'teams',
    Pagerduty: 'pagerduty',
    IncidentIo: 'incident_io',
    Email: 'email',
    InApp: 'in_app',
} as const

/**
 * * `critical` - critical
 * * `error` - error
 * * `warning` - warning
 * * `info` - info
 */
export type PagerDutySeverityEnumApi = (typeof PagerDutySeverityEnumApi)[keyof typeof PagerDutySeverityEnumApi]

export const PagerDutySeverityEnumApi = {
    Critical: 'critical',
    Error: 'error',
    Warning: 'warning',
    Info: 'info',
} as const

/**
 * * `us` - us
 * * `eu` - eu
 */
export type PagerDutyRegionEnumApi = (typeof PagerDutyRegionEnumApi)[keyof typeof PagerDutyRegionEnumApi]

export const PagerDutyRegionEnumApi = {
    Us: 'us',
    Eu: 'eu',
} as const

export interface AlertDestinationListItemApi {
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `discord` - Discord
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `pagerduty` - PagerDuty
     * * `incident_io` - incident.io
     * * `email` - Email
     * * `in_app` - In-app notification */
    type: DestinationTypeEnumApi
    /** Slack workspace integration ID. */
    slack_workspace_id?: number
    /** Slack channel ID. */
    slack_channel_id?: string
    /** Slack channel name, when it was saved. */
    slack_channel_name?: string
    /** Webhook URL reduced to scheme and host. The path and query carry the secret. */
    webhook_url?: string
    /** PagerDuty integration key reduced to its last four characters. */
    pagerduty_routing_key?: string
    /** Severity of the incidents it opens.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** Region of the PagerDuty account.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /**
     * The destination's ID on the alerts platform. Null for a destination added before the platform kept one, which `hog_function_ids` identifies instead.
     * @nullable
     */
    id: string | null
    /** The HogFunctions that send for the destination. Empty once they are gone. */
    hog_function_ids: string[]
    /** Whether the destination sends. */
    enabled: boolean
    /** Whether a test delivery reaches the destination, through its HogFunctions or natively. */
    hears_firing: boolean
    /** Whether someone edited the destination's message, so it no longer sends the standard one. */
    message_customized: boolean
}

/**
 * * `slack` - slack
 */
export type ChannelTypeEnumApi = (typeof ChannelTypeEnumApi)[keyof typeof ChannelTypeEnumApi]

export const ChannelTypeEnumApi = {
    Slack: 'slack',
} as const

export interface AlertCreateDestinationApi {
    /** Destination type. Slack is the only type this endpoint creates.
     *
     * * `slack` - slack */
    type?: ChannelTypeEnumApi
    /** Integration ID of the Slack workspace to post in. List them with the integrations endpoint. */
    slack_workspace_id: number
    /** Slack channel ID to post in, for example C0123456789. */
    slack_channel_id: string
    /** Channel name shown on the destination, for example product-alerts. */
    slack_channel_name?: string
}

export interface AlertCreatedDestinationResponseApi {
    /** Notification destination type.
     *
     * * `slack` - Slack
     * * `discord` - Discord
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams
     * * `pagerduty` - PagerDuty
     * * `incident_io` - incident.io
     * * `email` - Email
     * * `in_app` - In-app notification */
    type: DestinationTypeEnumApi
    /** Slack workspace integration ID. */
    slack_workspace_id?: number
    /** Slack channel ID. */
    slack_channel_id?: string
    /** Slack channel name, when it was saved. */
    slack_channel_name?: string
    /** Webhook URL reduced to scheme and host. The path and query carry the secret. */
    webhook_url?: string
    /** PagerDuty integration key reduced to its last four characters. */
    pagerduty_routing_key?: string
    /** Severity of the incidents it opens.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** Region of the PagerDuty account.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
    /**
     * The new destination's ID, the `id` that listing the alert's destinations shows. Delete the destination by passing it in `destination_ids`. Null when the alert is not on the alerts platform, in which case `hog_function_ids` identifies the destination.
     * @nullable
     */
    id: string | null
    /** HogFunction IDs of the new destination. Empty when the alerts platform checks the alert, since the platform sends the destination's message itself until someone customizes it. */
    hog_function_ids: string[]
}

export interface AlertCustomizeDestinationApi {
    /**
     * The destination's `id` from the destinations list. Use it for a destination with no HogFunctions.
     * @nullable
     */
    destination_id?: string | null
    /**
     * The destination's `hog_function_ids` from the destinations list, when it has HogFunctions.
     * @maxItems 100
     */
    hog_function_ids?: string[]
}

export interface AlertDestinationResponseApi {
    /** IDs of the created destination. Pass them to destinations/delete to remove it. */
    hog_function_ids: string[]
}

export interface AlertDeleteDestinationApi {
    /**
     * HogFunction IDs of the destination, as returned when it was created.
     * @maxItems 100
     */
    hog_function_ids?: string[]
    /**
     * Destination IDs from the destinations list or from creating the destination, to delete with their HogFunctions.
     * @maxItems 100
     */
    destination_ids?: string[]
}

export interface AlertCreatePagerDutyDestinationApi {
    /** The 32-character integration key of a PagerDuty Events API v2 integration. */
    pagerduty_routing_key: string
    /** Severity of the incidents the alert opens.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** Region of the PagerDuty account.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
}

export interface AlertResetDestinationApi {
    /**
     * Every HogFunction of the customized destination, from the destinations list.
     * @minItems 1
     * @maxItems 100
     */
    hog_function_ids: string[]
}

export interface AlertResetDestinationResponseApi {
    /** The destination's new ID on the alerts platform, which now sends it. */
    id: string
}

/**
 * * `discord` - discord
 * * `teams` - teams
 * * `webhook` - webhook
 */
export type AlertCreateUrlDestinationTypeEnumApi =
    (typeof AlertCreateUrlDestinationTypeEnumApi)[keyof typeof AlertCreateUrlDestinationTypeEnumApi]

export const AlertCreateUrlDestinationTypeEnumApi = {
    Discord: 'discord',
    Teams: 'teams',
    Webhook: 'webhook',
} as const

export interface AlertCreateUrlDestinationApi {
    /** Destination type: a Discord or Microsoft Teams channel, or any webhook.
     *
     * * `discord` - discord
     * * `teams` - teams
     * * `webhook` - webhook */
    type: AlertCreateUrlDestinationTypeEnumApi
    /** The https URL to send to. Its path and query are a credential, so reads show only the host. */
    webhook_url: string
}

export interface AlertTransferOwnershipApi {
    /** New owner's user UUID. Must be an active organization member. Defaults to yourself. */
    user_uuid?: string
}

/**
 * * `email` - email
 * * `destination` - destination
 */
export type FailedDeliveryChannelsEnumApi =
    (typeof FailedDeliveryChannelsEnumApi)[keyof typeof FailedDeliveryChannelsEnumApi]

export const FailedDeliveryChannelsEnumApi = {
    Email: 'email',
    Destination: 'destination',
} as const

export interface AlertTestDeliveryResponseApi {
    /** Number of active destinations queued for test delivery or sent a test message. */
    destination_count: number
    /** Number of subscribed users sent a test email. */
    email_recipient_count: number
    /** Configured delivery channels that failed to schedule or send. */
    failed_delivery_channels: FailedDeliveryChannelsEnumApi[]
}

export interface AlertPagerDutyAvailabilityApi {
    /** Whether a new alert with these settings can open PagerDuty incidents. */
    available: boolean
}

export interface AlertSimulateApi {
    /**
     * Skip this many completed insight intervals before simulation, matching live evaluation. Time-series Trends only; a positive delay requires check_ongoing_interval=false.
     * @minimum 0
     * @maximum 100
     */
    evaluation_delay_intervals?: number
    /** Numeric insight ID or saved insight short ID to simulate the detector on. */
    insight: number | string
    /** Detector configuration to simulate. Omit it to use the default daily z-score detector (threshold 0.95, window 90, first-difference preprocessing). */
    detector_config?: DetectorConfigApi
    /** Zero-based index of the series to analyze (trends insights only). */
    series_index?: number
    /**
     * Relative date string for how far back to simulate (e.g. '-24h', '-30d', '-4w'). If not provided, uses the detector's minimum required samples. Trends insights only — a SQL query's own rows are the series.
     * @nullable
     */
    date_from?: string | null
    /** Per-insight-kind alert config. For SQL insights, selects the evaluated column and read direction (last_row/first_row) so the preview matches the alert; ignored for trends. */
    config?: AlertConfigUnionApi | null
    /**
     * ID of the saved alert this preview is for. The AI detector reads the points that the alert's earlier AI checks fired on, the same way a live check does. Omit it for a new alert.
     * @nullable
     */
    alert?: string | null
}

export type AlertSimulateResponseApiSubDetectorScoresItem = { [key: string]: unknown }

/**
 * * `above` - Above the forecast
 * * `below` - Below the forecast
 */
export type ForecastSideEnumApi = (typeof ForecastSideEnumApi)[keyof typeof ForecastSideEnumApi]

export const ForecastSideEnumApi = {
    Above: 'above',
    Below: 'below',
} as const

export interface ForecastSimulationApi {
    /** Forecast quantile that `lower` holds, for example 0.05. */
    lower_quantile: number
    /** Forecast quantile that `upper` holds, for example 0.95. */
    upper_quantile: number
    /** Expected value (the 0.5 forecast quantile) for each point. Null for a point that was not scored: it has fewer than 30 points before it, or it is older than the points the preview scores. */
    expected: (number | null)[]
    /** Lower end of the forecast range for each point, at `lower_quantile`. Null for an unscored point. */
    lower: (number | null)[]
    /** Upper end of the forecast range for each point, at `upper_quantile`. Null for an unscored point. */
    upper: (number | null)[]
    /** Side of the forecast that fired for each point: 'above' or 'below'. Null when the point did not fire or was not scored. */
    fired_side: (ForecastSideEnumApi | null)[]
}

export type BreakdownSimulationResultApiSubDetectorScoresItem = { [key: string]: unknown }

export interface BreakdownSimulationResultApi {
    /** Breakdown value label. */
    label: string
    /** Data values for each point. */
    data: number[]
    /** Date labels for each point. */
    dates: string[]
    /** Anomaly score for each point. */
    scores: (number | null)[]
    /** Indices of points flagged as anomalies. */
    triggered_indices: number[]
    /** Dates of points flagged as anomalies. */
    triggered_dates: string[]
    /** Total number of data points analyzed. */
    total_points: number
    /** Number of anomalies detected. */
    anomaly_count: number
    /** Per-sub-detector scores for ensemble detectors. */
    sub_detector_scores?: BreakdownSimulationResultApiSubDetectorScoresItem[]
    /** Forecast detector only: the one-step forecast of each point, for drawing the expected range. */
    forecast?: ForecastSimulationApi
}

export interface AlertSimulateResponseApi {
    /** Completed intervals skipped. */
    evaluation_delay_intervals?: number
    /** Start of the latest eligible interval. */
    evaluated_interval_start?: string
    /** Exclusive end of the latest eligible interval. */
    evaluated_interval_end?: string
    /** Project timezone of the interval. */
    evaluated_interval_timezone?: string
    /** Data values for each point. */
    data: number[]
    /** Date labels for each point. */
    dates: string[]
    /** Score for each point. Null can mean insufficient data or a valid unscored point. The AI and forecast detectors have no score, so every point is null in their previews. */
    scores: (number | null)[]
    /** Indices of points flagged as anomalies. */
    triggered_indices: number[]
    /** Dates of points flagged as anomalies. */
    triggered_dates: string[]
    /**
     * Interval of the trends query (hour, day, week, month).
     * @nullable
     */
    interval: string | null
    /** Total number of data points analyzed. */
    total_points: number
    /** Number of anomalies detected. */
    anomaly_count: number
    /** Per-sub-detector scores for ensemble detectors. Each entry has 'type' and 'scores' fields. */
    sub_detector_scores?: AlertSimulateResponseApiSubDetectorScoresItem[]
    /** Forecast detector only: the one-step forecast of each point, for drawing the expected range. */
    forecast?: ForecastSimulationApi
    /** AI detector only: the model's reason for its verdict on the latest point. */
    rationale?: string
    /**
     * AI detector only: the shape the model saw at the latest point, or 'none'.
     * @nullable
     */
    kind?: string | null
    /** Per-breakdown-value simulation results. Present only when the insight has breakdowns (up to 25 values). */
    breakdown_results?: BreakdownSimulationResultApi[]
}

export interface ThresholdWithAlertApi {
    readonly id: string
    readonly created_at: string
    /**
     * Optional name for the threshold.
     * @maxLength 255
     */
    name?: string
    /** Threshold bounds and type. Includes bounds (lower/upper floats) and type (absolute or percentage). For threshold-based alerts (no detector_config), at least one of lower or upper must be set. */
    configuration: InsightThresholdApi
    readonly alerts: readonly AlertApi[]
}

export interface PaginatedThresholdWithAlertListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ThresholdWithAlertApi[]
}

export type AlertsListParams = {
    /**
     * Optional. Restrict results to alerts created by the user with this UUID.
     */
    created_by?: string
    /**
     * Optional. Restrict results by whether the alert uses anomaly detection.
     */
    has_detector?: boolean
    /**
     * Optional. Restrict results to alerts on this insight ID.
     */
    insight_id?: number
    /**
     * Optional. Restrict results to alerts whose insight has this tag.
     */
    insight_tag?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Optional. Fuzzy match against alert `name` using Postgres trigram word similarity (handles typos, transpositions, and prefix-as-you-type). Results are ordered by relevance, then creation time. Capped at 200 characters; longer queries return a 400 error.
     */
    search?: string
}

export type AlertsRetrieveParams = {
    /**
     * Relative date string for the start of the check history window (e.g. '-24h', '-7d', '-14d'). Returns checks created after this time. Max retention is 14 days.
     */
    checks_date_from?: string
    /**
     * Relative date string for the end of the check history window (e.g. '-1h', '-1d'). Defaults to now if not specified.
     */
    checks_date_to?: string
    /**
     * Maximum number of check results to return (default 5, max 500). Applied after date filtering.
     */
    checks_limit?: number
    /**
     * Number of newest checks to skip (0-based). Use with checks_limit for pagination. Default 0.
     */
    checks_offset?: number
}

export type AlertsPagerdutyAvailabilityRetrieveParams = {
    /**
     * How often the new alert is checked.
     *
     * * `real_time` - real_time
     * * `every_15_minutes` - every_15_minutes
     * * `hourly` - hourly
     * * `daily` - daily
     * * `weekly` - weekly
     * * `monthly` - monthly
     * @minLength 1
     */
    calculation_interval: AlertsPagerdutyAvailabilityRetrieveCalculationInterval
    /**
     * Whether the new alert runs the investigation agent.
     */
    investigation_agent_enabled?: boolean
}

export type AlertsPagerdutyAvailabilityRetrieveCalculationInterval =
    (typeof AlertsPagerdutyAvailabilityRetrieveCalculationInterval)[keyof typeof AlertsPagerdutyAvailabilityRetrieveCalculationInterval]

export const AlertsPagerdutyAvailabilityRetrieveCalculationInterval = {
    RealTime: 'real_time',
    Every15Minutes: 'every_15_minutes',
    Hourly: 'hourly',
    Daily: 'daily',
    Weekly: 'weekly',
    Monthly: 'monthly',
} as const

export type InsightsThresholdsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}
