import { type HostOptions, type ShownOptions, keptOptions } from '../chartOptionFields'
import type { VizOptions, VizSpec } from '../vizTypes'

/** The grouped options a page offers when its host names none. A chart's main options always show. */
export const ESSENTIAL_DISPLAY_OPTIONS: readonly string[] = ['legend', 'yAxis.scale']

type DisplayOptionsOfType = {
    shown?: ShownOptions
    defaults?: VizOptions
}

export type DisplayOptions = DisplayOptionsOfType & {
    byType?: Record<string, DisplayOptionsOfType>
}

function isOptions(value: VizOptions[string]): value is VizOptions {
    return typeof value === 'object' && !Array.isArray(value)
}

function merged(under: VizOptions, over: VizOptions): VizOptions {
    const result = { ...under }
    for (const [name, value] of Object.entries(over)) {
        const below = result[name]
        result[name] = isOptions(below) && isOptions(value) ? merged(below, value) : value
    }
    return result
}

export function displayOptionsFor(display: DisplayOptions | undefined, viz: VizSpec): HostOptions {
    const own = display?.byType?.[viz.type]
    return {
        shown: own?.shown ?? display?.shown ?? ESSENTIAL_DISPLAY_OPTIONS,
        defaults: keptOptions(merged(display?.defaults ?? {}, own?.defaults ?? {}), viz),
    }
}

export function drawnOptions(defaults: VizOptions, saved: VizOptions): VizOptions {
    return Object.keys(defaults).length === 0 ? saved : merged(defaults, saved)
}
