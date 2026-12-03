import './MetricViz.css'

import { useContext } from 'react'

import { useResolvedChartTheme } from '@posthog/quill-charts'
import { Metric, MetricDelta, MetricSparkline, MetricSubtitle, MetricValue } from '@posthog/quill-components/metric'

import { dayjs } from 'lib/dayjs'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { currentPeriod, percentChange, previousPeriodOf } from '../../data/comparedFrames'
import { latestValue } from '../../data/frameShapes'
import { timeSeriesFromFrames } from '../../data/timeSeriesFrames'
import { METRIC_FORMATTERS, type MetricOptions } from './metricSpec'

/** The latest value of the first frame as a metric card, over a sparkline of the whole range when the frame has timestamps. */
export function MetricViz({ frames, options }: { frames: DataFrame[]; options: MetricOptions }): JSX.Element {
    const theme = useResolvedChartTheme()
    const { timezone } = useContext(PanelHostContext)
    const { thresholds } = options
    const first = currentPeriod(frames).slice(0, 1)
    const latest = latestValue(first)
    if (latest === null) {
        return <span className="MetricViz__empty">-</span>
    }
    const { labels, series } = timeSeriesFromFrames(first)
    const data = series[0]?.data.filter(Number.isFinite) ?? []
    const trend = data.length > 1
    const previousFrame = previousPeriodOf(frames, first[0])
    const percent = previousFrame ? percentChange(latest, latestValue([previousFrame])) : null
    // `null` hides the change, which `undefined` would work out from the sparkline instead.
    const change = previousFrame ? (percent === null ? null : { value: percent }) : undefined
    return (
        <Metric
            value={latest}
            change={change}
            changeTooltip={previousFrame ? 'Change from the previous period' : undefined}
            data={trend ? data : undefined}
            labels={trend ? labels.filter((_, index) => Number.isFinite(series[0].data[index])) : undefined}
            formatLabel={(label) => formatTimeLabel(label, first[0]?.meta?.interval, timezone)}
            goodDirection={options.lowerIsBetter ? 'down' : 'up'}
            valueColor={thresholds?.length ? (value) => thresholdColor(value, thresholds) : undefined}
            formatValue={METRIC_FORMATTERS[options.format ?? 'number']}
            theme={theme}
            sparklineFill
            // The tile already pads its content, so the card's own padding would inset the number past the title.
            className="MetricViz px-0"
        >
            {/* The change wraps under the value when both do not fit, so a narrow tile cuts the value off last. */}
            <div className="MetricViz__headline">
                <MetricValue />
                {(trend || change) && <MetricDelta />}
            </div>
            {trend && <MetricSubtitle className="MetricViz__subtitle" />}
            {trend ? (
                <MetricSparkline className="MetricViz__sparkline" />
            ) : (
                <div className="MetricViz__noTrend">
                    <span className="MetricViz__noTrendHint">Not enough data for a trend</span>
                </div>
            )}
        </Metric>
    )
}

const DATE_INTERVALS = new Set(['day', 'week', 'month'])

function formatTimeLabel(label: string, interval: string | null | undefined, timezone: string | undefined): string {
    // A bare date has no time to shift, so reading it in a timezone behind UTC would land on the evening before.
    if (!label.includes('T')) {
        return dayjs.utc(label).format('MMM D, YYYY')
    }
    // Trends buckets are midnight in the project's timezone, so they are read there to keep their date.
    const time = timezone ? dayjs.utc(label).tz(timezone) : dayjs.utc(label).local()
    return time.format(interval && DATE_INTERVALS.has(interval) ? 'MMM D, YYYY' : 'MMM D, YYYY HH:mm')
}

const THRESHOLD_COLORS = {
    green: 'var(--success-foreground)',
    yellow: 'var(--warning-foreground)',
    red: 'var(--destructive-foreground)',
} as const

function thresholdColor(value: number, thresholds: NonNullable<MetricOptions['thresholds']>): string | undefined {
    const reached = thresholds.filter((threshold) => value > threshold.above)
    if (reached.length === 0) {
        return undefined
    }
    return THRESHOLD_COLORS[reached.reduce((top, next) => (next.above > top.above ? next : top)).color]
}
