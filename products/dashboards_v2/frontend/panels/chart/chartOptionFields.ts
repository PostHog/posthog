import { z } from 'zod'

import type { VizDefinition, VizSpec } from './vizTypes'

export const DEFAULT_OPTION_GROUP = 'Display options'

export type ChartOptionField = {
    /** Where the option sits in `viz.options`, such as `legend.position`. */
    key: string
    label: string
    /** The section of the Edit panel that holds the option. */
    group: string
} & (
    | { control: 'switch' }
    | { control: 'choice'; choices: string[] }
    | { control: 'number' }
    | { control: 'text' }
    | { control: 'custom' }
)

type Options = Record<string, unknown>

function optionLabel(name: string, field: z.ZodType): string {
    return field.meta()?.title ?? field.description ?? name.charAt(0).toUpperCase() + name.slice(1)
}

function fieldsOf(
    shape: Record<string, z.ZodType>,
    parentKey: string | null,
    parentGroup: string,
    editors: VizDefinition['optionEditors']
): ChartOptionField[] {
    return Object.entries(shape).flatMap(([name, field]): ChartOptionField[] => {
        const inner = field instanceof z.ZodOptional ? (field.unwrap() as z.ZodType) : field
        const key = parentKey ? `${parentKey}.${name}` : name
        const ownGroup = field.meta()?.group
        const group = typeof ownGroup === 'string' ? ownGroup : parentGroup
        const base = { key, label: optionLabel(name, field), group }
        if (editors?.[key]) {
            return [{ ...base, control: 'custom' }]
        }
        if (inner instanceof z.ZodBoolean) {
            return [{ ...base, control: 'switch' }]
        }
        if (inner instanceof z.ZodEnum) {
            return [{ ...base, control: 'choice', choices: inner.options as string[] }]
        }
        if (inner instanceof z.ZodNumber) {
            return [{ ...base, control: 'number' }]
        }
        if (inner instanceof z.ZodString) {
            return [{ ...base, control: 'text' }]
        }
        if (inner instanceof z.ZodObject) {
            return fieldsOf(inner.shape as Record<string, z.ZodType>, key, group, editors)
        }
        return []
    })
}

export function chartOptionFields(viz: VizSpec & Pick<VizDefinition, 'optionEditors'>): ChartOptionField[] {
    if (!(viz.optionsSchema instanceof z.ZodObject)) {
        return []
    }
    return fieldsOf(viz.optionsSchema.shape as Record<string, z.ZodType>, null, DEFAULT_OPTION_GROUP, viz.optionEditors)
}

export function optionSections(fields: ChartOptionField[]): { group: string; fields: ChartOptionField[] }[] {
    const sections = new Map<string, ChartOptionField[]>()
    for (const field of fields) {
        sections.set(field.group, [...(sections.get(field.group) ?? []), field])
    }
    return [...sections].map(([group, grouped]) => ({ group, fields: grouped }))
}

function childOptions(value: unknown): Options {
    return typeof value === 'object' && value !== null ? (value as Options) : {}
}

export function optionAt(options: Options, key: string): unknown {
    return key.split('.').reduce<unknown>((value, name) => childOptions(value)[name], options)
}

/** Unsetting an option removes it, and the parent it leaves empty, so no `legend: {}` is saved. */
export function withOption(options: Options, key: string, value: unknown): Options {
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

export function choiceLabel(choice: string): string {
    return choice.charAt(0).toUpperCase() + choice.slice(1)
}

export function chartOptionsSummary(fields: ChartOptionField[], values: Options): string {
    return fields
        .flatMap((field) => {
            const value = optionAt(values, field.key)
            if (value === undefined) {
                return []
            }
            if (field.control === 'switch') {
                return value === true ? [field.label] : []
            }
            if (field.control === 'choice') {
                return typeof value === 'string' ? [choiceLabel(value)] : []
            }
            return field.control === 'custom' ? [field.label] : [`${field.label} ${String(value)}`]
        })
        .join(', ')
}
