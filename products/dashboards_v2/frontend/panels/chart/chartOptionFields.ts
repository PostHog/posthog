import { z } from 'zod'

import type { VizSpec } from './vizTypes'

export type ChartOptionField = { key: string; label: string } & (
    | { control: 'switch' }
    | { control: 'choice'; choices: string[] }
)

function optionLabel(key: string, field: z.ZodType): string {
    return field.meta()?.title ?? field.description ?? key.charAt(0).toUpperCase() + key.slice(1)
}

/** A control for each option a kind of chart declares: a switch for a boolean, a choice for an enum. */
export function chartOptionFields(viz: VizSpec): ChartOptionField[] {
    if (!(viz.optionsSchema instanceof z.ZodObject)) {
        return []
    }
    return Object.entries(viz.optionsSchema.shape as Record<string, z.ZodType>).flatMap(
        ([key, field]): ChartOptionField[] => {
            const inner = field instanceof z.ZodOptional ? (field.unwrap() as z.ZodType) : field
            const label = optionLabel(key, field)
            if (inner instanceof z.ZodBoolean) {
                return [{ key, label, control: 'switch' }]
            }
            if (inner instanceof z.ZodEnum) {
                return [{ key, label, control: 'choice', choices: inner.options as string[] }]
            }
            return []
        }
    )
}

export function choiceLabel(choice: string): string {
    return choice.charAt(0).toUpperCase() + choice.slice(1)
}

/** The options a person has set, in a few words: the switches that are on and the choices picked. */
export function chartOptionsSummary(fields: ChartOptionField[], values: Record<string, unknown>): string {
    return fields
        .flatMap((field) => {
            const value = values[field.key]
            if (field.control === 'switch') {
                return value === true ? [field.label] : []
            }
            return typeof value === 'string' ? [choiceLabel(value)] : []
        })
        .join(', ')
}
