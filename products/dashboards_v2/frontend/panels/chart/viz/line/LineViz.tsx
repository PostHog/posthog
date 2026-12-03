import { useMemo } from 'react'

import { TimeSeriesLineChart, type TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import { AnnotationMarkers } from '../../../../annotations/AnnotationMarkers'
import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import type { NoOptions } from '../../vizTypes'

export function LineViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { labels, series, multiTarget, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames)
    const severalTargets = useMemo(() => new Set(frames.map((frame) => frame.refId)).size > 1, [frames])
    const config = useMemo(
        (): TimeSeriesLineChartConfig => ({
            ...baseConfig,
            // Targets in other languages sample on their own steps, so a series is drawn across the others' points.
            connectNulls: severalTargets,
            // Their merged timestamps are unevenly spaced, so each point sits at its time rather than its index.
            ...(multiTarget ? { xScale: 'time' as const } : {}),
        }),
        [baseConfig, multiTarget, severalTargets]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesLineChart series={series} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom}>
                <AnnotationMarkers />
            </TimeSeriesLineChart>
        </div>
    )
}
