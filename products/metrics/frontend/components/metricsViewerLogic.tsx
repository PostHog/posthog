import { MakeLogicType, actions, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { router } from 'kea-router'

import { lemonToast } from '@posthog/lemon-ui'

import { DEFAULT_UNIVERSAL_GROUP_FILTER } from 'lib/components/UniversalFilters/constants'
import { isUniversalGroupFilterLike } from 'lib/components/UniversalFilters/utils'
import { dayjs } from 'lib/dayjs'
import { escapeRegex } from 'lib/utils/actions'
import { dateStringToDayJs } from 'lib/utils/dateFilters'
import {
    NEW_QUERY_STARTED_ERROR_MESSAGE,
    abortResilientLoading,
    isUserInitiatedError,
} from 'lib/utils/kea-logic-builders'
import { objectsEqual } from 'lib/utils/objects'
import { alphabet, truncate } from 'lib/utils/strings'
import { insightsApi } from 'scenes/insights/utils/api'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { performQuery } from '~/queries/query'
import {
    GoalLine,
    MetricsAttributeScope,
    MetricsDisplaySettings,
    MetricsDisplayType,
    MetricsHistogramQuery,
    MetricsQuery,
    MetricsQueryClause,
    MetricsQueryFilter,
    MetricsReducer,
    MetricsQueryLanguage,
    MetricsStatGoodDirection,
    MetricsYAxisSettings,
    NodeKind,
} from '~/queries/schema/schema-general'
import { InsightModel } from '~/types'
import { PropertyFilterType, PropertyOperator, UniversalFilterValue, UniversalFiltersGroup } from '~/types'

import {
    metricsAttributesRetrieve,
    metricsCharacterizeCreate,
    metricsQueryCreate,
} from 'products/metrics/frontend/generated/api'
import { OtelMetricTypeEnumApi } from 'products/metrics/frontend/generated/api.schemas'
import type {
    _MetricAnomalyBodyApi,
    _MetricAnomalyReportApi,
    _MetricClauseApi,
    _MetricFilterApi,
    _MetricQueryBodyApi,
    _MetricQueryPointApi,
    _MetricSeriesApi,
    MetricAnomalyDirectionEnumApi,
    MetricQueryIntervalEnumApi,
} from 'products/metrics/frontend/generated/api.schemas'
import { canCreateMetricsInsight, canViewMetrics } from 'products/metrics/frontend/metricsAccess'

import type { Node } from '../../../../frontend/src/queries/schema/schema-general'
import type { _MetricPickerNameApi } from '../generated/api.schemas'
import { type MetricTopMoverRow, topMoverRows } from '../metricsAnomaly'
import { EMPTY_SERVICE_PATTERN, SERVICE_NAME_KEY } from '../metricsAttributes'
import { correlationServiceNames, metricsFilterGroup } from '../metricsLinks'
import { METRICS_PANELS, resolveReducer } from '../panels/registry'
import { metricsQueryText, queryLanguage } from '../queryLanguages/convert'
import { metricNamePickerLogic } from './metricNamePickerLogic'
import type { MetricNameItem } from './metricNamePickerLogic'
import type { MetricsChartSeries } from './metricsSeries'

// A derived type ((typeof METRIC_AGGREGATIONS)[number]) would keep these in sync, but
// kea-typegen inlines derived unions into every consumer's generated block — keep the
// named alias so those blocks stay stable.
export type HistogramQuantileAggregation = 'histogram_p50' | 'histogram_p95' | 'histogram_p99'
export type HistogramCountAggregation = 'count_rate' | 'count_increase'
export type MetricAggregation =
    | 'sum'
    | 'avg'
    | 'count'
    | 'min'
    | 'max'
    | 'p95'
    | HistogramQuantileAggregation
    | HistogramCountAggregation
export const METRIC_AGGREGATIONS: MetricAggregation[] = [
    'sum',
    'avg',
    'count',
    'min',
    'max',
    'p95',
    'histogram_p50',
    'histogram_p95',
    'histogram_p99',
    'count_rate',
    'count_increase',
]

/** Viewer shorthands for the API's `histogram_quantile`, which reads the bucket distribution. */
const HISTOGRAM_QUANTILES: Record<HistogramQuantileAggregation, number> = {
    histogram_p50: 0.5,
    histogram_p95: 0.95,
    histogram_p99: 0.99,
}
export const DEFAULT_HISTOGRAM_AGGREGATION: HistogramQuantileAggregation = 'histogram_p95'

export const isHistogramQuantileAggregation = (
    aggregation: string | null
): aggregation is HistogramQuantileAggregation =>
    !!aggregation && Object.prototype.hasOwnProperty.call(HISTOGRAM_QUANTILES, aggregation)

/**
 * Aggregations that read a histogram's buckets or observation count. They need a histogram,
 * and the backend rejects them together with a range function.
 */
export const isHistogramOnlyAggregation = (aggregation: string | null): boolean =>
    isHistogramQuantileAggregation(aggregation) || aggregation === 'count_rate' || aggregation === 'count_increase'

const histogramQuantileFields = (
    aggregation: HistogramQuantileAggregation
): { aggregation: 'histogram_quantile'; quantile: number } => ({
    aggregation: 'histogram_quantile',
    quantile: HISTOGRAM_QUANTILES[aggregation],
})

const histogramAggregationForQuantile = (quantile: number | undefined): HistogramQuantileAggregation | null =>
    (Object.keys(HISTOGRAM_QUANTILES) as HistogramQuantileAggregation[]).find(
        (aggregation) => HISTOGRAM_QUANTILES[aggregation] === quantile
    ) ?? null

/** Applied to each series before any aggregation, like `rate()` and `increase()` in PromQL. */
export type MetricRangeFunction = 'rate' | 'increase'
export const METRIC_RANGE_FUNCTIONS: MetricRangeFunction[] = ['rate', 'increase']

/** Narrows an untrusted value (a URL param, a saved link) to an aggregation the backend accepts. */
export const isMetricAggregation = (value: unknown): value is MetricAggregation =>
    typeof value === 'string' && METRIC_AGGREGATIONS.includes(value as MetricAggregation)

export const isMetricRangeFunction = (value: unknown): value is MetricRangeFunction =>
    typeof value === 'string' && METRIC_RANGE_FUNCTIONS.includes(value as MetricRangeFunction)

/** The old single `aggregation` field held a range function as one of its values: `rate` meant rate, then sum. */
export const splitLegacyAggregation = (
    value: unknown
): { rangeFunction: MetricRangeFunction | null; aggregation: MetricAggregation | null } => {
    if (isMetricRangeFunction(value)) {
        return { rangeFunction: value, aggregation: 'sum' }
    }
    return { rangeFunction: null, aggregation: isMetricAggregation(value) ? value : null }
}

export { EMPTY_SERVICE_PATTERN, SERVICE_NAME_KEY }

// The viewer runs range queries only, so every series it holds has its points.
export type MetricsViewerSeries = _MetricSeriesApi & { points: _MetricQueryPointApi[] }

/** One query line of the viewer — the state behind one clause row. */
export interface MetricsViewerClause {
    /** Alias a formula refers to; unique within the query (a, b, c…). */
    name: string
    metricName: string
    /** Latched from the picker for heatmap eligibility and series pinning. Never shown. */
    selectedMetricType: OtelMetricTypeEnumApi | null
    /** Applied to each series first. Null means the raw samples. */
    rangeFunction: MetricRangeFunction | null
    /** Combines series, split by `groupByKeys`. Null means one line per series. */
    aggregation: MetricAggregation | null
    filterGroup: UniversalFiltersGroup
    groupByKeys: string[]
}

export interface MetricsViewerQueryState {
    clauses: MetricsViewerClause[]
    /** Which clause the samples panel, anomaly badge, and picker scoping follow. */
    activeClauseIndex: number
    /** Arithmetic over clause aliases (e.g. "a / b"); empty string means off. */
    formula: string
}

/** One clause's share of the picker's late type backfill. */
export interface MetricsViewerClauseBackfill {
    index: number
    metricType: OtelMetricTypeEnumApi
}

// Request-body slices the viewer assembles; the window fields are added at fetch time.
export type MetricsQueryRequestBody = Pick<_MetricQueryBodyApi, 'clauses' | 'formula' | 'interval'>
export type MetricsAnomalyRequestBody = Pick<
    _MetricAnomalyBodyApi,
    'metricName' | 'aggregation' | 'quantile' | 'filters'
>

// Mirrors the backend's MAX_CLAUSES_PER_QUERY.
export const MAX_CLAUSES = 10
// Mirrors the backend's MAX_RAW_SERIES: a clause without an aggregation returns at most this many series.
export const MAX_UNAGGREGATED_SERIES = 100
// More letters than MAX_CLAUSES, so the cap is the only thing that limits adding
// a series — a shorter alias supply would make "Add series" silently no-op.
const CLAUSE_ALIASES = alphabet.map((letter) => letter.toLowerCase())

export const createViewerClause = (name: string): MetricsViewerClause => ({
    name,
    metricName: '',
    selectedMetricType: null,
    rangeFunction: null,
    aggregation: null,
    filterGroup: DEFAULT_UNIVERSAL_GROUP_FILTER,
    groupByKeys: [],
})

const nextClauseAlias = (clauses: MetricsViewerClause[]): string | null => {
    if (clauses.length >= MAX_CLAUSES) {
        return null
    }
    const used = new Set(clauses.map((clause) => clause.name))
    for (const letter of CLAUSE_ALIASES) {
        if (!used.has(letter)) {
            return letter
        }
    }
    return null
}

// Clause aliases are lowercase and the backend formula parser is case-sensitive,
// so input is lowercased rather than rejected. Underscores stay — the alias grammar
// (and the backend tokenizer) allows them. The backend caps formulas at 512 chars.
export const sanitizeFormulaInput = (value: string): string =>
    value
        .toLowerCase()
        .replace(/[^a-z0-9_ +\-*/().]/g, '')
        .slice(0, 512)

// Display shape for the "vs baseline" anomaly badge (null = no anomaly / flat metric).
export interface MetricsAnomalyBadge {
    direction: MetricAnomalyDirectionEnumApi
    percent: number
    baselineMean: number
    anomalyMean: number
    onsetTime: string | null
}

export const DEFAULT_DATE_FROM = '-1h'
// Kept off the persisted node: a saved query with no `display` renders as a line chart anyway.
export const DEFAULT_DISPLAY_TYPE: MetricsDisplayType = 'line'
export const DEFAULT_REDUCER: MetricsReducer = 'last'
// A latency-over-time heatmap only makes sense for a distribution metric; gauges and
// counters have no per-bucket histogram to grid.
const HISTOGRAM_METRIC_TYPES: readonly OtelMetricTypeEnumApi[] = [
    OtelMetricTypeEnumApi.Histogram,
    OtelMetricTypeEnumApi.ExponentialHistogram,
    OtelMetricTypeEnumApi.Summary,
]
// Ingest keeps these types' bucket distribution apart from the scalar value, which holds the running
// sum of observations. The backend quantile turns the stored lower edges of exponential buckets into
// upper edges.
const HISTOGRAM_QUANTILE_METRIC_TYPES: readonly OtelMetricTypeEnumApi[] = [
    OtelMetricTypeEnumApi.Histogram,
    OtelMetricTypeEnumApi.ExponentialHistogram,
]

export const supportsHistogramQuantile = (metricType: OtelMetricTypeEnumApi | null): boolean =>
    !!metricType && HISTOGRAM_QUANTILE_METRIC_TYPES.includes(metricType)

// The backend rejects histogram_quantile together with a range function, so a clause with a range
// function never defaults to a histogram percentile.
const defaultsToHistogramQuantile = (
    metricType: OtelMetricTypeEnumApi | null,
    rangeFunction: MetricRangeFunction | null
): boolean => !rangeFunction && supportsHistogramQuantile(metricType)

// Grouping needs an aggregation to combine series, so a grouped clause falls back to sum, not to none.
const fallbackAggregation = (groupByKeys: string[]): MetricAggregation | null => (groupByKeys.length ? 'sum' : null)

// The backend computes Apdex as one score per bucket and accepts only `avg` to combine it, not `sum`.
const DERIVED_APDEX_METRIC = 'posthog.derived.spans.apdex'

// The anomaly badge characterizes the most recent slice of the selected window against the rest.
const ANOMALY_WINDOW_FRACTION = 0.2
export const LIVE_REFRESH_MS = 15_000
const LIVE_REFRESH_KEY = 'metricsLiveRefresh'

// The metrics backend speaks Prometheus-style label matchers, not the full PropertyOperator set.
export const METRIC_FILTER_OPERATOR_ALLOWLIST: PropertyOperator[] = [
    PropertyOperator.Exact,
    PropertyOperator.IsNot,
    PropertyOperator.Regex,
    PropertyOperator.NotRegex,
]

const OPERATOR_TO_FILTER_OP: Partial<Record<PropertyOperator, _MetricFilterApi['op']>> = {
    [PropertyOperator.Exact]: 'eq',
    [PropertyOperator.IsNot]: 'neq',
    [PropertyOperator.Regex]: 'regex',
    [PropertyOperator.NotRegex]: 'not_regex',
}

const toValueStrings = (value: unknown): string[] => {
    const raw = Array.isArray(value) ? value : value === null || value === undefined ? [] : [value]
    return raw.map((item) => String(item)).filter((item) => item.length > 0)
}

// Convert one filter-bar chip into the backend's `{key, op, value}` matcher. Filters run with
// scope 'auto' (resource attributes first, datapoint attributes as fallback), so scope is omitted.
// Returns null for chips still being edited (no key/value) or unsupported operators.
const propertyFilterToMetricFilter = (filter: UniversalFilterValue): _MetricFilterApi | null => {
    const key = 'key' in filter && filter.key ? String(filter.key) : ''
    const operator = 'operator' in filter && filter.operator ? filter.operator : PropertyOperator.Exact
    // A non-PropertyOperator value (e.g. an ActionFilter's fields) simply isn't in the map -> null.
    const op = OPERATOR_TO_FILTER_OP[operator as PropertyOperator]
    if (!key || !op) {
        return null
    }
    const values = toValueStrings('value' in filter ? filter.value : null)
    if (values.length === 0) {
        return null
    }
    if (values.length === 1) {
        return { key, op, value: values[0] }
    }
    // Multi-value chips become Prometheus-style alternations: eq/neq turn into an anchored
    // (not-)regex over the escaped literals; regex operators just OR the patterns together.
    if (op === 'eq' || op === 'neq') {
        return {
            key,
            op: op === 'eq' ? 'regex' : 'not_regex',
            value: `^(?:${values.map(escapeRegex).join('|')})$`,
        }
    }
    return { key, op, value: values.map((pattern) => `(?:${pattern})`).join('|') }
}

const flattenFilterValues = (group: UniversalFiltersGroup): UniversalFilterValue[] =>
    group.values.flatMap((value) => (isUniversalGroupFilterLike(value) ? flattenFilterValues(value) : [value]))

/** A clause's filter bar as backend matchers, skipping chips still being edited. */
export const metricFiltersForGroup = (group: UniversalFiltersGroup): _MetricFilterApi[] =>
    flattenFilterValues(group)
        .map(propertyFilterToMetricFilter)
        .filter((f): f is _MetricFilterApi => f !== null)

/** The services a chip pins the query to, or `[]` when it isn't a membership test. */
const serviceChipValues = (chip: UniversalFilterValue): string[] => {
    const operator = 'operator' in chip ? chip.operator : undefined
    const values = toValueStrings('value' in chip ? chip.value : null)
    if (operator === PropertyOperator.Exact) {
        return values
    }
    // `toValueStrings` drops the empty string, so the "unknown service" chip only
    // survives the trip as this regex; anything else narrows in ways an IN cannot.
    if (operator === PropertyOperator.Regex && values.length === 1 && values[0] === EMPTY_SERVICE_PATTERN) {
        return ['']
    }
    return []
}

// The chart query resolves its range in the project timezone on the backend, so the
// side requests must resolve theirs the same way or they cover a shifted window.
export const resolveDate = (value: string | null | undefined, timezone: string): string | null => {
    if (!value) {
        return null
    }
    const dj = dateStringToDayJs(value, timezone) ?? dayjs(value)
    return dj.isValid() ? dj.toISOString() : null
}

// The picker reports raw ingest strings; only enum members may reach the API.
export const toKnownMetricType = (metricType: string | undefined): OtelMetricTypeEnumApi | null => {
    const known = Object.values(OtelMetricTypeEnumApi) as string[]
    return metricType && known.includes(metricType) ? (metricType as OtelMetricTypeEnumApi) : null
}

/** The REST viewer's 'p95' shorthand maps to the schema node's quantile aggregation. */
export const nodeAggregationFields = (
    aggregation: MetricAggregation | null
): Pick<MetricsQueryClause, 'aggregation' | 'quantile'> => {
    if (!aggregation) {
        return {}
    }
    if (aggregation === 'p95') {
        return { aggregation: 'quantile', quantile: 0.95 }
    }
    return isHistogramQuantileAggregation(aggregation) ? histogramQuantileFields(aggregation) : { aggregation }
}

/** Inverse of `nodeAggregationFields`, for reading a saved node back in viewer vocabulary. */
export const viewerAggregationFromNode = (
    aggregation: MetricsQueryClause['aggregation'] | undefined,
    quantile?: number
): string | null => {
    if (aggregation === 'quantile') {
        return 'p95'
    }
    if (aggregation === 'histogram_quantile') {
        return histogramAggregationForQuantile(quantile) ?? aggregation
    }
    return aggregation ?? null
}

const clauseWithoutAggregation = (clause: MetricsViewerClause): Omit<_MetricClauseApi, 'aggregation'> => {
    const filters = metricFiltersForGroup(clause.filterGroup)
    return {
        name: clause.name,
        metricName: clause.metricName.trim(),
        ...(clause.rangeFunction ? { rangeFunction: clause.rangeFunction } : {}),
        // Pins the OTel type so a name that exists as several types (e.g. a counter
        // and a gauge) charts only the picked one instead of blending them.
        ...(clause.selectedMetricType ? { metricType: clause.selectedMetricType } : {}),
        ...(filters.length ? { filters } : {}),
        ...(clause.groupByKeys.length ? { groupBy: clause.groupByKeys.map((key) => ({ key })) } : {}),
    }
}

// The REST API defaults a missing aggregation to 'sum', so a clause without one sends 'none' explicitly.
const clauseToApiClause = (clause: MetricsViewerClause): _MetricClauseApi => ({
    ...clauseWithoutAggregation(clause),
    ...(isHistogramQuantileAggregation(clause.aggregation)
        ? histogramQuantileFields(clause.aggregation)
        : { aggregation: clause.aggregation ?? 'none' }),
})

// Built from the same base as the API clause so a new clause field cannot reach one payload and
// miss the other — the two shapes differ only in the aggregation vocabulary.
const clauseToNodeClause = (clause: MetricsViewerClause): MetricsQueryClause =>
    ({
        ...clauseWithoutAggregation(clause),
        ...nodeAggregationFields(clause.aggregation),
    }) as MetricsQueryClause

/** The single aggregation the anomaly endpoint takes, where `rate` and `increase` imply a sum over series.
 * Null for a combination they cannot express. */
export const singleAggregationForClause = (
    clause: Pick<MetricsViewerClause, 'rangeFunction' | 'aggregation'>
): MetricAggregation | MetricRangeFunction | null => {
    if (!clause.rangeFunction) {
        return clause.aggregation ?? 'sum'
    }
    return !clause.aggregation || clause.aggregation === 'sum' ? clause.rangeFunction : null
}

const insightNameForViewerQuery = (
    language: MetricsQueryLanguage,
    queryText: string,
    clauses: MetricsViewerClause[],
    formula: string
): string => {
    const names = clauses.map((clause) => clause.metricName.trim())
    let name: string
    if (language !== 'builder') {
        // A PromQL or SQL query has no named clauses, so its text names it.
        name = `${language === 'promql' ? 'PromQL' : 'SQL'}: ${queryText.replace(/\s+/g, ' ').trim()}`
    } else if (formula) {
        name = `${formula} (${names.join(', ')})`
    } else if (clauses.length > 1) {
        name = `${names.join(', ')} (${clauses.length} series)`
    } else {
        const { rangeFunction, aggregation } = clauses[0]
        const operations = [rangeFunction, aggregation].filter(Boolean).join(', ')
        name = operations ? `${names[0]} (${operations})` : names[0]
    }
    return truncate(name, 120)
}

const DEFAULT_QUERY_STATE: MetricsViewerQueryState = {
    clauses: [createViewerClause('a')],
    activeClauseIndex: 0,
    formula: '',
}

export interface MetricsViewerLogicProps {
    /** Separates an insight editor's state from the `/metrics` viewer's. */
    key?: string
    /** Seeds the state once, when the logic mounts. Later changes are not read. */
    initialQuery?: MetricsQuery
}

const FILTER_OP_TO_OPERATOR: Record<MetricsQueryFilter['op'], PropertyOperator> = {
    eq: PropertyOperator.Exact,
    neq: PropertyOperator.IsNot,
    regex: PropertyOperator.Regex,
    not_regex: PropertyOperator.NotRegex,
}

/** Saved label matchers as filter bar chips. A multi-value chip comes back as one regex chip. */
export const filterGroupFromMetricFilters = (filters: MetricsQueryFilter[]): UniversalFiltersGroup =>
    metricsFilterGroup(
        filters.map((filter) => ({
            key: filter.key,
            value: [filter.value],
            operator: FILTER_OP_TO_OPERATOR[filter.op],
        }))
    )

const isAutoScope = (scope: MetricsAttributeScope | undefined): boolean => !scope || scope === 'auto'

/** Whether the builder can show every part of a saved node, so an edit does not drop settings it cannot show. */
export const isBuilderCompatibleQuery = (query: MetricsQuery): boolean =>
    query.clauses.every(
        (clause) =>
            (!clause.aggregation ||
                isMetricAggregation(clause.aggregation) ||
                isMetricRangeFunction(clause.aggregation) ||
                (clause.aggregation === 'quantile' && clause.quantile === 0.95) ||
                (clause.aggregation === 'histogram_quantile' &&
                    histogramAggregationForQuantile(clause.quantile) !== null)) &&
            // The builder has no Apdex threshold control, so an edit would reset a saved one to the default.
            clause.apdexThresholdMs === undefined &&
            (clause.filters ?? []).every((filter) => isAutoScope(filter.scope)) &&
            (clause.groupBy ?? []).every((groupBy) => isAutoScope(groupBy.scope))
    )

const viewerClauseFromNode = (clause: MetricsQueryClause): MetricsViewerClause => {
    // Saved queries predating range functions hold `rate` or `increase` as the aggregation.
    const legacy = splitLegacyAggregation(clause.aggregation)
    const aggregation = legacy.aggregation ?? viewerAggregationFromNode(clause.aggregation, clause.quantile)
    return {
        name: clause.name,
        metricName: clause.metricName,
        selectedMetricType: toKnownMetricType(clause.metricType),
        rangeFunction: legacy.rangeFunction ?? clause.rangeFunction ?? null,
        aggregation: isMetricAggregation(aggregation) ? aggregation : null,
        filterGroup: filterGroupFromMetricFilters(clause.filters ?? []),
        groupByKeys: (clause.groupBy ?? []).map((groupBy) => groupBy.key),
    }
}

const queryStateFromNode = (query: MetricsQuery): MetricsViewerQueryState =>
    query.clauses.length
        ? {
              clauses: query.clauses.slice(0, MAX_CLAUSES).map(viewerClauseFromNode),
              activeClauseIndex: 0,
              formula: sanitizeFormulaInput(query.formula ?? ''),
          }
        : DEFAULT_QUERY_STATE

const withClauseAt = (
    state: MetricsViewerQueryState,
    index: number,
    update: (clause: MetricsViewerClause) => MetricsViewerClause
): MetricsViewerQueryState =>
    state.clauses[index]
        ? { ...state, clauses: state.clauses.map((clause, i) => (i === index ? update(clause) : clause)) }
        : state

const withActiveClause = (
    state: MetricsViewerQueryState,
    update: (clause: MetricsViewerClause) => MetricsViewerClause
): MetricsViewerQueryState => withClauseAt(state, state.activeClauseIndex, update)

// Aborts a still-running fetch superseded by a new one. An AbortError-named DOMException
// (not a bare string) is what api.ts and the global loader onFailure recognize as a
// cancellation, so the superseded fetch is swallowed rather than logged/captured as an error.
const abortPrevious = (controller: AbortController | null): void => {
    controller?.abort(new DOMException(NEW_QUERY_STARTED_ERROR_MESSAGE, 'AbortError'))
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface metricsViewerLogicValues {
    items: MetricNameItem[] // metricNamePickerLogic
    pickerServices: string[] // metricNamePickerLogic
    currentTeamId: number | null // teamLogic
    timezone: string // teamLogic
    activeClause: MetricsViewerClause
    activeClauseIndex: number
    aggregation: MetricAggregation | null
    anomalyAbortController: AbortController | null
    anomalyBadge: MetricsAnomalyBadge | null
    anomalyFingerprint: string
    anomalyQuery: MetricsAnomalyRequestBody | null
    anomalyReport: _MetricAnomalyReportApi | null
    anomalyReportLoading: boolean
    anomalyTopMovers: MetricTopMoverRow[]
    attributeEndpointFilters: Record<string, string>
    attributeKeyOptions: {
        key: string
        label: string
        valueCount: number
    }[]
    attributeKeyOptionsLoading: boolean
    chartSeries: MetricsChartSeries[]
    correlationServices: string[]
    dateFrom: string | null
    dateTo: string | null
    displayType: MetricsDisplayType
    filterGroup: UniversalFiltersGroup
    formula: string
    goalLines: GoalLine[]
    groupByKeys: string[]
    groupBySearch: string
    hasMetricName: boolean
    hasQuery: boolean
    hasResults: boolean
    heatmapEligible: boolean
    histogramQueryNode: MetricsHistogramQuery | null
    interval: string | null
    isAddToDashboardModalOpen: boolean
    isHeatmap: boolean
    language: MetricsQueryLanguage
    lastSavedQueryNode: MetricsHistogramQuery | MetricsQuery | null
    liveRefresh: boolean
    metricName: string
    metricsDisplay: MetricsDisplaySettings | undefined
    metricsQueryNode: MetricsQuery | null
    namedClauses: MetricsViewerClause[]
    noQueryReason: string | undefined
    pendingAddToDashboard: boolean
    pendingAlert: boolean
    queryAbortController: AbortController | null
    queryDraft: string
    queryError: string | null
    queryFilters: _MetricFilterApi[]
    queryFingerprint: string
    queryLoading: boolean
    queryPayload: MetricsQueryRequestBody | null
    queryResults: MetricsViewerSeries[]
    queryResultsLoading: boolean
    queryState: MetricsViewerQueryState
    queryText: string
    queryTextChanged: boolean
    rangeFunction: MetricRangeFunction | null
    reduce: MetricsReducer
    refreshCount: number
    savedInsight: InsightModel | null
    savedInsightLoading: boolean
    savedQueryNode: MetricsHistogramQuery | MetricsQuery | null
    selectedMetricType: OtelMetricTypeEnumApi | null
    selectedServices: string[]
    seriesCapReached: boolean
    statGoodDirection: MetricsStatGoodDirection
    statSparkline: boolean
    viewerClauses: MetricsViewerClause[]
    yAxisSettings: MetricsYAxisSettings
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface metricsViewerLogicActions {
    loadItemsSuccess: (
        fullItems: _MetricPickerNameApi[],
        payload?: void | undefined
    ) => {
        fullItems: _MetricPickerNameApi[]
        payload?: void | undefined
    } // metricNamePickerLogic
    searchItemsSuccess: (
        searchedItems: _MetricPickerNameApi[],
        payload?: void | undefined
    ) => {
        payload?: void | undefined
        searchedItems: _MetricPickerNameApi[]
    } // metricNamePickerLogic
    setServices: (services: string[]) => {
        services: string[]
    } // metricNamePickerLogic
    addAttributeFilter: (
        key: string,
        value: string
    ) => {
        key: string
        value: string
    }
    addClause: () => {
        value: true
    }
    addGoalLine: () => {
        value: true
    }
    addToDashboard: () => {
        value: true
    }
    applyQuery: (query: MetricsQuery) => {
        query: MetricsQuery
    }
    backfillClauses: (updates: MetricsViewerClauseBackfill[]) => {
        updates: MetricsViewerClauseBackfill[]
    }
    cancelInProgressAnomaly: (controller: AbortController | null) => {
        controller: AbortController | null
    }
    cancelInProgressQuery: (controller: AbortController | null) => {
        controller: AbortController | null
    }
    clearAnomaly: () => any
    clearAnomalyFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    clearAnomalySuccess: (
        anomalyReport: null,
        payload?: any
    ) => {
        anomalyReport: null
        payload?: any
    }
    closeAddToDashboardModal: () => {
        value: true
    }
    createAlert: () => {
        value: true
    }
    duplicateClause: (index: number) => {
        index: number
    }
    fetchAnomaly: (_: any) => any
    fetchAnomalyFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    fetchAnomalySuccess: (
        anomalyReport: _MetricAnomalyReportApi | null,
        payload?: any
    ) => {
        anomalyReport: _MetricAnomalyReportApi | null
        payload?: any
    }
    fetchQueryResults: (_: any) => any
    fetchQueryResultsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    fetchQueryResultsSuccess: (
        queryResults: MetricsViewerSeries[],
        payload?: any
    ) => {
        queryResults: MetricsViewerSeries[]
        payload?: any
    }
    liveRefreshTick: () => {
        value: true
    }
    loadAttributeKeyOptions: (_: any) => any
    loadAttributeKeyOptionsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadAttributeKeyOptionsSuccess: (
        attributeKeyOptions: {
            key: string
            label: string
            valueCount: number
        }[],
        payload?: any
    ) => {
        attributeKeyOptions: {
            key: string
            label: string
            valueCount: number
        }[]
        payload?: any
    }
    openAddToDashboardModal: () => {
        value: true
    }
    refresh: () => {
        value: true
    }
    removeClause: (index: number) => {
        index: number
    }
    removeGoalLine: (index: number) => {
        index: number
    }
    resetPendingAlert: () => {
        value: true
    }
    runQueryText: () => {
        value: true
    }
    saveAsInsight: () => any
    saveAsInsightFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    saveAsInsightSuccess: (
        savedInsight: InsightModel<Node<Record<string, any>>> | null,
        payload?: any
    ) => {
        savedInsight: InsightModel<Node<Record<string, any>>> | null
        payload?: any
    }
    setActiveClauseIndex: (index: number) => {
        index: number
    }
    setAggregation: (aggregation: MetricAggregation | null) => {
        aggregation: MetricAggregation | null
    }
    setAnomalyAbortController: (controller: AbortController | null) => {
        controller: AbortController | null
    }
    setClauses: (
        clauses: MetricsViewerClause[],
        formula: string
    ) => {
        clauses: MetricsViewerClause[]
        formula: string
    }
    setDateFrom: (dateFrom: string | null) => {
        dateFrom: string | null
    }
    setDateTo: (dateTo: string | null) => {
        dateTo: string | null
    }
    setDisplayType: (displayType: MetricsDisplayType) => {
        displayType: MetricsDisplayType
    }
    setFilterGroup: (filterGroup: UniversalFiltersGroup) => {
        filterGroup: UniversalFiltersGroup
    }
    setFormula: (formula: string) => {
        formula: string
    }
    setGroupByKeys: (groupByKeys: string[]) => {
        groupByKeys: string[]
    }
    setGroupBySearch: (groupBySearch: string) => {
        groupBySearch: string
    }
    setInterval: (interval: string | null) => {
        interval: string | null
    }
    setLastSavedQueryNode: (query: MetricsHistogramQuery | MetricsQuery) => {
        query: MetricsHistogramQuery | MetricsQuery
    }
    setLiveRefresh: (liveRefresh: boolean) => {
        liveRefresh: boolean
    }
    setMetricName: (metricName: string) => {
        metricName: string
    }
    setQueryAbortController: (controller: AbortController | null) => {
        controller: AbortController | null
    }
    setQueryDraft: (queryDraft: string) => {
        queryDraft: string
    }
    setQueryText: (queryText: string) => {
        queryText: string
    }
    setRangeFunction: (rangeFunction: MetricRangeFunction | null) => {
        rangeFunction: MetricRangeFunction | null
    }
    setReduce: (reduce: MetricsReducer) => {
        reduce: MetricsReducer
    }
    setSelectedMetricType: (metricType: OtelMetricTypeEnumApi | null) => {
        metricType: OtelMetricTypeEnumApi | null
    }
    setStatGoodDirection: (statGoodDirection: MetricsStatGoodDirection) => {
        statGoodDirection: MetricsStatGoodDirection
    }
    setStatSparkline: (statSparkline: boolean) => {
        statSparkline: boolean
    }
    setYAxisSetting: (
        key: keyof MetricsYAxisSettings,
        value: boolean | number | string | undefined
    ) => {
        key: keyof MetricsYAxisSettings
        value: boolean | number | string | undefined
    }
    updateGoalLine: (
        index: number,
        key: keyof GoalLine,
        value: boolean | number | string
    ) => {
        index: number
        key: keyof GoalLine
        value: boolean | number | string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface metricsViewerLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        viewerClauses: (queryState: MetricsViewerQueryState) => MetricsViewerClause[]
        activeClauseIndex: (queryState: MetricsViewerQueryState) => number
        formula: (queryState: MetricsViewerQueryState) => string
        activeClause: (viewerClauses: MetricsViewerClause[], activeClauseIndex: number) => MetricsViewerClause
        metricName: (activeClause: MetricsViewerClause) => string
        selectedMetricType: (activeClause: MetricsViewerClause) => OtelMetricTypeEnumApi | null
        rangeFunction: (activeClause: MetricsViewerClause) => MetricRangeFunction | null
        aggregation: (activeClause: MetricsViewerClause) => MetricAggregation | null
        groupByKeys: (activeClause: MetricsViewerClause) => string[]
        filterGroup: (activeClause: MetricsViewerClause) => UniversalFiltersGroup
        namedClauses: (viewerClauses: MetricsViewerClause[]) => MetricsViewerClause[]
        hasMetricName: (namedClauses: MetricsViewerClause[]) => boolean
        hasQuery: (language: MetricsQueryLanguage, hasMetricName: boolean, queryText: string) => boolean
        noQueryReason: (hasQuery: boolean, language: MetricsQueryLanguage) => string | undefined
        queryPayload: (
            namedClauses: MetricsViewerClause[],
            formula: string,
            interval: string | null
        ) => MetricsQueryRequestBody | null
        queryFingerprint: (
            queryPayload: MetricsQueryRequestBody | null,
            language: MetricsQueryLanguage,
            queryText: string,
            interval: string | null
        ) => string
        anomalyQuery: (namedClauses: MetricsViewerClause[], formula: string) => MetricsAnomalyRequestBody | null
        anomalyFingerprint: (anomalyQuery: MetricsAnomalyRequestBody | null) => string
        metricsDisplay: (
            displayType: MetricsDisplayType,
            goalLines: GoalLine[],
            yAxisSettings: MetricsYAxisSettings,
            reduce: MetricsReducer,
            statSparkline: boolean,
            statGoodDirection: MetricsStatGoodDirection
        ) => MetricsDisplaySettings | undefined
        metricsQueryNode: (
            namedClauses: MetricsViewerClause[],
            formula: string,
            dateFrom: string | null,
            dateTo: string | null,
            metricsDisplay: MetricsDisplaySettings | undefined,
            interval: string | null,
            language: MetricsQueryLanguage,
            queryText: string
        ) => MetricsQuery | null
        queryTextChanged: (queryDraft: string, queryText: string) => boolean
        isHeatmap: (displayType: MetricsDisplayType, histogramQueryNode: MetricsHistogramQuery | null) => boolean
        heatmapEligible: (
            language: MetricsQueryLanguage,
            namedClauses: MetricsViewerClause[],
            formula: string
        ) => boolean
        histogramQueryNode: (
            namedClauses: MetricsViewerClause[],
            heatmapEligible: boolean,
            dateFrom: string | null,
            dateTo: string | null
        ) => MetricsHistogramQuery | null
        savedQueryNode: (
            displayType: MetricsDisplayType,
            metricsQueryNode: MetricsQuery | null,
            histogramQueryNode: MetricsHistogramQuery | null
        ) => MetricsHistogramQuery | MetricsQuery | null
        queryFilters: (activeClause: MetricsViewerClause) => _MetricFilterApi[]
        selectedServices: (activeClause: MetricsViewerClause) => string[]
        correlationServices: (selectedServices: string[], queryResults: MetricsViewerSeries[]) => string[]
        attributeEndpointFilters: (
            dateFrom: string | null,
            dateTo: string | null,
            timezone: string
        ) => Record<string, string>
        chartSeries: (queryResults: MetricsViewerSeries[]) => MetricsChartSeries[]
        hasResults: (queryResults: MetricsViewerSeries[]) => boolean
        seriesCapReached: (viewerClauses: MetricsViewerClause[], queryResults: MetricsViewerSeries[]) => boolean
        anomalyTopMovers: (anomalyReport: _MetricAnomalyReportApi | null) => MetricTopMoverRow[]
        anomalyBadge: (anomalyReport: _MetricAnomalyReportApi | null) => MetricsAnomalyBadge | null
    }
}

export type metricsViewerLogicType = MakeLogicType<
    metricsViewerLogicValues,
    metricsViewerLogicActions,
    MetricsViewerLogicProps,
    metricsViewerLogicMeta
>

export const metricsViewerLogic = kea<metricsViewerLogicType>([
    props({} as MetricsViewerLogicProps),
    key((props) => props.key ?? 'viewer'),
    path((key) => ['products', 'metrics', 'frontend', 'components', 'metricsViewerLogic', key]),
    connect(() => ({
        values: [
            teamLogic,
            ['currentTeamId', 'timezone'],
            metricNamePickerLogic,
            ['items', 'services as pickerServices'],
        ],
        actions: [metricNamePickerLogic, ['loadItemsSuccess', 'searchItemsSuccess', 'setServices']],
    })),
    actions({
        // The single-clause setters target the active clause, so everything that
        // followed the viewer's one metric (URL sync, samples, usage tracking)
        // keeps working unchanged with several clauses on screen.
        setMetricName: (metricName: string) => ({ metricName }),
        setSelectedMetricType: (metricType: OtelMetricTypeEnumApi | null) => ({ metricType }),
        // Null removes the aggregation, so each series gets its own line.
        setAggregation: (aggregation: MetricAggregation | null) => ({ aggregation }),
        setRangeFunction: (rangeFunction: MetricRangeFunction | null) => ({ rangeFunction }),
        setGroupByKeys: (groupByKeys: string[]) => ({ groupByKeys }),
        setFilterGroup: (filterGroup: UniversalFiltersGroup) => ({ filterGroup }),
        addClause: true,
        removeClause: (index: number) => ({ index }),
        duplicateClause: (index: number) => ({ index }),
        setActiveClauseIndex: (index: number) => ({ index }),
        setFormula: (formula: string) => ({ formula }),
        // Bulk replace, used by the scene's URL restore.
        setClauses: (clauses: MetricsViewerClause[], formula: string) => ({ clauses, formula }),
        // The picker's late type backfill, applied to every clause in one
        // pass so a 10-clause deep link costs one reducer run and one URL write.
        backfillClauses: (updates: MetricsViewerClauseBackfill[]) => ({ updates }),
        setDateFrom: (dateFrom: string | null) => ({ dateFrom }),
        setDateTo: (dateTo: string | null) => ({ dateTo }),
        // Null means auto: the backend picks a step from the range.
        setInterval: (interval: string | null) => ({ interval }),
        setLiveRefresh: (liveRefresh: boolean) => ({ liveRefresh }),
        // One auto-refresh cycle. The chart and the facet rail both reload on it.
        liveRefreshTick: true,
        // Reloads everything the chart area shows: the series, the anomaly badge and the heatmap.
        refresh: true,
        setGroupBySearch: (groupBySearch: string) => ({ groupBySearch }),
        // Narrows the chart to one label value, from the anomaly panel's ranked movers.
        addAttributeFilter: (key: string, value: string) => ({ key, value }),
        // Saves the current query as an insight (reusing the last save while the
        // query is unchanged) and opens the dashboard picker for it.
        addToDashboard: true,
        openAddToDashboardModal: true,
        closeAddToDashboardModal: true,
        setLastSavedQueryNode: (query: MetricsQuery | MetricsHistogramQuery) => ({ query }),
        // Saves the current query as an insight (reusing the last save while the query is
        // unchanged) and routes to its alerts page, where the shared insight-alert form
        // builds a MetricsAlertConfig on it. Surfaces insight alerts for metrics instead of
        // a parallel metrics-specific alert model.
        createAlert: true,
        // Clears the armed createAlert flag after the success listener has routed to the alerts
        // page, so a later plain save isn't mis-routed. Resetting in the reducer on
        // saveAsInsightSuccess wouldn't work — reducers run before listeners, so the listener
        // would already read it cleared and never route.
        resetPendingAlert: true,
        // AbortController plumbing mirrors logsViewerDataLogic: a `cancelInProgress`
        // action aborts the previous controller before storing the new one.
        setQueryAbortController: (controller: AbortController | null) => ({ controller }),
        cancelInProgressQuery: (controller: AbortController | null) => ({ controller }),
        setAnomalyAbortController: (controller: AbortController | null) => ({ controller }),
        cancelInProgressAnomaly: (controller: AbortController | null) => ({ controller }),
        // Chart presentation. These ride along on the saved query node but never reach the query
        // engine, so changing one re-renders without refetching.
        setDisplayType: (displayType: MetricsDisplayType) => ({ displayType }),
        addGoalLine: true,
        updateGoalLine: (index: number, key: keyof GoalLine, value: string | number | boolean) => ({
            index,
            key,
            value,
        }),
        removeGoalLine: (index: number) => ({ index }),
        setYAxisSetting: (key: keyof MetricsYAxisSettings, value: number | string | boolean | undefined) => ({
            key,
            value,
        }),
        setReduce: (reduce: MetricsReducer) => ({ reduce }),
        setStatSparkline: (statSparkline: boolean) => ({ statSparkline }),
        setStatGoodDirection: (statGoodDirection: MetricsStatGoodDirection) => ({ statGoodDirection }),
        // PromQL and SQL modes: the draft follows each keystroke, and only a run moves it into the
        // query, so typing does not run a half-written query.
        setQueryDraft: (queryDraft: string) => ({ queryDraft }),
        setQueryText: (queryText: string) => ({ queryText }),
        runQueryText: true,
        // Replaces the whole query, as a language switch does.
        applyQuery: (query: MetricsQuery) => ({ query }),
    }),
    reducers(({ props }) => ({
        // The clause list, active index, and formula live in one reducer so the
        // active-clause setters can resolve their target synchronously — URL sync
        // and connected listeners read the updated value in the same dispatch.
        queryState: [
            (props.initialQuery
                ? queryStateFromNode(props.initialQuery)
                : DEFAULT_QUERY_STATE) as MetricsViewerQueryState,
            {
                applyQuery: (_, { query }) => queryStateFromNode(query),
                setMetricName: (state, { metricName }) =>
                    withActiveClause(state, (clause) => ({ ...clause, metricName })),
                // The picked metric's type, latched at pick time (and backfilled if the
                // picker list arrives later). Not derived from the picker's `items` —
                // those are live search results, so typing a new search would wipe a
                // derived value and queries/saves would silently go untyped.
                // A histogram's scalar value is the running sum of observations, so a histogram clause
                // without operations charts a bucket percentile instead. A type without buckets cannot
                // keep a histogram percentile.
                setSelectedMetricType: (state, { metricType }) =>
                    withActiveClause(state, (clause) => {
                        if (metricType === clause.selectedMetricType) {
                            return clause
                        }
                        let aggregation = clause.aggregation
                        if (!aggregation && defaultsToHistogramQuantile(metricType, clause.rangeFunction)) {
                            aggregation = DEFAULT_HISTOGRAM_AGGREGATION
                        } else if (isHistogramOnlyAggregation(aggregation) && !supportsHistogramQuantile(metricType)) {
                            aggregation = fallbackAggregation(clause.groupByKeys)
                        }
                        return { ...clause, selectedMetricType: metricType, aggregation }
                    }),
                // The backend cannot apply a histogram percentile after a range function, so the later
                // of the two picks replaces the other.
                setAggregation: (state, { aggregation }) =>
                    // Without an aggregation there is nothing to split by.
                    withActiveClause(state, (clause) => ({
                        ...clause,
                        aggregation,
                        rangeFunction: isHistogramOnlyAggregation(aggregation) ? null : clause.rangeFunction,
                        groupByKeys: aggregation ? clause.groupByKeys : [],
                    })),
                setRangeFunction: (state, { rangeFunction }) =>
                    withActiveClause(state, (clause) => ({
                        ...clause,
                        rangeFunction,
                        aggregation:
                            rangeFunction && isHistogramOnlyAggregation(clause.aggregation)
                                ? fallbackAggregation(clause.groupByKeys)
                                : clause.aggregation,
                    })),
                // Attribute keys to split the clause into one series each (e.g. ['service.name', 'env']).
                // Grouping needs an aggregation to combine series, so a clause without one gets a default.
                setGroupByKeys: (state, { groupByKeys }) =>
                    withActiveClause(state, (clause) => ({
                        ...clause,
                        groupByKeys,
                        aggregation:
                            clause.aggregation ??
                            (groupByKeys.length && clause.metricName.trim() === DERIVED_APDEX_METRIC
                                ? 'avg'
                                : groupByKeys.length &&
                                    defaultsToHistogramQuantile(clause.selectedMetricType, clause.rangeFunction)
                                  ? DEFAULT_HISTOGRAM_AGGREGATION
                                  : fallbackAggregation(groupByKeys)),
                    })),
                // The clause's UniversalFilters group; converted into backend matchers by `metricFiltersForGroup`.
                setFilterGroup: (state, { filterGroup }) =>
                    withActiveClause(state, (clause) => ({ ...clause, filterGroup })),
                backfillClauses: (state, { updates }) => ({
                    ...state,
                    clauses: state.clauses.map((clause, index) => {
                        const update = updates.find((u) => u.index === index)
                        if (!update) {
                            return clause
                        }
                        return {
                            ...clause,
                            // A backfill never overrides a latched type.
                            ...(clause.selectedMetricType === null ? { selectedMetricType: update.metricType } : {}),
                        }
                    }),
                }),
                addClause: (state) => {
                    const name = nextClauseAlias(state.clauses)
                    if (!name) {
                        return state
                    }
                    // The new clause becomes active so the picker and samples follow it.
                    return {
                        ...state,
                        clauses: [...state.clauses, createViewerClause(name)],
                        activeClauseIndex: state.clauses.length,
                    }
                },
                duplicateClause: (state, { index }) => {
                    const source = state.clauses[index]
                    const name = nextClauseAlias(state.clauses)
                    if (!source || !name) {
                        return state
                    }
                    const clauses = [...state.clauses]
                    clauses.splice(index + 1, 0, { ...source, name })
                    return { ...state, clauses, activeClauseIndex: index + 1 }
                },
                removeClause: (state, { index }) => {
                    const removed = state.clauses[index]
                    if (state.clauses.length <= 1 || !removed) {
                        return state
                    }
                    const clauses = state.clauses.filter((_, i) => i !== index)
                    const active =
                        state.activeClauseIndex > index ? state.activeClauseIndex - 1 : state.activeClauseIndex
                    // A formula referencing the removed alias can only error; clearing it
                    // keeps the remaining series charted instead of an error banner.
                    // Aliases are word characters, so \b is an exact token boundary.
                    const formula = new RegExp(`\\b${removed.name}\\b`).test(state.formula) ? '' : state.formula
                    return {
                        clauses,
                        activeClauseIndex: Math.max(0, Math.min(active, clauses.length - 1)),
                        formula,
                    }
                },
                setActiveClauseIndex: (state, { index }) =>
                    state.clauses[index] ? { ...state, activeClauseIndex: index } : state,
                setFormula: (state, { formula }) => ({ ...state, formula: sanitizeFormulaInput(formula) }),
                setClauses: (state, { clauses, formula }) =>
                    clauses.length
                        ? {
                              clauses: clauses.slice(0, MAX_CLAUSES),
                              activeClauseIndex: 0,
                              formula: sanitizeFormulaInput(formula),
                          }
                        : state,
            },
        ],
        language: [
            (props.initialQuery?.language ?? 'builder') as MetricsQueryLanguage,
            { applyQuery: (_, { query }) => queryLanguage(query) },
        ],
        queryText: [
            props.initialQuery ? metricsQueryText(props.initialQuery) : '',
            {
                setQueryText: (_, { queryText }) => queryText,
                applyQuery: (_, { query }) => metricsQueryText(query),
            },
        ],
        queryDraft: [
            props.initialQuery ? metricsQueryText(props.initialQuery) : '',
            {
                setQueryDraft: (_, { queryDraft }) => queryDraft,
                setQueryText: (_, { queryText }) => queryText,
                applyQuery: (_, { query }) => metricsQueryText(query),
            },
        ],
        dateFrom: [
            (props.initialQuery?.dateRange?.date_from ?? DEFAULT_DATE_FROM) as string | null,
            { setDateFrom: (_, { dateFrom }) => dateFrom },
        ],
        dateTo: [
            (props.initialQuery?.dateRange?.date_to ?? null) as string | null,
            { setDateTo: (_, { dateTo }) => dateTo },
        ],
        interval: [
            (props.initialQuery?.interval ?? null) as string | null,
            { setInterval: (_, { interval }) => interval },
        ],
        liveRefresh: [false, { setLiveRefresh: (_, { liveRefresh }) => liveRefresh }],
        // The heatmap loads through its own query node, which remounts when this changes.
        refreshCount: [0, { refresh: (count) => count + 1 }],
        // Free-text search backing the group-by attribute-key autocomplete.
        groupBySearch: ['' as string, { setGroupBySearch: (_, { groupBySearch }) => groupBySearch }],
        queryAbortController: [
            null as AbortController | null,
            { setQueryAbortController: (_, { controller }) => controller },
        ],
        anomalyAbortController: [
            null as AbortController | null,
            { setAnomalyAbortController: (_, { controller }) => controller },
        ],
        displayType: [
            (props.initialQuery?.display?.type ?? DEFAULT_DISPLAY_TYPE) as MetricsDisplayType,
            { setDisplayType: (_, { displayType }) => displayType },
        ],
        goalLines: [
            (props.initialQuery?.display?.goalLines ?? []) as GoalLine[],
            {
                addGoalLine: (state) => [...state, { label: '', value: 0 }],
                updateGoalLine: (state, { index, key, value }) =>
                    state.map((line, i) => (i === index ? { ...line, [key]: value } : line)),
                removeGoalLine: (state, { index }) => state.filter((_, i) => i !== index),
            },
        ],
        yAxisSettings: [
            (props.initialQuery?.display?.yAxis ?? {}) as MetricsYAxisSettings,
            {
                // An undefined value clears the setting rather than persisting an explicit
                // undefined, so an emptied number input goes back to automatic.
                setYAxisSetting: (state, { key, value }) => {
                    const next = { ...state }
                    if (value === undefined) {
                        delete next[key]
                    } else {
                        Object.assign(next, { [key]: value })
                    }
                    return next
                },
            },
        ],
        // Seeded through resolveReducer so a node saved with the deprecated `statSummary` keeps
        // its summary when the editor rebuilds `display`.
        reduce: [
            resolveReducer(props.initialQuery?.display) as MetricsReducer,
            { setReduce: (_, { reduce }) => reduce },
        ],
        statSparkline: [
            props.initialQuery?.display?.statSparkline !== false,
            { setStatSparkline: (_, { statSparkline }) => statSparkline },
        ],
        statGoodDirection: [
            (props.initialQuery?.display?.statGoodDirection ?? 'up') as MetricsStatGoodDirection,
            { setStatGoodDirection: (_, { statGoodDirection }) => statGoodDirection },
        ],
        isAddToDashboardModalOpen: [
            false,
            {
                openAddToDashboardModal: () => true,
                closeAddToDashboardModal: () => false,
            },
        ],
        // The query node exactly as the last successful save sent it. The reuse
        // check compares against this, not the server-returned insight.query —
        // the API may normalize the stored node (injected defaults, version
        // stamps), and a comparison against that would never match and would
        // save a duplicate insight on every click.
        lastSavedQueryNode: [
            null as MetricsQuery | MetricsHistogramQuery | null,
            { setLastSavedQueryNode: (_, { query }) => query },
        ],
        // Armed while an addToDashboard-initiated save is in flight, so the success
        // path opens the modal instead of the "View insight" toast. Not reset on
        // success by a reducer — the success listener must still read it as armed.
        pendingAddToDashboard: [
            false,
            {
                addToDashboard: (state) => (canCreateMetricsInsight() ? true : state),
                openAddToDashboardModal: () => false,
                saveAsInsightFailure: () => false,
            },
        ],
        // Armed while a createAlert-initiated save is in flight, so the success listener routes to
        // the alerts page instead of showing the "View insight" toast. Reducers run before listeners,
        // so this can't reset on saveAsInsightSuccess (the listener needs to read it still armed);
        // the listener clears it via resetPendingAlert after routing. Cleared on failure.
        pendingAlert: [
            false,
            {
                createAlert: (state) => (canCreateMetricsInsight() ? true : state),
                resetPendingAlert: () => false,
                saveAsInsightFailure: () => false,
            },
        ],
        // A real query failure (bad regex, 500, timeout) — surfaced as a banner so it isn't mistaken
        // for the empty-result state. Cleared when a new query starts or one succeeds; an aborted
        // (superseded) query leaves the previous state untouched so refetches don't flash an error.
        queryError: [
            null as string | null,
            {
                fetchQueryResults: () => null,
                fetchQueryResultsSuccess: () => null,
                fetchQueryResultsFailure: (state, { error }) =>
                    isUserInitiatedError(error) ? state : error || 'Something went wrong running this query.',
            },
        ],
        // Rides out superseded-query aborts, so the UI must read it instead of the auto
        // `queryResultsLoading`, which drops mid-refetch and flashes the empty state.
        queryLoading: [false as boolean, abortResilientLoading('fetchQueryResults')],
    })),
    listeners(({ actions, values, cache }) => {
        // Recovers each clause's type when the metric names were set before the picker's list
        // arrived — the shape of a deep link on a cold load. An already-latched type is left alone.
        const backfillClauseTypes = (): void => {
            const updates: MetricsViewerClauseBackfill[] = []
            values.viewerClauses.forEach((clause, index) => {
                const trimmedName = clause.metricName.trim()
                if (!trimmedName) {
                    return
                }
                const known = toKnownMetricType(values.items.find((item) => item.name === trimmedName)?.metric_type)
                if (known && clause.selectedMetricType === null) {
                    updates.push({ index, metricType: known })
                }
            })
            if (updates.length) {
                actions.backfillClauses(updates)
            }
        }
        // Narrows the metric picker to the active clause's service chips, so it offers
        // only the metrics they report. The scope is compared before pushing so an
        // unrelated edit does not refetch the list.
        const syncPickerServices = (): void => {
            if (!objectsEqual(values.selectedServices, values.pickerServices)) {
                actions.setServices(values.selectedServices)
            }
        }
        // The heatmap display is valid only while the query stays eligible. Every change
        // that can end eligibility (a formula, a second clause, a group-by, a URL restore,
        // a switch to PromQL or SQL) must fall back, or "heatmap" stays selected while the viewer renders a time
        // series and saving silently does nothing (savedQueryNode is null).
        const resetHeatmapIfIneligible = (): void => {
            if (values.displayType === 'heatmap' && !values.heatmapEligible) {
                actions.setDisplayType(DEFAULT_DISPLAY_TYPE)
            }
        }
        return {
            // A panel whose registry entry needs grouped data cannot stay selected once nothing
            // is grouped anymore — fall back rather than render it against a result shape it
            // does not support.
            setGroupByKeys: ({ groupByKeys }) => {
                if (
                    groupByKeys.length === 0 &&
                    !values.viewerClauses.some((clause) => clause.groupByKeys.length > 0) &&
                    METRICS_PANELS[values.displayType]?.needsGroupBy
                ) {
                    actions.setDisplayType(DEFAULT_DISPLAY_TYPE)
                }
                resetHeatmapIfIneligible()
            },
            setFormula: resetHeatmapIfIneligible,
            applyQuery: resetHeatmapIfIneligible,
            // `setFilterGroup` changes the active clause's chips; the clause-navigation
            // actions change which clause's chips are the scope.
            setFilterGroup: syncPickerServices,
            setActiveClauseIndex: syncPickerServices,
            addClause: () => {
                syncPickerServices()
                resetHeatmapIfIneligible()
            },
            removeClause: () => {
                syncPickerServices()
                resetHeatmapIfIneligible()
            },
            duplicateClause: () => {
                syncPickerServices()
                resetHeatmapIfIneligible()
            },
            addAttributeFilter: ({ key, value }) => {
                const inner = values.filterGroup.values[0] as UniversalFiltersGroup
                const existingIndex = inner.values.findIndex(
                    (filter) =>
                        !isUniversalGroupFilterLike(filter) &&
                        'key' in filter &&
                        filter.key === key &&
                        'operator' in filter &&
                        filter.operator === PropertyOperator.Exact
                )
                const existing = existingIndex >= 0 ? (inner.values[existingIndex] as UniversalFilterValue) : null
                const existingValues = existing ? toValueStrings('value' in existing ? existing.value : null) : []
                if (existingValues.includes(value)) {
                    return
                }
                // Two chips on one key are ANDed, and no series equals both values, so a second pick of
                // the same key widens the chip it already has instead of adding another.
                const chip = {
                    type: PropertyFilterType.MetricAttribute,
                    key,
                    value: [...existingValues, value],
                    operator: PropertyOperator.Exact,
                }
                const nextValues = [...inner.values]
                if (existingIndex >= 0) {
                    nextValues[existingIndex] = chip as UniversalFilterValue
                } else {
                    nextValues.push(chip as UniversalFilterValue)
                }
                actions.setFilterGroup({
                    ...values.filterGroup,
                    values: [
                        { ...inner, values: nextValues as UniversalFiltersGroup['values'] },
                        ...values.filterGroup.values.slice(1),
                    ],
                })
            },
            setMetricName: ({ metricName }) => {
                const metricType = values.items.find((item) => item.name === metricName.trim())?.metric_type
                const knownType = toKnownMetricType(metricType)
                actions.setSelectedMetricType(knownType)
                // A distribution metric leaving the chart can't keep the heatmap display —
                // fall back rather than render it against a metric with no histogram.
                if (values.displayType === 'heatmap' && (!knownType || !HISTOGRAM_METRIC_TYPES.includes(knownType))) {
                    actions.setDisplayType(DEFAULT_DISPLAY_TYPE)
                }
            },
            loadItemsSuccess: backfillClauseTypes,
            searchItemsSuccess: backfillClauseTypes,
            // A URL restore replaces every clause at once and never ran the pick-time
            // latch, so it needs the same backfill against whatever the picker has.
            setClauses: () => {
                backfillClauseTypes()
                syncPickerServices()
                resetHeatmapIfIneligible()
            },
            saveAsInsightFailure: ({ error }) => {
                lemonToast.error(`Failed to save insight: ${error}`)
            },
            runQueryText: () => {
                actions.setQueryText(values.queryDraft.trim())
            },
            addToDashboard: () => {
                if (!canCreateMetricsInsight() || !values.savedQueryNode) {
                    return
                }
                // Re-clicking with an unchanged query reuses the saved insight instead
                // of littering saved insights with duplicates.
                if (values.savedInsight && objectsEqual(values.lastSavedQueryNode, values.savedQueryNode)) {
                    actions.openAddToDashboardModal()
                    return
                }
                actions.saveAsInsight()
            },
            saveAsInsightSuccess: ({ savedInsight }) => {
                if (savedInsight && values.pendingAddToDashboard) {
                    actions.openAddToDashboardModal()
                    return
                }
                if (savedInsight && values.pendingAlert) {
                    router.actions.push(urls.insightAlerts(savedInsight.short_id))
                    // Clear the armed flag so a later plain save isn't mis-routed to the alerts page.
                    actions.resetPendingAlert()
                }
            },
            createAlert: () => {
                if (!canCreateMetricsInsight() || !values.savedQueryNode) {
                    return
                }
                // Reuse the saved insight while the query is unchanged; route straight to its
                // alerts page since no save (and so no saveAsInsightSuccess) is coming.
                if (values.savedInsight && objectsEqual(values.lastSavedQueryNode, values.savedQueryNode)) {
                    router.actions.push(urls.insightAlerts(values.savedInsight.short_id))
                    return
                }
                actions.saveAsInsight()
            },
            setGroupBySearch: () => {
                actions.loadAttributeKeyOptions({})
            },
            cancelInProgressQuery: ({ controller }) => {
                abortPrevious(values.queryAbortController)
                actions.setQueryAbortController(controller)
            },
            cancelInProgressAnomaly: ({ controller }) => {
                abortPrevious(values.anomalyAbortController)
                actions.setAnomalyAbortController(controller)
            },
            setLiveRefresh: ({ liveRefresh }) => {
                if (!liveRefresh) {
                    cache.disposables.dispose(LIVE_REFRESH_KEY)
                    return
                }
                // pauseOnPageHidden (default) stops polling on a hidden tab and resumes on focus.
                cache.disposables.add(() => {
                    const intervalId = setInterval(() => actions.liveRefreshTick(), LIVE_REFRESH_MS)
                    return () => clearInterval(intervalId)
                }, LIVE_REFRESH_KEY)
            },
            liveRefreshTick: () => {
                actions.refresh()
            },
            refresh: () => {
                actions.fetchQueryResults({})
                actions.fetchAnomaly({})
            },
        }
    }),
    loaders(({ values, actions }) => ({
        // Backs the group-by attribute-key autocomplete. Scope it to the active metric and
        // viewer window so choices match the data the clause can actually group; debounce to
        // match the chart fetch cadence.
        attributeKeyOptions: [
            [] as { key: string; label: string; valueCount: number }[],
            {
                loadAttributeKeyOptions: async (_, breakpoint) => {
                    if (!canViewMetrics()) {
                        return []
                    }
                    await breakpoint(300)
                    const dateFrom = resolveDate(values.dateFrom, values.timezone) ?? undefined
                    const dateTo = resolveDate(values.dateTo, values.timezone) ?? undefined
                    const response = await metricsAttributesRetrieve(String(values.currentTeamId), {
                        search: values.groupBySearch,
                        ...(values.metricName.trim() ? { metricName: values.metricName.trim() } : {}),
                        ...(dateFrom ? { dateFrom } : {}),
                        ...(dateTo ? { dateTo } : {}),
                        limit: 100,
                    })
                    breakpoint()
                    return response.results.map((result) => ({
                        key: result.name,
                        label: result.name,
                        valueCount: result.value_count,
                    }))
                },
            },
        ],
        queryResults: [
            [] as MetricsViewerSeries[],
            {
                fetchQueryResults: async (_, breakpoint): Promise<MetricsViewerSeries[]> => {
                    if (!canViewMetrics()) {
                        return []
                    }
                    if (values.language !== 'builder') {
                        // PromQL and SQL run through the same query runner as a saved metrics insight.
                        const node = values.metricsQueryNode
                        if (!node || !values.queryText.trim()) {
                            return []
                        }
                        await breakpoint(300)
                        const controller = new AbortController()
                        actions.cancelInProgressQuery(controller)
                        const response = await performQuery(node, { signal: controller.signal })
                        breakpoint()
                        actions.setQueryAbortController(null)
                        return response.results.map((series) => ({
                            labels: series.labels,
                            points: series.points,
                            metric_name: series.metricName ?? null,
                            clause: series.clause ?? null,
                            unit: series.unit ?? null,
                            histogram_bounds: series.histogramBounds ?? null,
                        }))
                    }
                    const queryPayload = values.queryPayload
                    if (!queryPayload) {
                        return []
                    }
                    const dateFromISO = resolveDate(values.dateFrom, values.timezone)
                    if (!dateFromISO) {
                        return []
                    }
                    await breakpoint(300)
                    const dateToISO = resolveDate(values.dateTo, values.timezone) ?? undefined
                    const controller = new AbortController()
                    actions.cancelInProgressQuery(controller)
                    const response = await metricsQueryCreate(
                        String(values.currentTeamId),
                        {
                            query: {
                                ...queryPayload,
                                dateFrom: dateFromISO,
                                ...(dateToISO ? { dateTo: dateToISO } : {}),
                            },
                        },
                        { signal: controller.signal }
                    )
                    breakpoint()
                    actions.setQueryAbortController(null)
                    return response.results.map((series) => ({ ...series, points: series.points ?? [] }))
                },
            },
        ],
        savedInsight: [
            null as InsightModel | null,
            {
                saveAsInsight: async () => {
                    if (!canCreateMetricsInsight()) {
                        return null
                    }
                    const query = values.savedQueryNode
                    if (!query) {
                        return null
                    }
                    const insight = await insightsApi.create({
                        name: insightNameForViewerQuery(
                            values.language,
                            values.queryText,
                            values.namedClauses,
                            values.formula
                        ),
                        query,
                        saved: true,
                    })
                    actions.setLastSavedQueryNode(query)
                    // The add-to-dashboard and create-alert flows route onward instead of a toast.
                    if (!values.pendingAddToDashboard && !values.pendingAlert) {
                        lemonToast.success('Insight saved', {
                            button: {
                                label: 'View insight',
                                action: () => router.actions.push(urls.insightView(insight.short_id)),
                            },
                        })
                    }
                    return insight
                },
            },
        ],
        anomalyReport: [
            null as _MetricAnomalyReportApi | null,
            {
                clearAnomaly: () => null,
                fetchAnomaly: async (_, breakpoint) => {
                    if (!canViewMetrics()) {
                        return null
                    }
                    // Null while suppressed (multi-series or formula): a badge computed from
                    // one input clause would be attributed to the wrong chart line.
                    const anomalyQuery = values.anomalyQuery
                    if (!anomalyQuery) {
                        return null
                    }
                    const fromISO = resolveDate(values.dateFrom, values.timezone)
                    if (!fromISO) {
                        return null
                    }
                    const toISO = resolveDate(values.dateTo, values.timezone) ?? dayjs().toISOString()
                    const spanMs = dayjs(toISO).diff(dayjs(fromISO))
                    if (spanMs <= 0) {
                        return null
                    }
                    const anomalyFrom = dayjs(toISO)
                        .subtract(spanMs * ANOMALY_WINDOW_FRACTION, 'ms')
                        .toISOString()
                    await breakpoint(300)
                    const controller = new AbortController()
                    actions.cancelInProgressAnomaly(controller)
                    let report: _MetricAnomalyReportApi
                    try {
                        report = await metricsCharacterizeCreate(
                            String(values.currentTeamId),
                            {
                                query: {
                                    ...anomalyQuery,
                                    anomalyFrom,
                                    anomalyTo: toISO,
                                },
                            },
                            { signal: controller.signal }
                        )
                    } catch (error: any) {
                        if (error?.name === 'AbortError') {
                            throw error
                        }
                        // The badge is a nice-to-have: a failed characterization hides it rather than toasting.
                        actions.setAnomalyAbortController(null)
                        return null
                    }
                    breakpoint()
                    actions.setAnomalyAbortController(null)
                    return report
                },
            },
        ],
    })),
    selectors({
        viewerClauses: [(s) => [s.queryState], (queryState: MetricsViewerQueryState) => queryState.clauses],
        activeClauseIndex: [
            (s) => [s.queryState],
            (queryState: MetricsViewerQueryState) => queryState.activeClauseIndex,
        ],
        formula: [(s) => [s.queryState], (queryState: MetricsViewerQueryState) => queryState.formula],
        activeClause: [
            (s) => [s.viewerClauses, s.activeClauseIndex],
            (clauses: MetricsViewerClause[], activeClauseIndex: number): MetricsViewerClause =>
                clauses[activeClauseIndex] ?? clauses[0],
        ],
        // The single-clause vocabulary, kept as selectors over the active clause so
        // everything that followed the viewer's one metric still works unchanged.
        metricName: [(s) => [s.activeClause], (activeClause: MetricsViewerClause) => activeClause.metricName],
        selectedMetricType: [
            (s) => [s.activeClause],
            (activeClause: MetricsViewerClause) => activeClause.selectedMetricType,
        ],
        rangeFunction: [(s) => [s.activeClause], (activeClause: MetricsViewerClause) => activeClause.rangeFunction],
        aggregation: [(s) => [s.activeClause], (activeClause: MetricsViewerClause) => activeClause.aggregation],
        groupByKeys: [(s) => [s.activeClause], (activeClause: MetricsViewerClause) => activeClause.groupByKeys],
        filterGroup: [(s) => [s.activeClause], (activeClause: MetricsViewerClause) => activeClause.filterGroup],
        // The clauses that actually query something — a just-added blank row is
        // unsaved work in progress and stays out of every request and serialization.
        namedClauses: [
            (s) => [s.viewerClauses],
            (clauses: MetricsViewerClause[]): MetricsViewerClause[] =>
                clauses.filter((clause) => clause.metricName.trim().length > 0),
        ],
        hasMetricName: [(s) => [s.namedClauses], (namedClauses: MetricsViewerClause[]) => namedClauses.length > 0],
        // Whether there is anything to run: a picked metric, or PromQL or SQL text.
        hasQuery: [
            (s) => [s.language, s.hasMetricName, s.queryText],
            (language: MetricsQueryLanguage, hasMetricName: boolean, queryText: string): boolean =>
                language === 'builder' ? hasMetricName : queryText.trim() !== '',
        ],
        noQueryReason: [
            (s) => [s.hasQuery, s.language],
            (hasQuery: boolean, language: MetricsQueryLanguage): string | undefined =>
                hasQuery ? undefined : language === 'builder' ? 'Pick a metric first' : 'Write a query first',
        ],
        // The chart request minus the date range (resolved at fetch time). The fetch
        // loader sends this object verbatim, so the fingerprint below can't drift from
        // the real payload. Null when nothing queries anything yet.
        queryPayload: [
            (s) => [s.namedClauses, s.formula, s.interval],
            (
                namedClauses: MetricsViewerClause[],
                formula: string,
                interval: string | null
            ): MetricsQueryRequestBody | null =>
                namedClauses.length
                    ? {
                          clauses: namedClauses.map(clauseToApiClause),
                          ...(formula ? { formula } : {}),
                          ...(interval ? { interval: interval as MetricQueryIntervalEnumApi } : {}),
                      }
                    : null,
        ],
        // Effect key for the chart fetch: string-valued so equal queries compare equal,
        // and a blank-row add/remove (which changes `viewerClauses` but not the request)
        // doesn't refetch the chart and cascade into samples/exemplar reloads.
        queryFingerprint: [
            (s) => [s.queryPayload, s.language, s.queryText, s.interval],
            (
                queryPayload: MetricsQueryRequestBody | null,
                language: MetricsQueryLanguage,
                queryText: string,
                interval: string | null
            ): string => JSON.stringify(language === 'builder' ? queryPayload : { language, queryText, interval }),
        ],
        // The characterize request minus the anomaly window, null when the badge is
        // suppressed: with several clauses (or a formula result) there is no single
        // input series it could honestly describe. Sent verbatim by the loader.
        anomalyQuery: [
            (s) => [s.namedClauses, s.formula],
            (namedClauses: MetricsViewerClause[], formula: string): MetricsAnomalyRequestBody | null => {
                if (namedClauses.length !== 1 || formula) {
                    return null
                }
                const clause = namedClauses[0]
                const aggregation = singleAggregationForClause(clause)
                if (!aggregation) {
                    return null
                }
                const filters = metricFiltersForGroup(clause.filterGroup)
                return {
                    metricName: clause.metricName.trim(),
                    ...(isHistogramQuantileAggregation(aggregation)
                        ? histogramQuantileFields(aggregation)
                        : { aggregation }),
                    ...(filters.length ? { filters } : {}),
                }
            },
        ],
        // Same idea as queryFingerprint: the badge only refetches when its own request
        // changes — a group-by edit redraws the chart but not the characterization.
        anomalyFingerprint: [
            (s) => [s.anomalyQuery],
            (anomalyQuery: MetricsAnomalyRequestBody | null): string => JSON.stringify(anomalyQuery),
        ],
        // Chart settings as they'd be persisted, with every default omitted — an all-defaults
        // object would change the shape of newly-saved nodes for no gain.
        metricsDisplay: [
            (s) => [s.displayType, s.goalLines, s.yAxisSettings, s.reduce, s.statSparkline, s.statGoodDirection],
            (
                displayType: MetricsDisplayType,
                goalLines: GoalLine[],
                yAxisSettings: MetricsYAxisSettings,
                reduce: MetricsReducer,
                statSparkline: boolean,
                statGoodDirection: MetricsStatGoodDirection
            ): MetricsDisplaySettings | undefined => {
                const display: MetricsDisplaySettings = {
                    ...(displayType !== DEFAULT_DISPLAY_TYPE ? { type: displayType } : {}),
                    ...(goalLines.length ? { goalLines } : {}),
                    ...(Object.keys(yAxisSettings).length ? { yAxis: yAxisSettings } : {}),
                    ...(reduce !== DEFAULT_REDUCER ? { reduce } : {}),
                    ...(statSparkline ? {} : { statSparkline: false }),
                    ...(statGoodDirection === 'up' ? {} : { statGoodDirection }),
                }
                return Object.keys(display).length ? display : undefined
            },
        ],
        // The viewer state as a `MetricsQuery` schema node — what "Save as insight"
        // persists, so the saved tile re-runs exactly what the viewer shows.
        metricsQueryNode: [
            (s) => [
                s.namedClauses,
                s.formula,
                s.dateFrom,
                s.dateTo,
                s.metricsDisplay,
                s.interval,
                s.language,
                s.queryText,
            ],
            (
                namedClauses: MetricsViewerClause[],
                formula: string,
                dateFrom: string | null,
                dateTo: string | null,
                metricsDisplay: MetricsDisplaySettings | undefined,
                interval: string | null,
                language: MetricsQueryLanguage,
                queryText: string
            ): MetricsQuery | null => {
                const shared = {
                    dateRange: {
                        date_from: dateFrom ?? DEFAULT_DATE_FROM,
                        ...(dateTo ? { date_to: dateTo } : {}),
                    },
                    ...(interval ? { interval } : {}),
                    ...(metricsDisplay ? { display: metricsDisplay } : {}),
                }
                if (language !== 'builder') {
                    return {
                        kind: NodeKind.MetricsQuery,
                        clauses: [],
                        language,
                        ...(language === 'promql' ? { promql: queryText } : { sql: queryText }),
                        ...shared,
                    }
                }
                if (!namedClauses.length) {
                    return null
                }
                return {
                    kind: NodeKind.MetricsQuery,
                    clauses: namedClauses.map(clauseToNodeClause),
                    ...(formula ? { formula } : {}),
                    ...shared,
                }
            },
        ],
        queryTextChanged: [
            (s) => [s.queryDraft, s.queryText],
            (queryDraft: string, queryText: string): boolean => queryDraft.trim() !== queryText,
        ],
        // The heatmap renders one distribution, so it needs exactly one non-formula builder clause
        // on a distribution metric. The OTel type is latched at pick time (backfilled from the picker
        // list), so this doesn't flicker as the live picker search results change.
        // The heatmap draws a separate histogram query, so the time-series result does not feed it.
        isHeatmap: [
            (s) => [s.displayType, s.histogramQueryNode],
            (displayType: MetricsDisplayType, histogramQueryNode: MetricsHistogramQuery | null): boolean =>
                displayType === 'heatmap' && histogramQueryNode !== null,
        ],
        heatmapEligible: [
            (s) => [s.language, s.namedClauses, s.formula],
            (language: MetricsQueryLanguage, namedClauses: MetricsViewerClause[], formula: string): boolean =>
                language === 'builder' &&
                namedClauses.length === 1 &&
                !formula &&
                namedClauses[0].groupByKeys.length === 0 &&
                namedClauses[0].selectedMetricType !== null &&
                HISTOGRAM_METRIC_TYPES.includes(namedClauses[0].selectedMetricType),
        ],
        // The viewer state as a `MetricsHistogramQuery` schema node — the heatmap's query, built
        // from the same clause and window as the time-series node so the tile re-runs exactly
        // what the viewer shows. Null while the query can't grid a distribution.
        histogramQueryNode: [
            (s) => [s.namedClauses, s.heatmapEligible, s.dateFrom, s.dateTo],
            (
                namedClauses: MetricsViewerClause[],
                heatmapEligible: boolean,
                dateFrom: string | null,
                dateTo: string | null
            ): MetricsHistogramQuery | null => {
                if (!heatmapEligible) {
                    return null
                }
                const clause = namedClauses[0]
                const filters = metricFiltersForGroup(clause.filterGroup)
                return {
                    kind: NodeKind.MetricsHistogramQuery,
                    metricName: clause.metricName.trim(),
                    ...(clause.selectedMetricType ? { metricType: clause.selectedMetricType } : {}),
                    ...(filters.length ? { filters: filters as MetricsQueryFilter[] } : {}),
                    dateRange: {
                        date_from: dateFrom ?? DEFAULT_DATE_FROM,
                        ...(dateTo ? { date_to: dateTo } : {}),
                    },
                }
            },
        ],
        // What "Save as insight" / add-to-dashboard / create-alert persist and route on: the
        // histogram query while the heatmap display is selected, otherwise the time-series node.
        savedQueryNode: [
            (s) => [s.displayType, s.metricsQueryNode, s.histogramQueryNode],
            (
                displayType: MetricsDisplayType,
                metricsQueryNode: MetricsQuery | null,
                histogramQueryNode: MetricsHistogramQuery | null
            ): MetricsQuery | MetricsHistogramQuery | null =>
                displayType === 'heatmap' ? histogramQueryNode : metricsQueryNode,
        ],
        // The active clause's filter bar as backend matchers — what the samples panel sends.
        queryFilters: [
            (s) => [s.activeClause],
            (activeClause: MetricsViewerClause): _MetricFilterApi[] => metricFiltersForGroup(activeClause.filterGroup),
        ],
        // Services the metric picker is narrowed to, so it only offers metrics the
        // filtered services actually report. Empty means "every service".
        selectedServices: [
            (s) => [s.activeClause],
            (activeClause: MetricsViewerClause): string[] => {
                const chips = flattenFilterValues(activeClause.filterGroup).filter(
                    (filter) => 'key' in filter && filter.key === SERVICE_NAME_KEY
                )
                // Two service chips are ANDed, which no single IN list expresses, so
                // the picker stays unscoped rather than guessing at the intersection.
                if (chips.length !== 1) {
                    return []
                }
                return serviceChipValues(chips[0])
            },
        ],
        // Services the logs and traces pivots can be scoped to: the pinned service filter, or
        // failing that whichever services the chart is grouped by.
        correlationServices: [
            (s) => [s.selectedServices, s.queryResults],
            (selectedServices: string[], results: MetricsViewerSeries[]): string[] =>
                correlationServiceNames(
                    selectedServices,
                    results.map((series) => series.labels)
                ),
        ],
        // Scopes the filter bar's key/value suggestions to the viewer's window; splatted onto the
        // taxonomic endpoints as query params.
        attributeEndpointFilters: [
            (s) => [s.dateFrom, s.dateTo, s.timezone],
            (dateFrom: string | null, dateTo: string | null, timezone: string): Record<string, string> => {
                const from = resolveDate(dateFrom, timezone)
                const to = resolveDate(dateTo, timezone)
                return { ...(from ? { dateFrom: from } : {}), ...(to ? { dateTo: to } : {}) }
            },
        ],
        // All series rendered as chart lines (a group-by query returns one series per label combination).
        // `MetricsPanel` owns naming, colors and unit resolution; this only bridges the API's snake_case fields.
        chartSeries: [
            (s) => [s.queryResults],
            (results: MetricsViewerSeries[]): MetricsChartSeries[] =>
                results.map((series) => ({
                    labels: series.labels,
                    points: series.points,
                    metricName: series.metric_name,
                    clause: series.clause,
                    unit: series.unit,
                })),
        ],
        // Whether the chart has anything to draw. A query can return series with no points
        // in the selected window, which is the empty state rather than a plottable result.
        hasResults: [
            (s) => [s.queryResults],
            (results: MetricsViewerSeries[]): boolean => results.some((series) => series.points.length > 0),
        ],
        // Whether a clause without an aggregation hit the series cap, so the chart is missing series.
        seriesCapReached: [
            (s) => [s.viewerClauses, s.queryResults],
            (clauses: MetricsViewerClause[], results: MetricsViewerSeries[]): boolean =>
                clauses.some(
                    (clause) =>
                        !clause.aggregation &&
                        results.filter((series) => series.clause === clause.name).length >= MAX_UNAGGREGATED_SERIES
                ),
        ],
        // The label values behind the current anomaly, ranked. Empty for an ungrouped metric or
        // when nothing stood out, which the panel reports rather than hiding.
        anomalyTopMovers: [
            (s) => [s.anomalyReport],
            (report: _MetricAnomalyReportApi | null): MetricTopMoverRow[] =>
                report ? topMoverRows(report.top_movers) : [],
        ],
        // Display shape for the anomaly badge — null when there's no report or the metric is flat.
        anomalyBadge: [
            (s) => [s.anomalyReport],
            (report: _MetricAnomalyReportApi | null): MetricsAnomalyBadge | null =>
                report && report.direction !== 'flat'
                    ? {
                          direction: report.direction,
                          percent: Math.abs(Math.round((report.change_ratio - 1) * 100)),
                          baselineMean: report.baseline_mean,
                          anomalyMean: report.anomaly_mean,
                          onsetTime: report.onset_time,
                      }
                    : null,
        ],
    }),
])
