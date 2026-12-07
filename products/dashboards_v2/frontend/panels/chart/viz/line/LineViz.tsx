import { useMemo } from 'react'

import { TimeSeriesLineChart, type TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import { styledSeries } from '../../options/timeSeriesConfig'
import type { LineOptions } from './lineSpec'

export function LineViz({ frames, options }: { frames: DataFrame[]; options: LineOptions }): JSX.Element {
    const { labels, series, multiTarget, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(
        frames,
        options
    )
    const severalTargets = useMemo(() => new Set(frames.map((frame) => frame.refId)).size > 1, [frames])
    const config = useMemo(
        (): TimeSeriesLineChartConfig => ({
            ...baseConfig,
            curve: options.curve,
            // Targets in other languages sample on their own steps, so a series is drawn across the others' points.
            connectNulls: options.connectNulls ?? severalTargets,
            // Their merged timestamps are unevenly spaced, so each point sits at its time rather than its index.
            ...(multiTarget ? { xScale: 'time' as const } : {}),
        }),
        [baseConfig, multiTarget, severalTargets, options.curve, options.connectNulls]
    )
    const styled = useMemo(() => styledSeries(series, options), [series, options])
    return (
        <div className={zoomClassName}>
            <TimeSeriesLineChart series={styled} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}
