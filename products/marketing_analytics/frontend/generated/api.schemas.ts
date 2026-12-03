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
 * * `setup_tab` - setup_tab
 * * `apply_all_safe` - apply_all_safe
 * * `mcp` - mcp
 */
export type ApplySetupOpsSourceEnumApi = (typeof ApplySetupOpsSourceEnumApi)[keyof typeof ApplySetupOpsSourceEnumApi]

export const ApplySetupOpsSourceEnumApi = {
    SetupTab: 'setup_tab',
    ApplyAllSafe: 'apply_all_safe',
    Mcp: 'mcp',
} as const

export interface ApplySetupOpsApi {
    /** Operations to apply, in order. Send `apply` payloads returned verbatim by setup_plan — never hand-craft one. Navigate-only ops (open_oauth, open_source_wizard, open_settings, fix_platform_urls) are rejected: they describe something a browser or a human does. */
    ops: unknown[]
    /** Where the request came from, recorded in the activity log
     *
     * * `setup_tab` - setup_tab
     * * `apply_all_safe` - apply_all_safe
     * * `mcp` - mcp */
    source?: ApplySetupOpsSourceEnumApi
}

export interface ApplySetupOpsResponseApi {
    /** The operations that were applied */
    applied: unknown[]
    /** Operations that reverse this batch, in the order they should be sent. Computed server-side from the pre-change state — POST them back to undo. */
    undo_ops: unknown[]
    /** The config as it now stands */
    marketing_analytics_config: unknown
}

/**
 * * `search_console` - Search Console
 * * `brand_campaign` - Brand Campaign
 * * `project_name` - Project Name
 */
export type BrandSuggestionSourceEnumApi =
    (typeof BrandSuggestionSourceEnumApi)[keyof typeof BrandSuggestionSourceEnumApi]

export const BrandSuggestionSourceEnumApi = {
    SearchConsole: 'search_console',
    BrandCampaign: 'brand_campaign',
    ProjectName: 'project_name',
} as const

export interface BrandNameSuggestionApi {
    /** Brand name to suggest, as it would be saved. */
    name: string
    /** Where the name comes from: the Search Console domain, the top searches of a campaign named brand or marca, or the project name.
     *
     * * `search_console` - Search Console
     * * `brand_campaign` - Brand Campaign
     * * `project_name` - Project Name */
    origin: BrandSuggestionSourceEnumApi
    /**
     * Share of Google Ads search term spend in the last 30 days whose search contains the name, from 0 to 1. Null without search term spend.
     * @nullable
     */
    search_spend_share: number | null
}

export interface BrandNameSuggestionsResponseApi {
    /** Up to 5 brand names not saved yet, most search spend first. */
    suggestions: BrandNameSuggestionApi[]
}

/**
 * * `EventsNode` - EventsNode
 * * `ActionsNode` - ActionsNode
 * * `DataWarehouseNode` - DataWarehouseNode
 */
export type ConversionGoalKindEnumApi = (typeof ConversionGoalKindEnumApi)[keyof typeof ConversionGoalKindEnumApi]

export const ConversionGoalKindEnumApi = {
    EventsNode: 'EventsNode',
    ActionsNode: 'ActionsNode',
    DataWarehouseNode: 'DataWarehouseNode',
} as const

export interface ConversionGoalSummaryApi {
    /** Id of the goal. Pass this to the explain, update and delete endpoints. */
    conversion_goal_id: string
    /** Display name of the conversion goal */
    name: string
    /** Goal type: EventsNode (PostHog event), ActionsNode (PostHog action), or DataWarehouseNode (external table)
     *
     * * `EventsNode` - EventsNode
     * * `ActionsNode` - ActionsNode
     * * `DataWarehouseNode` - DataWarehouseNode */
    kind: ConversionGoalKindEnumApi
    /** Human-readable target the goal matches (event/action name or table) */
    target_label: string
    /** Count of matching conversion events in the last 30 days */
    last_30d_count: number
    /**
     * Conversions whose utm_source matches a known integration. Null for DataWarehouseNode goals.
     * @nullable
     */
    integrated_count: number | null
    /**
     * Conversions with no utm_source at all (fix by tagging UTMs). Null for DataWarehouseNode goals.
     * @nullable
     */
    events_without_utm_source: number | null
    /**
     * Conversions with a utm_source that matches no integration (fix with custom_source_mappings). Null for DataWarehouseNode goals.
     * @nullable
     */
    events_with_unmatched_utm_source: number | null
    /**
     * Total non-integrated conversions (without + unmatched utm_source). Null for DataWarehouseNode goals.
     * @nullable
     */
    non_integrated_count: number | null
    /**
     * Percentage of conversions that are integrated. Null for DataWarehouseNode goals.
     * @nullable
     */
    integrated_pct: number | null
    /** Whether the goal could not be evaluated (e.g. deleted action) */
    is_misconfigured: boolean
    /**
     * Explanation when is_misconfigured is true
     * @nullable
     */
    misconfig_reason: string | null
    /** True when this 30d count may differ from the dashboard's attribution-windowed number */
    is_approximate: boolean
    /**
     * Explanation when is_approximate is true
     * @nullable
     */
    approximation_reason: string | null
}

export interface ConversionGoalsListResponseApi {
    /** One summary entry per configured conversion goal */
    goals: ConversionGoalSummaryApi[]
    /** The team's configured attribution window in days */
    attribution_window_days: number
    /** The team's attribution model (e.g. last_touch, first_touch, linear) */
    attribution_mode: string
    /** True if any goal is misconfigured */
    has_misconfigured: boolean
}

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

export type BaseMathTypeApi = (typeof BaseMathTypeApi)[keyof typeof BaseMathTypeApi]

export const BaseMathTypeApi = {
    Total: 'total',
    Dau: 'dau',
    WeeklyActive: 'weekly_active',
    MonthlyActive: 'monthly_active',
    UniqueSession: 'unique_session',
    FirstTimeForUser: 'first_time_for_user',
    FirstMatchingEventForUser: 'first_matching_event_for_user',
} as const

export type FunnelMathTypeApi = (typeof FunnelMathTypeApi)[keyof typeof FunnelMathTypeApi]

export const FunnelMathTypeApi = {
    Total: 'total',
    FirstTimeForUser: 'first_time_for_user',
    FirstTimeForUserWithFilters: 'first_time_for_user_with_filters',
} as const

export type PropertyMathTypeApi = (typeof PropertyMathTypeApi)[keyof typeof PropertyMathTypeApi]

export const PropertyMathTypeApi = {
    Avg: 'avg',
    Sum: 'sum',
    Min: 'min',
    Max: 'max',
    Median: 'median',
    P75: 'p75',
    P90: 'p90',
    P95: 'p95',
    P99: 'p99',
} as const

export type CountPerActorMathTypeApi = (typeof CountPerActorMathTypeApi)[keyof typeof CountPerActorMathTypeApi]

export const CountPerActorMathTypeApi = {
    AvgCountPerActor: 'avg_count_per_actor',
    MinCountPerActor: 'min_count_per_actor',
    MaxCountPerActor: 'max_count_per_actor',
    MedianCountPerActor: 'median_count_per_actor',
    P75CountPerActor: 'p75_count_per_actor',
    P90CountPerActor: 'p90_count_per_actor',
    P95CountPerActor: 'p95_count_per_actor',
    P99CountPerActor: 'p99_count_per_actor',
} as const

export type GroupMathTypeApi = (typeof GroupMathTypeApi)[keyof typeof GroupMathTypeApi]

export const GroupMathTypeApi = {
    UniqueGroup: 'unique_group',
    FirstTimeForGroup: 'first_time_for_group',
    FirstMatchingEventForGroup: 'first_matching_event_for_group',
} as const

export type ExperimentMetricMathTypeApi = (typeof ExperimentMetricMathTypeApi)[keyof typeof ExperimentMetricMathTypeApi]

export const ExperimentMetricMathTypeApi = {
    Total: 'total',
    Sum: 'sum',
    UniqueSession: 'unique_session',
    Min: 'min',
    Max: 'max',
    Avg: 'avg',
    Dau: 'dau',
    UniqueGroup: 'unique_group',
    Hogql: 'hogql',
} as const

export type CalendarHeatmapMathTypeApi = (typeof CalendarHeatmapMathTypeApi)[keyof typeof CalendarHeatmapMathTypeApi]

export const CalendarHeatmapMathTypeApi = {
    Total: 'total',
    Dau: 'dau',
} as const

export type MathGroupTypeIndexApi = (typeof MathGroupTypeIndexApi)[keyof typeof MathGroupTypeIndexApi]

export const MathGroupTypeIndexApi = {
    Number0: 0,
    Number1: 1,
    Number2: 2,
    Number3: 3,
    Number4: 4,
} as const

export type CurrencyCodeApi = (typeof CurrencyCodeApi)[keyof typeof CurrencyCodeApi]

export const CurrencyCodeApi = {
    Aed: 'AED',
    Afn: 'AFN',
    All: 'ALL',
    Amd: 'AMD',
    Ang: 'ANG',
    Aoa: 'AOA',
    Ars: 'ARS',
    Aud: 'AUD',
    Awg: 'AWG',
    Azn: 'AZN',
    Bam: 'BAM',
    Bbd: 'BBD',
    Bdt: 'BDT',
    Bgn: 'BGN',
    Bhd: 'BHD',
    Bif: 'BIF',
    Bmd: 'BMD',
    Bnd: 'BND',
    Bob: 'BOB',
    Brl: 'BRL',
    Bsd: 'BSD',
    Btc: 'BTC',
    Btn: 'BTN',
    Bwp: 'BWP',
    Byn: 'BYN',
    Bzd: 'BZD',
    Cad: 'CAD',
    Cdf: 'CDF',
    Chf: 'CHF',
    Clp: 'CLP',
    Cny: 'CNY',
    Cop: 'COP',
    Crc: 'CRC',
    Cve: 'CVE',
    Czk: 'CZK',
    Djf: 'DJF',
    Dkk: 'DKK',
    Dop: 'DOP',
    Dzd: 'DZD',
    Egp: 'EGP',
    Ern: 'ERN',
    Etb: 'ETB',
    Eur: 'EUR',
    Fjd: 'FJD',
    Gbp: 'GBP',
    Gel: 'GEL',
    Ghs: 'GHS',
    Gip: 'GIP',
    Gmd: 'GMD',
    Gnf: 'GNF',
    Gtq: 'GTQ',
    Gyd: 'GYD',
    Hkd: 'HKD',
    Hnl: 'HNL',
    Hrk: 'HRK',
    Htg: 'HTG',
    Huf: 'HUF',
    Idr: 'IDR',
    Ils: 'ILS',
    Inr: 'INR',
    Iqd: 'IQD',
    Irr: 'IRR',
    Isk: 'ISK',
    Jmd: 'JMD',
    Jod: 'JOD',
    Jpy: 'JPY',
    Kes: 'KES',
    Kgs: 'KGS',
    Khr: 'KHR',
    Kmf: 'KMF',
    Krw: 'KRW',
    Kwd: 'KWD',
    Kyd: 'KYD',
    Kzt: 'KZT',
    Lak: 'LAK',
    Lbp: 'LBP',
    Lkr: 'LKR',
    Lrd: 'LRD',
    Ltl: 'LTL',
    Lvl: 'LVL',
    Lsl: 'LSL',
    Lyd: 'LYD',
    Mad: 'MAD',
    Mdl: 'MDL',
    Mga: 'MGA',
    Mkd: 'MKD',
    Mmk: 'MMK',
    Mnt: 'MNT',
    Mop: 'MOP',
    Mru: 'MRU',
    Mtl: 'MTL',
    Mur: 'MUR',
    Mvr: 'MVR',
    Mwk: 'MWK',
    Mxn: 'MXN',
    Myr: 'MYR',
    Mzn: 'MZN',
    Nad: 'NAD',
    Ngn: 'NGN',
    Nio: 'NIO',
    Nok: 'NOK',
    Npr: 'NPR',
    Nzd: 'NZD',
    Omr: 'OMR',
    Pab: 'PAB',
    Pen: 'PEN',
    Pgk: 'PGK',
    Php: 'PHP',
    Pkr: 'PKR',
    Pln: 'PLN',
    Pyg: 'PYG',
    Qar: 'QAR',
    Ron: 'RON',
    Rsd: 'RSD',
    Rub: 'RUB',
    Rwf: 'RWF',
    Sar: 'SAR',
    Sbd: 'SBD',
    Scr: 'SCR',
    Sdg: 'SDG',
    Sek: 'SEK',
    Sgd: 'SGD',
    Srd: 'SRD',
    Ssp: 'SSP',
    Stn: 'STN',
    Syp: 'SYP',
    Szl: 'SZL',
    Thb: 'THB',
    Tjs: 'TJS',
    Tmt: 'TMT',
    Tnd: 'TND',
    Top: 'TOP',
    Try: 'TRY',
    Ttd: 'TTD',
    Twd: 'TWD',
    Tzs: 'TZS',
    Uah: 'UAH',
    Ugx: 'UGX',
    Usd: 'USD',
    Uyu: 'UYU',
    Uzs: 'UZS',
    Ves: 'VES',
    Vnd: 'VND',
    Vuv: 'VUV',
    Wst: 'WST',
    Xaf: 'XAF',
    Xcd: 'XCD',
    Xof: 'XOF',
    Xpf: 'XPF',
    Yer: 'YER',
    Zar: 'ZAR',
    Zmw: 'ZMW',
} as const

export interface RevenueCurrencyPropertyConfigApi {
    property?: string | null
    static?: CurrencyCodeApi | null
}

export type ConversionGoalFilter1ApiResponse = { [key: string]: unknown } | null

export type ConversionGoalFilter1ApiSchemaMap = { [key: string]: string | unknown }

export interface ConversionGoalFilter1Api {
    conversion_goal_id: string
    conversion_goal_name: string
    /** Marks this goal as customer-defining: a conversion here means the person became a customer (e.g. a payment or subscription), not an intermediate step like a sign up. It gates customer-based metrics such as CAC, whose denominator is this goal's conversions — its count, or its unique converters under dau math. That equals new customers only for a once-per-person moment: a repeatable event such as a monthly payment counts every time and understates cost per customer, and dedup under dau is per result row, so someone converting under two sources counts twice at channel level. Defaults to false. */
    counts_as_customer?: boolean | null
    /** Marks this goal as revenue-bearing: the value of a conversion is a monetary amount, not a count or an arbitrary numeric property. It gates revenue metrics such as ROAS and LTV:CAC. The amount itself comes from math_property, and its currency from math_property_revenue_currency, the same shape Revenue analytics uses for revenue events. Independent of counts_as_customer: a purchase is usually both, a trial signup neither. Defaults to false. */
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    /** The event or `null` for all events. */
    event?: string | null
    /** Fixed properties in the query, can't be edited in the interface (e.g. scoping down by person) */
    fixedProperties?:
        | (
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
        | null
    kind?: 'EventsNode'
    limit?: number | null
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    /** Columns to order by */
    orderBy?: string[] | null
    /** Properties configurable in the interface */
    properties?:
        | (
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
        | null
    response?: ConversionGoalFilter1ApiResponse
    schema_map: ConversionGoalFilter1ApiSchemaMap
    /** When true, Google Ads recommendations judge campaigns by this goal's conversions instead of the conversions Google Ads reports. Conversions from every marked goal are added together, so marking two goals the same person completes counts that person twice. Defaults to false. */
    use_in_recommendations?: boolean | null
    /** version of the node, used for schema migrations */
    version?: number | null
}

export type ConversionGoalFilter2ApiResponse = { [key: string]: unknown } | null

export type ConversionGoalFilter2ApiSchemaMap = { [key: string]: string | unknown }

export interface ConversionGoalFilter2Api {
    conversion_goal_id: string
    conversion_goal_name: string
    /** Marks this goal as customer-defining: a conversion here means the person became a customer (e.g. a payment or subscription), not an intermediate step like a sign up. It gates customer-based metrics such as CAC, whose denominator is this goal's conversions — its count, or its unique converters under dau math. That equals new customers only for a once-per-person moment: a repeatable event such as a monthly payment counts every time and understates cost per customer, and dedup under dau is per result row, so someone converting under two sources counts twice at channel level. Defaults to false. */
    counts_as_customer?: boolean | null
    /** Marks this goal as revenue-bearing: the value of a conversion is a monetary amount, not a count or an arbitrary numeric property. It gates revenue metrics such as ROAS and LTV:CAC. The amount itself comes from math_property, and its currency from math_property_revenue_currency, the same shape Revenue analytics uses for revenue events. Independent of counts_as_customer: a purchase is usually both, a trial signup neither. Defaults to false. */
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    /** Fixed properties in the query, can't be edited in the interface (e.g. scoping down by person) */
    fixedProperties?:
        | (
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
        | null
    id: number
    kind?: 'ActionsNode'
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    /** Properties configurable in the interface */
    properties?:
        | (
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
        | null
    response?: ConversionGoalFilter2ApiResponse
    schema_map: ConversionGoalFilter2ApiSchemaMap
    /** When true, Google Ads recommendations judge campaigns by this goal's conversions instead of the conversions Google Ads reports. Conversions from every marked goal are added together, so marking two goals the same person completes counts that person twice. Defaults to false. */
    use_in_recommendations?: boolean | null
    /** version of the node, used for schema migrations */
    version?: number | null
}

export type ConversionGoalFilter3ApiResponse = { [key: string]: unknown } | null

export type ConversionGoalFilter3ApiSchemaMap = { [key: string]: string | unknown }

export interface ConversionGoalFilter3Api {
    conversion_goal_id: string
    conversion_goal_name: string
    /** Marks this goal as customer-defining: a conversion here means the person became a customer (e.g. a payment or subscription), not an intermediate step like a sign up. It gates customer-based metrics such as CAC, whose denominator is this goal's conversions — its count, or its unique converters under dau math. That equals new customers only for a once-per-person moment: a repeatable event such as a monthly payment counts every time and understates cost per customer, and dedup under dau is per result row, so someone converting under two sources counts twice at channel level. Defaults to false. */
    counts_as_customer?: boolean | null
    /** Marks this goal as revenue-bearing: the value of a conversion is a monetary amount, not a count or an arbitrary numeric property. It gates revenue metrics such as ROAS and LTV:CAC. The amount itself comes from math_property, and its currency from math_property_revenue_currency, the same shape Revenue analytics uses for revenue events. Independent of counts_as_customer: a purchase is usually both, a trial signup neither. Defaults to false. */
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    distinct_id_field: string
    dw_source_type?: string | null
    /** Fixed properties in the query, can't be edited in the interface (e.g. scoping down by person) */
    fixedProperties?:
        | (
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
        | null
    id: string
    id_field: string
    kind?: 'DataWarehouseNode'
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    /** Properties configurable in the interface */
    properties?:
        | (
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
        | null
    response?: ConversionGoalFilter3ApiResponse
    schema_map: ConversionGoalFilter3ApiSchemaMap
    table_name: string
    timestamp_field: string
    /** When true, Google Ads recommendations judge campaigns by this goal's conversions instead of the conversions Google Ads reports. Conversions from every marked goal are added together, so marking two goals the same person completes counts that person twice. Defaults to false. */
    use_in_recommendations?: boolean | null
    /** version of the node, used for schema migrations */
    version?: number | null
}

/**
 * Wrapper for OpenAPI schema generation - one goal, in any of the three node shapes.
 */
export type ConversionGoalApi = ConversionGoalFilter1Api | ConversionGoalFilter2Api | ConversionGoalFilter3Api

/**
 * List wrapper for OpenAPI schema generation - the response carries every configured goal.
 */
export type ConversionGoalWrittenListApi = (
    | ConversionGoalFilter1Api
    | ConversionGoalFilter2Api
    | ConversionGoalFilter3Api
)[]

export interface ConversionGoalWriteResponseApi {
    /** The goal as stored after the write */
    goal: ConversionGoalApi
    /** Every configured goal after the write, in display order */
    conversion_goals: ConversionGoalWrittenListApi
}

export type PartialConversionGoalFilter1ApiResponse = { [key: string]: unknown } | null

export type PartialConversionGoalFilter1ApiSchemaMap = { [key: string]: string | unknown } | null

/**
 * ConversionGoalFilter1 with every field optional - the fields you send are merged into the stored goal.
 */
export interface PartialConversionGoalFilter1Api {
    conversion_goal_id?: string | null
    conversion_goal_name?: string | null
    counts_as_customer?: boolean | null
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    event?: string | null
    fixedProperties?:
        | (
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
        | null
    kind?: 'EventsNode' | null
    limit?: number | null
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    orderBy?: string[] | null
    properties?:
        | (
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
        | null
    response?: PartialConversionGoalFilter1ApiResponse
    schema_map?: PartialConversionGoalFilter1ApiSchemaMap
    use_in_recommendations?: boolean | null
    version?: number | null
}

export type PartialConversionGoalFilter2ApiResponse = { [key: string]: unknown } | null

export type PartialConversionGoalFilter2ApiSchemaMap = { [key: string]: string | unknown } | null

/**
 * ConversionGoalFilter2 with every field optional - the fields you send are merged into the stored goal.
 */
export interface PartialConversionGoalFilter2Api {
    conversion_goal_id?: string | null
    conversion_goal_name?: string | null
    counts_as_customer?: boolean | null
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    fixedProperties?:
        | (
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
        | null
    id?: number | null
    kind?: 'ActionsNode' | null
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    properties?:
        | (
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
        | null
    response?: PartialConversionGoalFilter2ApiResponse
    schema_map?: PartialConversionGoalFilter2ApiSchemaMap
    use_in_recommendations?: boolean | null
    version?: number | null
}

export type PartialConversionGoalFilter3ApiResponse = { [key: string]: unknown } | null

export type PartialConversionGoalFilter3ApiSchemaMap = { [key: string]: string | unknown } | null

/**
 * ConversionGoalFilter3 with every field optional - the fields you send are merged into the stored goal.
 */
export interface PartialConversionGoalFilter3Api {
    conversion_goal_id?: string | null
    conversion_goal_name?: string | null
    counts_as_customer?: boolean | null
    counts_as_revenue?: boolean | null
    custom_name?: string | null
    distinct_id_field?: string | null
    dw_source_type?: string | null
    fixedProperties?:
        | (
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
        | null
    id?: string | null
    id_field?: string | null
    kind?: 'DataWarehouseNode' | null
    math?:
        | BaseMathTypeApi
        | FunnelMathTypeApi
        | PropertyMathTypeApi
        | CountPerActorMathTypeApi
        | GroupMathTypeApi
        | ExperimentMetricMathTypeApi
        | CalendarHeatmapMathTypeApi
        | 'hogql'
        | null
    math_group_type_index?: MathGroupTypeIndexApi | null
    math_hogql?: string | null
    math_multiplier?: number | null
    math_property?: string | null
    math_property_revenue_currency?: RevenueCurrencyPropertyConfigApi | null
    math_property_type?: string | null
    name?: string | null
    optionalInFunnel?: boolean | null
    properties?:
        | (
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
        | null
    response?: PartialConversionGoalFilter3ApiResponse
    schema_map?: PartialConversionGoalFilter3ApiSchemaMap
    table_name?: string | null
    timestamp_field?: string | null
    use_in_recommendations?: boolean | null
    version?: number | null
}

export type ConversionGoalPatchApi =
    | PartialConversionGoalFilter1Api
    | PartialConversionGoalFilter2Api
    | PartialConversionGoalFilter3Api

/**
 * Separate from create: the body is a patch, so the documented partial has to type-check.
 */
export interface PatchedConversionGoalUpdateApi {
    /** The fields to change, merged into the stored goal — anything you leave out is kept, and the goal keeps its position in the list. schema_map is merged key by key. The merged result must still match one of the ConversionGoalFilter shapes. Send `kind` only to change the goal's shape, in which case the goal is replaced rather than merged and the whole new shape is required. conversion_goal_id comes from the URL and any value sent is ignored. */
    goal?: ConversionGoalPatchApi
}

export interface ConversionGoalWriteApi {
    /** The conversion goal. Must match one of the ConversionGoalFilter shapes: an events node, an actions node or a data warehouse node. conversion_goal_id is assigned by the server and any value sent is ignored. */
    goal: ConversionGoalApi
}

/**
 * * `pending` - Pending
 * * `running` - Running
 * * `completed` - Completed
 * * `failed` - Failed
 */
export type ZendeskImportJobStatusEnumApi =
    (typeof ZendeskImportJobStatusEnumApi)[keyof typeof ZendeskImportJobStatusEnumApi]

export const ZendeskImportJobStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

export interface ConversionRecommendationRunApi {
    readonly id: string
    readonly status: ZendeskImportJobStatusEnumApi
    readonly lookback_days: number
    readonly date_from: string
    readonly date_to: string
    readonly created_at: string
    /** @nullable */
    readonly completed_at: string | null
    readonly error: string
}

export type IntentEnumApi = (typeof IntentEnumApi)[keyof typeof IntentEnumApi]

export const IntentEnumApi = {
    Conversion: 'conversion',
    Customer: 'customer',
    Revenue: 'revenue',
} as const

export type ConversionCandidateKindEnumApi =
    (typeof ConversionCandidateKindEnumApi)[keyof typeof ConversionCandidateKindEnumApi]

export const ConversionCandidateKindEnumApi = {
    EventsNode: 'EventsNode',
    ActionsNode: 'ActionsNode',
} as const

export interface ConversionCandidateApi {
    source_ref: string
    kind: ConversionCandidateKindEnumApi
    event?: string | null
    action_id?: number | null
    name: string
    description?: string
    count?: number | null
    distinct_users?: number | null
    numeric_properties?: string[]
    property_names?: string[]
    already_configured?: boolean
}

export interface ConversionRecommendationApi {
    source_ref: string
    name: string
    reason: string
    intent: IntentEnumApi
    questions: string[]
    candidate: ConversionCandidateApi
    /** Observed numeric property proposed for revenue. Confirm its units and currency. */
    amount_property?: string | null
}

export interface ConversionRecommendationResultsApi {
    recommendations?: ConversionRecommendationApi[]
    limitations?: string[]
}

export interface ConversionRecommendationStateApi {
    /**
     * Why this user cannot start an analysis, or null when generation is available.
     * @nullable
     */
    generation_disabled_reason: string | null
    /** Latest analysis, including its actual state and observation period. */
    latest_run: ConversionRecommendationRunApi | null
    /** Completed analysis that supplied the visible recommendations. Previous results remain available during an update or failure. */
    result_run: ConversionRecommendationRunApi | null
    /** Suggested event or action goals with source evidence and business questions. Configure reviewed goals with the existing editor. */
    results: ConversionRecommendationResultsApi
    /** Whether this user can request or initialize project recommendations. */
    can_generate: boolean
}

export interface ConversionRecommendationStartApi {
    /** False starts the first 30-day analysis once. True requests a new 14-day analysis; use only after an explicit user request. */
    refresh?: boolean
}

export interface CompareFilterApi {
    /** Whether to compare the current date range to a previous date range. */
    compare?: boolean | null
    /** The date range to compare to. The value is a relative date. Examples of relative dates are: `-1y` for 1 year ago, `-14m` for 14 months ago, `-100w` for 100 weeks ago, `-14d` for 14 days ago, `-30h` for 30 hours ago. */
    compare_to?: string | null
}

export interface ActionConversionGoalApi {
    actionId: number
    properties?:
        | (EventPropertyFilterApi | PersonPropertyFilterApi | SessionPropertyFilterApi | CohortPropertyFilterApi)[]
        | null
}

export interface CustomEventConversionGoalApi {
    customEventName: string
    properties?:
        | (EventPropertyFilterApi | PersonPropertyFilterApi | SessionPropertyFilterApi | CohortPropertyFilterApi)[]
        | null
}

export type DaysOfWeekEnumApi = (typeof DaysOfWeekEnumApi)[keyof typeof DaysOfWeekEnumApi]

export const DaysOfWeekEnumApi = {
    Number1: 1,
    Number2: 2,
    Number3: 3,
    Number4: 4,
    Number5: 5,
    Number6: 6,
    Number7: 7,
} as const

export interface DateRangeApi {
    /** Start of the date range. Accepts ISO 8601 timestamps (e.g., 2024-01-15T00:00:00Z) or relative formats: -7d (7 days ago), -2w (2 weeks ago), -1m (1 month ago),
     * -1h (1 hour ago), -1mStart (start of last month), -1yStart (start of last year). */
    date_from?: string | null
    /** End of the date range. Same format as date_from. Omit or null for "now". A calendar day without a time (2024-01-15) is inclusive: it rounds to the last moment of that day in the project timezone, unless explicitDate is set. */
    date_to?: string | null
    /** Restrict the query to events occurring on these ISO days of week (1=Monday to 7=Sunday), evaluated in the project timezone. Omit or empty for all days. Only applied by insight queries. */
    daysOfWeek?: DaysOfWeekEnumApi[] | null
    /** Exclude the current, still-collecting period by clipping date_to to the end of the last complete interval (evaluated in the project timezone). No-op when the range contains no complete interval. Only applied by insight queries. */
    excludeIncompletePeriods?: boolean | null
    /** Whether the date_from and date_to should be used verbatim. Disables rounding to the start and end of period. */
    explicitDate?: boolean | null
}

export type MarketingAnalyticsDrillDownLevelApi =
    (typeof MarketingAnalyticsDrillDownLevelApi)[keyof typeof MarketingAnalyticsDrillDownLevelApi]

export const MarketingAnalyticsDrillDownLevelApi = {
    Channel: 'channel',
    ChannelSource: 'channel_source',
    Source: 'source',
    Campaign: 'campaign',
    AdGroup: 'ad_group',
    Ad: 'ad',
    Medium: 'medium',
    Content: 'content',
    Term: 'term',
} as const

export interface IntegrationFilterApi {
    /** Keep rows that no integration reports cost for, such as organic, email or an unmapped source. Defaults to true. */
    includeNonIntegrated?: boolean | null
    /** Selected integration source IDs to filter by (e.g., table IDs or source map IDs) */
    integrationSourceIds?: string[] | null
}

export type IntervalTypeApi = (typeof IntervalTypeApi)[keyof typeof IntervalTypeApi]

export const IntervalTypeApi = {
    Second: 'second',
    Minute: 'minute',
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
    Month: 'month',
    Quarter: 'quarter',
    Year: 'year',
} as const

export type BounceRatePageViewModeApi = (typeof BounceRatePageViewModeApi)[keyof typeof BounceRatePageViewModeApi]

export const BounceRatePageViewModeApi = {
    CountPageviews: 'count_pageviews',
    UniqUrls: 'uniq_urls',
    UniqPageScreenAutocaptures: 'uniq_page_screen_autocaptures',
} as const

export type FilterLogicalOperatorApi = (typeof FilterLogicalOperatorApi)[keyof typeof FilterLogicalOperatorApi]

export const FilterLogicalOperatorApi = {
    And: 'AND',
    Or: 'OR',
} as const

export type CustomBotFieldApi = (typeof CustomBotFieldApi)[keyof typeof CustomBotFieldApi]

export const CustomBotFieldApi = {
    RawUserAgent: '$raw_user_agent',
    Ip: '$ip',
    Lib: '$lib',
    Host: '$host',
    Pathname: '$pathname',
    CurrentUrl: '$current_url',
    Browser: '$browser',
    Os: '$os',
    BrowserLanguage: '$browser_language',
    ScreenWidth: '$screen_width',
    ScreenHeight: '$screen_height',
    GeoipCountryCode: '$geoip_country_code',
    Referrer: '$referrer',
    ReferringDomain: '$referring_domain',
} as const

export type CustomBotMatcherApi = (typeof CustomBotMatcherApi)[keyof typeof CustomBotMatcherApi]

export const CustomBotMatcherApi = {
    Contains: 'contains',
    Regex: 'regex',
    Exact: 'exact',
    Cidr: 'cidr',
} as const

export interface CustomBotConditionApi {
    id: string
    /** The event property this condition reads. */
    key: CustomBotFieldApi
    matcher: CustomBotMatcherApi
    /** Matched against the property named by `key`. */
    pattern: string
}

export interface CustomBotRuleApi {
    /** Reported by `$virt_traffic_category`. Defaults to `custom`. */
    category?: string | null
    /** Whether every condition must match (AND) or any one of them (OR). */
    combiner: FilterLogicalOperatorApi
    id: string
    items: CustomBotConditionApi[]
    /** Reported by `$virt_bot_name` and `$virt_bot_operator` when the rule matches. */
    name: string
}

export type CustomChannelFieldApi = (typeof CustomChannelFieldApi)[keyof typeof CustomChannelFieldApi]

export const CustomChannelFieldApi = {
    UtmSource: 'utm_source',
    UtmMedium: 'utm_medium',
    UtmCampaign: 'utm_campaign',
    ReferringDomain: 'referring_domain',
    Url: 'url',
    Pathname: 'pathname',
    Hostname: 'hostname',
} as const

export type CustomChannelOperatorApi = (typeof CustomChannelOperatorApi)[keyof typeof CustomChannelOperatorApi]

export const CustomChannelOperatorApi = {
    Exact: 'exact',
    IsNot: 'is_not',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
    Icontains: 'icontains',
    NotIcontains: 'not_icontains',
    Regex: 'regex',
    NotRegex: 'not_regex',
} as const

export interface CustomChannelConditionApi {
    id: string
    key: CustomChannelFieldApi
    op: CustomChannelOperatorApi
    value?: string | string[] | null
}

export interface CustomChannelRuleApi {
    channel_type: string
    combiner: FilterLogicalOperatorApi
    id: string
    items: CustomChannelConditionApi[]
}

export interface DataWarehouseEventsModifierApi {
    distinct_id_field: string
    id_field: string
    table_name: string
    timestamp_field: string
}

export type InCohortViaApi = (typeof InCohortViaApi)[keyof typeof InCohortViaApi]

export const InCohortViaApi = {
    Auto: 'auto',
    Leftjoin: 'leftjoin',
    Subquery: 'subquery',
    LeftjoinConjoined: 'leftjoin_conjoined',
} as const

export type InlineCohortCalculationApi = (typeof InlineCohortCalculationApi)[keyof typeof InlineCohortCalculationApi]

export const InlineCohortCalculationApi = {
    Off: 'off',
    Auto: 'auto',
    Always: 'always',
} as const

export type MaterializationModeApi = (typeof MaterializationModeApi)[keyof typeof MaterializationModeApi]

export const MaterializationModeApi = {
    Auto: 'auto',
    LegacyNullAsString: 'legacy_null_as_string',
    LegacyNullAsNull: 'legacy_null_as_null',
    Disabled: 'disabled',
} as const

export type MaterializedColumnsOptimizationModeApi =
    (typeof MaterializedColumnsOptimizationModeApi)[keyof typeof MaterializedColumnsOptimizationModeApi]

export const MaterializedColumnsOptimizationModeApi = {
    Disabled: 'disabled',
    Optimized: 'optimized',
} as const

export type ParserModeApi = (typeof ParserModeApi)[keyof typeof ParserModeApi]

export const ParserModeApi = {
    CppOnly: 'cpp_only',
    CppWithRustShadow: 'cpp_with_rust_shadow',
    CppWithRustPyShadow: 'cpp_with_rust_py_shadow',
    RustWithCppShadow: 'rust_with_cpp_shadow',
    RustOnly: 'rust_only',
    RustPyOnly: 'rust_py_only',
    RustPyWithCppShadow: 'rust_py_with_cpp_shadow',
} as const

export type PersonsArgMaxVersionApi = (typeof PersonsArgMaxVersionApi)[keyof typeof PersonsArgMaxVersionApi]

export const PersonsArgMaxVersionApi = {
    Auto: 'auto',
    V1: 'v1',
    V2: 'v2',
} as const

export type PersonsJoinModeApi = (typeof PersonsJoinModeApi)[keyof typeof PersonsJoinModeApi]

export const PersonsJoinModeApi = {
    Inner: 'inner',
    Left: 'left',
} as const

export type PersonsOnEventsModeApi = (typeof PersonsOnEventsModeApi)[keyof typeof PersonsOnEventsModeApi]

export const PersonsOnEventsModeApi = {
    Disabled: 'disabled',
    PersonIdNoOverridePropertiesOnEvents: 'person_id_no_override_properties_on_events',
    PersonIdOverridePropertiesOnEvents: 'person_id_override_properties_on_events',
    PersonIdOverridePropertiesJoined: 'person_id_override_properties_joined',
} as const

export type PropertyGroupsModeApi = (typeof PropertyGroupsModeApi)[keyof typeof PropertyGroupsModeApi]

export const PropertyGroupsModeApi = {
    Enabled: 'enabled',
    Disabled: 'disabled',
    Optimized: 'optimized',
} as const

export type SessionTableVersionApi = (typeof SessionTableVersionApi)[keyof typeof SessionTableVersionApi]

export const SessionTableVersionApi = {
    Auto: 'auto',
    V1: 'v1',
    V2: 'v2',
    V3: 'v3',
} as const

export type SessionsV2JoinModeApi = (typeof SessionsV2JoinModeApi)[keyof typeof SessionsV2JoinModeApi]

export const SessionsV2JoinModeApi = {
    String: 'string',
    Uuid: 'uuid',
} as const

export interface HogQLQueryModifiersApi {
    bounceRateDurationSeconds?: number | null
    bounceRatePageViewMode?: BounceRatePageViewModeApi | null
    convertToProjectTimezone?: boolean | null
    /** Do not treat a missing user agent as automation on cookieless events. Positive bot signals and custom project rules still apply. Resolved server-side; not intended to be set by clients. */
    cookielessTrafficIsRegular?: boolean | null
    customBotDefinitions?: CustomBotRuleApi[] | null
    customChannelTypeRules?: CustomChannelRuleApi[] | null
    dataWarehouseEventsModifiers?: DataWarehouseEventsModifierApi[] | null
    debug?: boolean | null
    /** If these are provided, the query will fail if these skip indexes are not used */
    forceClickhouseDataSkippingIndexes?: string[] | null
    formatCsvAllowDoubleQuotes?: boolean | null
    inCohortVia?: InCohortViaApi | null
    inlineCohortCalculation?: InlineCohortCalculationApi | null
    materializationMode?: MaterializationModeApi | null
    /** Reuse eligible bounded event aggregates within one query execution. When unset, the server may enable it via the cloud feature flag. */
    materializeRepeatedCTEs?: boolean | null
    materializedColumnsOptimizationMode?: MaterializedColumnsOptimizationModeApi | null
    /** Merge sibling aggregating LEFT JOINs over federated Postgres tables into one UNION ALL join, so their scans overlap */
    mergeFederatedAggregateJoins?: boolean | null
    /** Replace negated person-property filters in the WHERE of an `events` query (such as `email not_icontains`) with `person_id NOT IN (SELECT id FROM persons WHERE <the filters fail>)`, so the query no longer joins every person. Applies only when every filtered person property has a materialized column, nothing else in the query reads that persons join, and the join would be a LEFT JOIN. */
    negatedPersonFiltersNotIn?: boolean | null
    /** Move eligible non-nullable equality filters from CROSS JOIN queries into ALL INNER JOIN constraints */
    optimizeCrossJoins?: boolean | null
    optimizeJoinedFilters?: boolean | null
    optimizeProjections?: boolean | null
    /** HogQL parser backend; absent → `rust_py_with_cpp_shadow` (rust-py is primary, cpp runs as a sampled shadow). `*_shadow` modes return the primary result and sample-compare against the other parser, reporting divergences without failing the request. The `rust_py_*` modes drive the same hand-rolled Rust parser as `rust_*` but build `posthog.hogql.ast` dataclass instances directly via PyO3, skipping the JSON round-trip. */
    parserMode?: ParserModeApi | null
    /** Push an `id IN (SELECT person_id FROM <left table> WHERE …)` predicate into the joined persons subquery, so the latest-version lookup only reads persons that the outer query's left-table filters can reach. Applies only to a persons join from the query's own FROM table. Unset, it applies to a persons join from `posthog.flag_evaluations` or from the union of events and flag_evaluations, and to no other join. */
    personIdPushdown?: boolean | null
    personsArgMaxVersion?: PersonsArgMaxVersionApi | null
    personsJoinMode?: PersonsJoinModeApi | null
    personsOnEventsMode?: PersonsOnEventsModeApi | null
    propertyGroupsMode?: PropertyGroupsModeApi | null
    pushDownPredicates?: boolean | null
    s3TableUseInvalidColumns?: boolean | null
    /** Filter the sessions join of an events query by its session property filters and run it as a `GLOBAL LEFT JOIN`, so the sessions are read once instead of once per events shard. Applies only when every session filter is an equality or `IN` against non-empty strings, which are false for an event with no matching session. */
    sessionFilterGlobalJoin?: boolean | null
    /** Push a `session_id_v7 IN (SELECT … FROM events WHERE …)` predicate into the raw_sessions subquery to limit aggregation to sessions that participate in the outer events filter. */
    sessionIdPushdown?: boolean | null
    /** Pre-filter raw_sessions aggregation by `session_id_v7 IN (cheap pre-aggregation that only materializes the columns referenced by the outer-WHERE session predicate)`. Useful when the breakdown/SELECT pulls in many session columns (e.g. `$channel_type`) but the filter only references one (e.g. `$entry_current_url`). */
    sessionPropertyPreAggregation?: boolean | null
    sessionTableVersion?: SessionTableVersionApi | null
    /** Padding, in minutes, on each side of the event time range when it filters the sessions table by session start. Defaults to 3 days. It can only narrow the range: values above the default are ignored. Lower it only for a query that keeps just the sessions that start inside its own time range. */
    sessionTimestampBufferMinutes?: number | null
    sessionsV2JoinMode?: SessionsV2JoinModeApi | null
    timings?: boolean | null
    /** Remove provably redundant casts and nullability wrappers (e.g. `toString(String)`, `assumeNotNull(non_nullable)`, dead `ifNull` fallbacks) using inferred expression types */
    typeAwareCastSimplification?: boolean | null
    useMaterializedViews?: boolean | null
    /** Read events from the native JSON events table (`true`) or the legacy events table (`false`). When unset, a staff person's tab switch or `ph_new_events_schema` cookie applies, then the project. A project reads the native table once PostHog has moved it there. Before that, it can opt in early by storing `true` here in its project settings. A stored `false` is ignored. */
    useNewEventsSchema?: boolean | null
    usePreaggregatedIntermediateResults?: boolean | null
    /** Try to automatically convert HogQL queries to use preaggregated tables at the AST level * */
    usePreaggregatedTableTransforms?: boolean | null
    useWebAnalyticsPreAggregatedTables?: boolean | null
    /** Serve filters on the stored session-entry attribution properties (`$channel_type`, `$entry_utm_*`, `$entry_referring_domain`) by recomputing the value from the session's first pageview. Resolved server-side; not intended to be set by clients. */
    webAnalyticsFirstPageviewFilters?: boolean | null
}

export type MarketingAnalyticsOrderByEnumApi =
    (typeof MarketingAnalyticsOrderByEnumApi)[keyof typeof MarketingAnalyticsOrderByEnumApi]

export const MarketingAnalyticsOrderByEnumApi = {
    Asc: 'ASC',
    Desc: 'DESC',
} as const

export interface ClickhouseQueryProgressApi {
    active_cpu_time: number
    bytes_read: number
    estimated_rows_total: number
    rows_read: number
    time_elapsed: number
}

export type QueryScanFixLocationApi = (typeof QueryScanFixLocationApi)[keyof typeof QueryScanFixLocationApi]

export const QueryScanFixLocationApi = {
    Query: 'query',
    Subquery: 'subquery',
    View: 'view',
    InsightDateRange: 'insight_date_range',
    DashboardDateFilter: 'dashboard_date_filter',
} as const

export type QueryScanFindingKindApi = (typeof QueryScanFindingKindApi)[keyof typeof QueryScanFindingKindApi]

export const QueryScanFindingKindApi = {
    NoEventFilter: 'no_event_filter',
    NoStartDate: 'no_start_date',
    PersonsJoin: 'persons_join',
    RepeatedCteExpansion: 'repeated_cte_expansion',
    CrossJoinEquality: 'cross_join_equality',
    DateArraysBeforeBreakdownLimit: 'date_arrays_before_breakdown_limit',
} as const

export interface QueryScanWarningApi {
    /** Whether the person can change the query so it reads less and still answers the same question. Surfaces show the full advice and "Fix with AI" only when a finding is actionable. */
    actionable: boolean
    /** True when the query reads this much on purpose, so reading less would change the answer. Absent means no. */
    by_design?: boolean | null
    /** A label for what in the query text kept the read wide, such as `in_or`. Only analytics and the assistant read it, and the labels can change. */
    cause?: string | null
    /** The one fact the finding rests on. */
    evidence?: string | null
    /** What "Fix with AI" and the assistant are told to do. */
    fix: string
    /** Where the change goes. Absent means the query itself. */
    fix_location?: QueryScanFixLocationApi | null
    kind: QueryScanFindingKindApi
    /** Shown to the person: what happened and what to do. */
    message: string
}

export interface QueryScanAnalysisApi {
    /** The message the Fix with AI button sends to the assistant. Absent when no finding can be fixed in the query. */
    assistant_prompt?: string | null
    /** Every finding, fixable or not. Empty when the analysis found none. */
    findings: QueryScanWarningApi[]
    /** How much of all the project's events the query read, 0 to 1. */
    project_share?: number | null
    /** How much of the project's events in the query's date range the query read, 0 to 1. */
    range_share?: number | null
}

export interface QueryScanSummaryApi {
    /** The stored analysis, put on the response when it is served. Absent while the analysis runs, and when none was requested. */
    analysis?: QueryScanAnalysisApi | null
    /** True when the run asked for an analysis, or found one stored. While `analysis` is absent, poll `GET /query/scan/{cache_key}` for it. */
    analysis_requested?: boolean | null
    /** ClickHouse time for the last fresh run, summed over its ClickHouse queries. */
    duration_ms: number
    /** True when ClickHouse stopped the run instead of finishing it. */
    killed?: boolean | null
    /** Rows ClickHouse read for the last fresh run, all tables included. */
    rows_read: number
}

export interface QueryStatusApi {
    budget_remaining_bytes?: number | null
    bytes_read?: number | null
    /** Cache key of the run that failed, so clients can ask for its query scan. */
    cache_key?: string | null
    /** Whether the query is still running. Will be true if the query is complete, even if it errored. Either result or error will be set. */
    complete?: boolean | null
    dashboard_id?: number | null
    /** When did the query execution task finish (whether successfully or not). */
    end_time?: string | null
    /** If the query failed, this will be set to true. More information can be found in the error_message field. */
    error?: boolean | null
    /** Stable machine-readable code for the error, when known: the DRF exception code, the ClickHouse error name, the HogQL error code, or `unhandled_<exception class>` for a failure that no handler classified. */
    error_code?: string | null
    error_message?: string | null
    expiration_time?: string | null
    id: string
    insight_id?: number | null
    labels?: string[] | null
    /** When was the query execution task picked up by a worker. */
    pickup_time?: string | null
    /** ONLY async queries use QueryStatus. */
    query_async?: true
    query_progress?: ClickhouseQueryProgressApi | null
    query_scan?: QueryScanSummaryApi | null
    results?: unknown
    /** When was query execution task enqueued. */
    start_time?: string | null
    task_id?: string | null
    team_id: number
}

export interface ResolvedDateRangeResponseApi {
    date_from: string
    date_to: string
    /** The earliest timestamp the query reads, when only its first interval depends on rows from before date_from. Lifecycle sets it to the start of the interval before the range. */
    read_from?: string | null
}

export type WebAnalyticsItemKindApi = (typeof WebAnalyticsItemKindApi)[keyof typeof WebAnalyticsItemKindApi]

export const WebAnalyticsItemKindApi = {
    Unit: 'unit',
    DurationS: 'duration_s',
    Percentage: 'percentage',
    Currency: 'currency',
} as const

export interface MarketingAnalyticsItemApi {
    changeFromPreviousPct?: number | null
    hasComparison?: boolean | null
    isIncreaseBad?: boolean | null
    key: string
    kind: WebAnalyticsItemKindApi
    previous?: number | string | null
    value?: number | string | null
}

export interface SamplingRateApi {
    denominator?: number | null
    numerator: number
}

export interface QueryTimingApi {
    /** Key. Shortened to 'k' to save on data. */
    k: string
    /** Time in seconds. Shortened to 't' to save on data. */
    t: number
}

export interface DataWarehouseSourceUsageApi {
    /** ExternalDataSource id */
    id: string
    /** Connector type of the source (e.g. Stripe, Postgres), if known */
    source_type?: string | null
    /** Warehouse table name that was referenced */
    table_name: string
    /** Whether the query read a history table of this source */
    uses_history_table?: boolean | null
}

export type WarehouseSuggestionNoteKindApi =
    (typeof WarehouseSuggestionNoteKindApi)[keyof typeof WarehouseSuggestionNoteKindApi]

export const WarehouseSuggestionNoteKindApi = {
    Materialize: 'materialize',
    Unmaterialize: 'unmaterialize',
} as const

export interface WarehouseSuggestionNoteApi {
    /** Whether this user can edit the view, which accepting the suggestion needs. */
    can_act: boolean
    /** The suggestion id to pass to `warehouse-suggestions-get`, `-accept-prepare` or `-dismiss`. */
    id: string
    /** What the suggestion proposes. */
    kind: WarehouseSuggestionNoteKindApi
    /** Plain-language note for the person, with the next step. */
    message: string
    /** Absolute link to the view's page in Models. */
    url: string
    /** The view's current name. */
    view_name: string
}

export interface DataWarehouseSyncWarningApi {
    /** True when the last sync is still within the table's sync interval, so the data is current and the warning only says it will stop updating (a sync paused recently). False or absent when the data is out of date. */
    data_is_current?: boolean | null
    /** Human-readable warning shown to the user */
    message: string
    /** Name of the ExternalDataSchema responsible for syncing the table */
    schema_name: string
    /** ID of the ExternalDataSource, used to link to its management page. Null for self-managed tables. */
    source_id?: string | null
    /** Source type, e.g. "Stripe", "Hubspot" */
    source_type: string
    /** Sync status that triggered the warning, e.g. "Failed", "Paused", "BillingLimitReached" */
    status: string
    /** Name of the warehouse table the warning refers to */
    table_name: string
    /** Tells warning kinds apart in the shared `warnings` list */
    type?: 'warehouse_sync'
}

export interface AccessControlFilterWarningApi {
    /** Human-readable warning shown to the user */
    message: string
    /** Resource types the user has access restrictions on, referenced by the query, e.g. ["insight", "dashboard"] */
    resources: string[]
    /** Tells warning kinds apart in the shared `warnings` list */
    type?: 'access_control'
}

export interface BreakdownNotAppliedWarningApi {
    /** Human-readable warning shown to the user */
    message: string
    /** Tells warning kinds apart in the shared `warnings` list */
    type?: 'breakdown_not_applied'
}

export interface MarketingAnalyticsTableQueryResponseApi {
    columns?: unknown[] | null
    /** ISO timestamp of the oldest precompute window backing this result. */
    dataComputedAt?: string | null
    /** Query error. Returned only if 'explain' or `modifiers.debug` is true. Throws an error otherwise. */
    error?: string | null
    hasMore?: boolean | null
    /** Generated HogQL query. */
    hogql?: string | null
    /** ISO timestamp of when the numbers for the most recent day in the range were computed, at this time or later. It is the oldest stamp among the precompute windows that hold that day, across costs and conversion goals. Unset when no precompute was read or a window has no stamp. */
    latestDayComputedAt?: string | null
    limit?: number | null
    /** Modifiers used when performing the query */
    modifiers?: HogQLQueryModifiersApi | null
    offset?: number | null
    /** True when a conversion goal's precompute has not been warmed for this window yet — the UI shows a "computing" state rather than empty results. Marketing analytics serves exclusively from precompute. */
    precomputeNotReady?: boolean | null
    /** Query status indicates whether next to the provided data, a query is still running. */
    query_status?: QueryStatusApi | null
    /** The resolved previous/comparison period date range, when comparing against another period */
    resolved_compare_date_range?: ResolvedDateRangeResponseApi | null
    /** The date range used for the query */
    resolved_date_range?: ResolvedDateRangeResponseApi | null
    results: MarketingAnalyticsItemApi[][]
    samplingRate?: SamplingRateApi | null
    /** Measured timings for different parts of the query generation process */
    timings?: QueryTimingApi[] | null
    types?: unknown[] | null
    /** Connector-synced data warehouse sources referenced by this query, if any. */
    used_data_warehouse_sources?: DataWarehouseSourceUsageApi[] | null
    /** Open warehouse suggestions about views this query read. Set only on fresh runs for agent callers; absent when not evaluated, empty when evaluated and none apply. */
    warehouse_suggestions?: WarehouseSuggestionNoteApi[] | null
    /** Warnings about data warehouse sources referenced by the query whose latest sync failed, is paused, hit a billing limit, or is otherwise stale. Results may not reflect current source data. Accumulated across every HogQL execution that contributes to this response — so insights backed by warehouse tables (Trends, Funnels, etc.) receive the same warnings as raw HogQL queries. Also carries access control warnings when a system-table query filters out objects the user can't access, and a breakdown warning when the query ran without its requested breakdown. */
    warnings?: (DataWarehouseSyncWarningApi | AccessControlFilterWarningApi | BreakdownNotAppliedWarningApi)[] | null
}

export interface WebAnalyticsSamplingApi {
    enabled?: boolean | null
    forceSamplingRate?: SamplingRateApi | null
}

export interface QueryLogTagsApi {
    /** Name of the query, preferably unique. For example web_analytics_vitals */
    name?: string | null
    /** Short id of the saved Web analytics filter preset this query was run under, if any. */
    presetId?: string | null
    /** Product responsible for this query. Use string, there's no need to churn the Schema when we add a new product * */
    productKey?: string | null
    /** Scene where this query is shown in the UI. Use string, there's no need to churn the Schema when we add a new Scene * */
    scene?: string | null
}

export interface WebAnalyticsQueryModifiersApi {
    /** Serve web overview and stats table queries from the dimensional precompute tables when they hold ready data for the whole date range. Falls back to the normal path otherwise. */
    useDimensionalTables?: boolean | null
    /** Serve the Page, Entry page and Exit page breakdowns from the dimensional tables by first picking the paths with the most views, then computing the metrics for those paths only. Unset, a per-project flag decides. */
    useDimensionalTopKPaths?: boolean | null
}

export interface MarketingAnalyticsTableQueryApi {
    /** Groups aggregation - not used in Web Analytics but required for type compatibility */
    aggregation_group_type_index?: number | null
    /** Compare to date range */
    compareFilter?: CompareFilterApi | null
    conversionGoal?: ActionConversionGoalApi | CustomEventConversionGoalApi | null
    /** Colors used in the insight's visualization - not used in Web Analytics but required for type compatibility */
    dataColorTheme?: number | null
    dateRange?: DateRangeApi | null
    doPathCleaning?: boolean | null
    /** Draft conversion goal that can be set in the UI without saving */
    draftConversionGoal?: ConversionGoalFilter1Api | ConversionGoalFilter2Api | ConversionGoalFilter3Api | null
    /** Drill-down hierarchy level: channel, source, or campaign (default) */
    drillDownLevel?: MarketingAnalyticsDrillDownLevelApi | null
    /** Filter test accounts */
    filterTestAccounts?: boolean | null
    includeRevenue?: boolean | null
    /** Filter by integration type */
    integrationFilter?: IntegrationFilterApi | null
    /** Interval for date range calculation (affects date_to rounding for hour vs day ranges) */
    interval?: IntervalTypeApi | null
    kind?: 'MarketingAnalyticsTableQuery'
    /** Number of rows to return */
    limit?: number | null
    /** Modifiers used when performing the query */
    modifiers?: HogQLQueryModifiersApi | null
    /** Number of rows to skip before returning rows */
    offset?: number | null
    /** Columns to order by - similar to EventsQuery format */
    orderBy?: (string | MarketingAnalyticsOrderByEnumApi)[][] | null
    properties: (
        | EventPropertyFilterApi
        | PersonPropertyFilterApi
        | SessionPropertyFilterApi
        | CohortPropertyFilterApi
    )[]
    response?: MarketingAnalyticsTableQueryResponseApi | null
    sampling?: WebAnalyticsSamplingApi | null
    /** Sampling rate */
    samplingFactor?: number | null
    /** Return a limited set of data. Will use default columns if empty. */
    select?: string[] | null
    tags?: QueryLogTagsApi | null
    useSessionsTable?: boolean | null
    /** version of the node, used for schema migrations */
    version?: number | null
    /** Per-request switches for how web analytics serves this query. */
    webQueryModifiers?: WebAnalyticsQueryModifiersApi | null
}

export interface ConversionRecordingsRequestApi {
    /** A unique query ID for tracing this request in query logs. */
    client_query_id?: string
    /** The table query whose conversion cell was selected. */
    source: MarketingAnalyticsTableQueryApi
    /** The selected conversion goal ID. */
    goal_id: string
    /** The displayed row grouping value. */
    group: string
    /** The displayed row source. */
    source_name?: string
    /**
     * The displayed campaign ID, omitted for comparison rows.
     * @nullable
     */
    campaign_id?: string | null
    /**
     * The last session ID returned by the previous page. Omit for the first page.
     * @maxLength 200
     */
    after?: string
    /**
     * The maximum number of conversion session IDs to return.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export interface ConversionRecordingsResponseApi {
    /** Sessions in which the attributed conversions occurred. A session might not have a recording. */
    session_ids: string[]
    /** Whether another page of conversion sessions is available. */
    has_more: boolean
    /** Whether the conversion data is still being prepared. */
    preparing: boolean
}

export interface RequiredTableStatusApi {
    /** Name of the required source table (e.g. 'campaign', 'campaign_stats') */
    table_name: string
    /** Whether the table exists as a schema on the connected source */
    present: boolean
    /** Whether the table is enabled for sync */
    should_sync: boolean
    /**
     * ExternalDataSchema status: Completed/Running/Failed/Paused/Cancelled, or null
     * @nullable
     */
    status: string | null
    /**
     * When this table last completed a sync
     * @nullable
     */
    last_synced_at: string | null
}

export interface DataSourceHealthEntryApi {
    /** External data source type key (e.g. 'GoogleAds', 'MetaAds') */
    source_type: string
    /** Whether this is a native marketing integration */
    is_native: boolean
    /** Human-readable integration name (e.g. 'Google Ads') */
    display_name: string
    /** Whether a live source of this type is connected */
    connected: boolean
    /**
     * When the source last completed a sync
     * @nullable
     */
    last_sync_at: string | null
    /** Sync status: ok/error/stale/tables_failed/not_connected/never */
    last_sync_status: string
    /**
     * Latest unresolved sync error message, if any
     * @nullable
     */
    last_error: string | null
    /** Rows synced in the last 24 hours */
    rows_last_24h: number
    /** Rows synced in the last 7 days */
    rows_last_7d: number
    /** Whether a column mapping exists for this source */
    sources_map_present: boolean
    /** Schema columns currently mapped for this source */
    schema_columns_mapped: string[]
    /** Required schema columns that are not yet mapped */
    schema_columns_required_missing: string[]
    /** Per-required-table sync status for this integration */
    required_tables: RequiredTableStatusApi[]
    /** URL to the Marketing analytics global settings page */
    settings_url: string
    /**
     * URL to the per-source Schemas tab, or null if not connected
     * @nullable
     */
    schemas_url: string | null
    /** Human-readable diagnosis of this source's health */
    diagnosis: string
    /**
     * Suggested fix when the source is unhealthy
     * @nullable
     */
    fix_suggestion: string | null
}

export interface DataSourceHealthResponseApi {
    /** One health entry per native integration */
    integrations: DataSourceHealthEntryApi[]
    /** True if any integration synced rows in the last 7 days */
    has_any_data: boolean
    /** Overall: healthy/degraded/broken/no_sources */
    overall_status: string
    /** Short human-readable summary of detected issues */
    issues_summary: string[]
}

export interface UnmatchedUtmSampleApi {
    /** A raw utm_source value that doesn't match the integration exactly */
    raw_value: string
    /** Number of events with this raw value in the window */
    event_count: number
    /**
     * Integration suggested by token match, if any
     * @nullable
     */
    suggested_integration: string | null
}

export interface AttributionHealthEntryApi {
    /** Integration key (e.g. 'google', 'meta') */
    integration_key: string
    /** Human-readable integration name */
    display_name: string
    /** Total events with any utm_source in the window */
    events_with_utm_last_7d: number
    /** Events whose utm_source matched this integration */
    events_matched_last_7d: number
    /** Events that look like this integration's but don't match exactly */
    events_unmatched_likely_yours_last_7d: number
    /**
     * Timestamp of the most recent matched event
     * @nullable
     */
    last_event_with_matching_utm_at: string | null
    /** Percentage of UTM events matched to this integration */
    matched_pct: number
    /** Sample of likely-yours unmatched utm_source values */
    sample_unmatched_utm_sources: UnmatchedUtmSampleApi[]
    /** Of the matched events, how many show paid evidence for this integration: a cost-bearing utm_medium (cpc, cpm, cpv, cpa, ppc, retargeting, or anything starting with 'paid') or one of this integration's own ad click parameters in the event properties or the current URL (for example gclid for Google Ads or msclkid for Microsoft Ads). Pinterest clicks with pp=1 never count. Campaign names, fbclid, and epik alone do not count. */
    events_matched_paid_last_7d: number
    /** Matched events carrying any utm_medium in the lookback window. Zero means no matched event carried a medium, including when no events matched. Missing paid signals do not prove organic traffic. */
    events_matched_tagged_medium_last_7d: number
}

export interface RecommendedActionApi {
    /** Short title of the recommended action */
    title: string
    /** Detailed explanation of the action */
    detail: string
    /** Action severity */
    severity: string
    /**
     * Follow-up tool to call next, if any
     * @nullable
     */
    target_tool: string | null
}

export interface IntegrationDiagnosticApi {
    /** Integration key (e.g. 'google', 'meta') */
    integration_key: string
    /** External data source type key (e.g. 'GoogleAds') */
    source_type: string
    /** Human-readable integration name */
    display_name: string
    /** Per-integration status */
    overall_status: string
    /** Human-readable cross-domain diagnosis */
    diagnosis: string
    /** Data-source (sync) side health, or null if not connected */
    data_source?: DataSourceHealthEntryApi | null
    /** Attribution (UTM events) side health, or null if no data */
    attribution?: AttributionHealthEntryApi | null
    /** Recommended next steps for this integration */
    recommended_actions: RecommendedActionApi[]
}

export interface MarketingDiagnosticResponseApi {
    /** Per-integration cross-domain diagnostics */
    integrations: IntegrationDiagnosticApi[]
    /** healthy/degraded/broken/no_sources */
    overall_status: string
    /** One-line plain-English summary of the diagnostic */
    summary: string
    /** Conversion goal summary, when requested */
    conversion_goals?: ConversionGoalsListResponseApi | null
    /** Top global recommended actions across all integrations */
    recommended_actions: RecommendedActionApi[]
}

export interface GoalExplanationPeriodApi {
    /**
     * Start of the analyzed period (ISO)
     * @nullable
     */
    date_from: string | null
    /**
     * End of the analyzed period (ISO)
     * @nullable
     */
    date_to: string | null
}

export interface GoalEventSampleApi {
    /** UUID of the sampled conversion event */
    event_uuid: string
    /** When the event occurred */
    timestamp: string
    /** Distinct id associated with the event */
    distinct_id: string
    /**
     * utm_source value on the event, if any
     * @nullable
     */
    utm_source: string | null
    /**
     * utm_campaign value on the event, if any
     * @nullable
     */
    utm_campaign: string | null
    /**
     * Integration the utm_source matched, if any
     * @nullable
     */
    matched_integration: string | null
}

export interface GoalExplanationApi {
    /** conversion_goal_id of the explained goal */
    conversion_goal_id: string
    /** Display name of the conversion goal */
    goal_name: string
    /** Goal type: EventsNode (PostHog event), ActionsNode (PostHog action), or DataWarehouseNode (external table)
     *
     * * `EventsNode` - EventsNode
     * * `ActionsNode` - ActionsNode
     * * `DataWarehouseNode` - DataWarehouseNode */
    kind: ConversionGoalKindEnumApi
    /** The period the breakdown was computed over */
    period: GoalExplanationPeriodApi
    /** Total matching conversion events in the period */
    total_count: number
    /**
     * Events whose utm_source matched a known integration. Null for DataWarehouseNode.
     * @nullable
     */
    integrated_count: number | null
    /**
     * Events with no utm_source at all. Null for DataWarehouseNode.
     * @nullable
     */
    events_without_utm_source: number | null
    /**
     * Events with a utm_source matching no integration. Null for DataWarehouseNode.
     * @nullable
     */
    events_with_unmatched_utm_source: number | null
    /**
     * Total non-integrated events (without + unmatched). Null for DataWarehouseNode.
     * @nullable
     */
    non_integrated_count: number | null
    /**
     * List of [event_name, count] pairs
     * @items.minItems 2
     * @items.maxItems 2
     */
    by_event: [string, number][]
    /**
     * List of [utm_source, count] pairs
     * @items.minItems 2
     * @items.maxItems 2
     */
    by_utm_source: [string, number][]
    /**
     * List of [integration, count] pairs
     * @items.minItems 2
     * @items.maxItems 2
     */
    by_matched_integration: [string, number][]
    /** A small sample of matching events */
    samples: GoalEventSampleApi[]
    /** Caveats about the breakdown (sampling, attribution, etc.) */
    notes: string[]
}

export interface SuggestionApi {
    /** Stable identifier for this finding. Deterministic across scans, so clients can dedupe and remember dismissals by it. */
    id: string
    /** Suggestion kind, e.g. connect_source / add_source_mapping */
    kind: string
    /** 'deterministic' or 'ai' — how this suggestion was produced */
    source: string
    /** error/warning/info */
    severity: string
    /** 0-1. Never 1.0: these are inferences, not proofs. */
    confidence: number
    /** Short imperative title, e.g. 'Connect Meta Ads' */
    title: string
    /** The concrete numbers behind the suggestion, so a user can sanity-check it without taking it on faith */
    evidence: string
    /** Capabilities this unblocks: cost, attribution, roas, cac */
    unlocks: string[]
    /** The operation that applies this suggestion, or null when there's nothing to automate. An object with an 'op' discriminator — see the ApplyOp union in setup_types. Pass it verbatim to apply_setup_ops; never hand-craft one. */
    apply: unknown
    /** Advice shown alongside the action. Mapping suggestions always carry a 'fix_platform_urls' entry, because a mapping is a workaround and correcting the ad platform's tracking template is the real fix. */
    also_recommended: unknown[]
    /** True only for high-confidence, reversible operations — what an 'apply all safe' button may include */
    safe_to_batch: boolean
    /** Ranking score; higher first. Unblocking actions dominate. */
    rank_score: number
    /**
     * Integration this concerns, if any
     * @nullable
     */
    integration: string | null
    /**
     * In-app URL to resolve this manually, if any
     * @nullable
     */
    deep_link: string | null
    /**
     * Documentation link, if any
     * @nullable
     */
    docs_url: string | null
    /** Ad spend currently mis- or un-attributed because of this */
    spend_at_risk: number
    /** Events affected in the window */
    event_volume: number
}

export interface CapabilityReadinessApi {
    /** cost/attribution/roas/cac */
    capability: string
    /** unlocked/partial/blocked */
    status: string
    /** Why it's in that state, in plain English */
    explanation: string
    /** Suggestion ids that unblock this capability — the link from a blocked metric to its fixes */
    blocked_by: string[]
}

export interface SetupPlanResponseApi {
    /**
     * Time of the latest seven-day source scan, including cached scans. Null if no scan time is available.
     * @nullable
     */
    readonly source_scanned_at: string | null
    /** Ranked suggestions, most important first */
    suggestions: SuggestionApi[]
    /** Per-capability readiness, with the suggestions blocking each */
    readiness: CapabilityReadinessApi[]
    /** Sub-services that failed. Their suggestions are missing, so do NOT present the plan as a complete clean bill of health when this is non-empty. */
    degraded: string[]
    /** True when the campaign or UTM queries hit their row caps. Rates and totals are then top-N subtotals — present them as approximate rather than exact. */
    truncated: boolean
    /** One-line summary of the plan */
    summary: string
}

/**
 * Validation errors keyed by the source or mapped table ID. Valid sources are omitted.
 */
export type SourceValidationApiErrorsBySource = { [key: string]: string[] }

export interface SourceValidationApi {
    /** Validation errors keyed by the source or mapped table ID. Valid sources are omitted. */
    errors_by_source: SourceValidationApiErrorsBySource
}

export interface CandidateEventApi {
    /** Name of the candidate event */
    event_name: string
    /** Count of this event in the last 30 days */
    last_30d_count: number
    /** Distinct users who triggered the event in 30 days */
    distinct_users_30d: number
    /** Percentage of events that carry a utm_source */
    pct_with_utm_source: number
    /** Percentage of events that carry a utm_campaign */
    pct_with_utm_campaign: number
    /**
     * List of [utm_source, count] pairs
     * @items.minItems 2
     * @items.maxItems 2
     */
    top_utm_sources: [string, number][]
    /** Whether this event is already configured as a goal */
    is_already_a_goal: boolean
    /** Ranking score (higher is a stronger candidate) */
    suggestion_score: number
    /** Human-readable rationale for the suggestion */
    suggestion_reason: string
}

export interface EventSuggestionsResponseApi {
    /** Ranked candidate events for conversion goals */
    candidates: CandidateEventApi[]
    /** Lookback window in days used for the analysis */
    lookback_days: number
    /** Number of system/autocaptured events excluded */
    excluded_events_count: number
}

export interface SourceMappingSuggestionApi {
    /** The raw utm_source value seen on events */
    raw_utm_source: string
    /** Integration key it maps to */
    suggested_target: string
    /** Human-readable name of the suggested integration */
    suggested_target_display_name: string
    /** Why this mapping is suggested */
    reason: string
    /** Events carrying this raw utm_source in the window. Suggestions are ordered by it. */
    event_count_30d: number
}

export interface CampaignMappingSuggestionApi {
    /** Integration key the campaign values belong to */
    integration: string
    /** Human-readable integration name */
    integration_display_name: string
    /** Proposed canonical campaign name */
    suggested_clean_name: string
    /** Raw campaign values clustered under this clean name */
    raw_campaign_values: string[]
    /** Confidence score for the clustering (0-1) */
    confidence: number
    /** Mapping method */
    method: string
    /** Why these campaign values were clustered together */
    reason: string
    /** Events across every raw value folded into this suggestion. Suggestions are ordered by it. */
    event_count_30d: number
}

export interface RawUnmatchedSampleApi {
    /** A raw utm_source value matching no integration */
    raw_utm_source: string
    /** Number of events with this raw value in the window */
    event_count: number
    /**
     * Integration suggested by token match, if any
     * @nullable
     */
    suggested_integration: string | null
}

export interface CatalogueEntryApi {
    /** A raw utm_source value seen in the window */
    raw_utm_source: string
    /** Number of events with this value */
    event_count: number
    /**
     * Integration this value exactly matches, if any
     * @nullable
     */
    matched_integration: string | null
    /**
     * Human-readable name of the matched integration, if any
     * @nullable
     */
    matched_integration_display_name: string | null
    /**
     * Integration suggested by token match, if any
     * @nullable
     */
    suggested_integration: string | null
}

export interface CurrentMappingApi {
    /** A utm_source value already mapped to an integration */
    raw_utm_source: string
    /** Integration key it maps to */
    target: string
    /** Human-readable name of the target integration */
    target_display_name: string
    /** canonical or team_custom */
    source: string
}

export interface UtmMappingSuggestionsResponseApi {
    /** Suggested custom_source_mappings entries */
    source_suggestions: SourceMappingSuggestionApi[]
    /** campaign_name_mappings entries for orphaned utm_campaign values that fuzzy-match a real campaign. Near-ties are withheld, so an absent campaign may still be mappable by hand. */
    campaign_suggestions: CampaignMappingSuggestionApi[]
    /** All unmatched raw utm_source values worth reviewing */
    raw_unmatched_samples: RawUnmatchedSampleApi[]
    /** Every utm_source value seen in the window, matched or not */
    full_utm_source_catalogue: CatalogueEntryApi[]
    /** Mappings already in effect (canonical + team_custom) */
    current_mappings: CurrentMappingApi[]
    /** Total events with an unmatched utm_source */
    total_unmatched_events_in_window: number
    /** Total events with any utm_source */
    total_events_with_utm_in_window: number
    /** Lookback window in days used for the analysis */
    lookback_days_used: number
    /** Caveats and guidance about the suggestions */
    notes: string[]
}

export interface TargetCpaAccountApi {
    /** Google Ads customer id, the key of the account in target_cpa_by_account. */
    customer_id: string
    /** Name of the ad account. */
    name: string
    /** Currency code of the ad account, empty when the synced data does not say. */
    currency: string
    /** The conversionUnit recommendations use for this account when no conversion actions are selected: the conversions they count. */
    conversion_unit: string
    /** The conversions a target saved now counts, as people read them. */
    conversion_label: string
}

export interface TargetCpaAccountsResponseApi {
    /** Google Ads accounts a target CPA can be saved for. */
    accounts: TargetCpaAccountApi[]
}

/**
 * * `error` - error
 * * `warning` - warning
 */
export type DiagnosticSeverityEnumApi = (typeof DiagnosticSeverityEnumApi)[keyof typeof DiagnosticSeverityEnumApi]

export const DiagnosticSeverityEnumApi = {
    Error: 'error',
    Warning: 'warning',
} as const

/**
 * * `not_linked` - not_linked
 * * `name_collision` - name_collision
 * * `no_tagged_events` - no_tagged_events
 * * `unknown_source` - unknown_source
 * * `missing_source` - missing_source
 */
export type UtmIssueKindEnumApi = (typeof UtmIssueKindEnumApi)[keyof typeof UtmIssueKindEnumApi]

export const UtmIssueKindEnumApi = {
    NotLinked: 'not_linked',
    NameCollision: 'name_collision',
    NoTaggedEvents: 'no_tagged_events',
    UnknownSource: 'unknown_source',
    MissingSource: 'missing_source',
} as const

export interface UtmAlternativeSourceApi {
    /** A utm_source value found on this campaign's pageviews */
    utm_source: string
    /** Number of pageview events with this utm_source */
    event_count: number
}

/**
 * * `fix_platform_urls` - fix_platform_urls
 * * `add_source_mapping` - add_source_mapping
 * * `switch_to_id_match` - switch_to_id_match
 * * `add_campaign_name_mapping` - add_campaign_name_mapping
 */
export type SuggestedActionsEnumApi = (typeof SuggestedActionsEnumApi)[keyof typeof SuggestedActionsEnumApi]

export const SuggestedActionsEnumApi = {
    FixPlatformUrls: 'fix_platform_urls',
    AddSourceMapping: 'add_source_mapping',
    SwitchToIdMatch: 'switch_to_id_match',
    AddCampaignNameMapping: 'add_campaign_name_mapping',
} as const

export interface UtmIssueApi {
    /** The UTM field with the issue (e.g. utm_campaign, utm_source) */
    field: string
    /** Issue severity level
     *
     * * `error` - error
     * * `warning` - warning */
    severity: DiagnosticSeverityEnumApi
    /** Which kind of UTM problem this campaign has
     *
     * * `not_linked` - not_linked
     * * `name_collision` - name_collision
     * * `no_tagged_events` - no_tagged_events
     * * `unknown_source` - unknown_source
     * * `missing_source` - missing_source */
    kind: UtmIssueKindEnumApi
    /** Human-readable headline; the frontend composes richer text from the fields below */
    message: string
    /** utm_source values actually found on this campaign's pageviews, ordered by event count */
    alternative_sources: UtmAlternativeSourceApi[]
    /** Other integrations whose campaigns share this campaign's name (name_collision only) */
    shared_with_integrations: string[]
    /** Pageviews that matched this campaign but carried no utm_source, on any issue kind */
    missing_source_count: number
    /** Recommended remediations, most-recommended first. fix_platform_urls cures the tagging bug itself; the others are workarounds that leave the bad URLs in place. */
    suggested_actions: SuggestedActionsEnumApi[]
    /** The orphaned utm_campaign value that looks like a typo of this campaign, when one was found confidently. Set only alongside add_campaign_name_mapping; empty otherwise, including when several candidates tie and picking one could misattribute spend. */
    mapping_candidate: string
}

export interface CampaignAuditResultApi {
    /** Campaign name from the ad platform */
    campaign_name: string
    /** Campaign ID from the ad platform */
    campaign_id: string
    /** Integration source name (e.g. google, meta) */
    source_name: string
    /** Total spend for this campaign in the period */
    spend: number
    /** Total clicks for this campaign */
    clicks: number
    /** Total impressions for this campaign */
    impressions: number
    /** Whether matching UTM pageview events were found */
    has_utm_events: boolean
    /** Number of matching UTM pageview events */
    event_count: number
    /** List of detected UTM configuration issues */
    issues: UtmIssueApi[]
}

/**
 * * `none` - none
 * * `auto` - auto
 * * `mapped` - mapped
 */
export type SourceMatchEnumApi = (typeof SourceMatchEnumApi)[keyof typeof SourceMatchEnumApi]

export const SourceMatchEnumApi = {
    None: 'none',
    Auto: 'auto',
    Mapped: 'mapped',
} as const

export interface UtmEventApi {
    /** UTM campaign value from pageview events */
    utm_campaign: string
    /** UTM source value from pageview events */
    utm_source: string
    /** Number of pageview events with this UTM combination */
    event_count: number
    /** How utm_campaign matched: none, auto (direct name/id), or mapped (manual mapping)
     *
     * * `none` - none
     * * `auto` - auto
     * * `mapped` - mapped */
    campaign_match: SourceMatchEnumApi
    /** How utm_source matched: none, auto (default source), or mapped (custom mapping)
     *
     * * `none` - none
     * * `auto` - auto
     * * `mapped` - mapped */
    source_match: SourceMatchEnumApi
    /**
     * Name of the matched campaign, if any
     * @nullable
     */
    matched_campaign: string | null
}

export interface UtmAuditResponseApi {
    /** Total number of campaigns with spend */
    total_campaigns: number
    /** Number of campaigns with UTM issues */
    campaigns_with_issues: number
    /** Number of campaigns without issues */
    campaigns_without_issues: number
    /** Total spend on campaigns with UTM issues */
    total_spend_at_risk: number
    /** Audit results per campaign */
    results: CampaignAuditResultApi[]
    /** All UTM events with match status */
    all_utm_events: UtmEventApi[]
}

/**
 * * `budget_constrained` - Budget Constrained
 * * `brand_leak` - Brand Leak
 * * `scale_campaign` - Scale Campaign
 * * `review_campaign` - Review Campaign
 * * `policy_limited` - Policy Limited
 * * `brand_overlap` - Brand Overlap
 * * `content_gap` - Content Gap
 * * `keyword_gap` - Keyword Gap
 * * `spend_without_conversions` - Spend Without Conversions
 * * `striking_distance` - Striking Distance
 * * `keyword_tracking` - Keyword Tracking
 * * `conversion_mismatch` - Conversion Mismatch
 * * `search_settings` - Search Settings
 * * `ad_copy` - Ad Copy
 * * `auto_apply` - Auto Apply
 * * `ad_assets` - Ad Assets
 * * `review_ad_group` - Review Ad Group
 * * `blocked_keywords` - Blocked Keywords
 * * `existing_customers` - Existing Customers
 */
export type RecommendationRuleEnumApi = (typeof RecommendationRuleEnumApi)[keyof typeof RecommendationRuleEnumApi]

export const RecommendationRuleEnumApi = {
    BudgetConstrained: 'budget_constrained',
    BrandLeak: 'brand_leak',
    ScaleCampaign: 'scale_campaign',
    ReviewCampaign: 'review_campaign',
    PolicyLimited: 'policy_limited',
    BrandOverlap: 'brand_overlap',
    ContentGap: 'content_gap',
    KeywordGap: 'keyword_gap',
    SpendWithoutConversions: 'spend_without_conversions',
    StrikingDistance: 'striking_distance',
    KeywordTracking: 'keyword_tracking',
    ConversionMismatch: 'conversion_mismatch',
    SearchSettings: 'search_settings',
    AdCopy: 'ad_copy',
    AutoApply: 'auto_apply',
    AdAssets: 'ad_assets',
    ReviewAdGroup: 'review_ad_group',
    BlockedKeywords: 'blocked_keywords',
    ExistingCustomers: 'existing_customers',
} as const

/**
 * * `google_ads` - Google Ads
 */
export type RecommendationSourceTypeEnumApi =
    (typeof RecommendationSourceTypeEnumApi)[keyof typeof RecommendationSourceTypeEnumApi]

export const RecommendationSourceTypeEnumApi = {
    GoogleAds: 'google_ads',
} as const

export interface RecommendationIdentityApi {
    /** The rule that produced the recommendation.
     *
     * * `budget_constrained` - Budget Constrained
     * * `brand_leak` - Brand Leak
     * * `scale_campaign` - Scale Campaign
     * * `review_campaign` - Review Campaign
     * * `policy_limited` - Policy Limited
     * * `brand_overlap` - Brand Overlap
     * * `content_gap` - Content Gap
     * * `keyword_gap` - Keyword Gap
     * * `spend_without_conversions` - Spend Without Conversions
     * * `striking_distance` - Striking Distance
     * * `keyword_tracking` - Keyword Tracking
     * * `conversion_mismatch` - Conversion Mismatch
     * * `search_settings` - Search Settings
     * * `ad_copy` - Ad Copy
     * * `auto_apply` - Auto Apply
     * * `ad_assets` - Ad Assets
     * * `review_ad_group` - Review Ad Group
     * * `blocked_keywords` - Blocked Keywords
     * * `existing_customers` - Existing Customers */
    rule: RecommendationRuleEnumApi
    /** The ad platform the ids belong to.
     *
     * * `google_ads` - Google Ads */
    source_type: RecommendationSourceTypeEnumApi
    /**
     * The Google Ads account id. Empty when the recommendation is not tied to one account.
     * @maxLength 64
     */
    customer_id: string
    /**
     * The Google Ads campaign id. Empty when the recommendation is not about one campaign.
     * @maxLength 64
     */
    campaign_id: string
    /**
     * The search term, or the budget id for a budget recommendation. Empty when the campaign id names the subject.
     * @maxLength 10000
     */
    subject: string
}

/**
 * * `dismissed` - Dismissed
 * * `applied` - Applied
 */
export type RecommendationResolutionStateEnumApi =
    (typeof RecommendationResolutionStateEnumApi)[keyof typeof RecommendationResolutionStateEnumApi]

export const RecommendationResolutionStateEnumApi = {
    Dismissed: 'dismissed',
    Applied: 'applied',
} as const

export interface RecommendationResolutionRequestApi {
    /** The recommendation's `identity` from the recommendations query, sent as is. */
    identity: RecommendationIdentityApi
    /** Dismissed hides the recommendation. Applied marks that someone made the change it suggests.
     *
     * * `dismissed` - Dismissed
     * * `applied` - Applied */
    resolution: RecommendationResolutionStateEnumApi
}

export interface RecommendationResolverApi {
    /** The user's id. */
    id: number
    /** The user's UUID. */
    uuid: string
    /**
     * The user's distinct id.
     * @nullable
     */
    distinct_id: string | null
    /** The user's first name. */
    first_name: string
    /** The user's last name. */
    last_name: string
    /** The user's email address. */
    email: string
}

export interface RecommendationResolutionApi {
    /** The resolution id. Delete it to show the recommendation again. */
    id: string
    /** The identity of the resolved recommendation. */
    identity: RecommendationIdentityApi
    /** Opaque id of `identity`, the same as the `key` of the recommendation in the recommendations query. */
    key: string
    /** Dismissed hides the recommendation. Applied marks that someone made the change it suggests.
     *
     * * `dismissed` - Dismissed
     * * `applied` - Applied */
    resolution: RecommendationResolutionStateEnumApi
    /** The user who last resolved the recommendation. Null when that user was deleted. */
    resolved_by: RecommendationResolverApi | null
    /** When the recommendation was last resolved. */
    resolved_at: string
    /** When the recommendation was first resolved. */
    created_at: string
}

export type MarketingAnalyticsDataSourcesRetrieveParams = {
    /**
     * Optional. Restrict to one integration (e.g. 'GoogleAds').
     * @nullable
     */
    source_type?: string | null
}

export type MarketingAnalyticsDiagnoseRetrieveParams = {
    /**
     * Lookback window for attribution health (1-365 days); defaults to 7
     * @minimum 1
     * @maximum 365
     */
    attribution_lookback_days?: number
    /**
     * Whether to include the conversion-goal summary in the diagnostic
     */
    include_conversion_goals?: boolean
    /**
     * Optional integration filter
     * @nullable
     */
    source_type?: string | null
}

export type MarketingAnalyticsExplainConversionGoalRetrieveParams = {
    /**
     * conversion_goal_id of the goal to explain, as returned by the conversion_goals list endpoint.
     * @minLength 1
     */
    conversion_goal_id: string
    /**
     * ISO start; defaults to 30 days ago
     * @nullable
     */
    date_from?: string | null
    /**
     * ISO end; defaults to now
     * @nullable
     */
    date_to?: string | null
}

export type MarketingAnalyticsSetupPlanRetrieveParams = {
    /**
     * Window for campaign spend and the UTM catalogue, as a relative range (e.g. '-30d'); defaults to -30d
     * @minLength 1
     */
    date_from?: string
    /**
     * Re-run every check instead of serving a recent result. Use right after changing something.
     */
    refresh?: boolean
}

export type MarketingAnalyticsSuggestConversionGoalsRetrieveParams = {
    /**
     * Minimum 30d event count to be a candidate
     */
    min_count?: number
    /**
     * Max candidates to return
     */
    top_n?: number
}

export type MarketingAnalyticsSuggestUtmMappingsRetrieveParams = {
    /**
     * Days of history to inspect (1-365); defaults to 90
     * @minimum 1
     * @maximum 365
     */
    lookback_days?: number
    /**
     * Only suggest for raw values with >= this many events
     */
    min_event_count?: number
}

export type MarketingAnalyticsUtmAuditRetrieveParams = {
    /**
     * Start date for the audit period
     * @minLength 1
     */
    date_from?: string
    /**
     * End date for the audit period
     * @nullable
     */
    date_to?: string | null
}
