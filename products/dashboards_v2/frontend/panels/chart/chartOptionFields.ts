import { z } from 'zod'

import type { VizDefinition, VizSpec } from './vizTypes'

export type ChartOptionField = { key: string; label: string } & (
    | { control: 'switch' }
    | { control: 'choice'; choices: string[] }
    | { control: 'custom' }
)

export type ChartFormField = Exclude<ChartOptionField, { control: 'custom' }>

export function isFormField(field: ChartOptionField): field is ChartFormField {
    return field.control !== 'custom'
}

function optionLabel(key: string, field: z.ZodType): string {
    return field.meta()?.title ?? field.description ?? key.charAt(0).toUpperCase() + key.slice(1)
}

export function chartOptionFields(viz: VizSpec & Pick<VizDefinition, 'optionEditors'>): ChartOptionField[] {
    if (!(viz.optionsSchema instanceof z.ZodObject)) {
        return []
    }
    return Object.entries(viz.optionsSchema.shape as Record<string, z.ZodType>).flatMap(
        ([key, field]): ChartOptionField[] => {
            const inner = field instanceof z.ZodOptional ? (field.unwrap() as z.ZodType) : field
            const label = optionLabel(key, field)
            if (viz.optionEditors?.[key]) {
                return [{ key, label, control: 'custom' }]
            }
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

export function chartOptionsSummary(fields: ChartFormField[], values: Record<string, unknown>): string {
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
