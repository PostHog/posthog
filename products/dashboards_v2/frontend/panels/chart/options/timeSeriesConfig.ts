import type { Series, TimeSeriesLineChartConfig, TooltipConfig, XAxisConfig, YAxisConfig } from '@posthog/quill-charts'

import type { SeriesStyleOptions, TimeSeriesOptions } from './timeSeriesOptions'

// The chart makes a label for every point before it drops the ones that overlap, so a huge chart would stall the tab.
const MOST_LABELLED_POINTS = 20_000

export type TimeSeriesConfig = Pick<
    TimeSeriesLineChartConfig,
    | 'xAxis'
    | 'yAxis'
    | 'legend'
    | 'tooltip'
    | 'showGrid'
    | 'showAxisLines'
    | 'showTickMarks'
    | 'showCrosshair'
    | 'valueLabels'
>

export function timeSeriesConfig(
    options: TimeSeriesOptions,
    base: {
        xAxis: XAxisConfig
        yAxis: YAxisConfig | YAxisConfig[]
        tooltip: TooltipConfig
        legend: boolean
        points: number
    }
): TimeSeriesConfig {
    const [primary, ...others] = Array.isArray(base.yAxis) ? base.yAxis : [base.yAxis]
    // The chart reads the grid from its first axis before its own `showGrid`.
    const yAxis = { ...primary, ...options.yAxis, showGrid: options.showGrid ?? primary.showGrid }
    return {
        xAxis: { ...base.xAxis, ...options.xAxis },
        yAxis: Array.isArray(base.yAxis) ? [yAxis, ...others] : yAxis,
        legend: {
            show: base.legend && options.legend?.show !== false,
            position: options.legend?.position ?? 'bottom',
        },
        tooltip: { ...base.tooltip, ...options.tooltip },
        showGrid: options.showGrid,
        showAxisLines: options.showAxisLines,
        showTickMarks: options.showTickMarks,
        showCrosshair: options.showCrosshair,
        valueLabels: options.valueLabels && base.points <= MOST_LABELLED_POINTS,
    }
}

export function styledSeries<T extends Series>(series: T[], { stroke, points, fill }: SeriesStyleOptions): T[] {
    if (stroke?.width === undefined && points?.radius === undefined && !fill) {
        return series
    }
    return series.map((one) => ({
        ...one,
        ...(stroke?.width !== undefined ? { stroke: { ...one.stroke, width: stroke.width } } : {}),
        ...(points?.radius !== undefined ? { points: { radius: points.radius } } : {}),
        ...(fill ? { fill: { ...one.fill, ...fill } } : {}),
    }))
}
