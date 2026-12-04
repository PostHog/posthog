import { useMemo } from 'react'

import { TimeSeriesComboChart, type TimeSeriesComboChartConfig } from '@posthog/quill-charts'

import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import type { NoOptions, VizProps } from '../../vizTypes'

export function AreaViz({ frames, overlay }: VizProps<NoOptions>): JSX.Element {
    const { labels, series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames)
    const config = useMemo(
        (): TimeSeriesComboChartConfig => ({ ...baseConfig, defaultSeriesType: 'area' }),
        [baseConfig]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesComboChart series={series} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom}>
                {overlay}
            </TimeSeriesComboChart>
        </div>
    )
}
