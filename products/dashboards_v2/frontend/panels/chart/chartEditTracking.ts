import posthog from 'posthog-js'

/** Where a person changed the chart: the tile's menu or its Edit panel. */
type ChartEditSource = 'menu' | 'editor'

// pinned: analytics event and property names below. Renaming them breaks the insights that read them.

export function captureChartTypeChanged(from: string, to: string, source: ChartEditSource): void {
    posthog.capture('dashboard v2 chart type changed', { from, to, source })
}

export function captureChartOptionChanged(chartType: string, option: string, source: ChartEditSource): void {
    posthog.capture('dashboard v2 chart option changed', { chart_type: chartType, option, source })
}
