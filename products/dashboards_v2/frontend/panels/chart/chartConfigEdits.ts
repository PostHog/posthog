import type { ChartConfig } from './chartSpec'

/** Switches the kind of chart. It keeps the query and drops the options, which belong to the old kind. */
export function withVizType(config: ChartConfig, type: string): ChartConfig {
    return { ...config, viz: { type } }
}

export function withVizOption(config: ChartConfig, key: string, value: unknown): ChartConfig {
    const options = (config.viz.options ?? {}) as Record<string, unknown>
    return { ...config, viz: { ...config.viz, options: { ...options, [key]: value } } }
}
