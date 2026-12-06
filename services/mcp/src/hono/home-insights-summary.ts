import { isRecord } from '@/lib/plain-object'
import type { HomeInsightSummary } from '@/ui-apps/apps/home-data'

const TREND_POINT_LIMIT = 30

type ResultRow = Record<string, unknown>
type FunnelStep = ResultRow & { count: number }
type FunnelStepSummary = Extract<HomeInsightSummary, { kind: 'funnel' }>['steps'][number]

export function summarizeInsightResult(query: unknown, result: unknown): HomeInsightSummary | null {
    if (!isRecord(query) || query.kind !== 'InsightVizNode' || !isRecord(query.source) || !Array.isArray(result)) {
        return null
    }
    if (query.source.kind === 'TrendsQuery') {
        return summarizeTrends(result)
    }
    if (query.source.kind === 'FunnelsQuery' && showsFunnelSteps(query.source)) {
        return summarizeFunnelSteps(result)
    }
    return null
}

function summarizeTrends(result: unknown[]): HomeInsightSummary | null {
    const series = result.find((row): row is ResultRow => isRecord(row) && isCurrentPeriod(row))
    if (!series) {
        return null
    }
    const label = seriesLabel(series)
    if (isFiniteNumber(series.aggregated_value)) {
        return { kind: 'number', label, value: series.aggregated_value }
    }
    if (!isFiniteNumber(series.count)) {
        return null
    }
    const days = Array.isArray(series.days) ? series.days : []
    const points = (Array.isArray(series.data) ? series.data : [])
        .flatMap((value: unknown, index) => (isFiniteNumber(value) ? [{ value, day: days[index] }] : []))
        .slice(-TREND_POINT_LIMIT)
    if (points.length === 0) {
        return null
    }
    return {
        kind: 'trend',
        label,
        values: points.map(({ value }) => value),
        labels: points.map(({ day }) => isoDate(day)),
        total: series.count,
    }
}

function summarizeFunnelSteps(result: unknown[]): HomeInsightSummary | null {
    // A breakdown funnel returns one list of steps for each breakdown value. The PostHog funnel chart
    // adds the counts of each step across those lists, so the summary does the same.
    const groups = Array.isArray(result[0]) ? result : [result]
    const steps: FunnelStepSummary[] = []
    for (const group of groups) {
        const groupSteps = Array.isArray(group) ? group.filter(isCurrentFunnelStep) : []
        groupSteps.forEach((step, index) => {
            const total = steps[index]
            if (total) {
                total.count += step.count
            } else {
                steps.push({ name: stepName(step), count: step.count })
            }
        })
    }
    const first = steps[0]
    const last = steps[steps.length - 1]
    if (!first || !last) {
        return null
    }
    return { kind: 'funnel', steps, conversion_rate: first.count === 0 ? 0 : last.count / first.count }
}

function showsFunnelSteps(source: Record<string, unknown>): boolean {
    const vizType = isRecord(source.funnelsFilter) ? source.funnelsFilter.funnelVizType : undefined
    return vizType === undefined || vizType === null || vizType === 'steps' || vizType === 'flow'
}

function isCurrentPeriod(row: ResultRow): boolean {
    return row.compare_label !== 'previous'
}

function isCurrentFunnelStep(step: unknown): step is FunnelStep {
    return isRecord(step) && isFiniteNumber(step.count) && isCurrentPeriod(step)
}

// A breakdown row's runner label carries the breakdown value, which the series' custom name would hide.
function seriesLabel(series: ResultRow): string {
    const customName = series.breakdown_value === undefined ? nonEmptyString(series.custom_name) : undefined
    return customName ?? nonEmptyString(series.label) ?? ''
}

// The funnel runner names a step after its event, and a step that matches all events has no event.
function stepName(step: ResultRow): string {
    return nonEmptyString(step.custom_name) ?? nonEmptyString(step.name) ?? 'All events'
}

function isoDate(day: unknown): string {
    return typeof day === 'string' ? day.replace(' ', 'T') : ''
}

function nonEmptyString(value: unknown): string | undefined {
    return typeof value === 'string' && value !== '' ? value : undefined
}

function isFiniteNumber(value: unknown): value is number {
    return typeof value === 'number' && Number.isFinite(value)
}
