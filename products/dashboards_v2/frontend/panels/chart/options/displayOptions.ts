import { type HostOptions, type ShownOptions, mergedOptions, parsedOptions } from '../chartOptionFields'
import type { VizOptions, VizSpec } from '../vizTypes'

type DisplayOptionsOfType = {
    /** The advanced options to offer as well: all of them, or the named ones. A name such as `stroke` covers what is under it. */
    shown?: ShownOptions
    hidden?: readonly string[]
    defaults?: VizOptions
}

export type DisplayOptions = DisplayOptionsOfType & {
    byType?: Record<string, DisplayOptionsOfType>
}

export function displayOptionsFor(display: DisplayOptions | undefined, viz: VizSpec): HostOptions {
    const own = display?.byType?.[viz.type]
    return {
        shown: own?.shown ?? display?.shown ?? [],
        hidden: own?.hidden ?? display?.hidden ?? [],
        defaults: parsedOptions(mergedOptions(display?.defaults ?? {}, own?.defaults ?? {}), viz),
    }
}
