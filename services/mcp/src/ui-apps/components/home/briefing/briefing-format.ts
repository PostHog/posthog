import type { HomeBriefing, HomeMetric, HomeMetricFormat } from '../../../apps/home-data'
import { formatDuration } from '../../utils'

export const NO_VALUE = '--'

// Changes smaller than this read as noise, so the chip stays neutral instead of claiming good or bad news.
export const NEUTRAL_CHANGE = 0.005

export const KPI_TILE_COUNT: Record<HomeBriefing['kind'], number> = { web: 5, product: 3 }

export const LISTENING_LABELS = ['Visitors', 'Page views', 'Sessions', 'Session duration', 'Bounce rate']

const WHOLE = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })
const ONE_DECIMAL = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 })
const COMPACT = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 })

function formatCount(value: number): string {
    const magnitude = Math.abs(value)
    if (magnitude >= 10_000) {
        return COMPACT.format(value)
    }
    if (magnitude < 100 && !Number.isInteger(value)) {
        return ONE_DECIMAL.format(value)
    }
    return WHOLE.format(value)
}

function formatPercentOf(fraction: number): string {
    const percent = fraction * 100
    return `${(Math.abs(percent) >= 10 ? WHOLE : ONE_DECIMAL).format(percent)}%`
}

export function formatMetricValue(value: number | null, format: HomeMetricFormat): string {
    if (value === null || !Number.isFinite(value)) {
        return NO_VALUE
    }
    switch (format) {
        case 'percent':
            return formatPercentOf(value)
        case 'duration':
            return formatDuration(value * 1000)
        default:
            return formatCount(value)
    }
}

export type DeltaTone = 'good' | 'bad' | 'neutral'
export type DeltaDirection = 'up' | 'down' | 'flat'

export interface MetricDelta {
    tone: DeltaTone
    direction: DeltaDirection
    text: string
}

export function metricDelta(change: number | null, higherIsBetter: boolean): MetricDelta | null {
    if (change === null || !Number.isFinite(change)) {
        return null
    }
    const text = formatPercentOf(Math.abs(change))
    const direction: DeltaDirection = text === '0%' ? 'flat' : change > 0 ? 'up' : 'down'
    if (Math.abs(change) < NEUTRAL_CHANGE) {
        return { tone: 'neutral', direction, text }
    }
    return { tone: change > 0 === higherIsBetter ? 'good' : 'bad', direction, text }
}

export function deltaDescription(delta: MetricDelta): string {
    switch (delta.direction) {
        case 'up':
            return `up ${delta.text}`
        case 'down':
            return `down ${delta.text}`
        default:
            return 'unchanged'
    }
}

export function kpiMetrics(briefing: HomeBriefing): HomeMetric[] {
    return briefing.metrics.slice(0, KPI_TILE_COUNT[briefing.kind])
}

export interface SparklineGeometry {
    line: string
    area: string
    end: { x: number; y: number }
}

// Near-flat series keep at least this share of their peak as vertical range, so a small wobble doesn't read as a spike.
const MIN_RELATIVE_SPAN = 0.1

export function sparklineGeometry(
    series: number[],
    width: number,
    height: number,
    inset = 3
): SparklineGeometry | null {
    const values = series.filter((value) => Number.isFinite(value))
    if (values.length < 2 || width <= inset * 2 || height <= inset * 2) {
        return null
    }
    let low = Math.min(...values)
    let high = Math.max(...values)
    const minSpan = Math.abs(high) * MIN_RELATIVE_SPAN || 1
    if (high - low < minSpan) {
        const middle = (high + low) / 2
        low = middle - minSpan / 2
        high = middle + minSpan / 2
    }
    const step = (width - inset * 2) / (values.length - 1)
    const points = values.map((value, index) => ({
        x: inset + index * step,
        y: inset + (1 - (value - low) / (high - low)) * (height - inset * 2),
    }))
    const line = points
        .map((point, index) => `${index ? 'L' : 'M'}${point.x.toFixed(1)},${point.y.toFixed(1)}`)
        .join('')
    const first = points[0]!
    const end = points[points.length - 1]!
    const area = `${line}L${end.x.toFixed(1)},${height}L${first.x.toFixed(1)},${height}Z`
    return { line, area, end }
}
