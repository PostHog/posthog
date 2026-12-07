import { z } from 'zod'

import type { OptionValue, VizDefinition, VizOptions, VizSpec } from './vizTypes'

export const DEFAULT_OPTION_GROUP = 'Display options'

export type ChartOptionField = {
    /** Where the option sits in `viz.options`, such as `legend.position`. */
    key: string
    label: string
    group: string
    advanced: boolean
    default?: OptionValue
} & (
    | { control: 'switch' }
    | { control: 'choice'; choices: string[]; labels?: Record<string, string> }
    | { control: 'number' }
    | { control: 'text' }
    | { control: 'custom' }
)

type Shape = Record<string, z.ZodType>

function unwrapped(field: z.ZodType): z.ZodType {
    return field instanceof z.ZodOptional ? (field.unwrap() as z.ZodType) : field
}

function optionLabel(name: string, field: z.ZodType): string {
    return field.meta()?.title ?? field.description ?? name.charAt(0).toUpperCase() + name.slice(1)
}

function optionDefault(field: z.ZodType): OptionValue | undefined {
    const value = field.meta()?.default
    return typeof value === 'boolean' || typeof value === 'number' || typeof value === 'string' ? value : undefined
}

function fieldsOf(
    shape: Shape,
    parentKey: string | null,
    parentGroup: string,
    parentAdvanced: boolean,
    editors: VizDefinition['optionEditors']
): ChartOptionField[] {
    return Object.entries(shape).flatMap(([name, field]): ChartOptionField[] => {
        const inner = unwrapped(field)
        const key = parentKey ? `${parentKey}.${name}` : name
        const meta = field.meta()
        const group = typeof meta?.group === 'string' ? meta.group : parentGroup
        const advanced = typeof meta?.advanced === 'boolean' ? meta.advanced : parentAdvanced
        const base = { key, label: optionLabel(name, field), group, advanced, default: optionDefault(field) }
        if (editors?.[key]) {
            return [{ ...base, control: 'custom' }]
        }
        if (inner instanceof z.ZodBoolean) {
            return [{ ...base, control: 'switch' }]
        }
        if (inner instanceof z.ZodEnum) {
            const labels = meta?.labels as Record<string, string> | undefined
            return [{ ...base, control: 'choice', choices: inner.options as string[], labels }]
        }
        if (inner instanceof z.ZodNumber) {
            return [{ ...base, control: 'number' }]
        }
        if (inner instanceof z.ZodString) {
            return [{ ...base, control: 'text' }]
        }
        if (inner instanceof z.ZodObject) {
            return fieldsOf(inner.shape as Shape, key, group, advanced, editors)
        }
        return []
    })
}

export type ShownOptions = 'all' | readonly string[]

export type HostOptions = { shown: ShownOptions; hidden: readonly string[]; defaults: VizOptions }

function covers(names: readonly string[], key: string): boolean {
    return names.some((name) => key === name || key.startsWith(`${name}.`))
}

export function chartOptionFields(
    viz: VizSpec & Pick<VizDefinition, 'optionEditors'>,
    options: VizOptions = {},
    host?: HostOptions
): ChartOptionField[] {
    if (!(viz.optionsSchema instanceof z.ZodObject)) {
        return []
    }
    // A host default counts as set, so an option the chart ignores because of one is left out too.
    const ignored = viz.ignoredOptions?.(host ? drawnOptions(host.defaults, options) : options) ?? []
    const offered = (field: ChartOptionField): boolean =>
        !host ||
        (!covers(host.hidden, field.key) && (!field.advanced || host.shown === 'all' || covers(host.shown, field.key)))
    return fieldsOf(viz.optionsSchema.shape as Shape, null, DEFAULT_OPTION_GROUP, false, viz.optionEditors)
        .filter((field) => !covers(ignored, field.key) && offered(field))
        .map((field) => {
            const hostDefault = host && optionAt(host.defaults, field.key)
            return hostDefault === undefined ? field : { ...field, default: hostDefault }
        })
}

export function optionSections(fields: ChartOptionField[]): { group: string; fields: ChartOptionField[] }[] {
    const sections = new Map<string, ChartOptionField[]>()
    for (const field of fields) {
        sections.set(field.group, [...(sections.get(field.group) ?? []), field])
    }
    return [...sections].map(([group, grouped]) => ({ group, fields: grouped }))
}

function childOptions(value: OptionValue | undefined): VizOptions {
    return typeof value === 'object' && !Array.isArray(value) ? value : {}
}

export function optionAt(options: VizOptions, key: string): OptionValue | undefined {
    return key.split('.').reduce<OptionValue | undefined>((value, name) => childOptions(value)[name], options)
}

/** Unsetting an option removes it, and the parent it leaves empty, so no `legend: {}` is saved. */
export function withOption(options: VizOptions, key: string, value: OptionValue | undefined): VizOptions {
    const [name, ...rest] = key.split('.')
    const { [name]: current, ...others } = options
    if (rest.length === 0) {
        return value === undefined ? others : { ...options, [name]: value }
    }
    const child = withOption(childOptions(current), rest.join('.'), value)
    return Object.keys(child).length === 0 ? others : { ...options, [name]: child }
}

/** An option's key as part of a `data-attr`, where a dot would read as a separator. */
export function optionSlug(key: string): string {
    return key.split('.').join('-')
}

export function choiceLabel(choice: string, labels?: Record<string, string>): string {
    return labels?.[choice] ?? choice.charAt(0).toUpperCase() + choice.slice(1)
}

export function optionFallback(field: ChartOptionField): OptionValue | undefined {
    if (field.default !== undefined) {
        return field.default
    }
    if (field.control === 'switch') {
        return false
    }
    return field.control === 'choice' ? field.choices[0] : undefined
}

function keptBy(shape: Shape, options: VizOptions, parsed: boolean): VizOptions {
    const kept: VizOptions = {}
    for (const [name, field] of Object.entries(shape)) {
        const value = options[name]
        const inner = unwrapped(field)
        if (value === undefined) {
            continue
        }
        if (inner instanceof z.ZodObject) {
            const child = keptBy(inner.shape as Shape, childOptions(value), parsed)
            if (Object.keys(child).length > 0) {
                kept[name] = child
            }
            continue
        }
        const result = field.safeParse(value)
        if (result.success) {
            kept[name] = parsed ? (result.data as OptionValue) : value
        }
    }
    return kept
}

export function keptOptions(options: VizOptions, viz: VizSpec): VizOptions {
    return viz.optionsSchema instanceof z.ZodObject ? keptBy(viz.optionsSchema.shape as Shape, options, false) : {}
}

export function parsedOptions(options: VizOptions, viz: VizSpec): VizOptions {
    return viz.optionsSchema instanceof z.ZodObject ? keptBy(viz.optionsSchema.shape as Shape, options, true) : {}
}

function isOptions(value: OptionValue | undefined): value is VizOptions {
    return typeof value === 'object' && !Array.isArray(value)
}

export function mergedOptions(under: VizOptions, over: VizOptions): VizOptions {
    const result = { ...under }
    for (const [name, value] of Object.entries(over)) {
        // Assigning to `__proto__` would swap the result's prototype, and a chart would read what it inherits as options.
        if (name === '__proto__') {
            continue
        }
        const below = Object.hasOwn(result, name) ? result[name] : undefined
        result[name] = isOptions(below) && isOptions(value) ? mergedOptions(below, value) : value
    }
    return result
}

export function drawnOptions(defaults: VizOptions, saved: VizOptions): VizOptions {
    return Object.keys(defaults).length === 0 ? saved : mergedOptions(defaults, saved)
}
