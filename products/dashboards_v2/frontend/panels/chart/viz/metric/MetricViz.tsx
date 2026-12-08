import './MetricViz.css'

import { useContext } from 'react'

import { useResolvedChartTheme } from '@posthog/quill-charts'
import { Metric, MetricDelta, MetricSparkline, MetricSubtitle, MetricValue } from '@posthog/quill-components/metric'

import { dayjs } from 'lib/dayjs'

import type { DataFrame } from '../../../../query/queryTypes'
import { PanelHostContext } from '../../../core/panelHostContext'
import { averageValue, latestValue, splitPrevious, totalValue } from '../../data/frameShapes'
import { timeSeriesFromFrames } from '../../data/timeSeriesFrames'
import { formatMetricValue, type MetricOptions, thresholdColor } from './metricSpec'
import { useElementSize } from './useElementSize'

const SUMMARY_VALUE = { latest: latestValue, average: averageValue, total: totalValue }
// A total can be an average over the whole range, such as session duration, so its subtitle names the range, not a sum.
const SUMMARY_SUBTITLE = { latest: undefined, average: 'Average', total: 'For selected period' }

/**
 * The latest, average or total value of the first frame as a metric card, over a sparkline of the whole range when the
 * frame has timestamps.
 */
export function MetricViz({ frames, options }: { frames: DataFrame[]; options: MetricOptions }): JSX.Element {
    const theme = useResolvedChartTheme()
    const { timezone } = useContext(PanelHostContext)
    const [ref, { width }] = useElementSize<HTMLDivElement>()
    const { thresholds } = options
    const summary = options.summary ?? 'latest'
    // A range summary has no first-to-last change across its sparkline, only one from the previous period.
    const ofRange = summary !== 'latest'
    const { current, compared, change } = splitPrevious(frames, summary === 'average' ? 'average' : 'total')
    const first = current.slice(0, 1)
    const value = SUMMARY_VALUE[summary](first)
    if (value === null) {
        return <span className="MetricViz__empty">-</span>
    }
    const { labels, series } = timeSeriesFromFrames(first)
    const data = series[0]?.data.filter(Number.isFinite) ?? []
    const trend = data.length > 1
    return (
        <Metric
            value={value}
            data={trend ? data : undefined}
            labels={trend ? labels.filter((_, index) => Number.isFinite(series[0].data[index])) : undefined}
            formatLabel={(label) => formatTimeLabel(label, first[0]?.meta?.interval, timezone)}
            {...restingChange(compared, change, ofRange)}
            restingSubtitle={SUMMARY_SUBTITLE[summary]}
            goodDirection={options.lowerIsBetter ? 'down' : 'up'}
            valueColor={thresholds?.length ? (value) => thresholdColor(value, thresholds) : undefined}
            formatValue={(value) => formatMetricValue(value, options.format, (text) => textWidth(text) <= width)}
            theme={theme}
            sparklineFill
            // The tile already pads its content, so the card's own padding would inset the number past the title.
            className="MetricViz px-0"
        >
            {/* The change wraps under the value when both do not fit, so a narrow tile cuts the value off last. */}
            <div className="MetricViz__headline" ref={ref}>
                <MetricValue />
                {((trend && !ofRange) || compared) && <MetricDelta />}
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

// A compared query's change is from its previous period. Otherwise the card measures it across the sparkline, first point
// to last, which says nothing about an average or a total.
function restingChange(
    compared: boolean,
    change: number | null,
    ofRange: boolean
): { change?: { value: number } | null } {
    if (compared) {
        return { change: change === null ? null : { value: change } }
    }
    return ofRange ? { change: null } : {}
}

let measureContext: CanvasRenderingContext2D | null = null

// Matches MetricValue's text-4xl bold, so the full value is only shown when it would not be truncated.
function textWidth(text: string): number {
    measureContext ??= document.createElement('canvas').getContext('2d')
    if (!measureContext) {
        return 0
    }
    measureContext.font = `700 36px ${getComputedStyle(document.body).fontFamily}`
    return measureContext.measureText(text).width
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
