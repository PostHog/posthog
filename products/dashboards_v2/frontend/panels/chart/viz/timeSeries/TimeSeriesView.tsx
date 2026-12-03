import { useMemo } from 'react'

import { TimeSeriesBarChart, TimeSeriesComboChart, TimeSeriesLineChart } from '@posthog/quill-charts'

import type { ChartProps } from '../../chartTypeDefinition'
import { useTimeSeriesView } from '../../data/useTimeSeriesChart'
import type { TimeSeriesShape } from '../../shapes/timeSeriesShape'

export type TimeSeriesOptions = { hideLegend?: boolean; stack?: boolean }

/** Line, area and vertical bar charts: one time series drawn with the mark its `variant` names. */
export function TimeSeriesView({
    data,
    options,
    variant,
}: ChartProps<TimeSeriesShape, TimeSeriesOptions>): JSX.Element {
    const { series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesView(data, data.interval, options)
    const lineConfig = useMemo(
        () => ({
            ...baseConfig,
            // Targets in other languages sample on their own steps, so a series is drawn across the others' points.
            connectNulls: data.severalTargets,
            // Their merged timestamps are unevenly spaced, so each point sits at its time rather than its index.
            ...(data.multiTarget ? { xScale: 'time' as const } : {}),
        }),
        [baseConfig, data.severalTargets, data.multiTarget]
    )
    const props = { series, labels: data.labels, onDateRangeZoom }
    return (
        <div className={zoomClassName}>
            {variant === 'bar' ? (
                <TimeSeriesBarChart
                    {...props}
                    config={{ ...baseConfig, barLayout: options.stack ? 'stacked' : 'grouped' }}
                />
            ) : variant === 'area' ? (
                <TimeSeriesComboChart {...props} config={{ ...baseConfig, defaultSeriesType: 'area' }} />
            ) : (
                <TimeSeriesLineChart {...props} config={lineConfig} />
            )}
        </div>
    )
}
