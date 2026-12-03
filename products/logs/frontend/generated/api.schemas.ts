/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface TeamLogsConfigApi {
    /** Legacy single-key alias — always the first entry of `logs_distinct_id_attribute_keys`. Read-only; write the plural field instead. */
    readonly logs_distinct_id_attribute_key: string
    /**
     * Log attribute keys whose values should match a person's distinct_id — a log links to a person when any of these attributes equals one of their distinct IDs. Used by the person profile Logs tab and the `query-logs` MCP tool. Defaults to ['posthogDistinctId'] — the convention documented at https://posthog.com/docs/logs/link-session-replay and the key the posthog-js / posthog-react-native SDKs auto-attach. Add keys only if your pipeline emits the person identifier under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_distinct_id_attribute_keys: string[]
    /**
     * Ordered list of log attribute keys whose values hold the PostHog session ID. Detection checks keys in order, then falls back to common session ID attribute conventions; the first key with a value wins. Defaults to ['sessionId'] — the convention documented at https://posthog.com/docs/logs/link-session-replay and the key the posthog-js / posthog-react-native SDKs auto-attach. Add keys only if your pipeline emits the session ID under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_session_id_attribute_keys: string[]
    /**
     * Ordered list of top-level JSON keys whose value is the message text that log patterns are derived from. Keys are matched literally at the top level of the log body; a dot in a key is part of the key name, not a path into nested objects. Selection checks keys in order; the first key whose value is a non-empty string wins. Defaults to ['message', 'msg', 'event']. An empty list turns message extraction off, so JSON log bodies group by their key set instead. The stored log body is never changed by this setting.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_pattern_message_keys: string[]
}

export interface PatchedTeamLogsConfigApi {
    /** Legacy single-key alias — always the first entry of `logs_distinct_id_attribute_keys`. Read-only; write the plural field instead. */
    readonly logs_distinct_id_attribute_key?: string
    /**
     * Log attribute keys whose values should match a person's distinct_id — a log links to a person when any of these attributes equals one of their distinct IDs. Used by the person profile Logs tab and the `query-logs` MCP tool. Defaults to ['posthogDistinctId'] — the convention documented at https://posthog.com/docs/logs/link-session-replay and the key the posthog-js / posthog-react-native SDKs auto-attach. Add keys only if your pipeline emits the person identifier under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_distinct_id_attribute_keys?: string[]
    /**
     * Ordered list of log attribute keys whose values hold the PostHog session ID. Detection checks keys in order, then falls back to common session ID attribute conventions; the first key with a value wins. Defaults to ['sessionId'] — the convention documented at https://posthog.com/docs/logs/link-session-replay and the key the posthog-js / posthog-react-native SDKs auto-attach. Add keys only if your pipeline emits the session ID under different attributes.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_session_id_attribute_keys?: string[]
    /**
     * Ordered list of top-level JSON keys whose value is the message text that log patterns are derived from. Keys are matched literally at the top level of the log body; a dot in a key is part of the key name, not a path into nested objects. Selection checks keys in order; the first key whose value is a non-empty string wins. Defaults to ['message', 'msg', 'event']. An empty list turns message extraction off, so JSON log bodies group by their key set instead. The stored log body is never changed by this setting.
     * @maxItems 10
     * @items.maxLength 200
     */
    logs_pattern_message_keys?: string[]
}

export type FilterLogicalOperatorApi = (typeof FilterLogicalOperatorApi)[keyof typeof FilterLogicalOperatorApi]

export const FilterLogicalOperatorApi = {
    And: 'AND',
    Or: 'OR',
} as const

export type PropertyOperatorApi = (typeof PropertyOperatorApi)[keyof typeof PropertyOperatorApi]

export const PropertyOperatorApi = {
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
    Gte: 'gte',
    Lt: 'lt',
    Lte: 'lte',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
    IsDateExact: 'is_date_exact',
    IsDateBefore: 'is_date_before',
    IsDateAfter: 'is_date_after',
    Between: 'between',
    NotBetween: 'not_between',
    Min: 'min',
    Max: 'max',
    In: 'in',
    NotIn: 'not_in',
    IsCleanedPathExact: 'is_cleaned_path_exact',
    IsCleanedPathNotExact: 'is_cleaned_path_not_exact',
    FlagEvaluatesTo: 'flag_evaluates_to',
    SemverEq: 'semver_eq',
    SemverNeq: 'semver_neq',
    SemverGt: 'semver_gt',
    SemverGte: 'semver_gte',
    SemverLt: 'semver_lt',
    SemverLte: 'semver_lte',
    SemverTilde: 'semver_tilde',
    SemverCaret: 'semver_caret',
    SemverWildcard: 'semver_wildcard',
    IcontainsMulti: 'icontains_multi',
    NotIcontainsMulti: 'not_icontains_multi',
} as const

export interface EventPropertyFilterApi {
    key: string
    label?: string | null
    operator?: PropertyOperatorApi | null
    /** Event properties */
    type?: 'event'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface PersonPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Person properties */
    type?: 'person'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface PersonMetadataPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Top-level columns on the persons table (e.g. created_at), not properties JSON */
    type?: 'person_metadata'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type Key10Api = (typeof Key10Api)[keyof typeof Key10Api]

export const Key10Api = {
    TagName: 'tag_name',
    Text: 'text',
    Href: 'href',
    Selector: 'selector',
} as const

export interface ElementPropertyFilterApi {
    key: Key10Api
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'element'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface EventMetadataPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'event_metadata'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface SessionPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'session'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface CohortPropertyFilterApi {
    /** Set by the feature flag API when the cohort is deleted or does not exist. */
    cohort_deleted?: boolean | null
    /** Set by the feature flag API when the cohort does not exist, so it cannot be restored. */
    cohort_missing?: boolean | null
    cohort_name?: string | null
    key?: 'id'
    label?: string | null
    operator?: PropertyOperatorApi | null
    type?: 'cohort'
    value: number
}

export type DurationTypeApi = (typeof DurationTypeApi)[keyof typeof DurationTypeApi]

export const DurationTypeApi = {
    Duration: 'duration',
    ActiveSeconds: 'active_seconds',
    InactiveSeconds: 'inactive_seconds',
} as const

export interface RecordingPropertyFilterApi {
    key: DurationTypeApi | string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'recording'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface LogEntryPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'log_entry'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type GroupPropertyFilterApiGroupKeyNames = { [key: string]: string } | null

export interface GroupPropertyFilterApi {
    group_key_names?: GroupPropertyFilterApiGroupKeyNames
    group_type_index?: number | null
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'group'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface FeaturePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Event property with "$feature/" prepended */
    type?: 'feature'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface FlagPropertyFilterApi {
    /** The key should be the flag ID */
    key: string
    label?: string | null
    /** Only flag_evaluates_to operator is allowed for flag dependencies */
    operator?: 'flag_evaluates_to'
    /** Feature flag dependency */
    type?: 'flag'
    /** The value can be true, false, or a variant name */
    value: boolean | string
}

export interface HogQLPropertyFilterApi {
    key: string
    label?: string | null
    type?: 'hogql'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export const EmptyPropertyFilterApiValue = {
    type: 'empty',
} as const
export type EmptyPropertyFilterApi = typeof EmptyPropertyFilterApiValue

export interface DataWarehousePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'data_warehouse'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface DataWarehousePersonPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'data_warehouse_person_property'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface ErrorTrackingIssueFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'error_tracking_issue'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type LogPropertyFilterTypeApi = (typeof LogPropertyFilterTypeApi)[keyof typeof LogPropertyFilterTypeApi]

export const LogPropertyFilterTypeApi = {
    Log: 'log',
    LogAttribute: 'log_attribute',
    LogResourceAttribute: 'log_resource_attribute',
} as const

export interface LogPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type: LogPropertyFilterTypeApi
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface MetricPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'metric_attribute'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type SpanPropertyFilterTypeApi = (typeof SpanPropertyFilterTypeApi)[keyof typeof SpanPropertyFilterTypeApi]

export const SpanPropertyFilterTypeApi = {
    Span: 'span',
    SpanAttribute: 'span_attribute',
    SpanResourceAttribute: 'span_resource_attribute',
} as const

export interface SpanPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type: SpanPropertyFilterTypeApi
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface RevenueAnalyticsPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'revenue_analytics'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface AccountCustomPropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    /** Customer analytics account custom property — the key is the property definition id */
    type?: 'account_custom_property'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export interface WorkflowVariablePropertyFilterApi {
    key: string
    label?: string | null
    operator: PropertyOperatorApi
    type?: 'workflow_variable'
    value?: (string | number | boolean)[] | string | number | boolean | null
}

export type BehavioralEventSourceApi = (typeof BehavioralEventSourceApi)[keyof typeof BehavioralEventSourceApi]

export const BehavioralEventSourceApi = {
    Events: 'events',
    Actions: 'actions',
} as const

export type TimeUnitTypeApi = (typeof TimeUnitTypeApi)[keyof typeof TimeUnitTypeApi]

export const TimeUnitTypeApi = {
    Day: 'day',
    Week: 'week',
    Month: 'month',
    Year: 'year',
} as const

export type InlineBehavioralTypeApi = (typeof InlineBehavioralTypeApi)[keyof typeof InlineBehavioralTypeApi]

export const InlineBehavioralTypeApi = {
    PerformedEvent: 'performed_event',
    PerformedEventMultiple: 'performed_event_multiple',
} as const

export interface BehavioralPropertyFilterApi {
    /** Extra property filters the matching events must satisfy. Deliberately excludes nested behavioral/cohort filters and groups */
    event_filters?:
        | (
              | EventPropertyFilterApi
              | PersonPropertyFilterApi
              | ElementPropertyFilterApi
              | FeaturePropertyFilterApi
              | HogQLPropertyFilterApi
          )[]
        | null
    event_type: BehavioralEventSourceApi
    /** Absolute or relative (e.g. -30d) lower date bound — alternative to time_value/time_interval */
    explicit_datetime?: string | null
    explicit_datetime_to?: string | null
    /** Event name, or action id when event_type is 'actions' */
    key: string
    label?: string | null
    /** Match persons who did NOT satisfy the criterion. Not the same as a low count — zero-occurrence persons never match count operators */
    negation?: boolean | null
    /** Count comparison for performed_event_multiple, defaults to exact */
    operator?: PropertyOperatorApi | null
    /** Count threshold for performed_event_multiple */
    operator_value?: number | null
    time_interval?: TimeUnitTypeApi | null
    /** Relative time window size, paired with time_interval */
    time_value?: number | null
    /** Person performed (or didn't perform) an event in a time window. ClickHouse-only — not evaluable by flags or CDP */
    type?: 'behavioral'
    value: InlineBehavioralTypeApi
}

export interface PropertyGroupFilterValueApi {
    type: FilterLogicalOperatorApi
    values: (
        | PropertyGroupFilterValueApi
        | EventPropertyFilterApi
        | PersonPropertyFilterApi
        | PersonMetadataPropertyFilterApi
        | ElementPropertyFilterApi
        | EventMetadataPropertyFilterApi
        | SessionPropertyFilterApi
        | CohortPropertyFilterApi
        | RecordingPropertyFilterApi
        | LogEntryPropertyFilterApi
        | GroupPropertyFilterApi
        | FeaturePropertyFilterApi
        | FlagPropertyFilterApi
        | HogQLPropertyFilterApi
        | EmptyPropertyFilterApi
        | DataWarehousePropertyFilterApi
        | DataWarehousePersonPropertyFilterApi
        | ErrorTrackingIssueFilterApi
        | LogPropertyFilterApi
        | MetricPropertyFilterApi
        | SpanPropertyFilterApi
        | RevenueAnalyticsPropertyFilterApi
        | AccountCustomPropertyFilterApi
        | WorkflowVariablePropertyFilterApi
        | BehavioralPropertyFilterApi
    )[]
}

export interface PropertyGroupFilterApi {
    type: FilterLogicalOperatorApi
    values: PropertyGroupFilterValueApi[]
}

export type LogSeverityLevelApi = (typeof LogSeverityLevelApi)[keyof typeof LogSeverityLevelApi]

export const LogSeverityLevelApi = {
    Trace: 'trace',
    Debug: 'debug',
    Info: 'info',
    Warn: 'warn',
    Error: 'error',
    Fatal: 'fatal',
} as const

export interface LogsAlertFiltersApi {
    filterGroup?: PropertyGroupFilterApi | null
    serviceNames?: string[] | null
    severityLevels?: LogSeverityLevelApi[] | null
}

/**
 * * `above` - Above
 * * `below` - Below
 */
export type LogsAlertConfigurationThresholdOperatorEnumApi =
    (typeof LogsAlertConfigurationThresholdOperatorEnumApi)[keyof typeof LogsAlertConfigurationThresholdOperatorEnumApi]

export const LogsAlertConfigurationThresholdOperatorEnumApi = {
    Above: 'above',
    Below: 'below',
} as const

/**
 * * `not_firing` - Not firing
 * * `firing` - Firing
 * * `pending_resolve` - Pending resolve
 * * `errored` - Errored
 * * `snoozed` - Snoozed
 * * `broken` - Broken
 */
export type LogsAlertConfigurationStateEnumApi =
    (typeof LogsAlertConfigurationStateEnumApi)[keyof typeof LogsAlertConfigurationStateEnumApi]

export const LogsAlertConfigurationStateEnumApi = {
    NotFiring: 'not_firing',
    Firing: 'firing',
    PendingResolve: 'pending_resolve',
    Errored: 'errored',
    Snoozed: 'snoozed',
    Broken: 'broken',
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

export interface LogsAlertStateIntervalApi {
    /** Interval start (UTC, inclusive). */
    start: string
    /** Interval end (UTC, exclusive). */
    end: string
    /** Alert state during this interval.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `pending_resolve` - Pending resolve
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    state: LogsAlertConfigurationStateEnumApi
    /** Whether the alert was enabled during this interval. Disabled alerts keep their state but are inactive. */
    enabled: boolean
}

/**
 * * `slack` - slack
 * * `webhook` - webhook
 * * `teams` - teams
 * * `pagerduty` - pagerduty
 */
export type LogsAlertDestinationTypeEnumApi =
    (typeof LogsAlertDestinationTypeEnumApi)[keyof typeof LogsAlertDestinationTypeEnumApi]

export const LogsAlertDestinationTypeEnumApi = {
    Slack: 'slack',
    Webhook: 'webhook',
    Teams: 'teams',
    Pagerduty: 'pagerduty',
} as const

/**
 * * `single` - Single
 * * `by_result_labels` - By result labels
 */
export type GroupingModeEnumApi = (typeof GroupingModeEnumApi)[keyof typeof GroupingModeEnumApi]

export const GroupingModeEnumApi = {
    Single: 'single',
    ByResultLabels: 'by_result_labels',
} as const

/**
 * * `degrade_visible` - Degrade visible
 */
export type OnOverflowEnumApi = (typeof OnOverflowEnumApi)[keyof typeof OnOverflowEnumApi]

export const OnOverflowEnumApi = {
    DegradeVisible: 'degrade_visible',
} as const

/**
 * How a logs alert splits its results into instances.
 */
export interface LogsAlertGroupingApi {
    /** single keeps one instance for the whole alert. by_result_labels keeps one instance per distinct value of the labels in keys, so each group fires and resolves on its own.
     *
     * * `single` - Single
     * * `by_result_labels` - By result labels */
    mode: GroupingModeEnumApi
    /** Result labels whose values make a group, such as service_name. Empty for mode single, required for by_result_labels. Changing them deletes the existing instances and closes their notification threads without a message. */
    keys?: string[]
    /**
     * Most instances the alert keeps at once. Groups past it are not tracked, and the last message says how many were left out.
     * @minimum 1
     * @maximum 100
     */
    max_instances?: number
    /** What happens to groups past max_instances. degrade_visible names how many were left out.
     *
     * * `degrade_visible` - Degrade visible */
    on_overflow?: OnOverflowEnumApi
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
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them.
 */
export type LogsAlertConfigurationApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them.
 */
export type LogsAlertConfigurationApiAnnotations = { [key: string]: string }

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it.
 */
export type LogsAlertConfigurationApiManagedVia = { [key: string]: string }

export interface LogsAlertConfigurationApi {
    /** Unique identifier for this alert. */
    readonly id: string
    /**
     * Human-readable name for this alert. Defaults to 'Untitled alert' on create when omitted.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is actively being evaluated. Disabling resets the state to not_firing. */
    enabled?: boolean
    /** Filter criteria — subset of LogsViewerFilters. Must contain at least one of: severityLevels (list of severity strings), serviceNames (list of service name strings), or filterGroup (property filter group object). May be empty on draft alerts (enabled=false). */
    filters?: LogsAlertFiltersApi
    /**
     * Number of matching log entries that constitutes a threshold breach within the evaluation window. Defaults to 100. Use 0 with the 'above' operator to fire on any matching log.
     * @minimum 0
     */
    threshold_count?: number
    /** Whether the alert fires when the count is above or below the threshold.
     *
     * * `above` - Above
     * * `below` - Below */
    threshold_operator?: LogsAlertConfigurationThresholdOperatorEnumApi
    /** Time window in minutes over which log entries are counted. Allowed values: 5, 10, 15, 30, 60. */
    window_minutes?: number
    /** How often the alert is evaluated, in minutes. Server-managed. */
    readonly check_interval_minutes: number
    /** Current alert state: not_firing, firing, pending_resolve, errored, or snoozed. Server-managed.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `pending_resolve` - Pending resolve
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state: LogsAlertConfigurationStateEnumApi
    /**
     * Total number of check periods in the sliding evaluation window for firing (M in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    evaluation_periods?: number
    /**
     * How many periods within the evaluation window must breach the threshold to fire (N in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications. The alert notifies once when it starts firing and once when it resolves. It does not notify again on each check while it stays firing. A fire or resolve notification inside the cooldown is skipped. Cooldown does not apply to PagerDuty incidents. 0 means no minimum.
     * @minimum 0
     */
    cooldown_minutes?: number
    /** Blocked local time windows when the alert must not run. Times use the project timezone. Null disables quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * ISO 8601 timestamp until which the alert is snoozed. Set to null to unsnooze.
     * @nullable
     */
    snooze_until?: string | null
    /**
     * When the next evaluation is scheduled. Server-managed.
     * @nullable
     */
    readonly next_check_at: string | null
    /**
     * When the last notification was sent. Server-managed.
     * @nullable
     */
    readonly last_notified_at: string | null
    /**
     * When the alert was last evaluated. Server-managed.
     * @nullable
     */
    readonly last_checked_at: string | null
    /** Number of consecutive evaluation failures. Resets on success. Server-managed. */
    readonly consecutive_failures: number
    /**
     * Error message from the most recent errored check, or null if the alert's most recent check was successful. Sourced from LogsAlertEvent without denormalization so retention-aware cleanup rules stay the only source of truth. For an alert the alerts platform evaluates, sourced from the platform's check history.
     * @nullable
     */
    readonly last_error_message: string | null
    /** Continuous state intervals over the last 24h, ordered oldest-first. Each interval covers a span during which (state, enabled) was constant. Derived from LogsAlertEvent rows walked in chronological order; consecutive identical intervals are collapsed. For an alert the alerts platform evaluates, state changes come from the platform's check history instead. Drives the 'Last 24h' status bar on the alert list. */
    readonly state_timeline: readonly LogsAlertStateIntervalApi[]
    /** Notification destination types configured for this alert — e.g. 'slack', 'webhook'. Empty list means no notifications will fire. One or more destinations should be added after creating an alert. */
    readonly destination_types: readonly LogsAlertDestinationTypeEnumApi[]
    /** How the alert splits its results into instances. Mode single keeps one instance for the whole alert. Mode by_result_labels with keys service_name and/or severity_text keeps one instance per service or severity, each firing and resolving on its own, and needs threshold_operator above. Only an alert the alerts platform evaluates can group. Any other alert reads as single and rejects a different value. Omit it on update to keep the current grouping. Changing the keys deletes the existing instances and closes their notification threads without a message. */
    grouping?: LogsAlertGroupingApi
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them. */
    labels?: LogsAlertConfigurationApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them. */
    annotations?: LogsAlertConfigurationApiAnnotations
    /** Whether the alert's destinations get a message when the alert resolves. Incident destinations such as PagerDuty always get the resolve, so their incidents close. Only an alert the alerts platform evaluates can turn it off. Any other alert reads as true and rejects false. Omit it on update to keep the current value. */
    send_resolved?: boolean
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. */
    readonly managed_via: LogsAlertConfigurationApiManagedVia
    /** Whether the alerts platform evaluates this alert and sends its notifications. Only such an alert can set labels, annotations, or a grouping other than single. */
    readonly platform_owned: boolean
    /**
     * When the alert was first enabled. Null means the alert is still in draft state.
     * @nullable
     */
    readonly first_enabled_at: string | null
    /** When the alert was created. */
    readonly created_at: string
    readonly created_by: UserBasicApi
    /**
     * When the alert was last modified.
     * @nullable
     */
    readonly updated_at: string | null
}

export interface PaginatedLogsAlertConfigurationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsAlertConfigurationApi[]
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them.
 */
export type LogsAlertConfigurationDetailApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them.
 */
export type LogsAlertConfigurationDetailApiAnnotations = { [key: string]: string }

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it.
 */
export type LogsAlertConfigurationDetailApiManagedVia = { [key: string]: string }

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

export interface LogsAlertDestinationConfigApi {
    /** The HogFunction IDs that delete this destination as a group. A destination moved off HogFunctions keeps the IDs it had, though those HogFunctions are deleted. */
    hog_function_ids: string[]
    /**
     * The destination's ID on the alerts platform. Null for a destination added before the platform kept one, which `hog_function_ids` identifies instead. A destination added with no HogFunctions has an empty `hog_function_ids`, and is deleted by this ID.
     * @nullable
     */
    id: string | null
    /** Notification destination type.
     *
     * * `slack` - slack
     * * `webhook` - webhook
     * * `teams` - teams
     * * `pagerduty` - pagerduty */
    type: LogsAlertDestinationTypeEnumApi
    /** Whether every HogFunction in the group is enabled, so the destination notifies for all alert event kinds. This is the stored setting: a destination PostHog stopped delivering to after repeated failures still reads as true. */
    enabled: boolean
    /** Whether any HogFunction in the group sends something other than the stock message, such as an edited body, headers, method or code. A customized destination sends exactly what its HogFunctions build. */
    message_customized: boolean
    slack_workspace_id?: number
    slack_channel_id?: string
    /** The Slack channel's name when the destination was added. Absent for older destinations. */
    slack_channel_name?: string
    /** Webhook endpoint reduced to scheme and host. The path, query and userinfo carry the secret. */
    webhook_url?: string
    /** PagerDuty integration key reduced to its last four characters. */
    pagerduty_routing_key?: string
    /** Severity of the PagerDuty incident.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region the events go to.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
}

/**
 * One alert, with the destinations attached to it. The list endpoint leaves them out:
 * reading a destination pulls its stored inputs, which run to several KB per row.
 */
export interface LogsAlertConfigurationDetailApi {
    /** Unique identifier for this alert. */
    readonly id: string
    /**
     * Human-readable name for this alert. Defaults to 'Untitled alert' on create when omitted.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is actively being evaluated. Disabling resets the state to not_firing. */
    enabled?: boolean
    /** Filter criteria — subset of LogsViewerFilters. Must contain at least one of: severityLevels (list of severity strings), serviceNames (list of service name strings), or filterGroup (property filter group object). May be empty on draft alerts (enabled=false). */
    filters?: LogsAlertFiltersApi
    /**
     * Number of matching log entries that constitutes a threshold breach within the evaluation window. Defaults to 100. Use 0 with the 'above' operator to fire on any matching log.
     * @minimum 0
     */
    threshold_count?: number
    /** Whether the alert fires when the count is above or below the threshold.
     *
     * * `above` - Above
     * * `below` - Below */
    threshold_operator?: LogsAlertConfigurationThresholdOperatorEnumApi
    /** Time window in minutes over which log entries are counted. Allowed values: 5, 10, 15, 30, 60. */
    window_minutes?: number
    /** How often the alert is evaluated, in minutes. Server-managed. */
    readonly check_interval_minutes: number
    /** Current alert state: not_firing, firing, pending_resolve, errored, or snoozed. Server-managed.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `pending_resolve` - Pending resolve
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state: LogsAlertConfigurationStateEnumApi
    /**
     * Total number of check periods in the sliding evaluation window for firing (M in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    evaluation_periods?: number
    /**
     * How many periods within the evaluation window must breach the threshold to fire (N in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications. The alert notifies once when it starts firing and once when it resolves. It does not notify again on each check while it stays firing. A fire or resolve notification inside the cooldown is skipped. Cooldown does not apply to PagerDuty incidents. 0 means no minimum.
     * @minimum 0
     */
    cooldown_minutes?: number
    /** Blocked local time windows when the alert must not run. Times use the project timezone. Null disables quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * ISO 8601 timestamp until which the alert is snoozed. Set to null to unsnooze.
     * @nullable
     */
    snooze_until?: string | null
    /**
     * When the next evaluation is scheduled. Server-managed.
     * @nullable
     */
    readonly next_check_at: string | null
    /**
     * When the last notification was sent. Server-managed.
     * @nullable
     */
    readonly last_notified_at: string | null
    /**
     * When the alert was last evaluated. Server-managed.
     * @nullable
     */
    readonly last_checked_at: string | null
    /** Number of consecutive evaluation failures. Resets on success. Server-managed. */
    readonly consecutive_failures: number
    /**
     * Error message from the most recent errored check, or null if the alert's most recent check was successful. Sourced from LogsAlertEvent without denormalization so retention-aware cleanup rules stay the only source of truth. For an alert the alerts platform evaluates, sourced from the platform's check history.
     * @nullable
     */
    readonly last_error_message: string | null
    /** Continuous state intervals over the last 24h, ordered oldest-first. Each interval covers a span during which (state, enabled) was constant. Derived from LogsAlertEvent rows walked in chronological order; consecutive identical intervals are collapsed. For an alert the alerts platform evaluates, state changes come from the platform's check history instead. Drives the 'Last 24h' status bar on the alert list. */
    readonly state_timeline: readonly LogsAlertStateIntervalApi[]
    /** Notification destination types configured for this alert — e.g. 'slack', 'webhook'. Empty list means no notifications will fire. One or more destinations should be added after creating an alert. */
    readonly destination_types: readonly LogsAlertDestinationTypeEnumApi[]
    /** How the alert splits its results into instances. Mode single keeps one instance for the whole alert. Mode by_result_labels with keys service_name and/or severity_text keeps one instance per service or severity, each firing and resolving on its own, and needs threshold_operator above. Only an alert the alerts platform evaluates can group. Any other alert reads as single and rejects a different value. Omit it on update to keep the current grouping. Changing the keys deletes the existing instances and closes their notification threads without a message. */
    grouping?: LogsAlertGroupingApi
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them. */
    labels?: LogsAlertConfigurationDetailApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them. */
    annotations?: LogsAlertConfigurationDetailApiAnnotations
    /** Whether the alert's destinations get a message when the alert resolves. Incident destinations such as PagerDuty always get the resolve, so their incidents close. Only an alert the alerts platform evaluates can turn it off. Any other alert reads as true and rejects false. Omit it on update to keep the current value. */
    send_resolved?: boolean
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. */
    readonly managed_via: LogsAlertConfigurationDetailApiManagedVia
    /** Whether the alerts platform evaluates this alert and sends its notifications. Only such an alert can set labels, annotations, or a grouping other than single. */
    readonly platform_owned: boolean
    /**
     * When the alert was first enabled. Null means the alert is still in draft state.
     * @nullable
     */
    readonly first_enabled_at: string | null
    /** When the alert was created. */
    readonly created_at: string
    readonly created_by: UserBasicApi
    /**
     * When the alert was last modified.
     * @nullable
     */
    readonly updated_at: string | null
    /** This alert's notification destinations, one entry per destination. Each carries the HogFunction IDs that delete it as a group, and its configuration with credential-bearing URL components removed. */
    readonly destinations: readonly LogsAlertDestinationConfigApi[]
}

/**
 * Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them.
 */
export type PatchedLogsAlertConfigurationApiLabels = { [key: string]: string }

/**
 * Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them.
 */
export type PatchedLogsAlertConfigurationApiAnnotations = { [key: string]: string }

/**
 * When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it.
 */
export type PatchedLogsAlertConfigurationApiManagedVia = { [key: string]: string }

export interface PatchedLogsAlertConfigurationApi {
    /** Unique identifier for this alert. */
    readonly id?: string
    /**
     * Human-readable name for this alert. Defaults to 'Untitled alert' on create when omitted.
     * @maxLength 255
     */
    name?: string
    /** Whether the alert is actively being evaluated. Disabling resets the state to not_firing. */
    enabled?: boolean
    /** Filter criteria — subset of LogsViewerFilters. Must contain at least one of: severityLevels (list of severity strings), serviceNames (list of service name strings), or filterGroup (property filter group object). May be empty on draft alerts (enabled=false). */
    filters?: LogsAlertFiltersApi
    /**
     * Number of matching log entries that constitutes a threshold breach within the evaluation window. Defaults to 100. Use 0 with the 'above' operator to fire on any matching log.
     * @minimum 0
     */
    threshold_count?: number
    /** Whether the alert fires when the count is above or below the threshold.
     *
     * * `above` - Above
     * * `below` - Below */
    threshold_operator?: LogsAlertConfigurationThresholdOperatorEnumApi
    /** Time window in minutes over which log entries are counted. Allowed values: 5, 10, 15, 30, 60. */
    window_minutes?: number
    /** How often the alert is evaluated, in minutes. Server-managed. */
    readonly check_interval_minutes?: number
    /** Current alert state: not_firing, firing, pending_resolve, errored, or snoozed. Server-managed.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `pending_resolve` - Pending resolve
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state?: LogsAlertConfigurationStateEnumApi
    /**
     * Total number of check periods in the sliding evaluation window for firing (M in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    evaluation_periods?: number
    /**
     * How many periods within the evaluation window must breach the threshold to fire (N in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications. The alert notifies once when it starts firing and once when it resolves. It does not notify again on each check while it stays firing. A fire or resolve notification inside the cooldown is skipped. Cooldown does not apply to PagerDuty incidents. 0 means no minimum.
     * @minimum 0
     */
    cooldown_minutes?: number
    /** Blocked local time windows when the alert must not run. Times use the project timezone. Null disables quiet hours. */
    schedule_restriction?: AlertScheduleRestrictionApi | null
    /**
     * ISO 8601 timestamp until which the alert is snoozed. Set to null to unsnooze.
     * @nullable
     */
    snooze_until?: string | null
    /**
     * When the next evaluation is scheduled. Server-managed.
     * @nullable
     */
    readonly next_check_at?: string | null
    /**
     * When the last notification was sent. Server-managed.
     * @nullable
     */
    readonly last_notified_at?: string | null
    /**
     * When the alert was last evaluated. Server-managed.
     * @nullable
     */
    readonly last_checked_at?: string | null
    /** Number of consecutive evaluation failures. Resets on success. Server-managed. */
    readonly consecutive_failures?: number
    /**
     * Error message from the most recent errored check, or null if the alert's most recent check was successful. Sourced from LogsAlertEvent without denormalization so retention-aware cleanup rules stay the only source of truth. For an alert the alerts platform evaluates, sourced from the platform's check history.
     * @nullable
     */
    readonly last_error_message?: string | null
    /** Continuous state intervals over the last 24h, ordered oldest-first. Each interval covers a span during which (state, enabled) was constant. Derived from LogsAlertEvent rows walked in chronological order; consecutive identical intervals are collapsed. For an alert the alerts platform evaluates, state changes come from the platform's check history instead. Drives the 'Last 24h' status bar on the alert list. */
    readonly state_timeline?: readonly LogsAlertStateIntervalApi[]
    /** Notification destination types configured for this alert — e.g. 'slack', 'webhook'. Empty list means no notifications will fire. One or more destinations should be added after creating an alert. */
    readonly destination_types?: readonly LogsAlertDestinationTypeEnumApi[]
    /** How the alert splits its results into instances. Mode single keeps one instance for the whole alert. Mode by_result_labels with keys service_name and/or severity_text keeps one instance per service or severity, each firing and resolving on its own, and needs threshold_operator above. Only an alert the alerts platform evaluates can group. Any other alert reads as single and rejects a different value. Omit it on update to keep the current grouping. Changing the keys deletes the existing instances and closes their notification threads without a message. */
    grouping?: LogsAlertGroupingApi
    /** Labels that say who owns the alert and how urgent it is, such as {"team": "checkout", "severity": "critical"}. Names use letters, digits and underscores. alertname and names that start with posthog_ are reserved. Values cannot use templates. Alert routes match on labels to send the alert to shared receivers. Only an alert the alerts platform evaluates can have labels. Any other alert reads as empty and rejects a value. Omit it on update to keep the current labels. A value replaces all of them. */
    labels?: PatchedLogsAlertConfigurationApiLabels
    /** Context for whoever responds, such as {"runbook_url": "https://..."}. Values can use {{ $labels.<name> }} for a grouping key or label of the alert, and {{ $value }}. An annotation whose name ends in _url must start with https://. Notifications show annotations. Only an alert the alerts platform evaluates can have annotations. Any other alert reads as empty and rejects a value. Omit it on update to keep the current annotations. A value replaces all of them. */
    annotations?: PatchedLogsAlertConfigurationApiAnnotations
    /** Whether the alert's destinations get a message when the alert resolves. Incident destinations such as PagerDuty always get the resolve, so their incidents close. Only an alert the alerts platform evaluates can turn it off. Any other alert reads as true and rejects false. Omit it on update to keep the current value. */
    send_resolved?: boolean
    /** When each infrastructure-as-code client last read or changed this alert, keyed by client name, such as `terraform`. A Terraform run reads every alert it manages, so a recent time means Terraform still manages the alert. Empty when no such client has read or changed it. */
    readonly managed_via?: PatchedLogsAlertConfigurationApiManagedVia
    /** Whether the alerts platform evaluates this alert and sends its notifications. Only such an alert can set labels, annotations, or a grouping other than single. */
    readonly platform_owned?: boolean
    /**
     * When the alert was first enabled. Null means the alert is still in draft state.
     * @nullable
     */
    readonly first_enabled_at?: string | null
    /** When the alert was created. */
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    /**
     * When the alert was last modified.
     * @nullable
     */
    readonly updated_at?: string | null
}

export interface LogsAlertCreateDestinationApi {
    /** Notification destination type.
     *
     * * `slack` - slack
     * * `webhook` - webhook
     * * `teams` - teams
     * * `pagerduty` - pagerduty */
    type: LogsAlertDestinationTypeEnumApi
    /** Integration ID for the Slack workspace. Required when type=slack. */
    slack_workspace_id?: number
    /** Slack channel ID. Required when type=slack. */
    slack_channel_id?: string
    /** Human-readable channel name for display. */
    slack_channel_name?: string
    /** HTTPS endpoint to post to. Required for webhook and teams. */
    webhook_url?: string
    /** Integration key of a PagerDuty Events API v2 integration. Required when type=pagerduty. */
    pagerduty_routing_key?: string
    /** Severity PagerDuty records on the incident. Used when type=pagerduty.
     *
     * * `critical` - critical
     * * `error` - error
     * * `warning` - warning
     * * `info` - info */
    pagerduty_severity?: PagerDutySeverityEnumApi
    /** PagerDuty service region of the account. Used when type=pagerduty.
     *
     * * `us` - us
     * * `eu` - eu */
    pagerduty_region?: PagerDutyRegionEnumApi
}

export interface LogsAlertCreatedDestinationResponseApi {
    hog_function_ids: string[]
    /**
     * The new destination's ID on the alerts platform, the `id` that listing the alert's destinations shows. Delete the destination by passing it in `destination_ids`. Null when the alert is not on the alerts platform, in which case `hog_function_ids` identifies the destination.
     * @nullable
     */
    id: string | null
}

export interface LogsAlertCustomizeDestinationApi {
    /**
     * The destination's `destinations[].id`. Use it for a destination with no HogFunctions.
     * @nullable
     */
    destination_id?: string | null
    /**
     * The destination's `destinations[].hog_function_ids`, for a destination that has HogFunctions.
     * @maxItems 100
     */
    hog_function_ids?: string[]
}

export interface LogsAlertDestinationResponseApi {
    hog_function_ids: string[]
}

export interface LogsAlertDeleteDestinationApi {
    /** HogFunction IDs to delete as one atomic destination group. */
    hog_function_ids?: string[]
    /**
     * Destination IDs, from `destinations[].id`, to delete with their HogFunctions.
     * @maxItems 100
     */
    destination_ids?: string[]
}

export interface LogsAlertResetDestinationApi {
    /**
     * Every HogFunction of the customized destination, from `destinations[].hog_function_ids`.
     * @minItems 1
     * @maxItems 100
     */
    hog_function_ids: string[]
}

export interface LogsAlertResetDestinationResponseApi {
    /** The destination's new ID on the alerts platform, which now sends it. */
    id: string
}

/**
 * * `native` - Native
 * * `hog_function` - HogFunction
 */
export type DeliveryPathEnumApi = (typeof DeliveryPathEnumApi)[keyof typeof DeliveryPathEnumApi]

export const DeliveryPathEnumApi = {
    Native: 'native',
    HogFunction: 'hog_function',
} as const

export interface LogsAlertDestinationSendApi {
    /** The HogFunction the message was sent for. It names the lifecycle event that was sent. */
    hog_function_id: string
    /** When the send started. */
    sent_at: string
    /** Which delivery path sent it. `native` is the stock message sent by the alerts platform. `hog_function` is the destination's HogFunction.
     *
     * * `native` - Native
     * * `hog_function` - HogFunction */
    path: DeliveryPathEnumApi
    /** Whether the destination accepted the message. */
    succeeded: boolean
    /**
     * Why a `native` send failed. Null when it succeeded, and for a `hog_function` send, whose reason is in the HogFunction's own logs.
     * @nullable
     */
    error: string | null
}

/**
 * * `check` - Check
 * * `reset` - Reset
 * * `enable` - Enable
 * * `disable` - Disable
 * * `snooze` - Snooze
 * * `unsnooze` - Unsnooze
 * * `threshold_change` - Threshold change
 * * `broken_config` - Broken config
 * * `handback` - Handback
 */
export type LogsAlertEventKindEnumApi = (typeof LogsAlertEventKindEnumApi)[keyof typeof LogsAlertEventKindEnumApi]

export const LogsAlertEventKindEnumApi = {
    Check: 'check',
    Reset: 'reset',
    Enable: 'enable',
    Disable: 'disable',
    Snooze: 'snooze',
    Unsnooze: 'unsnooze',
    ThresholdChange: 'threshold_change',
    BrokenConfig: 'broken_config',
    Handback: 'handback',
} as const

export interface LogsAlertEventApi {
    readonly id: string
    readonly created_at: string
    readonly kind: LogsAlertEventKindEnumApi
    readonly state_before: string
    readonly state_after: string
    /**
     * Whether the check crossed the threshold. Null when the check's count is hidden from you.
     * @nullable
     */
    readonly threshold_breached: boolean | null
    /** @nullable */
    readonly result_count: number | null
    /** @nullable */
    readonly error_message: string | null
    /** @nullable */
    readonly query_duration_ms: number | null
}

export interface PaginatedLogsAlertEventListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsAlertEventApi[]
}

export interface LogsAlertSimulateRequestApi {
    /** Filter criteria — same format as LogsAlertConfiguration.filters. */
    filters: LogsAlertFiltersApi
    /**
     * Threshold count to evaluate against.
     * @minimum 0
     */
    threshold_count: number
    /** Whether the alert fires when the count is above or below the threshold.
     *
     * * `above` - Above
     * * `below` - Below */
    threshold_operator: LogsAlertConfigurationThresholdOperatorEnumApi
    /** Window size in minutes — determines bucket interval. */
    window_minutes: number
    /**
     * How often the alert is evaluated, in minutes.
     * @minimum 1
     * @maximum 60
     */
    check_interval_minutes?: number
    /**
     * Total check periods in the N-of-M evaluation window (M).
     * @minimum 1
     * @maximum 10
     */
    evaluation_periods?: number
    /**
     * How many periods must breach to fire (N in N-of-M).
     * @minimum 1
     * @maximum 10
     */
    datapoints_to_alarm?: number
    /**
     * Minimum minutes between notifications. A fire or resolve notification inside the cooldown is skipped. 0 means no minimum.
     * @minimum 0
     */
    cooldown_minutes?: number
    /** Relative date string for how far back to simulate (e.g. '-24h', '-7d', '-30d'). */
    date_from: string
}

export interface LogsAlertSimulateBucketApi {
    /** Bucket start timestamp. */
    timestamp: string
    /** Number of matching logs in this bucket. */
    count: number
    /** Whether the count crossed the threshold in this bucket. */
    threshold_breached: boolean
    /** Alert state after evaluating this bucket. */
    state: string
    /** Notification action: none, fire, or resolve. */
    notification: string
    /** Human-readable explanation of the state transition. */
    reason: string
}

export interface LogsAlertSimulateResponseApi {
    /** Time-bucketed counts with full state machine evaluation. */
    buckets: LogsAlertSimulateBucketApi[]
    /** Number of times the alert would have sent a fire notification. */
    fire_count: number
    /** Number of times the alert would have sent a resolve notification. */
    resolve_count: number
    /** Total number of buckets in the simulation window. */
    total_buckets: number
    /** Threshold count used for evaluation. */
    threshold_count: number
    /** Threshold operator used for evaluation. */
    threshold_operator: string
}

export interface _ScanDateRangeApi {
    /** Start of the evaluation window (ISO 8601). Buckets before this are only used as baseline history. */
    date_from: string
    /** End of the evaluation window (ISO 8601), clamped to now. */
    date_to: string
}

export interface LogsAnomalyScanRequestApi {
    /** Service to scan (the log record's service_name). Required: the scan aggregates weeks of baseline history from raw logs, so it is scoped to one service per call. */
    serviceName: string
    /** Evaluation window to scan for anomalies. May span at most 7 days. */
    dateRange: _ScanDateRangeApi
}

/**
 * * `team_retention` - team_retention
 * * `byte_budget` - byte_budget
 */
export type BindingConstraintsEnumApi = (typeof BindingConstraintsEnumApi)[keyof typeof BindingConstraintsEnumApi]

export const BindingConstraintsEnumApi = {
    TeamRetention: 'team_retention',
    ByteBudget: 'byte_budget',
} as const

/**
 * * `insufficient` - insufficient
 * * `cold_start` - cold_start
 * * `developing` - developing
 * * `mature` - mature
 */
export type LogsAnomalyBaselineStageEnumApi =
    (typeof LogsAnomalyBaselineStageEnumApi)[keyof typeof LogsAnomalyBaselineStageEnumApi]

export const LogsAnomalyBaselineStageEnumApi = {
    Insufficient: 'insufficient',
    ColdStart: 'cold_start',
    Developing: 'developing',
    Mature: 'mature',
} as const

/**
 * * `a` - a
 * * `b` - b
 * * `c` - c
 * * `d` - d
 */
export type LogsAnomalyScanSeriesTierEnumApi =
    (typeof LogsAnomalyScanSeriesTierEnumApi)[keyof typeof LogsAnomalyScanSeriesTierEnumApi]

export const LogsAnomalyScanSeriesTierEnumApi = {
    A: 'a',
    B: 'b',
    C: 'c',
    D: 'd',
} as const

/**
 * * `series_history` - series_history
 * * `team_retention` - team_retention
 * * `byte_budget` - byte_budget
 */
export type LimitedByEnumApi = (typeof LimitedByEnumApi)[keyof typeof LimitedByEnumApi]

export const LimitedByEnumApi = {
    SeriesHistory: 'series_history',
    TeamRetention: 'team_retention',
    ByteBudget: 'byte_budget',
} as const

/**
 * * `spike` - spike
 * * `drop` - drop
 * * `silence` - silence
 */
export type LogsAnomalyVerdictEnumApi = (typeof LogsAnomalyVerdictEnumApi)[keyof typeof LogsAnomalyVerdictEnumApi]

export const LogsAnomalyVerdictEnumApi = {
    Spike: 'spike',
    Drop: 'drop',
    Silence: 'silence',
} as const

export interface LogsAnomalyScanBucketApi {
    /** Start of the 5 minute bucket (UTC). */
    time: string
    /** Log records observed in this bucket. */
    observed: number
    /**
     * Expected count from the learned baseline. Null when the bucket was not scored.
     * @nullable
     */
    expected: number | null
    /**
     * Lower edge of the expected band. Observed below this is a drop or silence candidate.
     * @nullable
     */
    lower: number | null
    /**
     * Upper edge of the expected band. Observed above this is a spike candidate.
     * @nullable
     */
    upper: number | null
    /** How much history backed the baseline for this bucket. Wider bands and lower confidence in cold_start; mature means a full seasonal baseline. Null when the bucket was gated out (for example, traffic below the detection floor).
     *
     * * `insufficient` - insufficient
     * * `cold_start` - cold_start
     * * `developing` - developing
     * * `mature` - mature */
    stage: LogsAnomalyBaselineStageEnumApi | null
    /** Anomaly verdict for this bucket, or null when the observed count sat inside the band.
     *
     * * `spike` - spike
     * * `drop` - drop
     * * `silence` - silence */
    verdict: LogsAnomalyVerdictEnumApi | null
}

export interface LogsAnomalyScanSeriesApi {
    /** Severity level of this log series (for example info, warn, error). */
    severity: string
    /** Baseline stage reached by the end of the evaluation window. Null if no bucket was scored.
     *
     * * `insufficient` - insufficient
     * * `cold_start` - cold_start
     * * `developing` - developing
     * * `mature` - mature */
    stage: LogsAnomalyBaselineStageEnumApi | null
    /** Traffic tier at the end of the window, from a (0.5 or more records per second) down to d (below the detection floor of roughly 1 record per minute).
     *
     * * `a` - a
     * * `b` - b
     * * `c` - c
     * * `d` - d */
    tier: LogsAnomalyScanSeriesTierEnumApi | null
    /**
     * Earliest bucket with data inside the fetched lookback.
     * @nullable
     */
    history_start: string | null
    /** What limited this series' baseline maturity, or null for a full baseline. series_history: data starts inside the lookback, because the series is young or a per-stream retention rule trimmed it (indistinguishable from the data). byte_budget and team_retention mirror the scan level constraints.
     *
     * * `series_history` - series_history
     * * `team_retention` - team_retention
     * * `byte_budget` - byte_budget */
    limited_by: LimitedByEnumApi | null
    /** Per bucket observed counts and expected bands across the evaluation window, for evidence charts. */
    buckets: LogsAnomalyScanBucketApi[]
}

/**
 * * `up` - up
 * * `down` - down
 */
export type LogsAnomalyScanIssueDirectionEnumApi =
    (typeof LogsAnomalyScanIssueDirectionEnumApi)[keyof typeof LogsAnomalyScanIssueDirectionEnumApi]

export const LogsAnomalyScanIssueDirectionEnumApi = {
    Up: 'up',
    Down: 'down',
} as const

/**
 * * `pending` - pending
 * * `active` - active
 * * `resolved` - resolved
 */
export type LogsAnomalyScanIssueStateEnumApi =
    (typeof LogsAnomalyScanIssueStateEnumApi)[keyof typeof LogsAnomalyScanIssueStateEnumApi]

export const LogsAnomalyScanIssueStateEnumApi = {
    Pending: 'pending',
    Active: 'active',
    Resolved: 'resolved',
} as const

export interface LogsAnomalyScanIssueApi {
    /** up covers spikes; down covers drops and silences (which share one issue per service).
     *
     * * `up` - up
     * * `down` - down */
    direction: LogsAnomalyScanIssueDirectionEnumApi
    /**
     * Severity of the spiking series. Null for down issues, which are tracked per service.
     * @nullable
     */
    severity: string | null
    /** Most severe verdict the issue reached. A drop that deepens into silence escalates in place.
     *
     * * `spike` - spike
     * * `drop` - drop
     * * `silence` - silence */
    kind: LogsAnomalyVerdictEnumApi
    /** Lifecycle state at the end of the evaluation window.
     *
     * * `pending` - pending
     * * `active` - active
     * * `resolved` - resolved */
    state: LogsAnomalyScanIssueStateEnumApi
    /** Bucket where the issue first opened. */
    opened_at: string
    /** Most recent anomalous bucket attributed to this issue. */
    last_anomalous_at: string
    /**
     * Bucket where the issue resolved, or null if it was still open at the end of the window.
     * @nullable
     */
    resolved_at: string | null
    /** Every anomalous bucket attributed to this issue, oldest first. */
    anomalous_bucket_times: string[]
}

export interface LogsAnomalyScanResponseApi {
    /** Service that was scanned. */
    service_name: string
    /** Actual start of the evaluated window after any clipping. */
    eval_start: string
    /** Actual end of the evaluated window after clamping to now. */
    eval_end: string
    /** Days of baseline history the scan used. */
    lookback_days: number
    /** True when the evaluation window was clipped to fit the read budget. The response covers only the clipped window. */
    eval_clipped: boolean
    /** True when the scan could not afford the full lookback and fell back to a cheaper configuration. */
    degraded: boolean
    /** Everything that limited the baseline, empty for an unconstrained scan. team_retention: the project's log retention is shorter than the full lookback. byte_budget: the scan degraded to stay inside its ClickHouse read budget. */
    binding_constraints: BindingConstraintsEnumApi[]
    /** One entry per severity level observed for the service, with per bucket evidence. */
    series: LogsAnomalyScanSeriesApi[]
    /** Anomaly issues that opened during the evaluation window, oldest first. */
    issues: LogsAnomalyScanIssueApi[]
}

export interface LogsAnomalyScanErrorApi {
    /** Human readable description of why the scan could not run. */
    error: string
}

export interface _SeriesBandsDateRangeApi {
    /**
     * Start of the window. Accepts ISO 8601 timestamps or relative formats: -7d, -1h, -1wStart, etc.
     * @nullable
     */
    date_from?: string | null
    /**
     * End of the window. Same format as date_from. Omit or null for "now".
     * @nullable
     */
    date_to?: string | null
}

/**
 * * `5` - 5
 * * `15` - 15
 * * `30` - 30
 * * `60` - 60
 */
export type IntervalMinutesEnumApi = (typeof IntervalMinutesEnumApi)[keyof typeof IntervalMinutesEnumApi]

export const IntervalMinutesEnumApi = {
    Number5: 5,
    Number15: 15,
    Number30: 30,
    Number60: 60,
} as const

export interface LogsSeriesBandsRequestApi {
    /** Service whose per-series volume to chart (the log record's service_name). */
    serviceName: string
    /** Window to chart. Defaults to the last 7 days. It may span at most 7 days and start at most 35 days ago, past which the volume rollup no longer reaches. */
    dateRange?: _SeriesBandsDateRangeApi
    /** Display grain in minutes for buckets and bands. One of 5, 15, 30, 60. The window may hold at most 500 buckets per series at the chosen grain, so a finer grain needs a shorter window. Omit it to let the window pick its grain, the coarsest that still cuts it into about 168 buckets. A series too sparse to read at this grain is returned at a coarser one; see each series' interval_minutes.
     *
     * * `5` - 5
     * * `15` - 15
     * * `30` - 30
     * * `60` - 60 */
    intervalMinutes?: IntervalMinutesEnumApi | null
}

/**
 * * `sparse` - sparse
 * * `quiet` - quiet
 */
export type CoarsenedReasonEnumApi = (typeof CoarsenedReasonEnumApi)[keyof typeof CoarsenedReasonEnumApi]

export const CoarsenedReasonEnumApi = {
    Sparse: 'sparse',
    Quiet: 'quiet',
} as const

/**
 * * `above` - Above the band
 * * `below` - Below the band
 */
export type LogsSeriesBandVerdictEnumApi =
    (typeof LogsSeriesBandVerdictEnumApi)[keyof typeof LogsSeriesBandVerdictEnumApi]

export const LogsSeriesBandVerdictEnumApi = {
    Above: 'above',
    Below: 'below',
} as const

export interface LogsSeriesBandBucketApi {
    /** Start of the display bucket (UTC). */
    time: string
    /** Log count observed in this bucket. */
    observed: number
    /**
     * Lower edge of the calibrated count range targeting 99% marginal bucket coverage under stable traffic. Null without four complete preceding weeks.
     * @nullable
     */
    lower: number | null
    /**
     * Upper edge of the calibrated count range targeting 99% marginal bucket coverage under stable traffic. Null without four complete preceding weeks.
     * @nullable
     */
    upper: number | null
    /** Where the observed count sits against the band: above when it exceeds upper, below when it falls under lower. Null while it sits inside the band, or while the band is not ready. An out-of-range bucket is not a confirmed incident or an alert.
     *
     * * `above` - Above the band
     * * `below` - Below the band */
    verdict: LogsSeriesBandVerdictEnumApi | null
}

export interface LogsSeriesBandSeriesApi {
    /** Namespace of the emitting resource; empty when the logs carry none. */
    namespace: string
    /** Deployment environment of the emitting resource; empty when the logs carry none. */
    environment: string
    /** Lowercased log severity of this series (for example info, error). */
    severity: string
    /** Total observed log count over the window. Series are ordered by this, descending. */
    total_count: number
    /** Full weeks of history behind the band, 0 to 5. Four complete weeks are required: at least two for fitting and two separate weeks for calibration. */
    baseline_weeks: number
    /** Start of sustained traffic inside the fetched lookback: the first bucket followed by a week with enough non-empty buckets. A stray earlier row does not move it. The window start when no traffic is sustained yet. */
    history_start: string
    /**
     * Earliest end of a rolling window of this length with four complete preceding weeks. Null when the band is ready. A fixed historical window does not gain history by waiting. Check the buckets' lower and upper values to determine whether a band is present.
     * @nullable
     */
    band_ready_at: string | null
    /** Grain of this series' buckets, in minutes. Equals the response interval_minutes unless the series was too sparse at that grain and was coarsened to the next rung it is dense enough to read at. */
    interval_minutes: number
    /** Why this series was too thin to read at the requested grain, or null when it was not. sparse: fewer than 20% of its buckets held any records. quiet: its non-empty buckets averaged under 5 records. A series that fails every rung is returned at the coarsest one. A series that a coarser rung has no rows for, or that the request's time budget cannot refetch, keeps the requested grain and still carries its reason.
     *
     * * `sparse` - sparse
     * * `quiet` - quiet */
    coarsened_reason: CoarsenedReasonEnumApi | null
    /** One entry per display bucket across the window at this series' interval_minutes, oldest first, zero-filled. A coarsened series' window is snapped to its grain, so it can end short of window_end. */
    buckets: LogsSeriesBandBucketApi[]
}

export interface LogsSeriesBandsResponseApi {
    /** Service the series belong to. */
    service_name: string
    /** Start of the observed window (UTC, inclusive). */
    window_start: string
    /** End of the observed window (UTC, exclusive). */
    window_end: string
    /** Display grain requested, or picked to cut the window into about 168 buckets when the request left it out. */
    interval_minutes: number
    /** True when the service has more series than the response carries; the quietest were dropped. */
    series_truncated: boolean
    /** One entry per (namespace, environment, severity) series, ordered by observed volume descending. */
    series: LogsSeriesBandSeriesApi[]
}

export interface LogsSeriesBandsErrorApi {
    /** Human readable description of why the series could not be charted. */
    error: string
}

export interface _DateRangeApi {
    /**
     * Start of the date range. Accepts ISO 8601 timestamps or relative formats: -7d, -1h, -1mStart, etc.
     * @nullable
     */
    date_from?: string | null
    /**
     * End of the date range. Same format as date_from. Omit or null for "now".
     * @nullable
     */
    date_to?: string | null
}

/**
 * * `log` - log
 * * `log_attribute` - log_attribute
 * * `log_resource_attribute` - log_resource_attribute
 */
export type _LogPropertyFilterTypeEnumApi =
    (typeof _LogPropertyFilterTypeEnumApi)[keyof typeof _LogPropertyFilterTypeEnumApi]

export const _LogPropertyFilterTypeEnumApi = {
    Log: 'log',
    LogAttribute: 'log_attribute',
    LogResourceAttribute: 'log_resource_attribute',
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
 * * `is_date_exact` - is_date_exact
 * * `is_date_before` - is_date_before
 * * `is_date_after` - is_date_after
 * * `is_set` - is_set
 * * `is_not_set` - is_not_set
 */
export type _LogPropertyFilterOperatorEnumApi =
    (typeof _LogPropertyFilterOperatorEnumApi)[keyof typeof _LogPropertyFilterOperatorEnumApi]

export const _LogPropertyFilterOperatorEnumApi = {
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
    IsDateExact: 'is_date_exact',
    IsDateBefore: 'is_date_before',
    IsDateAfter: 'is_date_after',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
} as const

export interface _LogPropertyFilterApi {
    /** Attribute key. For type "log", use "message" for the body text, or a log column: "pattern" and "pattern_version" (the patterns pivot), "severity_level", "service_name", "trace_id", "span_id". For "log_attribute"/"log_resource_attribute", use the attribute key (e.g. "k8s.container.name"). */
    key: string
    /** "log" filters the log body/message. "log_attribute" filters log-level attributes. "log_resource_attribute" filters resource-level attributes.
     *
     * * `log` - log
     * * `log_attribute` - log_attribute
     * * `log_resource_attribute` - log_resource_attribute */
    type: _LogPropertyFilterTypeEnumApi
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
     * * `is_date_exact` - is_date_exact
     * * `is_date_before` - is_date_before
     * * `is_date_after` - is_date_after
     * * `is_set` - is_set
     * * `is_not_set` - is_not_set */
    operator: _LogPropertyFilterOperatorEnumApi
    /** Value to compare against. String, number, or array of strings. Omit for is_set/is_not_set operators. */
    value?: unknown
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

export interface _LogAttributeEntryApi {
    name: string
    /** Property filter type: "log_attribute" or "log_resource_attribute". Use this as the `type` field when filtering. */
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

export interface _LogsAttributesResponseApi {
    /** Available attribute keys matching the filters. */
    results: _LogAttributeEntryApi[]
    /** Total attribute keys matched (not paginated). */
    count: number
}

export interface _LogsContextAttributeAnchorApi {
    /** Log attribute key, e.g. "workflow_run_id". */
    key: string
    /** Exact attribute value to follow. */
    value: string
}

export interface _LogsContextAnchorApi {
    /** uuid of one log line. Needs `timestamp`. */
    logUuid?: string
    /** ISO 8601 timestamp of the `logUuid` log line. */
    timestamp?: string
    /** Trace id, 32 hex characters or base64. */
    traceId?: string
    /** Follow every log with this attribute value. */
    attribute?: _LogsContextAttributeAnchorApi
    /** ISO 8601 time hint. Required with `attribute`, used with `traceId` only when the trace has no spans. */
    around?: string
}

/**
 * * `trace` - trace
 * * `debug` - debug
 * * `info` - info
 * * `warn` - warn
 * * `error` - error
 * * `fatal` - fatal
 */
export type LogsSeverityLevelEnumApi = (typeof LogsSeverityLevelEnumApi)[keyof typeof LogsSeverityLevelEnumApi]

export const LogsSeverityLevelEnumApi = {
    Trace: 'trace',
    Debug: 'debug',
    Info: 'info',
    Warn: 'warn',
    Error: 'error',
    Fatal: 'fatal',
} as const

/**
 * * `spans` - Spans
 */
export type LogsContextIncludeEnumApi = (typeof LogsContextIncludeEnumApi)[keyof typeof LogsContextIncludeEnumApi]

export const LogsContextIncludeEnumApi = {
    Spans: 'spans',
} as const

export interface _LogsContextBodyApi {
    /** Exactly one anchor: a log line, a trace, or an attribute value. */
    anchor: _LogsContextAnchorApi
    /** Time on each side of the anchor: "30s", "5m", "1h" (max 6h). Default 30s for a trace, 5m otherwise. */
    padding?: string
    /** Keep only these severities in the timeline. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Restrict the timeline to these services. Default: the trace's services, the log's service, or all. */
    serviceNames?: string[]
    /** "spans" adds spans_summary for a trace anchor. */
    include?: LogsContextIncludeEnumApi[]
    /**
     * Maximum timeline rows.
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /** `next_cursor` of a previous call with the same anchor. */
    after?: string
}

export interface LogsContextRequestApi {
    /** The context query. */
    query: _LogsContextBodyApi
}

export interface LogsAgentWindowBoundsApi {
    /** Window start, ISO 8601 UTC with a Z suffix (inclusive). */
    from: string
    /** Window end, ISO 8601 UTC with a Z suffix (exclusive). */
    to: string
}

export interface LogsAgentWindowApi {
    /** Absolute bounds the server used for the current window. */
    current: LogsAgentWindowBoundsApi
    /** Absolute bounds the server used for the baseline window, when there is one. */
    baseline?: LogsAgentWindowBoundsApi
    /** Always "UTC". */
    timezone: string
}

/**
 * * `trace` - Trace
 * * `log` - Log
 * * `attribute` - Attribute
 */
export type LogsContextAnchorTypeEnumApi =
    (typeof LogsContextAnchorTypeEnumApi)[keyof typeof LogsContextAnchorTypeEnumApi]

export const LogsContextAnchorTypeEnumApi = {
    Trace: 'trace',
    Log: 'log',
    Attribute: 'attribute',
} as const

export interface _LogsContextAnchorSummaryApi {
    /** The anchor kind.
     *
     * * `trace` - Trace
     * * `log` - Log
     * * `attribute` - Attribute */
    type: LogsContextAnchorTypeEnumApi
    /**
     * Trace id (hex) of the anchor, when there is one.
     * @nullable
     */
    trace_id: string | null
    /** Reference time (UTC) that `t_offset_ms` counts from. */
    timestamp: string
    /**
     * Trace start or first matching log (UTC).
     * @nullable
     */
    start: string | null
    /**
     * Trace end or last matching log (UTC).
     * @nullable
     */
    end: string | null
    /**
     * end - start in milliseconds.
     * @nullable
     */
    duration_ms: number | null
    /** Services of the anchor. */
    services: string[]
}

export interface _LogsContextCorrelationKeyApi {
    /** Id-like attribute of the anchor log. */
    key: string
    /** Its value on the anchor log. */
    value: string
    /** Logs in the window, any service, with this value. */
    log_count: number
}

export interface _LogsContextTimelineRowApi {
    /** Milliseconds from the anchor reference time. */
    t_offset_ms: number
    /** Log timestamp (UTC). */
    timestamp: string
    /** Service that emitted the line. */
    service: string
    /** Severity of the line. */
    severity: string
    /** Log body, cut to 300 characters. */
    body: string
    /** k=v attributes that differ from the anchor log, without noise keys. */
    attrs: string
    /** Log uuid, usable with `timestamp` as a log anchor. */
    uuid: string
}

export interface _LogsContextSpanApi {
    /** Span id (hex). */
    span_id: string
    /** Span name. */
    name: string
    /** Service of the span. */
    service: string
    /** Milliseconds from the trace start. */
    start_offset_ms: number
    /** Span duration in milliseconds. */
    duration_ms: number
    /** Duration not covered by child spans. */
    self_time_ms: number
    /** "error" or "ok". */
    status: string
}

export interface _LogsContextSpansSummaryApi {
    /** Spans read. */
    span_count: number
    /** True when the trace has more spans than were read. */
    truncated: boolean
    /** Services with spans in the trace. */
    services: string[]
    /** The root span, null when it never arrived. */
    root: _LogsContextSpanApi | null
    /** Up to 10 spans with an error status. */
    error_spans: _LogsContextSpanApi[]
    /** The 5 longest spans. */
    slowest: _LogsContextSpanApi[]
}

/**
 * Prefilled `query` object for that tool. Pass it as is or adjust it.
 */
export type LogsAgentNextCallApiQuery = { [key: string]: unknown }

export interface LogsAgentNextCallApi {
    /** MCP tool to call next, e.g. query-logs or logs-context. */
    tool: string
    /** One line on what the follow-up call answers. */
    why: string
    /** Prefilled `query` object for that tool. Pass it as is or adjust it. */
    query: LogsAgentNextCallApiQuery
}

export interface LogsContextResponseApi {
    /** Absolute UTC bounds the logs were read from. */
    window: LogsAgentWindowApi
    /** The resolved anchor. */
    anchor: _LogsContextAnchorSummaryApi
    /** Id-like attributes of the anchor log, with counts. */
    correlation_keys: _LogsContextCorrelationKeyApi[]
    /** Log lines, earliest first. */
    timeline: _LogsContextTimelineRowApi[]
    /** Set for a trace anchor with include ["spans"]. */
    spans_summary: _LogsContextSpansSummaryApi | null
    /** True when more rows exist past `limit`. */
    truncated: boolean
    /**
     * Pass as `after` for the next page.
     * @nullable
     */
    next_cursor: string | null
    /** Prefilled follow-up calls. */
    next: LogsAgentNextCallApi[]
    /** Caveats about the window. */
    notes: string[]
}

export interface _LogsCountBodyApi {
    /** Date range for the count. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Filter by service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies. */
    searchTerm?: string
    /** Property filters for the query. */
    filterGroup?: _LogPropertyFilterApi[]
}

export interface _LogsCountRequestApi {
    /** The count query to execute. */
    query: _LogsCountBodyApi
}

export interface _LogsCountResponseApi {
    /** Number of log entries matching the filters. */
    count: number
}

export interface _LogsCountRangesBodyApi {
    /** Window to bucket. Defaults to last hour. Use a bucket's date_from/date_to from a prior response to recursively narrow into a sub-range. */
    dateRange?: _DateRangeApi
    /**
     * Approximate number of buckets to return. The bucket interval is picked adaptively from a fixed list (1/5/10s, 1/2/5/10/15/30/60/120/240/360/720/1440m) to land near this target. Defaults to 10, capped at 100.
     * @minimum 1
     * @maximum 100
     */
    targetBuckets?: number
    /** Filter by log severity levels. Applied before bucketing. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Filter by service names. Applied before bucketing. */
    serviceNames?: string[]
    /** Full-text search across log bodies. Applied before bucketing. */
    searchTerm?: string
    /** Property filters applied before bucketing. Same shape as `query-logs`. */
    filterGroup?: _LogPropertyFilterApi[]
}

export interface _LogsCountRangesRequestApi {
    /** The bucketed-count query to execute. */
    query: _LogsCountRangesBodyApi
}

export interface _LogsCountRangeBucketApi {
    /** Bucket start as ISO 8601 timestamp. Inclusive lower bound. Pass back as `dateRange.date_from` to drill in. */
    date_from: string
    /** Bucket end as ISO 8601 timestamp. Exclusive upper bound. Pass back as `dateRange.date_to` to drill in. */
    date_to: string
    /** Log entries matching the filters within this bucket. */
    count: number
}

export interface _LogsCountRangesResponseApi {
    /** Buckets ordered by `date_from` ascending. Empty buckets are omitted — infer gaps by comparing each bucket's `date_to` to the next bucket's `date_from`. */
    ranges: _LogsCountRangeBucketApi[]
    /** Short-form duration of the chosen bucket width (e.g. "1h", "5m", "30s", "1d"). Informational only — use each bucket's `date_from`/`date_to` for follow-up queries. */
    interval: string
}

export interface ExplainRequestApi {
    /** UUID of the log entry to explain */
    uuid: string
    /** Timestamp of the log entry (used for efficient lookup) */
    timestamp: string
    /** Force regenerate explanation, bypassing cache */
    force_refresh?: boolean
}

/**
 * * `severity_text` - severity_text
 * * `service_name` - service_name
 */
export type FacetFieldEnumApi = (typeof FacetFieldEnumApi)[keyof typeof FacetFieldEnumApi]

export const FacetFieldEnumApi = {
    SeverityText: 'severity_text',
    ServiceName: 'service_name',
} as const

export interface _LogsFacetValuesBodyApi {
    /** Top-level column to facet on. Provide exactly one of facetField, facetResourceAttribute or facetAttribute. Counts come from a rollup with 5-minute buckets, so the window widens to the buckets that contain date_from and date_to. The rollup honours severityLevels and serviceNames, but not body search, log-attribute filters, or resource-attribute filters. When personId or sessionId is set, counts come from the logs table with the exact window and every other filter. Both paths exclude this facet's own filter.
     *
     * * `severity_text` - severity_text
     * * `service_name` - service_name */
    facetField?: FacetFieldEnumApi | null
    /**
     * Resource attribute key to facet on (e.g. 'k8s.namespace.name'). Provide exactly one of facetField, facetResourceAttribute or facetAttribute. Its own log_resource_attribute filter is excluded so counts reflect the other active filters.
     * @nullable
     */
    facetResourceAttribute?: string | null
    /**
     * Log attribute key to facet on (e.g. 'log.iostream'). Provide exactly one of facetField, facetResourceAttribute or facetAttribute. Counts honour severity, service and resource-attribute filters, but not body search, other log-attribute filters, or this facet's own filter.
     * @nullable
     */
    facetAttribute?: string | null
    /** Date range. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels (ignored when faceting on severity_text). */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Filter by service names (ignored when faceting on service_name). */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies. */
    searchTerm?: string
    /** Type-ahead filter over the faceted field's own values (case-insensitive substring match). Distinct from searchTerm, which searches log bodies. */
    facetSearch?: string
    /** Property filters for the query. */
    filterGroup?: _LogPropertyFilterApi[]
    /** Scope counts to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope counts to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
}

export interface _LogsFacetValuesRequestApi {
    /** The facet values query to execute. */
    query: _LogsFacetValuesBodyApi
}

export interface _LogFacetValueApi {
    /** The facet value (e.g. a severity level or service name). */
    value: string
    /** Number of matching log records, with all active filters applied except this facet's own selection. */
    count: number
}

export interface _LogsFacetValuesResponseApi {
    /** Facet values with cross-filtered counts, ordered by count descending. */
    results: _LogFacetValueApi[]
}

/**
 * * `log` - log
 * * `resource` - resource
 * * `column` - column
 * * `body` - body
 */
export type LogsGroupBySourceEnumApi = (typeof LogsGroupBySourceEnumApi)[keyof typeof LogsGroupBySourceEnumApi]

export const LogsGroupBySourceEnumApi = {
    Log: 'log',
    Resource: 'resource',
    Column: 'column',
    Body: 'body',
} as const

export interface _LogsGroupByDimensionApi {
    /** The key this dimension groups by — an attribute key (e.g. "session_id", "service.name"); when source is "column", one of the top-level log fields: "severity_level", "service_name", "trace_id", "span_id", "pattern" (the masked message template); when source is "body", a dot-separated JSON path into the log body (e.g. "fields.message"). */
    key: string
    /** Where this dimension's key lives: "log" for log-level attributes, "resource" for resource-level attributes, "column" for top-level log fields, "body" for a JSON path into the body.
     *
     * * `log` - log
     * * `resource` - resource
     * * `column` - column
     * * `body` - body */
    source?: LogsGroupBySourceEnumApi
}

/**
 * * `log_count` - log_count
 * * `error_count` - error_count
 * * `last_seen` - last_seen
 */
export type OrderGroupsByEnumApi = (typeof OrderGroupsByEnumApi)[keyof typeof OrderGroupsByEnumApi]

export const OrderGroupsByEnumApi = {
    LogCount: 'log_count',
    ErrorCount: 'error_count',
    LastSeen: 'last_seen',
} as const

export interface _LogsGroupByBodyApi {
    /** Date range to aggregate over. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels before grouping. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Restrict grouping to these service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies before grouping. */
    searchTerm?: string
    /** Property filters applied before grouping. Same shape as the query-logs endpoint. */
    filterGroup?: _LogPropertyFilterApi[]
    /** The key to group logs by — an attribute key (e.g. "session_id", "service.name") or, when groupBySource is "column", one of the top-level log fields: "severity_level", "service_name", "trace_id", "span_id", "pattern". Ignored when groupBys is provided. */
    groupBy?: string
    /** Where the grouping key lives: "log" for log-level attributes, "resource" for resource-level attributes, "column" for top-level log fields, "body" for a JSON path into the body. Ignored when groupBys is provided.
     *
     * * `log` - log
     * * `resource` - resource
     * * `column` - column
     * * `body` - body */
    groupBySource?: LogsGroupBySourceEnumApi
    /**
     * Ordered group-by dimensions to combine (a group is one combination of per-dimension values), up to 4. Takes precedence over groupBy/groupBySource; one of the two must be provided.
     * @minItems 1
     * @maxItems 4
     */
    groupBys?: _LogsGroupByDimensionApi[]
    /** Aggregate to rank groups by (descending): "log_count" for the noisiest groups, "error_count" for the most failing, "last_seen" for the most recent.
     *
     * * `log_count` - log_count
     * * `error_count` - error_count
     * * `last_seen` - last_seen */
    orderGroupsBy?: OrderGroupsByEnumApi
    /**
     * Maximum number of groups to return (top-N by orderGroupsBy). Defaults to 100.
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /** Scope grouping to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope grouping to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
}

export interface _LogsGroupByRequestApi {
    /** The group-by query to execute. */
    query: _LogsGroupByBodyApi
}

export interface _LogsGroupByGroupApi {
    /** The first dimension's grouped value. Kept for single-dimension callers; prefer `values`. */
    value: string
    /** This group's values, one per requested dimension, in request order. */
    values: string[]
    /** Number of matching logs in this group. */
    log_count: number
    /** Number of matching logs in this group at severity "error" or "fatal". */
    error_count: number
    /** ISO 8601 timestamp of the earliest matching log in this group. */
    first_seen?: string
    /** ISO 8601 timestamp of the most recent matching log in this group. */
    last_seen: string
}

export interface _LogsGroupByResponseApi {
    /** Top groups ordered by the requested aggregate, descending. Capped at `limit`. */
    groups: _LogsGroupByGroupApi[]
    /** Total distinct group values matching the filters, before the top-N cap. */
    total_groups: number
    /** Total matching logs across all groups (rows without the grouping key are excluded). */
    total_logs: number
    /** True when more groups matched than were returned (total_groups > groups length). */
    truncated: boolean
}

export interface _LogsImpactRequestApi {
    /** The impact query to execute. Takes the same filters as the count query. */
    query: _LogsCountBodyApi
}

export interface _LogsImpactTopValueApi {
    /** The session ID or person distinct ID. */
    value: string
    /** Approximate number of matching logs that carry this value (topK estimate). */
    count: number
}

export interface _LogsImpactGroupKeyApi {
    /** Attribute map the key lives in, in the group-by endpoint's vocabulary: "log" or "resource".
     *
     * * `log` - log
     * * `resource` - resource
     * * `column` - column
     * * `body` - body */
    source: LogsGroupBySourceEnumApi
    /** The attribute key that carries the ID on most matching logs. */
    key: string
}

export interface _LogsImpactResponseApi {
    /** Number of log entries matching the filters. */
    total: number
    /** How many of the matching logs carry a session ID under the team's configured or conventional attribute keys. */
    logsWithSessionId: number
    /** Estimated number of unique session IDs across the matching logs (HyperLogLog, about 1-2% error). */
    sessions: number
    /** How many of the matching logs carry a person distinct ID under the team's configured or conventional attribute keys. */
    logsWithDistinctId: number
    /** Estimated number of unique distinct IDs across the matching logs (HyperLogLog, about 1-2% error). */
    users: number
    /** Top session IDs on the matching logs, ordered by log count descending (topK, at most 5). */
    topSessions: _LogsImpactTopValueApi[]
    /** Top person distinct IDs on the matching logs, ordered by log count descending (topK, at most 5). */
    topUsers: _LogsImpactTopValueApi[]
    /** The dimension that carries the session ID on most matching logs. Group by this dimension to drill into the sessions behind the counts. Null when no matching log carries a session ID. */
    sessionGroupKey: _LogsImpactGroupKeyApi | null
    /** The dimension that carries the person distinct ID on most matching logs. Group by this dimension to drill into the users behind the counts. Null when no matching log carries a distinct ID. */
    personGroupKey: _LogsImpactGroupKeyApi | null
}

/**
 * * `logs` - Logs
 * * `spans` - Spans
 */
export type LogsMetricRuleRecordSourceEnumApi =
    (typeof LogsMetricRuleRecordSourceEnumApi)[keyof typeof LogsMetricRuleRecordSourceEnumApi]

export const LogsMetricRuleRecordSourceEnumApi = {
    Logs: 'logs',
    Spans: 'spans',
} as const

export interface LogsMetricRuleApi {
    /** Unique identifier for this metric rule. */
    readonly id: string
    /**
     * User-visible label for this rule.
     * @maxLength 255
     */
    name: string
    /**
     * Name of the generated metric as it appears in the Metrics product. Must start with a letter and contain only letters, digits, dots, underscores, and dashes. Unique per project and immutable after creation — create a new rule to emit under a different name.
     * @maxLength 200
     */
    metric_name: string
    /** When true, ingestion evaluates this rule against every log record. At most 10 rules can be enabled per project. */
    enabled?: boolean
    /** PropertyGroupFilter JSON (AND/OR tree of property predicates) selecting which log records feed the metric, e.g. `{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api","type":"log_attribute"}]}]}`. Null matches every ingested log record. Every group must contain at least one filter — empty groups never match. */
    filter_group?: unknown
    /**
     * Attribute key holding a numeric value to aggregate into a distribution (count + sum), e.g. `attributes.duration_ms` or `resource_attributes.batch.size`, prefixed with `attributes.` / `resource_attributes.`. For `source=spans` rules, the span pseudo-key `duration_ms` (span wall-clock duration) is also allowed. Omit to count matching records instead. Immutable after creation — it determines the emitted metric type.
     * @maxLength 512
     * @nullable
     */
    value_attribute?: string | null
    /**
     * Up to 5 dimension keys; each distinct value combination becomes its own metric series. For `source=logs` rules allowed: service_name, severity_text, event_name; for `source=spans` rules allowed: service_name, name, status_code, kind; for either, map keys prefixed with `attributes.` / `resource_attributes.`. Avoid high-cardinality keys (user IDs, request IDs) — excess series are dropped at ingestion. For `source=spans` rules, note that `name` is high-cardinality on poorly instrumented services (route params or SQL fragments in the span name), so grouping by `name` can overflow the per-rule series cap on its own.
     * @items.maxLength 512
     */
    group_by?: string[]
    /** Record source the rule tallies: `logs` (default) evaluates in the logs consumer, `spans` in the traces consumer. Immutable after creation — it decides which keys are valid and which pipeline runs the rule.
     *
     * * `logs` - Logs
     * * `spans` - Spans */
    source?: LogsMetricRuleRecordSourceEnumApi
    /** Incremented on each update for worker cache coherency. */
    readonly version: number
    readonly created_by: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedLogsMetricRuleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsMetricRuleApi[]
}

export interface PatchedLogsMetricRuleApi {
    /** Unique identifier for this metric rule. */
    readonly id?: string
    /**
     * User-visible label for this rule.
     * @maxLength 255
     */
    name?: string
    /**
     * Name of the generated metric as it appears in the Metrics product. Must start with a letter and contain only letters, digits, dots, underscores, and dashes. Unique per project and immutable after creation — create a new rule to emit under a different name.
     * @maxLength 200
     */
    metric_name?: string
    /** When true, ingestion evaluates this rule against every log record. At most 10 rules can be enabled per project. */
    enabled?: boolean
    /** PropertyGroupFilter JSON (AND/OR tree of property predicates) selecting which log records feed the metric, e.g. `{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api","type":"log_attribute"}]}]}`. Null matches every ingested log record. Every group must contain at least one filter — empty groups never match. */
    filter_group?: unknown
    /**
     * Attribute key holding a numeric value to aggregate into a distribution (count + sum), e.g. `attributes.duration_ms` or `resource_attributes.batch.size`, prefixed with `attributes.` / `resource_attributes.`. For `source=spans` rules, the span pseudo-key `duration_ms` (span wall-clock duration) is also allowed. Omit to count matching records instead. Immutable after creation — it determines the emitted metric type.
     * @maxLength 512
     * @nullable
     */
    value_attribute?: string | null
    /**
     * Up to 5 dimension keys; each distinct value combination becomes its own metric series. For `source=logs` rules allowed: service_name, severity_text, event_name; for `source=spans` rules allowed: service_name, name, status_code, kind; for either, map keys prefixed with `attributes.` / `resource_attributes.`. Avoid high-cardinality keys (user IDs, request IDs) — excess series are dropped at ingestion. For `source=spans` rules, note that `name` is high-cardinality on poorly instrumented services (route params or SQL fragments in the span name), so grouping by `name` can overflow the per-rule series cap on its own.
     * @items.maxLength 512
     */
    group_by?: string[]
    /** Record source the rule tallies: `logs` (default) evaluates in the logs consumer, `spans` in the traces consumer. Immutable after creation — it decides which keys are valid and which pipeline runs the rule.
     *
     * * `logs` - Logs
     * * `spans` - Spans */
    source?: LogsMetricRuleRecordSourceEnumApi
    /** Incremented on each update for worker cache coherency. */
    readonly version?: number
    readonly created_by?: number
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
}

export interface _LogsNaturalLanguageDateRangeApi {
    /**
     * Start of the date range. Accepts ISO 8601 timestamps or relative formats such as -1h or -7d.
     * @nullable
     */
    date_from?: string | null
    /**
     * End of the date range. Same format as date_from. Null means "now".
     * @nullable
     */
    date_to?: string | null
}

export interface LogsNaturalLanguageQueryRequestApi {
    /**
     * The plain-language request, for example 'error logs from checkout in the last 2 hours'.
     * @maxLength 500
     */
    query: string
    /** The viewer's current date range. Used when the request names no time, and to scope the service and attribute lists the model may choose from. */
    dateRange?: _LogsNaturalLanguageDateRangeApi
}

/**
 * * `log` - Log
 * * `log_attribute` - Log Attribute
 * * `log_resource_attribute` - Log Resource Attribute
 */
export type LogsNaturalLanguageFilterTypeEnumApi =
    (typeof LogsNaturalLanguageFilterTypeEnumApi)[keyof typeof LogsNaturalLanguageFilterTypeEnumApi]

export const LogsNaturalLanguageFilterTypeEnumApi = {
    Log: 'log',
    LogAttribute: 'log_attribute',
    LogResourceAttribute: 'log_resource_attribute',
} as const

export interface _LogsNaturalLanguageCandidateFilterApi {
    /** Attribute key, or "message" for the log body text. */
    key: string
    /** "log" filters the log body. "log_attribute" and "log_resource_attribute" filter attributes.
     *
     * * `log` - Log
     * * `log_attribute` - Log Attribute
     * * `log_resource_attribute` - Log Resource Attribute */
    type: LogsNaturalLanguageFilterTypeEnumApi
    /** Property operator, for example exact, icontains or is_set. */
    operator: string
    /** A list of strings for exact and is_not, a string for text operators, absent for is_set. */
    value?: unknown
}

export interface _LogsNaturalLanguageCandidateQueryApi {
    /** Date range of this reading. */
    dateRange: _LogsNaturalLanguageDateRangeApi
    /** Severity levels to keep. Empty means all levels. */
    severityLevels: LogsSeverityLevelEnumApi[]
    /** Services to keep. Empty means all services. */
    serviceNames: string[]
    /** Attribute and message filters, combined with AND. */
    filterGroup: _LogsNaturalLanguageCandidateFilterApi[]
}

export interface _LogsNaturalLanguageCandidateApi {
    /** Short plain-language summary of this reading of the request. */
    label: string
    /** Viewer filters for this reading. */
    query: _LogsNaturalLanguageCandidateQueryApi
    /**
     * How likely the decision model thinks this reading is. Null when not ranked.
     * @nullable
     */
    probability: number | null
}

/**
 * * `decision_model` - Decision Model
 * * `proposal_order` - Proposal Order
 */
export type LogsNaturalLanguageRankedByEnumApi =
    (typeof LogsNaturalLanguageRankedByEnumApi)[keyof typeof LogsNaturalLanguageRankedByEnumApi]

export const LogsNaturalLanguageRankedByEnumApi = {
    DecisionModel: 'decision_model',
    ProposalOrder: 'proposal_order',
} as const

export interface LogsNaturalLanguageQueryResponseApi {
    /** Readings of the request, best first. Can be empty. */
    candidates: _LogsNaturalLanguageCandidateApi[]
    /**
     * The first candidate's probability from the decision model. Null when it did not rank them.
     * @nullable
     */
    confidence: number | null
    /** decision_model when Jev ranked the candidates, proposal_order when it was skipped.
     *
     * * `decision_model` - Decision Model
     * * `proposal_order` - Proposal Order */
    ranked_by: LogsNaturalLanguageRankedByEnumApi
    /** Proposed readings dropped because they named a service or attribute key the project lacks. */
    dropped_count: number
}

export interface _LogsNaturalLanguageErrorApi {
    /** What went wrong. */
    error: string
}

export interface _LogsPatternsBodyApi {
    /** Date range to mine patterns from. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels before mining. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Restrict mining to these service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies before mining. */
    searchTerm?: string
    /** Property filters applied before mining. Same shape as the query-logs endpoint. */
    filterGroup?: _LogPropertyFilterApi[]
    /** Scope mining to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope mining to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
}

export interface _LogsPatternsRequestApi {
    /** The patterns query to execute. */
    query: _LogsPatternsBodyApi
}

/**
 * * `stored_patterns` - stored_patterns
 * * `body_mining` - body_mining
 */
export type LogsPatternsSourceEnumApi = (typeof LogsPatternsSourceEnumApi)[keyof typeof LogsPatternsSourceEnumApi]

export const LogsPatternsSourceEnumApi = {
    StoredPatterns: 'stored_patterns',
    BodyMining: 'body_mining',
} as const

/**
 * * `flag_disabled` - flag_disabled
 * * `insufficient_version_coverage` - insufficient_version_coverage
 * * `empty_window` - empty_window
 * * `comparison` - comparison
 */
export type FallbackReasonEnumApi = (typeof FallbackReasonEnumApi)[keyof typeof FallbackReasonEnumApi]

export const FallbackReasonEnumApi = {
    FlagDisabled: 'flag_disabled',
    InsufficientVersionCoverage: 'insufficient_version_coverage',
    EmptyWindow: 'empty_window',
    Comparison: 'comparison',
} as const

export interface _LogPatternExampleApi {
    /** Original-message example. Body mining normalizes whitespace, extracts JSON message fields and truncates to the mining cap. Stored-pattern aggregation returns the raw body prefix, limited to 4096 Unicode characters. */
    body: string
    /** Severity of the sampled line, e.g. "info", "error". */
    severity_text: string
    /** Service that emitted the sampled line. */
    service_name: string
    /** ISO 8601 timestamp of the sampled line. */
    timestamp: string
}

/**
 * Occurrences keyed by lowercased severity ("trace" through "fatal"). Never extrapolated, because severity dominance is a proportion that scaling would not change. Sample counts when `sampled` is true, counts over every matching row otherwise.
 */
export type _LogPatternApiSeverityCounts = { [key: string]: number }

export interface _LogPatternApi {
    /** Log template with variable tokens masked, e.g. "Connected to <ip> in <num>ms". Body mining masks <timestamp>, <uuid>, <ip>, <hex>, <num>, plus <*> for word positions Drain found to vary. Stored patterns use the ingestion vocabulary instead: <N>, <TIMESTAMP>, <KLOGTIME>, <UUID>, <IP>, <HOST>, <HEX>, <ID>, <EMAIL>, <JSON_ARRAY>, and <JSON:keys> for a JSON body reduced to its key set. The largest <JSON:keys> groups are split by the message their bodies carry (such as fields.message), so a key set remains only for rows with no message field. */
    pattern: string
    /** Occurrences of this pattern within the sample. When `sampled` is true this is a sample count, not the full-window total — prefer `estimated_count` for display. */
    count: number
    /** Estimated occurrences across the full window, extrapolated from the sample (`count / scanned_count * total_count`). Equals `count` when the window was not sampled. */
    estimated_count: number
    /** Share of the log volume this pattern represents (0–100). Measured over the sample when `sampled` is true, over every matching row otherwise. */
    volume_share_pct: number
    /** Occurrences at severity "error" or "fatal". A sample count when `sampled` is true, so prefer `estimated_error_count` for display. */
    error_count: number
    /** Estimated error/fatal occurrences across the full window, extrapolated from the sample. Equals `error_count` when the window was not sampled. */
    estimated_error_count: number
    /** ISO 8601 timestamp of the earliest occurrence. Taken from the sample when `sampled` is true, from every matching row otherwise. */
    first_seen: string
    /** ISO 8601 timestamp of the latest occurrence. Taken from the sample when `sampled` is true, from every matching row otherwise. */
    last_seen: string
    /** Up to 10 distinct sampled log lines that produced this pattern, with severity, service, and timestamp for display. */
    examples: _LogPatternExampleApi[]
    /** Up to 4 distinct service names this pattern was observed in. */
    services: string[]
    /** Occurrences per time bucket, aligned index-for-index with the response's `sparkline_buckets`. When `sampled` is true these are extrapolated like `estimated_count` and show the volume shape over the window rather than exact tallies. Otherwise they are exact per-bucket counts. */
    sparkline: number[]
    /** Occurrences keyed by lowercased severity ("trace" through "fatal"). Never extrapolated, because severity dominance is a proportion that scaling would not change. Sample counts when `sampled` is true, counts over every matching row otherwise. */
    severity_counts: _LogPatternApiSeverityCounts
    /**
     * RE2-safe regex over raw log bodies that matches lines of this pattern, compiled from the template and validated against the raw bodies of the pattern's own sampled rows before being offered. Null when the template lacks literal content or validation failed. Never trust an unvalidated predicate. Use with the message/regex log property filter.
     * @nullable
     */
    match_regex: string | null
    /**
     * Longest literal run in the template, for plain-text (icontains) filtering when `match_regex` is null. Null when the template has no usable literal content.
     * @nullable
     */
    match_literal: string | null
    /** Exact canonical members of a stored-pattern group. Filter pattern IN these values AND pattern_version equals this group's version. Empty for body mining and for a JSON key-set group split by message, which pivots with match_regex. */
    match_patterns?: string[]
    /**
     * Version required by match_patterns. Null when match_patterns is empty.
     * @nullable
     */
    pattern_version?: number | null
}

export interface _LogsPatternsSparklineBucketApi {
    /** Bucket start (ISO 8601, inclusive). */
    start: string
    /** Bucket end (ISO 8601, exclusive). */
    end: string
}

export interface _LogsPatternsResponseApi {
    /** Whether counts come from stored-pattern aggregation or body masking and Drain3 mining.
     *
     * * `stored_patterns` - stored_patterns
     * * `body_mining` - body_mining */
    source?: LogsPatternsSourceEnumApi
    /**
     * Stored pattern version used. Null for body mining.
     * @nullable
     */
    pattern_version?: number | null
    /** Why body mining was used. Null for stored-pattern aggregation.
     *
     * * `flag_disabled` - flag_disabled
     * * `insufficient_version_coverage` - insufficient_version_coverage
     * * `empty_window` - empty_window
     * * `comparison` - comparison */
    fallback_reason?: FallbackReasonEnumApi | null
    /**
     * Percentage of all matching rows with a nonempty pattern at the selected version. Null for body mining.
     * @nullable
     */
    pattern_coverage_pct?: number | null
    /**
     * Exact rows represented by the returned stored-pattern groups. Null for body mining.
     * @nullable
     */
    represented_count?: number | null
    /**
     * Matching rows outside returned groups, including other versions, unstamped rows and the long tail. Null for body mining.
     * @nullable
     */
    remainder_count?: number | null
    /** Pattern groups ordered by count. Stored-pattern counts are exact; body-mining counts describe the sample. */
    patterns: _LogPatternApi[]
    /** Rows scanned: the sample size for body mining, or the full matching count for stored-pattern aggregation. */
    scanned_count: number
    /** Total log rows matching the filters in the window, before sampling. Use with `scanned_count` to scale per-pattern counts when `sampled` is true. */
    total_count: number
    /** True when the window held more rows than the sample cap, so patterns were mined from a deterministic, evenly-distributed sample rather than every matching row. */
    sampled: boolean
    /** Share of the window's log rows that were eligible for sampling (0–100). Below 100, the scan was bounded to evenly-spaced time slices across the window to keep the query within its execution budget; rows outside the slices could not appear in the sample. */
    sample_coverage_pct: number
    /** Time buckets that every pattern's `sparkline` aligns to. When the scan was bounded to time slices, the buckets are the slices themselves (evenly spaced, gaps between them were never eligible for sampling); otherwise they divide the window uniformly. */
    sparkline_buckets: _LogsPatternsSparklineBucketApi[]
}

export interface _LogsPatternsDiffBodyApi {
    /** Date range to mine patterns from. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels before mining. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Restrict mining to these service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies before mining. */
    searchTerm?: string
    /** Property filters applied before mining. Same shape as the query-logs endpoint. */
    filterGroup?: _LogPropertyFilterApi[]
    /** Scope mining to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope mining to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
    /**
     * Return at most this many entries, most interesting first. Omit for all. Sets `truncated`.
     * @minimum 1
     * @maximum 500
     * @nullable
     */
    limit?: number | null
}

export interface _LogsPatternsDiffRequestApi {
    /** The patterns query for the current (foreground) window: date range plus any severity/service/search/property filters. The same filters are applied to the baseline window. */
    query: _LogsPatternsDiffBodyApi
    /** Baseline window to compare against. Omit to default to the current window shifted back exactly one week, which absorbs daily and weekly log-volume cycles. Pass an explicit range to compare against a specific period, e.g. pre-deploy or pre-incident. */
    baselineDateRange?: _DateRangeApi
}

/**
 * * `stored_patterns` - Stored Patterns
 * * `body_mining` - Body Mining
 */
export type PatternsDiffSourceEnumApi = (typeof PatternsDiffSourceEnumApi)[keyof typeof PatternsDiffSourceEnumApi]

export const PatternsDiffSourceEnumApi = {
    StoredPatterns: 'stored_patterns',
    BodyMining: 'body_mining',
} as const

/**
 * * `new` - new
 * * `rate_shift` - rate_shift
 * * `gone` - gone
 * * `unchanged` - unchanged
 */
export type _LogPatternDiffEntryClassificationEnumApi =
    (typeof _LogPatternDiffEntryClassificationEnumApi)[keyof typeof _LogPatternDiffEntryClassificationEnumApi]

export const _LogPatternDiffEntryClassificationEnumApi = {
    New: 'new',
    RateShift: 'rate_shift',
    Gone: 'gone',
    Unchanged: 'unchanged',
} as const

export interface _LogPatternDiffEntryApi {
    /** The template with variable parts masked. */
    masked_example: string
    /** Up to 4 services with this pattern. */
    services: string[]
    /**
     * Earliest 5-minute bucket (UTC) with this pattern, up to 14 days back. Null on body mining.
     * @nullable
     */
    first_seen_ever: string | null
    /** "new": appears only in the current window and clears the novelty floor (at least ~1% volume share, or any error/fatal occurrences). "rate_shift": present in both windows with the per-second rate changed by at least 2x either way, backed by enough samples on both sides to trust the estimates. "gone": cleared the floor in the baseline but absent from the current window. "unchanged" means "no confident claim", not "provably identical" — sampled mining cannot prove a below-floor template is genuinely new or gone.
     *
     * * `new` - new
     * * `rate_shift` - rate_shift
     * * `gone` - gone
     * * `unchanged` - unchanged */
    classification: _LogPatternDiffEntryClassificationEnumApi
    /**
     * Current-window rate divided by baseline rate, both normalized per second so windows of different lengths compare fairly. 4.0 means 4x faster now; 0.25 means quartered. Null when the pattern is missing from either window.
     * @nullable
     */
    rate_ratio: number | null
    /** The mined pattern with full stats. Taken from the current window, or from the baseline window for "gone" entries. When template wobble split one message across several near-identical templates, this is the highest-volume representative and the entry's classification reflects their combined counts. */
    pattern: _LogPatternApi
    /**
     * Estimated occurrences across the baseline window (extrapolated like `estimated_count`). Null when the pattern was not seen in the baseline sample.
     * @nullable
     */
    baseline_estimated_count: number | null
    /**
     * Share of the baseline sample this pattern represented (0-100). Null when absent from the baseline.
     * @nullable
     */
    baseline_volume_share_pct: number | null
}

export interface _LogsPatternsDiffWindowApi {
    /** Whether counts come from stored-pattern aggregation or body masking and Drain3 mining.
     *
     * * `stored_patterns` - stored_patterns
     * * `body_mining` - body_mining */
    source?: LogsPatternsSourceEnumApi
    /**
     * Stored pattern version used. Null for body mining.
     * @nullable
     */
    pattern_version?: number | null
    /** Why body mining was used. Null for stored-pattern aggregation.
     *
     * * `flag_disabled` - flag_disabled
     * * `insufficient_version_coverage` - insufficient_version_coverage
     * * `empty_window` - empty_window
     * * `comparison` - comparison */
    fallback_reason?: FallbackReasonEnumApi | null
    /**
     * Percentage of all matching rows with a nonempty pattern at the selected version. Null for body mining.
     * @nullable
     */
    pattern_coverage_pct?: number | null
    /**
     * Exact rows represented by the returned stored-pattern groups. Null for body mining.
     * @nullable
     */
    represented_count?: number | null
    /**
     * Matching rows outside returned groups, including other versions, unstamped rows and the long tail. Null for body mining.
     * @nullable
     */
    remainder_count?: number | null
    /** Log rows fed to the miner for this window (sample size). */
    scanned_count: number
    /** Total log rows matching the filters in this window. */
    total_count: number
    /** True when this window's counts are extrapolated from a sample rather than exact. */
    sampled: boolean
    /** Share of this window's rows eligible for sampling (0-100); below 100 the scan was time-slice bounded. */
    sample_coverage_pct: number
    /** Resolved window start (ISO 8601, inclusive). */
    date_from: string
    /** Resolved window end (ISO 8601, exclusive). */
    date_to: string
}

export interface _LogsPatternsDiffResponseApi {
    /** Absolute UTC bounds of the current and baseline windows. */
    window: LogsAgentWindowApi
    /** stored_patterns when both windows have ≥99% of rows on the same stored version, else body_mining.
     *
     * * `stored_patterns` - Stored Patterns
     * * `body_mining` - Body Mining */
    source: PatternsDiffSourceEnumApi
    /**
     * Stored pattern version, null for mining.
     * @nullable
     */
    pattern_version: number | null
    /** True on the body-mining fallback: counts are sample estimates. */
    sampled: boolean
    /** True when `limit` cut the entry list. */
    truncated: boolean
    /** Caveats that limit what the diff shows. */
    notes: string[]
    /** Prefilled query-logs calls for the top new or shifted patterns. */
    next: LogsAgentNextCallApi[]
    /** Classified diff entries, most interesting first: "new" (by estimated count), then "rate_shift" (by shift magnitude), then "gone", then "unchanged". A pattern in the baseline is matched to the current window by literal-content fingerprint, so a placeholder widening between runs does not read as one pattern vanishing and another appearing. */
    entries: _LogPatternDiffEntryApi[]
    /** Mining metadata for the current window. */
    current: _LogsPatternsDiffWindowApi
    /** Mining metadata for the baseline window. Check `total_count` before trusting a wall of "new" entries: an empty or tiny baseline (e.g. logging only started this week) makes everything look new. */
    baseline: _LogsPatternsDiffWindowApi
}

/**
 * * `latest` - latest
 * * `earliest` - earliest
 */
export type OrderByEnumApi = (typeof OrderByEnumApi)[keyof typeof OrderByEnumApi]

export const OrderByEnumApi = {
    Latest: 'latest',
    Earliest: 'earliest',
} as const

export type PropertyGroupOperatorEnumApi =
    (typeof PropertyGroupOperatorEnumApi)[keyof typeof PropertyGroupOperatorEnumApi]

export const PropertyGroupOperatorEnumApi = {
    And: 'AND',
    Or: 'OR',
} as const

export interface _LogsFilterInnerGroupApi {
    /** How to combine the filters in `values`.
     *
     * * `AND` - AND
     * * `OR` - OR */
    type: PropertyGroupOperatorEnumApi
    /** Property filters in this group. */
    values: _LogPropertyFilterApi[]
}

export interface _LogsFilterGroupApi {
    /** How to combine the groups in `values`.
     *
     * * `AND` - AND
     * * `OR` - OR */
    type: PropertyGroupOperatorEnumApi
    /** Groups of property filters. */
    values: _LogsFilterInnerGroupApi[]
}

export type LogsFilterGroupInputApi = _LogPropertyFilterApi[] | _LogsFilterGroupApi

export interface _LogsQueryBodyApi {
    /** Date range for the query. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Filter by service names. */
    serviceNames?: string[]
    /** Order results by timestamp.
     *
     * * `latest` - latest
     * * `earliest` - earliest */
    orderBy?: OrderByEnumApi
    /** Full-text search term to filter log bodies. */
    searchTerm?: string
    /** Property filters for the query. Pass a list of filters, which are all combined with AND, or a filter group object with nested AND/OR groups. */
    filterGroup?: LogsFilterGroupInputApi
    /**
     * Max results. Values above 2000 are capped at 2000.
     * @minimum 1
     */
    limit?: number
    /** Pagination cursor from previous response. */
    after?: string
    /** Omit the per-log attributes and resource_attributes maps from results to keep payloads compact. Defaults to false. */
    excludeAttributes?: boolean
    /** Custom column expressions evaluated per log row. Each entry is either a source-prefixed shorthand (`attributes.<key>`, `resource_attributes.<key>`, `body.<json.path>`) or a scalar HogQL expression (`upper(level)`, `coalesce(attributes['a'], attributes['b'])`). Aggregations and subqueries are rejected. Values come back on each result row keyed by the aliases echoed in the response `columns` field. */
    customColumns?: string[]
    /** Scope results to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope results to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
}

/**
 * * `initial_load` - initial_load
 * * `filter_change` - filter_change
 * * `filters_restored` - filters_restored
 * * `sort_change` - sort_change
 * * `column_change` - column_change
 * * `scope_change` - scope_change
 * * `refresh` - refresh
 */
export type LogsQueryTriggerEnumApi = (typeof LogsQueryTriggerEnumApi)[keyof typeof LogsQueryTriggerEnumApi]

export const LogsQueryTriggerEnumApi = {
    InitialLoad: 'initial_load',
    FilterChange: 'filter_change',
    FiltersRestored: 'filters_restored',
    SortChange: 'sort_change',
    ColumnChange: 'column_change',
    ScopeChange: 'scope_change',
    Refresh: 'refresh',
} as const

export interface _LogsQueryRequestApi {
    /** The logs query to execute. */
    query: _LogsQueryBodyApi
    /** What caused the PostHog app to run this query. Used for usage analytics only, with no effect on results. API clients omit it.
     *
     * * `initial_load` - initial_load
     * * `filter_change` - filter_change
     * * `filters_restored` - filters_restored
     * * `sort_change` - sort_change
     * * `column_change` - column_change
     * * `scope_change` - scope_change
     * * `refresh` - refresh */
    trigger?: LogsQueryTriggerEnumApi
}

/**
 * The parsed query that was executed, echoed back for confirmation.
 */
export type _LogsQueryResponseApiQuery = { [key: string]: unknown }

/**
 * Log-level attributes as a string-keyed map. Values are strings (numeric/datetime attributes are also accessible via materialized columns).
 */
export type _LogEntryApiAttributes = { [key: string]: string }

/**
 * Resource-level attributes (service.name, k8s.*, host.hostname, etc.) as a string-keyed map. Repeats across all logs from the same pod/host.
 */
export type _LogEntryApiResourceAttributes = { [key: string]: string }

export interface _LogEntryApi {
    uuid: string
    /** ISO 8601 timestamp of the original log event. */
    timestamp: string
    /** ISO 8601 timestamp the log pipeline observed the event (may differ from `timestamp`). */
    observed_timestamp: string
    body: string
    /** Log severity as a string (e.g. "info", "error"). Preferred over severity_number. */
    severity_text: string
    /** Log severity as a numeric code. Redundant with severity_text; kept for OpenTelemetry compatibility. */
    severity_number: number
    /** ClickHouse alias for severity_text. Redundant; prefer severity_text. */
    level: string
    /** Trace ID. Returns "00000000000000000000000000000000" when not set (padding, not null). */
    trace_id: string
    /** Span ID. Returns "0000000000000000" when not set (padding, not null). */
    span_id: string
    /** Log-level attributes as a string-keyed map. Values are strings (numeric/datetime attributes are also accessible via materialized columns). */
    attributes: _LogEntryApiAttributes
    /** Resource-level attributes (service.name, k8s.*, host.hostname, etc.) as a string-keyed map. Repeats across all logs from the same pod/host. */
    resource_attributes: _LogEntryApiResourceAttributes
    /** OpenTelemetry event name, if set. */
    event_name?: string
    /** OpenTelemetry instrumentation scope name. Empty when not set. */
    instrumentation_scope: string
    /** Hash of the resource attributes. Logs from the same pod or host share it. */
    resource_fingerprint: string
    /**
     * Latest timestamp up to which ingestion is known to be complete. The same on every row. Logs newer than it can still arrive.
     * @nullable
     */
    live_logs_checkpoint: string | null
}

export interface _LogsQueryResponseApi {
    /** The parsed query that was executed, echoed back for confirmation. */
    query: _LogsQueryResponseApiQuery
    /** Log entries matching the query. */
    results: _LogEntryApi[]
    /** True if more results exist beyond this page. */
    hasMore: boolean
    /**
     * Opaque cursor to pass as `after` in the next request to fetch the next page. Null when hasMore is false.
     * @nullable
     */
    nextCursor?: string | null
    /** Maximum number of rows the `export` endpoint will produce — informational. */
    maxExportableLogs: number
    /**
     * Aliases for the requested `customColumns`, in request order. Each result row carries its custom column values under these keys. Null when no custom columns were requested.
     * @nullable
     */
    columns?: string[] | null
}

export interface LogsRetentionRuleApi {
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

export interface PaginatedLogsRetentionRuleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsRetentionRuleApi[]
}

export interface PatchedLogsRetentionRuleApi {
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

/**
 * * `severity_sampling` - Severity-based reduction
 * * `path_drop` - Path exclusion
 * * `rate_limit` - Rate limit
 */
export type LogsExclusionRuleRuleTypeEnumApi =
    (typeof LogsExclusionRuleRuleTypeEnumApi)[keyof typeof LogsExclusionRuleRuleTypeEnumApi]

export const LogsExclusionRuleRuleTypeEnumApi = {
    SeveritySampling: 'severity_sampling',
    PathDrop: 'path_drop',
    RateLimit: 'rate_limit',
} as const

export type LogsSamplingRuleApiScopeAttributeFiltersItem = { [key: string]: unknown }

export interface LogsSamplingRuleApi {
    /** Unique identifier for this sampling rule. */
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
    /** Rule kind: severity_sampling, path_drop, or rate_limit (caps matching log volume at ingestion).
     *
     * * `severity_sampling` - Severity-based reduction
     * * `path_drop` - Path exclusion
     * * `rate_limit` - Rate limit */
    rule_type: LogsExclusionRuleRuleTypeEnumApi
    /**
     * Optional legacy service-name scope; new rules use `config.filter_group` for matching instead.
     * @maxLength 512
     * @nullable
     */
    scope_service?: string | null
    /**
     * Optional regex matched against a path-like log attribute when present.
     * @maxLength 1024
     * @nullable
     */
    scope_path_pattern?: string | null
    /** Optional list of predicates over string attributes, e.g. [{"key":"http.route","op":"eq","value":"/api"}]. */
    scope_attribute_filters?: LogsSamplingRuleApiScopeAttributeFiltersItem[]
    /** Type-specific JSON. For path_drop: object with optional `filter_group` (PropertyGroupFilter shape — AND/OR tree of property predicates evaluated per record) and/or legacy `patterns` (list of regex strings) + `match_attribute_key` (string). When both are present a record is dropped if EITHER matches. Filter group example: `{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api"}]}]}`. Every group in `filter_group` must contain at least one filter — empty groups never match, so the rule would never apply. For severity_sampling: object with `actions` per severity level and optional `always_keep`. For rate_limit: object with EITHER `logs_per_second` (integer 1–1000000, optional `burst_logs` integer ≥ logs_per_second, max 10000000) OR `kb_per_second` (integer 1–1000000 = 1 GB/s, optional `burst_kb` integer ≥ kb_per_second, max 10000000) — not both. Plus optional `filter_group` to narrow which logs the cap applies to. KB-mode charges each log its own uncompressed byte size, matching how billing measures ingested bytes. */
    config: unknown
    /** Record source the rule filters: `logs` (default) runs in the logs pipeline, `spans` in the traces pipeline. Immutable after creation. Span rules support path_drop and rate_limit only.
     *
     * * `logs` - Logs
     * * `spans` - Spans */
    source?: LogsMetricRuleRecordSourceEnumApi
    /** Incremented on each update for worker cache coherency. */
    readonly version: number
    readonly created_by: number
    readonly created_at: string
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedLogsSamplingRuleListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsSamplingRuleApi[]
}

export type PatchedLogsSamplingRuleApiScopeAttributeFiltersItem = { [key: string]: unknown }

export interface PatchedLogsSamplingRuleApi {
    /** Unique identifier for this sampling rule. */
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
    /** Rule kind: severity_sampling, path_drop, or rate_limit (caps matching log volume at ingestion).
     *
     * * `severity_sampling` - Severity-based reduction
     * * `path_drop` - Path exclusion
     * * `rate_limit` - Rate limit */
    rule_type?: LogsExclusionRuleRuleTypeEnumApi
    /**
     * Optional legacy service-name scope; new rules use `config.filter_group` for matching instead.
     * @maxLength 512
     * @nullable
     */
    scope_service?: string | null
    /**
     * Optional regex matched against a path-like log attribute when present.
     * @maxLength 1024
     * @nullable
     */
    scope_path_pattern?: string | null
    /** Optional list of predicates over string attributes, e.g. [{"key":"http.route","op":"eq","value":"/api"}]. */
    scope_attribute_filters?: PatchedLogsSamplingRuleApiScopeAttributeFiltersItem[]
    /** Type-specific JSON. For path_drop: object with optional `filter_group` (PropertyGroupFilter shape — AND/OR tree of property predicates evaluated per record) and/or legacy `patterns` (list of regex strings) + `match_attribute_key` (string). When both are present a record is dropped if EITHER matches. Filter group example: `{"type":"AND","values":[{"type":"AND","values":[{"key":"service.name","operator":"exact","value":"api"}]}]}`. Every group in `filter_group` must contain at least one filter — empty groups never match, so the rule would never apply. For severity_sampling: object with `actions` per severity level and optional `always_keep`. For rate_limit: object with EITHER `logs_per_second` (integer 1–1000000, optional `burst_logs` integer ≥ logs_per_second, max 10000000) OR `kb_per_second` (integer 1–1000000 = 1 GB/s, optional `burst_kb` integer ≥ kb_per_second, max 10000000) — not both. Plus optional `filter_group` to narrow which logs the cap applies to. KB-mode charges each log its own uncompressed byte size, matching how billing measures ingested bytes. */
    config?: unknown
    /** Record source the rule filters: `logs` (default) runs in the logs pipeline, `spans` in the traces pipeline. Immutable after creation. Span rules support path_drop and rate_limit only.
     *
     * * `logs` - Logs
     * * `spans` - Spans */
    source?: LogsMetricRuleRecordSourceEnumApi
    /** Incremented on each update for worker cache coherency. */
    readonly version?: number
    readonly created_by?: number
    readonly created_at?: string
    /** @nullable */
    readonly updated_at?: string | null
}

export interface LogsSamplingRuleSimulateResponseApi {
    /** Rough percent of log volume this rule would drop (0–100). Stub until ClickHouse-backed estimate ships. */
    estimated_reduction_pct: number
    /** Human-readable caveats for the estimate. */
    notes: string
}

export interface LogsSamplingRuleReorderApi {
    /** Rule IDs in the desired evaluation order (first element is highest priority / lowest order index). */
    ordered_ids: string[]
}

/**
 * * `none` - No baseline
 * * `previous_period` - Previous period
 * * `previous_day` - Same window a day earlier
 * * `previous_week` - Same window a week earlier
 */
export type LogsCompareModeEnumApi = (typeof LogsCompareModeEnumApi)[keyof typeof LogsCompareModeEnumApi]

export const LogsCompareModeEnumApi = {
    None: 'none',
    PreviousPeriod: 'previous_period',
    PreviousDay: 'previous_day',
    PreviousWeek: 'previous_week',
} as const

export interface _LogsServicesBodyApi {
    /** Date range for the services aggregation. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Restrict the aggregation to these service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies. */
    searchTerm?: string
    /**
     * Case-insensitive substring match on service name, applied before aggregation. Use to reach services beyond the response cap.
     * @maxLength 200
     */
    serviceNameSearch?: string
    /** Property filters for the query. */
    filterGroup?: _LogPropertyFilterApi[]
    /**
     * Deployment environment, matched without case against the first set resource attribute of deployment.environment.name, deployment.environment and env. "(none)" matches logs without one.
     * @maxLength 200
     */
    environment?: string
    /** Baseline window for per-service status: the window just before, the same window a day or a week earlier, or none. Silent services (logs in the baseline, none now) only appear with a baseline.
     *
     * * `none` - No baseline
     * * `previous_period` - Previous period
     * * `previous_day` - Same window a day earlier
     * * `previous_week` - Same window a week earlier */
    compare?: LogsCompareModeEnumApi
}

export interface _LogsServicesRequestApi {
    /** The services aggregation query to execute. */
    query: _LogsServicesBodyApi
    /** Explicit baseline window. Takes precedence over `query.compare`. */
    baselineDateRange?: _DateRangeApi
}

/**
 * * `ok` - OK
 * * `degraded` - Error rate 5% or more
 * * `regressed` - Error rate worse than the baseline
 * * `improved` - Error rate better than the baseline
 * * `recovered` - No longer degraded
 * * `new` - No logs in the baseline
 * * `silent` - Logs stopped
 */
export type LogsServiceStatusEnumApi = (typeof LogsServiceStatusEnumApi)[keyof typeof LogsServiceStatusEnumApi]

export const LogsServiceStatusEnumApi = {
    Ok: 'ok',
    Degraded: 'degraded',
    Regressed: 'regressed',
    Improved: 'improved',
    Recovered: 'recovered',
    New: 'new',
    Silent: 'silent',
} as const

export interface _LogsServiceSeverityBreakdownApi {
    debug: number
    info: number
    warn: number
    error: number
}

export interface _LogsServiceActiveRuleApi {
    rule_id: string
    rule_name: string
    summary_string: string
}

export interface _LogsServiceAggregateApi {
    /** Service name, or "(no value)" / "(no service)" placeholder for unset entries. */
    service_name: string
    /** ok, degraded (error rate of 5% or more), regressed or improved (error rate up or down by 1 pp and 2x), recovered (back under 5%), new (no baseline logs) or silent (baseline logs, none in the window).
     *
     * * `ok` - OK
     * * `degraded` - Error rate 5% or more
     * * `regressed` - Error rate worse than the baseline
     * * `improved` - Error rate better than the baseline
     * * `recovered` - No longer degraded
     * * `new` - No logs in the baseline
     * * `silent` - Logs stopped */
    status?: LogsServiceStatusEnumApi
    /** Short reason for the status, e.g. "error rate 0.4% → 3.1%". */
    reason?: string
    /** Error rate in percent, rounded to 1 decimal. */
    error_rate_pct?: number
    /**
     * Logs in the baseline. Null without one.
     * @nullable
     */
    baseline_log_count?: number | null
    /**
     * Error rate change against the baseline, in percentage points.
     * @nullable
     */
    error_rate_delta_pp?: number | null
    /**
     * Log volume change against the baseline, in percent.
     * @nullable
     */
    log_count_change_pct?: number | null
    /**
     * Latest log time (UTC). From the rollup, and for silent services, the start of the last 5-minute bucket.
     * @nullable
     */
    last_seen?: string | null
    /** Total log entries from this service in the window. */
    log_count: number
    /** Count of logs at severity "error" or "fatal". */
    error_count: number
    /** Pre-computed error_count / log_count, rounded to 4 decimals. Useful for ranking noisy services. */
    error_rate: number
    /** Share of total log volume in the window for this service (0–100). */
    volume_share_pct?: number
    /** Counts by coarse severity bucket (debug, info, warn, error+fatal). */
    severity_breakdown?: _LogsServiceSeverityBreakdownApi
    /** Enabled sampling rules whose scope includes this service. */
    active_rules?: _LogsServiceActiveRuleApi[]
}

export interface _LogsServicesSparklineBucketApi {
    /** Bucket start time (ISO 8601). */
    time: string
    service_name: string
    count: number
}

/**
 * Service rows per status.
 */
export type _LogsServicesSummaryApiStatusCounts = { [key: string]: number }

export interface _LogsServicesSummaryApi {
    /** Number of top services included in the volume_share aggregate (up to 5). */
    top_services_count: number
    /** Combined volume share (percent) of the top services by log_count. */
    top_services_volume_share_pct: number
    /** Service rows per status. */
    status_counts?: _LogsServicesSummaryApiStatusCounts
    /** True when more services matched than `services` holds. */
    truncated?: boolean
}

/**
 * `from` and `to` of the queried window, ISO 8601 UTC.
 */
export type _LogsWindowApiCurrent = { [key: string]: string }

/**
 * `from` and `to` of the baseline. Absent without one.
 */
export type _LogsWindowApiBaseline = { [key: string]: string }

export interface _LogsWindowApi {
    /** `from` and `to` of the queried window, ISO 8601 UTC. */
    current: _LogsWindowApiCurrent
    /** `from` and `to` of the baseline. Absent without one. */
    baseline?: _LogsWindowApiBaseline
    /** Always UTC. */
    timezone: string
}

/**
 * * `rollup` - Rollup
 * * `rollup+raw` - Rollup Raw
 * * `raw` - Raw
 */
export type LogsServicesSourceEnumApi = (typeof LogsServicesSourceEnumApi)[keyof typeof LogsServicesSourceEnumApi]

export const LogsServicesSourceEnumApi = {
    Rollup: 'rollup',
    RollupRaw: 'rollup+raw',
    Raw: 'raw',
} as const

/**
 * Prefilled `query` for that tool.
 */
export type _LogsNextStepApiQuery = { [key: string]: unknown }

/**
 * Prefilled sibling `baselineDateRange` argument, for tools that take one.
 */
export type _LogsNextStepApiBaselineDateRange = { [key: string]: unknown }

export interface _LogsNextStepApi {
    /** MCP tool to call next. */
    tool: string
    /** What the call answers. */
    why: string
    /** Prefilled `query` for that tool. */
    query: _LogsNextStepApiQuery
    /** Prefilled sibling `baselineDateRange` argument, for tools that take one. */
    baselineDateRange?: _LogsNextStepApiBaselineDateRange
}

export interface _LogsServicesResponseApi {
    /** Per-service aggregates, ordered by log_count descending. Capped at 10000 services. */
    services: _LogsServiceAggregateApi[]
    /** Time-bucketed counts broken down by service, for plotting volume over time. Covers only the top 25 services in this response; re-request with `serviceNames` to get sparklines for specific services. */
    sparkline: _LogsServicesSparklineBucketApi[]
    /** True distinct service count for the window and filters, unaffected by the 10000-service cap on `services`. Greater than the length of `services` when the response is truncated. */
    total_services: number
    /** Roll-up stats for the Services tab header. */
    summary?: _LogsServicesSummaryApi
    /** Absolute UTC bounds of the window and the baseline. */
    window?: _LogsWindowApi
    /** rollup: 5-minute rollup only. rollup+raw: rollup plus raw logs at unaligned window edges.
     *
     * * `rollup` - Rollup
     * * `rollup+raw` - Rollup Raw
     * * `raw` - Raw */
    source?: LogsServicesSourceEnumApi
    /** Prefilled follow-up calls for problem services. */
    next?: _LogsNextStepApi[]
}

export interface LogsSigningSecretApi {
    /**
     * Raw secret that a server uses to sign log requests (HMAC). Null until one exists.
     * @nullable
     */
    readonly secret: string | null
    /**
     * When the secret last changed, or null when no secret exists yet.
     * @nullable
     */
    readonly updated_at: string | null
    /**
     * Until when the previous secret stays valid after a rotation, or null when no grace period is active.
     * @nullable
     */
    readonly previous_secret_valid_until: string | null
}

/**
 * * `severity` - severity
 * * `service` - service
 */
export type SparklineBreakdownByEnumApi = (typeof SparklineBreakdownByEnumApi)[keyof typeof SparklineBreakdownByEnumApi]

export const SparklineBreakdownByEnumApi = {
    Severity: 'severity',
    Service: 'service',
} as const

/**
 * * `count` - count
 * * `bytes` - bytes
 */
export type SparklineRankByEnumApi = (typeof SparklineRankByEnumApi)[keyof typeof SparklineRankByEnumApi]

export const SparklineRankByEnumApi = {
    Count: 'count',
    Bytes: 'bytes',
} as const

export interface _LogsSparklineBodyApi {
    /** Date range for the sparkline. Defaults to last hour. */
    dateRange?: _DateRangeApi
    /** Filter by log severity levels. */
    severityLevels?: LogsSeverityLevelEnumApi[]
    /** Filter by service names. */
    serviceNames?: string[]
    /** Full-text search term to filter log bodies. */
    searchTerm?: string
    /** Property filters for the query. Pass a list of filters, which are all combined with AND, or a filter group object with nested AND/OR groups. */
    filterGroup?: LogsFilterGroupInputApi
    /** Break down sparkline by "severity" (default) or "service".
     *
     * * `severity` - severity
     * * `service` - service */
    sparklineBreakdownBy?: SparklineBreakdownByEnumApi
    /** Rank breakdown values by "count" (default) or "bytes" before collapsing the tail into "other".
     *
     * * `count` - count
     * * `bytes` - bytes */
    sparklineRankBy?: SparklineRankByEnumApi
    /** Scope results to one person (UUID or numeric ID). Expanded server-side to the person's distinct IDs and matched against the team's configured distinct-id log attribute keys. */
    personId?: string
    /** Scope results to one session ID. Matched server-side against the team's configured session-id log attribute keys plus the built-in conventions, in both log attributes and resource attributes. */
    sessionId?: string
}

export interface _LogsSparklineRequestApi {
    /** The sparkline query to execute. */
    query: _LogsSparklineBodyApi
}

export interface _LogsSparklineBucketApi {
    /** Bucket start time (ISO 8601). */
    time: string
    /** Severity label when sparklineBreakdownBy="severity". Present only for severity-broken-down sparklines. */
    severity?: string
    /** Service name when sparklineBreakdownBy="service". Present only for service-broken-down sparklines. */
    service?: string
    /** Number of log entries in the bucket. */
    count: number
    /** Sum of uncompressed bytes for the bucket. Present only when sparklineRankBy is "bytes". */
    bytes_uncompressed?: number
}

export interface _LogAttributeValueApi {
    /** Attribute value (used as the identifier). */
    id: string
    /** Display name — currently identical to `id`. */
    name: string
    /** Number of log records with this attribute value, scoped to the current date range, service, and resource filters. */
    count?: number
}

export interface _LogsValuesResponseApi {
    /** Distinct values observed for the requested attribute. */
    results: _LogAttributeValueApi[]
    /** Always false — reserved for future cached-value refresh signalling. */
    refreshing: boolean
}

/**
 * * `timestamp` - timestamp
 * * `level` - level
 * * `source` - source
 * * `trace_id` - trace_id
 * * `span_id` - span_id
 * * `person` - person
 * * `session` - session
 * * `pattern` - pattern
 * * `message` - message
 * * `custom` - custom
 */
export type LogsViewColumnTypeEnumApi = (typeof LogsViewColumnTypeEnumApi)[keyof typeof LogsViewColumnTypeEnumApi]

export const LogsViewColumnTypeEnumApi = {
    Timestamp: 'timestamp',
    Level: 'level',
    Source: 'source',
    TraceId: 'trace_id',
    SpanId: 'span_id',
    Person: 'person',
    Session: 'session',
    Pattern: 'pattern',
    Message: 'message',
    Custom: 'custom',
} as const

export interface LogsViewColumnApi {
    /** Client-generated stable identity for list operations (React keys, reorder). Never interpreted by the server. */
    id: string
    /** Column type. Most built-in types resolve client-side from log row fields; `pattern` and `custom` columns are computed server-side, the latter from `expression`.
     *
     * * `timestamp` - timestamp
     * * `level` - level
     * * `source` - source
     * * `trace_id` - trace_id
     * * `span_id` - span_id
     * * `person` - person
     * * `session` - session
     * * `pattern` - pattern
     * * `message` - message
     * * `custom` - custom */
    type: LogsViewColumnTypeEnumApi
    /** Header label override. Defaults to the built-in type's label, or to the expression for custom columns. */
    name?: string
    /** Only meaningful for `type: custom`: a source-prefixed shorthand (`attributes.<key>`, `resource_attributes.<key>`, `body.<json.path>`) or a scalar HogQL expression, sent verbatim in the logs query's `customColumns`. */
    expression?: string
    /**
     * Column width in pixels (1–2000). Omitted for the default width; ignored for the flex message column.
     * @minimum 1
     * @maximum 2000
     */
    width?: number
}

/**
 * Filter criteria — subset of LogsViewerFilters. May contain severityLevels, serviceNames, searchTerm, filterGroup, dateRange, and other keys.
 */
export type LogsViewApiFilters = { [key: string]: unknown }

export interface LogsViewApi {
    readonly id: string
    readonly short_id: string
    /** @maxLength 400 */
    name: string
    /** Filter criteria — subset of LogsViewerFilters. May contain severityLevels, serviceNames, searchTerm, filterGroup, dateRange, and other keys. */
    filters?: LogsViewApiFilters
    /**
     * Ordered column configuration for the logs table (LogsColumnConfig[]). Order is array index. Null means the view has no column preference and the client renders its default column set. Omitting the field on update leaves the saved configuration unchanged; send null to clear it.
     * @nullable
     */
    columns?: LogsViewColumnApi[] | null
    pinned?: boolean
    readonly created_at: string
    readonly created_by: UserBasicApi
    /** @nullable */
    readonly updated_at: string | null
}

export interface PaginatedLogsViewListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LogsViewApi[]
}

/**
 * Filter criteria — subset of LogsViewerFilters. May contain severityLevels, serviceNames, searchTerm, filterGroup, dateRange, and other keys.
 */
export type PatchedLogsViewApiFilters = { [key: string]: unknown }

export interface PatchedLogsViewApi {
    readonly id?: string
    readonly short_id?: string
    /** @maxLength 400 */
    name?: string
    /** Filter criteria — subset of LogsViewerFilters. May contain severityLevels, serviceNames, searchTerm, filterGroup, dateRange, and other keys. */
    filters?: PatchedLogsViewApiFilters
    /**
     * Ordered column configuration for the logs table (LogsColumnConfig[]). Order is array index. Null means the view has no column preference and the client renders its default column set. Omitting the field on update leaves the saved configuration unchanged; send null to clear it.
     * @nullable
     */
    columns?: LogsViewColumnApi[] | null
    pinned?: boolean
    readonly created_at?: string
    readonly created_by?: UserBasicApi
    /** @nullable */
    readonly updated_at?: string | null
}

export type LogsAlertsListParams = {
    /**
     * Only return log alerts created by the user with this UUID.
     */
    created_by?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LogsAlertsDestinationsSendsListParams = {
    /**
     * HogFunction IDs of one destination group. IDs that are not this alert's are ignored.
     * @minItems 1
     * @maxItems 100
     */
    hog_function_ids: string[]
}

export type LogsAlertsEventsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LogsAttributesRetrieveParams = {
    /**
     * Type of attributes: "log" for log attributes, "resource" for resource attributes. Defaults to "log".
     *
     * * `log` - log
     * * `resource` - resource
     * @minLength 1
     */
    attribute_type?: LogsAttributesRetrieveAttributeType
    /**
     * Date range to search within. Defaults to last hour.
     */
    dateRange?: _DateRangeApi
    /**
     * Start of the range as a top-level parameter. The endpoint ignores it when you send dateRange.
     * @minLength 1
     */
    date_from?: string
    /**
     * End of the range as a top-level parameter. The endpoint ignores it when you send dateRange.
     * @minLength 1
     */
    date_to?: string
    /**
     * Property filters to narrow which logs are scanned for attributes.
     */
    filterGroup?: _LogPropertyFilterApi[]
    /**
     * Comma-separated list of attribute keys. The endpoint returns only keys that exactly match an entry in the list.
     * @minLength 1
     */
    keys?: string
    /**
     * Max results (default: 100)
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Pagination offset (default: 0)
     * @minimum 0
     */
    offset?: number
    /**
     * Search filter for attribute names
     * @minLength 1
     */
    search?: string
    /**
     * When true, the search query also matches attribute values (not just keys). Each result indicates whether it matched on key or value.
     */
    search_values?: boolean
    /**
     * Filter attributes to those appearing in logs from these services.
     */
    serviceNames?: string[]
}

export type LogsAttributesRetrieveAttributeType =
    (typeof LogsAttributesRetrieveAttributeType)[keyof typeof LogsAttributesRetrieveAttributeType]

export const LogsAttributesRetrieveAttributeType = {
    Log: 'log',
    Resource: 'resource',
} as const

export type LogsExportCreate201 = { [key: string]: unknown }

export type LogsHasLogsRetrieve200 = { [key: string]: unknown }

export type LogsMetricRulesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LogsRetentionRulesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LogsRetentionRulesReorderCreateParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type LogsSamplingRulesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Record source whose rules to list or reorder. Defaults to `logs`.
     *
     * * `logs` - Logs
     * * `spans` - Spans
     * @minLength 1
     */
    source?: LogsSamplingRulesListSource
}

export type LogsSamplingRulesListSource = (typeof LogsSamplingRulesListSource)[keyof typeof LogsSamplingRulesListSource]

export const LogsSamplingRulesListSource = {
    Logs: 'logs',
    Spans: 'spans',
} as const

export type LogsSamplingRulesReorderCreateParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Record source whose rules to list or reorder. Defaults to `logs`.
     *
     * * `logs` - Logs
     * * `spans` - Spans
     * @minLength 1
     */
    source?: LogsSamplingRulesReorderCreateSource
}

export type LogsSamplingRulesReorderCreateSource =
    (typeof LogsSamplingRulesReorderCreateSource)[keyof typeof LogsSamplingRulesReorderCreateSource]

export const LogsSamplingRulesReorderCreateSource = {
    Logs: 'logs',
    Spans: 'spans',
} as const

export type LogsValuesRetrieveParams = {
    /**
     * Type of attribute: "log" or "resource". Defaults to "log".
     *
     * * `log` - log
     * * `resource` - resource
     * @minLength 1
     */
    attribute_type?: LogsValuesRetrieveAttributeType
    /**
     * Date range to search within. Defaults to last hour.
     */
    dateRange?: _DateRangeApi
    /**
     * Property filters to narrow which logs are scanned for values.
     */
    filterGroup?: _LogPropertyFilterApi[]
    /**
     * The attribute key to get values for
     * @minLength 1
     */
    key: string
    /**
     * Filter values to those appearing in logs from these services.
     */
    serviceNames?: string[]
    /**
     * Search filter for attribute values. Omit it or pass an empty string to list all values.
     */
    value?: string
}

export type LogsValuesRetrieveAttributeType =
    (typeof LogsValuesRetrieveAttributeType)[keyof typeof LogsValuesRetrieveAttributeType]

export const LogsValuesRetrieveAttributeType = {
    Log: 'log',
    Resource: 'resource',
} as const

export type LogsViewsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type TasksRunsLogsRetrieveParams = {
    /**
     * With tail_bytes, end the window before this entry index, so a client can page back through older turns: pass the X-Log-Offset of the oldest page it holds.
     * @minimum 0
     */
    before?: number
    /**
     * 'chain' returns the run's whole history: the logs of the runs it continues, oldest first, then its own log. 'run' returns only this run's own log. It applies to the full log and to every slice.
     *
     * * `chain` - chain
     * * `run` - run
     * @minLength 1
     */
    scope?: TasksRunsLogsRetrieveScope
    /**
     * With tail_bytes, return every entry from this index to the end, with no preamble, so a client that holds the entries before it can catch up after a disconnect: pass the X-Log-Count of its last read. When those entries are too large, the response holds the latest turns as tail_bytes alone returns them, and X-Log-Offset is greater than start.
     * @minimum 0
     */
    start?: number
    /**
     * Return only the latest turns of the log: the shortest suffix that starts at a user turn and holds at least this many bytes. The X-Log-Offset and X-Log-Count headers give the index of the first tail entry and the size of the full log. The slice starts with X-Log-Preamble earlier entries that still set run state, such as the run start, usage, mode, commands and open permission requests. X-Log-Turns-Before counts the user turns before the slice, so a client numbers turns the way the full log does.
     * @minimum 1
     */
    tail_bytes?: number
    /**
     * 'full' returns every entry as stored. 'thread' drops the duplicate tool response copy in _meta.claudeCode.toolResponse and keeps only its decisionReason and message, for clients that render the conversation. It applies to the full log and to every slice.
     *
     * * `full` - full
     * * `thread` - thread
     * @minLength 1
     */
    view?: TasksRunsLogsRetrieveView
}

export type TasksRunsLogsRetrieveScope = (typeof TasksRunsLogsRetrieveScope)[keyof typeof TasksRunsLogsRetrieveScope]

export const TasksRunsLogsRetrieveScope = {
    Chain: 'chain',
    Run: 'run',
} as const

export type TasksRunsLogsRetrieveView = (typeof TasksRunsLogsRetrieveView)[keyof typeof TasksRunsLogsRetrieveView]

export const TasksRunsLogsRetrieveView = {
    Full: 'full',
    Thread: 'thread',
} as const
