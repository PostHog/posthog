import { useMemo } from 'react'

import { TimeSeriesComboChart, type TimeSeriesComboChartConfig } from '@posthog/quill-charts'

import { AnnotationMarkers } from '../../../../annotations/AnnotationMarkers'
import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import type { NoOptions } from '../../vizTypes'

export function AreaViz({ frames }: { frames: DataFrame[]; options: NoOptions }): JSX.Element {
    const { labels, series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames)
    const config = useMemo(
        (): TimeSeriesComboChartConfig => ({ ...baseConfig, defaultSeriesType: 'area' }),
        [baseConfig]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesComboChart series={series} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom}>
                <AnnotationMarkers />
            </TimeSeriesComboChart>
        </div>
    )
}
