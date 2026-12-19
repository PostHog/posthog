import clsx from 'clsx'
import { useMemo } from 'react'

import { type Series, TimeSeriesLineChart, type TimeSeriesLineChartConfig } from '@posthog/quill-charts'

import { useChartConfig, useChartTheme } from 'lib/charts/hooks'
import { useChartLegendSeriesMenu } from 'lib/components/ChartLegendSeriesMenu/useChartLegendSeriesMenu'

import { AppMetricsTimeSeriesResponse } from './appMetricsLogic'

export interface AppMetricsSeriesOverride {
    label?: string
    color?: string
}

export interface AppMetricsTimeSeriesChartProps {
    timeSeries: AppMetricsTimeSeriesResponse
    className?: string
    /** Display label and color per series name. Unset colors fall back to the theme palette. */
    seriesOverrides?: Record<string, AppMetricsSeriesOverride>
    /** What each series counts, keyed by series name. Shown when its legend row is hovered. */
    seriesDescriptions?: Record<string, string>
    showLegend?: boolean
    /** Hide axes, ticks and grid lines for compact summary tiles. */
    minimal?: boolean
}

export function AppMetricsTimeSeriesChart({
    timeSeries,
    className,
    seriesOverrides,
    seriesDescriptions,
    showLegend = false,
    minimal = false,
}: AppMetricsTimeSeriesChartProps): JSX.Element {
    const theme = useChartTheme()

    const series = useMemo<Series[]>(
        () =>
            timeSeries.series.map((s) => {
                const override = seriesOverrides?.[s.name]
                return {
                    key: s.name,
                    label: override?.label ?? s.name,
                    data: s.values,
                    ...(override?.color ? { color: override.color } : {}),
                }
            }),
        [timeSeries.series, seriesOverrides]
    )

    const renderLegendItem = useChartLegendSeriesMenu({
        surface: 'app_metrics',
        seriesCount: series.length,
        seriesDescriptions,
    })

    const labels = timeSeries.labels
    const config = useChartConfig<TimeSeriesLineChartConfig>(
        () => ({
            xAxis: {
                hide: minimal,
                timezone: timeSeries.timezone,
                interval: timeSeries.interval,
                allDays: labels,
            },
            yAxis: { hide: minimal, showGrid: !minimal },
            ...(minimal ? { showAxisLines: { x: false, y: false } as const } : {}),
            legend: { show: showLegend, position: 'top', interactive: true, renderItem: renderLegendItem },
            tooltip: {
                placement: 'cursor',
                pinnable: true,
                sortedByValue: true,
            },
        }),
        [labels, minimal, renderLegendItem, showLegend, timeSeries.interval, timeSeries.timezone]
    )

    return (
        <div className={clsx('relative flex h-full w-full flex-col', className)}>
            <TimeSeriesLineChart series={series} labels={labels} theme={theme} config={config} />
        </div>
    )
}
