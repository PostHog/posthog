import { useMemo } from 'react'

import { TimeSeriesComboChart, type TimeSeriesComboChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import { styledSeries } from '../../options/timeSeriesConfig'
import type { AreaOptions } from './areaSpec'

export function AreaViz({ frames, options }: { frames: DataFrame[]; options: AreaOptions }): JSX.Element {
    const { labels, series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames, options)
    const config = useMemo(
        (): TimeSeriesComboChartConfig => ({ ...baseConfig, defaultSeriesType: 'area', curve: options.curve }),
        [baseConfig, options.curve]
    )
    const styled = useMemo(() => styledSeries(series, options), [series, options])
    return (
        <div className={zoomClassName}>
            <TimeSeriesComboChart series={styled} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}
