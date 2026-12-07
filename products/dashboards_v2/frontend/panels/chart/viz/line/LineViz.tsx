import { useMemo } from 'react'

import { TimeSeriesLineChart, type TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import { styledSeries } from '../../options/timeSeriesConfig'
import type { LineOptions } from './lineSpec'

function runningTotals(frames: DataFrame[]): DataFrame[] {
    return frames.map((frame) => ({
        ...frame,
        fields: frame.fields.map((field) => {
            if (field.type !== 'number') {
                return field
            }
            let total = 0
            return {
                ...field,
                values: field.values.map((value) =>
                    typeof value === 'number' && Number.isFinite(value) ? (total += value) : value
                ),
            }
        }),
    }))
}

export function LineViz({ frames, options }: { frames: DataFrame[]; options: LineOptions }): JSX.Element {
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
            <TimeSeriesLineChart series={styled} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}
