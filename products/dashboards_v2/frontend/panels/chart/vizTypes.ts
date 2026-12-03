import type { ComponentType } from 'react'
import { z } from 'zod'

import type { DataFrame } from '../../query/queryTypes'
import { type PanelSize } from '../core/panelSpec'
import type { ChartClick } from './chartClick'

/** The options of a kind of chart that has none. */
export const NO_OPTIONS = z.strictObject({})

export type NoOptions = z.infer<typeof NO_OPTIONS>

export const VIZ_GROUPS = ['Time series', 'Total value', 'Breakdown', 'Distribution', 'Flow'] as const

export type VizGroup = (typeof VIZ_GROUPS)[number]

/** One kind of chart, without its component, so code outside the browser can load it. */
export type VizSpec<Options = unknown> = {
    /** Matches `config.viz.type` on the charts it draws. */
    type: string
    label: string
    /** Where it sits in the chart type menu. Left out, it sits under "Other", last. */
    group?: VizGroup
    size: PanelSize
    /** The shape of `config.viz.options`. Missing options are `{}`. */
    optionsSchema: z.ZodType<Options>
    /** Filter types this kind of chart never takes, such as a breakdown on a chart of one number. */
    ignoredFilterTypes?: string[]
    /** Whether it calls `onItemClick`, so its tile offers a choice of what a click does. */
    clickable?: boolean
}

/**
 * What a chart shows before it has rows to draw. Each one is optional: a kind of chart can set its own, the host can
 * set defaults for every chart with `createChartPanel`, and the chart panel has built-in ones for the rest. The
 * built-in kinds of chart set a skeleton shaped like the chart, which a host's `states.Loading` replaces.
 */
export type ChartStates<Options = unknown> = {
    Loading?: ComponentType<{ options: Options }>
    Empty?: ComponentType<{ options: Options }>
    Error?: ComponentType<{ message: string; options: Options }>
    /** Shown while the host has no real data. By default, the chart is drawn from made-up frames with a "Sample data" tag. */
    SampleData?: ComponentType<{ options: Options }>
    /** Whether a result has nothing to draw. By default, a result is empty when no frame has any values. */
    isEmpty?: (frames: DataFrame[], options: Options) => boolean
}

export type VizProps<Options> = {
    frames: DataFrame[]
    options: Options
    /** Set when a click on an item can do something. A kind of chart that has clickable items calls it with what was clicked. */
    onItemClick?: (click: ChartClick) => void
}

export type VizDefinition<Options = unknown> = VizSpec<Options> &
    ChartStates<Options> & {
        /** Draws a query result that has rows. Loading, errors and empty results come from `ChartStates`. */
        Component: ComponentType<VizProps<Options>>
    }

/** The options a chart keeps when it switches to `viz`: the ones `viz` also takes, or none if any of them doesn't fit it. */
export function keptOptions(viz: VizSpec, options: unknown): Record<string, unknown> | undefined {
    if (!(viz.optionsSchema instanceof z.ZodObject) || !options || typeof options !== 'object') {
        return undefined
    }
    const taken = Object.keys(viz.optionsSchema.shape)
    const kept = Object.fromEntries(Object.entries(options).filter(([key]) => taken.includes(key)))
    return Object.keys(kept).length > 0 && viz.optionsSchema.safeParse(kept).success ? kept : undefined
}

/** Puts a kind of chart with its own options type into a list. A chart is only drawn by the kind it names. */
export function defineViz<Options>(viz: VizDefinition<Options>): VizDefinition {
    return viz as unknown as VizDefinition
}
