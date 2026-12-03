import type { ComponentType } from 'react'
import { z } from 'zod'

import type { DataFrame } from '../../query/queryTypes'
import type { ChartClick } from './chartClick'
import type { VizSpec } from './vizTypes'

/** A way to read query results, such as a time series or categories, that several chart types draw. */
export type ChartShape<Data> = {
    name: string
    /** The frames as this shape's data, or null when they can't be drawn this way. */
    from: (frames: DataFrame[]) => Data | null
}

// A tile asks for the shape to decide whether it is empty and again to draw, so each result is shaped once.
export function defineShape<Data>(name: string, read: (frames: DataFrame[]) => Data | null): ChartShape<Data> {
    const shaped = new WeakMap<DataFrame[], Data | null>()
    return {
        name,
        from: (frames) => {
            if (!shaped.has(frames)) {
                shaped.set(frames, read(frames))
            }
            return shaped.get(frames) ?? null
        },
    }
}

/** A display option that any chart type can take. Its `key` is saved in `config.viz.options`. */
export type ChartOption<Key extends string = string, Value = unknown> = {
    key: Key
    label: string
    schema: z.ZodType<Value>
}

export function defineOption<const Key extends string, Value>(
    key: Key,
    label: string,
    schema: z.ZodType<Value>
): ChartOption<Key, Value> {
    return { key, label, schema }
}

export type OptionsOf<Options extends readonly ChartOption[]> = {
    [Option in Options[number] as Option['key']]?: Option extends ChartOption<string, infer Value> ? Value : never
}

function optionsSchemaOf(options: readonly ChartOption[]): z.ZodType {
    return z.strictObject(
        Object.fromEntries(options.map((option) => [option.key, option.schema.optional().describe(option.label)]))
    )
}

/** The shared loading skeletons. A chart type names one, so its tile looks like it before it mounts. */
export type ChartSkeleton = 'line' | 'area' | 'bars' | 'pie' | 'rows'

export type ChartProps<Data, Options> = {
    data: Data
    options: Options
    variant?: string
    onItemClick?: (click: ChartClick) => void
}

type ChartTypeFields<Data, Options> = Omit<VizSpec<Options>, 'optionsSchema'> & {
    shape: ChartShape<Data> | ((options: Options) => ChartShape<Data>)
    skeleton: ChartSkeleton
    /** Passed to the component, so one component can draw several chart types, such as line and area. */
    variant?: string
    load: () => Promise<ComponentType<ChartProps<Data, Options>>>
}

export type ChartType = ChartTypeFields<unknown, unknown> & {
    options: readonly ChartOption[]
    optionsSchema: z.ZodType
}

/** One kind of chart. It has no components of its own, so code outside the browser can load it. */
export function defineChartType<Data, const Options extends readonly ChartOption[]>(
    type: ChartTypeFields<Data, OptionsOf<Options>> & { options: Options }
): ChartType {
    return { ...type, optionsSchema: optionsSchemaOf(type.options) } as unknown as ChartType
}

export function shapeOf(type: ChartType, options: unknown): ChartShape<unknown> {
    return typeof type.shape === 'function' ? type.shape(options) : type.shape
}

export function vizSpecOf(type: ChartType): VizSpec {
    const { type: name, label, group, size, optionsSchema, ignoredFilterTypes, clickable } = type
    return { type: name, label, group, size, optionsSchema, ignoredFilterTypes, clickable }
}
