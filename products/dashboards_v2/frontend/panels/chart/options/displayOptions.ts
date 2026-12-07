import { type HostOptions, type ShownOptions, mergedOptions, parsedOptions } from '../chartOptionFields'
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

export function displayOptionsFor(display: DisplayOptions | undefined, viz: VizSpec): HostOptions {
    const own = display?.byType?.[viz.type]
    return {
        shown: own?.shown ?? display?.shown ?? ESSENTIAL_DISPLAY_OPTIONS,
        defaults: parsedOptions(mergedOptions(display?.defaults ?? {}, own?.defaults ?? {}), viz),
    }
}
