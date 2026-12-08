import { useMemo } from 'react'

import { TimeSeriesLineChart, type TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import { runningTotals } from '../../data/timeSeriesFrames'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import { styledSeries } from '../../options/timeSeriesConfig'
import type { VizProps } from '../../vizTypes'
import type { LineOptions } from './lineSpec'

export function LineViz({ frames, options, overlay }: VizProps<LineOptions>): JSX.Element {
    const shownFrames = useMemo(
        () => (options.cumulative ? runningTotals(frames) : frames),
        [frames, options.cumulative]
    )
    const { labels, series, multiTarget, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(
        shownFrames,
        options
    )
    const severalTargets = useMemo(() => new Set(shownFrames.map((frame) => frame.refId)).size > 1, [shownFrames])
    const config = useMemo(
        (): TimeSeriesLineChartConfig => ({
            ...baseConfig,
            curve: options.curve,
            // Targets in other languages sample on their own steps, so a series is drawn across the others' points.
            connectNulls: severalTargets,
            // Their merged timestamps are unevenly spaced, so each point sits at its time rather than its index.
            ...(multiTarget ? { xScale: 'time' as const } : {}),
        }),
        [baseConfig, multiTarget, severalTargets, options.curve]
    )
    const styled = useMemo(() => styledSeries(series, options), [series, options])
    return (
        <div className={zoomClassName}>
            <TimeSeriesLineChart series={styled} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom}>
                {overlay}
            </TimeSeriesLineChart>
        </div>
    )
}
