import type { Series, TimeSeriesLineChartConfig, TooltipConfig, XAxisConfig, YAxisConfig } from '@posthog/quill-charts'

import type { SeriesStyleOptions, TimeSeriesOptions } from './timeSeriesOptions'

// A label or a marker is drawn for every point, so a huge chart skips both rather than stall the tab.
const MOST_DECORATED_POINTS = 20_000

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
        valueLabels: options.valueLabels && base.points <= MOST_DECORATED_POINTS,
    }
}

export function styledSeries<T extends Series>(series: T[], { stroke, points, fill }: SeriesStyleOptions): T[] {
    const drawn = series.reduce((count, one) => count + one.data.length, 0)
    const radius = points?.radius && drawn > MOST_DECORATED_POINTS ? undefined : points?.radius
    if (stroke?.width === undefined && radius === undefined && !fill) {
        return series
    }
    return series.map((one) => ({
        ...one,
        ...(stroke?.width !== undefined ? { stroke: { ...one.stroke, width: stroke.width } } : {}),
        ...(radius !== undefined ? { points: { radius } } : {}),
        ...(fill ? { fill: { ...one.fill, ...fill } } : {}),
    }))
}
