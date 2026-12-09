import { FEATURE_FLAGS } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { formatCurrency } from 'lib/utils/currency'
import { formatDurationMilliseconds, humanFriendlyDuration } from 'lib/utils/durations'
import { humanFriendlyNumber, percentage, significantDecimalPlaces } from 'lib/utils/numbers'

import { isInsightVizNode, isTrendsQuery } from '~/queries/schema/node-guards'
import { CurrencyCode, InsightVizNode, Node, NodeKind, TrendsQuery } from '~/queries/schema/schema-general'
import { ChartDisplayType, IntervalType, PropertyMathType } from '~/types'

import type { ReportMetricApi, SignalReportMetricSnapshotsApi } from 'products/signals/frontend/generated/api.schemas'

export type ReportMetricInsightQuery = InsightVizNode & { source: TrendsQuery }
type ReportMetricFormatting = Pick<ReportMetricApi, 'unit' | 'value_format'>
export type ReportMetricChartType = 'bar' | 'line'

function finiteNumber(value: unknown): number | null {
    return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function isString(value: unknown): value is string {
    return typeof value === 'string'
}

function firstTrendsSeries(response: unknown): Record<string, unknown> | null {
    if (!response || typeof response !== 'object') {
        return null
    }

    const wrappedResponse = response as { result?: unknown; results?: unknown }
    const series = Array.isArray(wrappedResponse.result)
        ? wrappedResponse.result
        : Array.isArray(wrappedResponse.results)
          ? wrappedResponse.results
          : null
    const firstSeries = series?.[0]

    return firstSeries && typeof firstSeries === 'object' ? (firstSeries as Record<string, unknown>) : null
}

export function reportMetricAggregate(response: unknown): number | null {
    return finiteNumber(firstTrendsSeries(response)?.aggregated_value)
}

export interface ReportMetricSeriesPoints {
    /** ISO bucket starts, aligned with `values`. */
    labels: string[]
    /** One value per bucket, `NaN` where the bucket has no number. */
    values: number[]
}

export function reportMetricSeriesPoints(response: unknown): ReportMetricSeriesPoints | null {
    const firstSeries = firstTrendsSeries(response)
    const days = firstSeries?.days
    const data = firstSeries?.data
    if (!Array.isArray(days) || !Array.isArray(data)) {
        return null
    }

    const labels = days.filter(isString)
    const length = Math.min(labels.length, data.length)
    if (length === 0) {
        return null
    }

    return {
        labels: labels.slice(0, length),
        values: data.slice(0, length).map((value) => finiteNumber(value) ?? NaN),
    }
}

function withUnit(value: string, unit: string | null): string {
    return unit ? `${value} ${unit}` : value
}

function isCurrencyCode(unit: string | null): unit is CurrencyCode {
    return !!unit && Object.values(CurrencyCode).includes(unit as CurrencyCode)
}

export interface ReportMetricValueParts {
    value: string
    /** Suffix to show beside the value; null when the format already carries it (%, duration, currency). */
    unit: string | null
}

export function formatReportMetricParts(
    metric: ReportMetricFormatting,
    value: number | null | undefined,
    precision?: 'exact'
): ReportMetricValueParts | null {
    if (value === null || value === undefined || !Number.isFinite(value)) {
        return null
    }

    const valueFormat = metric.value_format ?? 'number'
    const unit = metric.unit ?? null

    if (precision === 'exact') {
        if (valueFormat === 'percentage' || valueFormat === 'percentage_scaled') {
            return {
                value: `${valueFormat === 'percentage_scaled' ? value * 100 : value}%`,
                unit: unit === '%' ? null : unit,
            }
        }
        return { value: String(value), unit }
    }

    switch (valueFormat) {
        case 'count':
            return { value: humanFriendlyNumber(value, 0), unit }
        // Percentage and unbounded number values take decimal places from their magnitude, like the
        // insight chart axis (aggregationAxisFormat), so a small non-zero rate or number does not
        // round to `0%` or `0` and read as no impact.
        case 'percentage':
            return { value: percentage(value / 100, significantDecimalPlaces(value)), unit: unit === '%' ? null : unit }
        case 'percentage_scaled':
            return {
                value: percentage(value, significantDecimalPlaces(value * 100)),
                unit: unit === '%' ? null : unit,
            }
        case 'duration':
            if (unit === 'ms') {
                return { value: formatDurationMilliseconds(value), unit: null }
            }
            if (unit === 's') {
                return { value: humanFriendlyDuration(value, { maxUnits: 2, secondsPrecision: 3 }), unit: null }
            }
            return { value: humanFriendlyNumber(value, significantDecimalPlaces(value)), unit }
        case 'currency':
            return isCurrencyCode(unit)
                ? { value: formatCurrency(value, unit), unit: null }
                : { value: humanFriendlyNumber(value, 2), unit }
        case 'number':
            return { value: humanFriendlyNumber(value, significantDecimalPlaces(value)), unit }
    }
}

export function formatReportMetricValue(
    metric: ReportMetricFormatting,
    value: number | null | undefined,
    precision?: 'exact'
): string | null {
    const parts = formatReportMetricParts(metric, value, precision)
    return parts ? withUnit(parts.value, parts.unit) : null
}

export function asReportMetricTrendsQuery(query: unknown): ReportMetricInsightQuery | null {
    if (!query || typeof query !== 'object' || !isInsightVizNode(query as Node)) {
        return null
    }

    const insightQuery = query as InsightVizNode
    if (!isTrendsQuery(insightQuery.source)) {
        return null
    }

    return insightQuery as ReportMetricInsightQuery
}

function seriesMathValues(query: unknown): string[] {
    const source = asReportMetricTrendsQuery(query)?.source
    return source?.series.map((series) => (series as { math?: unknown }).math).filter(isString) ?? []
}

/**
 * Bars for a metric whose buckets add up: a count of events, sessions, or people, or revenue summed per
 * bucket. A line for a metric whose bucket value is a level: a rate, a duration, an average, or revenue
 * that is not a sum. Bars invite the reader to add the buckets up and compare their heights against
 * zero, which misreads a rate that sits between 35% and 45% as fourteen near-full bars.
 */
export function reportMetricChartType(metric: Pick<ReportMetricApi, 'value_format' | 'query'>): ReportMetricChartType {
    const valueFormat = metric.value_format ?? 'number'
    if (valueFormat === 'count') {
        return 'bar'
    }
    if (valueFormat === 'currency') {
        const maths = seriesMathValues(metric.query)
        return maths.length > 0 && maths.every((math) => math === PropertyMathType.Sum) ? 'bar' : 'line'
    }
    return 'line'
}

export function asReportMetricSeriesQuery(
    metric: Pick<ReportMetricApi, 'value_format' | 'query'>
): ReportMetricInsightQuery | null {
    const insightQuery = asReportMetricTrendsQuery(metric.query)
    if (!insightQuery) {
        return null
    }

    const source: TrendsQuery = {
        ...insightQuery.source,
        kind: NodeKind.TrendsQuery,
        trendsFilter: {
            ...insightQuery.source.trendsFilter,
            display:
                reportMetricChartType(metric) === 'bar'
                    ? ChartDisplayType.ActionsBar
                    : ChartDisplayType.ActionsLineGraph,
            // A report metric renders a single series, so a stored percent-stack view would normalize
            // every bucket to 100% and a hidden-legend index could blank the only series. Drop both
            // display leftovers before deriving the longitudinal chart.
            showPercentStackView: false,
            hiddenLegendIndexes: undefined,
        },
    }

    return {
        ...insightQuery,
        kind: NodeKind.InsightVizNode,
        source,
        full: false,
        showFilters: false,
        showHeader: false,
        showTable: false,
        showCorrelationTable: false,
        showResults: true,
        embedded: true,
    }
}

export function asReportMetricAggregateQuery(query: unknown): ReportMetricInsightQuery | null {
    const insightQuery = asReportMetricTrendsQuery(query)
    if (!insightQuery) {
        return null
    }

    const source: TrendsQuery = {
        ...insightQuery.source,
        kind: NodeKind.TrendsQuery,
        trendsFilter: {
            ...insightQuery.source.trendsFilter,
            // Time-series Trends responses intentionally expose interval buckets only. A total-value
            // display makes the backend aggregate over the whole date range, which is essential for
            // distinct-user metrics where summing the buckets would count returning people twice.
            display: ChartDisplayType.BoldNumber,
        },
    }

    return {
        ...insightQuery,
        kind: NodeKind.InsightVizNode,
        source,
        full: false,
        showFilters: false,
        showHeader: false,
        showTable: false,
        showCorrelationTable: false,
        showResults: true,
        embedded: true,
    }
}

function unitCarriesFormat(unit: string, valueFormat: NonNullable<ReportMetricApi['value_format']>): boolean {
    switch (valueFormat) {
        case 'percentage':
        case 'percentage_scaled':
            return unit === '%'
        case 'duration':
            return unit === 'ms' || unit === 's'
        case 'currency':
            return isCurrencyCode(unit)
        default:
            return false
    }
}

/** The one word an inbox row shows under the figure, such as `users`, `events`, or `seconds`. */
export function reportMetricUnitWord(metric: Pick<ReportMetricApi, 'kind' | 'unit' | 'value_format'>): string {
    const unit = metric.unit?.trim() ?? ''

    // An authored unit wins, except when the value format already renders it (a `%` sign, a duration
    // suffix, a currency symbol). Repeating it below the figure would read as `34% / %`.
    if (unit && !unitCarriesFormat(unit, metric.value_format ?? 'number')) {
        return unit
    }

    switch (metric.kind) {
        case 'affected_users':
            return 'users'
        case 'affected_sessions':
            return 'sessions'
        case 'occurrences':
            return 'events'
        case 'error_rate':
            return 'failure'
        case 'conversion_rate':
            return 'conversion'
        case 'duration':
            if (unit === 's') {
                return 'seconds'
            }
            if (unit === 'ms') {
                return 'ms'
            }
            return ''
        case 'revenue':
            return 'revenue'
        case 'custom':
            return ''
    }
}

/** The bucket size of the metric's chart. Trends uses days when the query names no interval. */
export function reportMetricInterval(metric: Pick<ReportMetricApi, 'query'>): IntervalType {
    return asReportMetricTrendsQuery(metric.query)?.source.interval ?? 'day'
}

/**
 * The word after a figure from `formatReportMetricParts`, given the unit it returned. A formatted
 * duration such as `1.25s` already carries its unit, so it gets none.
 */
export function reportMetricFigureUnit(
    metric: Pick<ReportMetricApi, 'kind' | 'unit' | 'value_format'>,
    unit: string | null
): string {
    return unit ?? (metric.value_format === 'duration' ? '' : reportMetricUnitWord(metric))
}

/** The words after the goal figure, such as `users` or `events per hour` for a goal each bucket must meet. */
export function reportMetricGoalUnit(
    metric: Pick<ReportMetricApi, 'kind' | 'unit' | 'value_format' | 'goal_grain' | 'query'>,
    unit: string | null
): string {
    const word = reportMetricFigureUnit(metric, unit)
    return metric.goal_grain === 'per_interval' ? `${word} per ${reportMetricInterval(metric)}`.trim() : word
}

const ROW_COMPACT_FROM = 10_000
const ROW_COMPACT_FORMAT = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 })

/** The row figure sits in a fixed column, so a large value shortens to `38.1M`. The tooltip has the exact value. */
function rowNumber(value: number, maximumFractionDigits: number): string {
    return Math.abs(value) >= ROW_COMPACT_FROM
        ? ROW_COMPACT_FORMAT.format(value)
        : humanFriendlyNumber(value, maximumFractionDigits)
}

function rowCurrency(value: number, currency: CurrencyCode): string {
    const magnitude = Math.abs(value)
    // Cents only matter on small amounts; `$1,200.00` does not fit the column.
    const options: Intl.NumberFormatOptions =
        magnitude >= ROW_COMPACT_FROM
            ? { notation: 'compact', minimumFractionDigits: 0, maximumFractionDigits: 1 }
            : magnitude >= 100
              ? { minimumFractionDigits: 0, maximumFractionDigits: 0 }
              : {}
    return new Intl.NumberFormat('en-US', { style: 'currency', currency, ...options }).format(value)
}

export function reportMetricRowParts(
    metric: Pick<ReportMetricApi, 'kind' | 'unit' | 'value_format'>,
    value: number | null | undefined
): { value: string; unit: string } | null {
    const numericValue = finiteNumber(value)
    if (numericValue === null) {
        return null
    }

    const unit = reportMetricUnitWord(metric)
    const valueFormat = metric.value_format ?? 'number'

    switch (valueFormat) {
        case 'count':
            return { value: rowNumber(numericValue, 0), unit }
        case 'percentage':
            return { value: percentage(numericValue / 100, significantDecimalPlaces(numericValue)), unit }
        case 'percentage_scaled':
            return { value: percentage(numericValue, significantDecimalPlaces(numericValue * 100)), unit }
        // The row stacks the unit word under the figure, so a duration stays a plain number in its own
        // unit. A composed `4m 47s` would collide with the `seconds` word below it.
        case 'duration':
            return { value: rowNumber(numericValue, significantDecimalPlaces(numericValue)), unit }
        case 'currency': {
            const currency = metric.unit?.trim() ?? null
            return isCurrencyCode(currency)
                ? { value: rowCurrency(numericValue, currency), unit }
                : { value: rowNumber(numericValue, 2), unit }
        }
        case 'number':
            return { value: rowNumber(numericValue, significantDecimalPlaces(numericValue)), unit }
    }
}

const RELATIVE_WINDOW_RE = /^-(\d+)(h|d|w|m|y)$/
const RELATIVE_WINDOW_NOUNS: Record<string, string> = {
    h: 'hour',
    d: 'day',
    w: 'week',
    m: 'month',
    y: 'year',
}

/** Label the live query's relative window, such as `Last 14 days`. Null when it is not relative. */
export function reportMetricWindowLabel(query: unknown): string | null {
    if (!query || typeof query !== 'object') {
        return null
    }
    const source = (query as { source?: unknown }).source
    if (!source || typeof source !== 'object') {
        return null
    }
    const dateRange = (source as { dateRange?: unknown }).dateRange
    if (!dateRange || typeof dateRange !== 'object') {
        return null
    }

    const dateFrom = (dateRange as { date_from?: unknown }).date_from
    const match = typeof dateFrom === 'string' ? RELATIVE_WINDOW_RE.exec(dateFrom) : null
    if (!match) {
        return null
    }

    const amount = Number(match[1])
    const noun = RELATIVE_WINDOW_NOUNS[match[2]]
    return amount === 1 ? `Last ${noun}` : `Last ${amount} ${noun}s`
}

function countPropertyFilters(properties: unknown): number {
    if (Array.isArray(properties)) {
        return properties.reduce<number>((count, item) => count + countPropertyFilters(item), 0)
    }
    if (!properties || typeof properties !== 'object') {
        return 0
    }
    // A property group nests its filters under `values`; a leaf filter is the one with a `key`.
    const node = properties as { values?: unknown; key?: unknown }
    if (Array.isArray(node.values)) {
        return countPropertyFilters(node.values)
    }
    return typeof node.key === 'string' ? 1 : 0
}

/** How many property filters narrow the query, across its series and the query itself. */
export function reportMetricFilterCount(query: ReportMetricInsightQuery): number {
    const seriesFilters = query.source.series.reduce<number>(
        (count, series) => count + countPropertyFilters((series as { properties?: unknown }).properties),
        0
    )
    return seriesFilters + countPropertyFilters(query.source.properties)
}

/**
 * Whether inbox report rows and the report detail show live impact metrics, and whether the client
 * asks the server to refresh their snapshots. One reader for every logic, so the flag key is
 * written once. Components read the same flag through `useFeatureFlag('SIGNALS_REPORT_METRICS')`.
 */
export function isReportMetricsEnabled(featureFlags: FeatureFlagsSet): boolean {
    return !!featureFlags[FEATURE_FLAGS.SIGNALS_REPORT_METRICS]
}

/** The server serves a snapshot measured inside this window as is, so the request is not worth sending. */
export const REPORT_METRIC_SNAPSHOT_FRESH_FOR_MS = 15 * 60 * 1000

/** Whether any metric on the report has no snapshot, or one older than the freshness window. */
export function reportNeedsMetricRefresh(
    report: { metrics?: readonly Pick<ReportMetricApi, 'value' | 'value_at'>[] },
    now: number
): boolean {
    return (report.metrics ?? []).some((metric) => {
        if (metric.value === null || metric.value === undefined || !metric.value_at) {
            return true
        }
        const measuredAt = Date.parse(metric.value_at)
        return !Number.isFinite(measuredAt) || now - measuredAt >= REPORT_METRIC_SNAPSHOT_FRESH_FOR_MS
    })
}

function sameLabels(a: readonly string[] | null | undefined, b: readonly string[] | null | undefined): boolean {
    if (!a || !b) {
        return !a === !b
    }
    return a.length === b.length && a.every((label, index) => label === b[index])
}

function sameSeries(a: number[] | null | undefined, b: number[] | null | undefined): boolean {
    if (!a || !b) {
        return !a === !b
    }
    return a.length === b.length && a.every((point, index) => point === b[index])
}

/**
 * Copy refreshed `value`, `value_at`, and `series` onto the report's metrics by metric_id. The
 * query stays as loaded. Returns the same report object when nothing changed, so a memoized row
 * does not re-render for a refresh that measured the same number.
 */
type SnapshotMetric = Pick<ReportMetricApi, 'metric_id' | 'value' | 'value_at' | 'series' | 'series_buckets'>

export function mergeReportMetricSnapshots<T extends { id: string; metrics?: readonly SnapshotMetric[] }>(
    report: T,
    snapshots: readonly SignalReportMetricSnapshotsApi[]
): T {
    const refreshed = snapshots.find((snapshot) => snapshot.id === report.id)
    if (!refreshed || !report.metrics?.length) {
        return report
    }
    const byId = new Map(refreshed.metrics.map((metric) => [metric.metric_id, metric]))
    let changed = false
    const metrics = report.metrics.map((metric) => {
        const snapshot = byId.get(metric.metric_id)
        if (
            !snapshot ||
            (snapshot.value === metric.value &&
                snapshot.value_at === metric.value_at &&
                sameSeries(snapshot.series, metric.series) &&
                sameLabels(snapshot.series_buckets, metric.series_buckets))
        ) {
            return metric
        }
        changed = true
        return {
            ...metric,
            value: snapshot.value,
            value_at: snapshot.value_at,
            series: snapshot.series,
            series_buckets: snapshot.series_buckets,
        }
    })
    // Only the snapshot fields change, so each metric keeps its own type.
    return changed ? ({ ...report, metrics } as T) : report
}

export function selectReportCardImpactMetric(metrics?: ReportMetricApi[]): ReportMetricApi | null {
    if (!metrics?.length) {
        return null
    }

    const hasSnapshot = (metric: ReportMetricApi): boolean =>
        metric.value !== null && Number.isFinite(metric.value) && formatReportMetricValue(metric, metric.value) !== null

    return (
        metrics.find((metric) => metric.kind === 'affected_users' && hasSnapshot(metric)) ??
        metrics.find((metric) => metric.role === 'primary' && hasSnapshot(metric)) ??
        null
    )
}
