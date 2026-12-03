import { useMemo } from 'react'

import { TimeSeriesLineChart, type TimeSeriesLineChartConfig, useResolvedChartTheme } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { currentPeriod, withPreviousPeriodSeries } from '../../data/comparedFrames'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import type { NoOptions } from '../../vizTypes'

export function LineViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const theme = useResolvedChartTheme()
    const current = useMemo(() => currentPeriod(frames), [frames])
    const { labels, series, multiTarget, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(current)
    const severalTargets = useMemo(() => new Set(frames.map((frame) => frame.refId)).size > 1, [frames])
    const drawn = useMemo(
        () => withPreviousPeriodSeries(frames, current, series, labels.length, theme.colors),
        [frames, current, series, labels.length, theme.colors]
    )
    const config = useMemo(
        (): TimeSeriesLineChartConfig => ({
            ...baseConfig,
            legend: { ...baseConfig.legend, show: drawn.length > 1 },
            // Targets in other languages sample on their own steps, so a series is drawn across the others' points.
            connectNulls: severalTargets,
            // Their merged timestamps are unevenly spaced, so each point sits at its time rather than its index.
            ...(multiTarget ? { xScale: 'time' as const } : {}),
        }),
        [baseConfig, drawn.length, multiTarget, severalTargets]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesLineChart series={drawn} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}
