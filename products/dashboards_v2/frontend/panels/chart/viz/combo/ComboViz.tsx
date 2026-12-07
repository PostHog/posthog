import { useMemo } from 'react'

import { TimeSeriesComboChart, type TimeSeriesComboChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import { styledSeries } from '../../options/timeSeriesConfig'
import type { ComboOptions } from './comboSpec'

export function ComboViz({ frames, options }: { frames: DataFrame[]; options: ComboOptions }): JSX.Element {
    const { labels, series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames, options)
    // The first series reads as the total, so it draws as bars under the others.
    const mixed = useMemo(
        () =>
            styledSeries(
                series.map((one, index) => ({ ...one, type: index === 0 ? 'bar' : 'line' }) as const),
                options
            ),
        [series, options]
    )
    const config = useMemo(
        (): TimeSeriesComboChartConfig => ({
            ...baseConfig,
            curve: options.curve,
            barCornerRadius: options.barCornerRadius,
        }),
        [baseConfig, options.curve, options.barCornerRadius]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesComboChart series={mixed} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}
