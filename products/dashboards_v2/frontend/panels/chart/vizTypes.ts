import type { ComponentType, ReactNode } from 'react'
import { z } from 'zod'

import type { ChartDisplayIcon } from 'lib/components/ChartFilter/chartDisplayOptions'

import type { DataFrame, QueryRequest } from '../../query/queryTypes'
import { type PanelSize } from '../core/panelSpec'
import type { ChartClick } from './chartClick'

/** The options of a kind of chart that has none. */
export const NO_OPTIONS = z.strictObject({})

export type NoOptions = z.infer<typeof NO_OPTIONS>

/** The headings of the "Chart type" menu, in menu order. */
export const VIZ_SECTIONS = ['Time series', 'Total value', 'Flows'] as const

/** One kind of chart, without its component, so code outside the browser can load it. */
export type VizSpec<Options = unknown> = {
    /** Matches `config.viz.type` on the charts it draws. */
    type: string
    label: string
    /** Left out, it sits after the headed sections. */
    section?: (typeof VIZ_SECTIONS)[number]
    icon?: ChartDisplayIcon
    size: PanelSize
    /** The shape of `config.viz.options`. Missing options are `{}`. */
    optionsSchema: z.ZodType<Options>
    /** Filter types this kind of chart never takes, such as a breakdown on a chart of one number. */
    ignoredFilterTypes?: string[]
    /** Whether it draws a compared query's previous period. Other kinds of chart run their query without a compare. */
    drawsPrevious?: boolean
    drawsAnnotations?: boolean
    /** Whether it calls `onItemClick`, so its tile offers a choice of what a click does. */
    clickable?: boolean
    /** `table` asks for a SQL result as its own rows and columns, instead of one series per string column. */
    queryFormat?: QueryRequest['format']
    /** Options the chart ignores while the others are as given, such as a legend on horizontal bars. Forms leave them out. */
    unusedOptions?: (options: VizOptions) => string[]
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
    /** Drawn inside the chart, such as annotation markers. A kind of chart that sets `drawsAnnotations` renders it. */
    overlay?: ReactNode
}

/** A saved option value: what JSON can hold. */
export type OptionValue = string | number | boolean | OptionValue[] | VizOptions

export type VizOptions = { [name: string]: OptionValue | undefined }

export type OptionEditorProps<Value> = {
    value: Value | undefined
    onChange: (value: Value | undefined) => void
    disabledReason: string | null
}

/** Erased to a lookup by name once `defineViz` drops the options type. */
type OptionEditors<Options> = unknown extends Options
    ? Partial<Record<string, ComponentType<OptionEditorProps<OptionValue>>>>
    : { [Key in keyof Options]?: ComponentType<OptionEditorProps<NonNullable<Options[Key]>>> }

export type VizDefinition<Options = unknown> = VizSpec<Options> &
    ChartStates<Options> & {
        /** Draws a query result that has rows. Loading, errors and empty results come from `ChartStates`. */
        Component: ComponentType<VizProps<Options>>
        /** The made-up frames sample data draws, for a kind that draws something other than a series over time. */
        sampleFrames?: DataFrame[]
        /** Forms for options no built-in control can set, by option. They show in the chart menu and the Edit panel. */
        optionEditors?: OptionEditors<Options>
    }

/** Puts a kind of chart with its own options type into a list. A chart is only drawn by the kind it names. */
export function defineViz<Options>(viz: VizDefinition<Options>): VizDefinition {
    return viz as unknown as VizDefinition
}
