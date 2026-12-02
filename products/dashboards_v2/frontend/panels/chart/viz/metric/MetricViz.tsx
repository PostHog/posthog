import './MetricViz.css'

import { useResolvedChartTheme } from '@posthog/quill-charts'
import { Metric, MetricDelta, MetricSparkline, MetricSubtitle, MetricValue } from '@posthog/quill-components/metric'

import type { DataFrame } from '../../../../query/queryTypes'
import { latestValue } from '../../data/frameShapes'
import { timeSeriesFromFrames } from '../../data/timeSeriesFrames'
import type { MetricOptions } from './metricSpec'

const FORMATTERS: Record<NonNullable<MetricOptions['format']>, (value: number) => string> = {
    number: (value) => value.toLocaleString(undefined, { maximumFractionDigits: 2 }),
    currency: (value) => value.toLocaleString(undefined, { style: 'currency', currency: 'USD' }),
    percentage: (value) => `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`,
}

/** The latest value of the first frame as a metric card, over a sparkline of the whole range when the frame has timestamps. */
export function MetricViz({ frames, options }: { frames: DataFrame[]; options: MetricOptions }): JSX.Element {
    const theme = useResolvedChartTheme()
    const first = frames.slice(0, 1)
    const latest = latestValue(first)
    if (latest === null) {
        return <span className="MetricViz__empty">-</span>
    }
    const { labels, series } = timeSeriesFromFrames(first)
    const data = series[0]?.data.filter(Number.isFinite) ?? []
    const trend = data.length > 1
    return (
        <Metric
            value={latest}
            data={trend ? data : undefined}
            labels={trend ? labels.filter((_, index) => Number.isFinite(series[0].data[index])) : undefined}
            formatValue={FORMATTERS[options.format ?? 'number']}
            theme={theme}
            sparklineFill
            // The tile already pads its content, so the card's own padding would inset the number past the title.
            className="MetricViz px-0"
        >
            {/* The change wraps under the value when both do not fit, so a narrow tile cuts the value off last. */}
            <div className="MetricViz__headline">
                <MetricValue />
                {trend && <MetricDelta />}
            </div>
            {trend && <MetricSubtitle className="MetricViz__subtitle" />}
            {trend && <MetricSparkline className="MetricViz__sparkline" />}
        </Metric>
    )
}
