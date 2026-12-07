import posthog from 'posthog-js'

import { keptOptions, optionAt, withOption } from './chartOptionFields'
import type { ChartConfig } from './chartSpec'
import type { OptionValue, VizOptions, VizSpec } from './vizTypes'

type ChartEditSource = 'menu' | 'editor'

export function vizOptionsOf(config: ChartConfig): VizOptions {
    return (config.viz.options ?? {}) as VizOptions
}

// pinned: analytics event and property names below. Renaming them breaks the insights that read them.

export function changeVizType(
    config: ChartConfig,
    viz: VizSpec,
    source: ChartEditSource,
    setConfig: (config: ChartConfig) => void
): void {
    if (viz.type === config.viz.type) {
        return
    }
    posthog.capture('dashboard v2 chart type changed', { from: config.viz.type, to: viz.type, source })
    const options = keptOptions(vizOptionsOf(config), viz)
    setConfig({ ...config, viz: Object.keys(options).length > 0 ? { type: viz.type, options } : { type: viz.type } })
}

export function changeVizOption(
    config: ChartConfig,
    key: string,
    value: OptionValue | undefined,
    source: ChartEditSource,
    setConfig: (config: ChartConfig) => void
): void {
    const options = vizOptionsOf(config)
    if (optionAt(options, key) === value) {
        return
    }
    posthog.capture('dashboard v2 chart option changed', { chart_type: config.viz.type, option: key, source })
    setConfig({ ...config, viz: { ...config.viz, options: withOption(options, key, value) } })
}
