import { z } from 'zod'

import { PropertyOperator } from '~/types'

import type { FilterSpec } from '../filterSpec'
import type { LoadedOptions } from '../pickers/useSearchedOptions'
import type { ValueOption } from '../pickers/ValueList'
import type { PropertyCondition } from './propertyOperators'

const PROPERTY_FILTER_SOURCES = ['event', 'person', 'session', 'group', 'cohort'] as const

/** What a property filter reads. A `cohort` filter's key is the cohort's id, and it keeps the people in that cohort. */
export type PropertyFilterSource = (typeof PROPERTY_FILTER_SOURCES)[number]

export type PropertyFilterConfig = {
    key: string
    source: PropertyFilterSource
    groupTypeIndex?: number
}

/** The conditions a person picked, such as "is not Chrome" and "contains Safari". All of them must hold. */
export type PropertyFilterValue = PropertyCondition[]

export type FeaturedProperty = {
    key: string
    label: string
    source?: PropertyFilterSource
    groupTypeIndex?: number
    /** The heading the add filter search lists it under. Left out, it is listed under its source. */
    section?: string
}

export type PropertyValues = (
    config: PropertyFilterConfig,
    search: string,
    signal: AbortSignal
) => Promise<LoadedOptions<ValueOption>>

export const PROPERTY_FILTER_TYPE = 'property'

export function propertyFilterSpec(
    featured: FeaturedProperty[],
    pickerLabel?: string
): FilterSpec<PropertyFilterConfig> {
    return {
        type: PROPERTY_FILTER_TYPE,
        addFilterOptions: featured.map(({ key, label, source = 'event', groupTypeIndex }) => ({
            label,
            create: () => ({ type: PROPERTY_FILTER_TYPE, label, config: propertyConfig(key, source, groupTypeIndex) }),
        })),
        pickerLabel,
        configSchema: z
            .strictObject({
                key: z.string().min(1),
                source: z.enum(PROPERTY_FILTER_SOURCES),
                groupTypeIndex: z.number().int().min(0).max(4).optional(),
            })
            .refine(({ source, groupTypeIndex }) => (source === 'group') === (groupTypeIndex !== undefined), {
                message: 'A group property needs its group type, and no other property has one.',
            })
            .refine(({ source, key }) => source !== 'cohort' || /^\d+$/.test(key), {
                message: "A cohort filter's key is the cohort's id.",
            }),
        valueSchema: z
            .array(
                z.strictObject({
                    operator: z.enum(PropertyOperator),
                    value: z.union([z.array(z.string()), z.string(), z.number()]).optional(),
                })
            )
            .min(1),
        fieldOf: propertyField,
        defaultValue: ({ source }) => (source === 'cohort' ? [{ operator: PropertyOperator.In }] : undefined),
    }
}

export function propertyConfig(
    key: string,
    source: PropertyFilterSource,
    groupTypeIndex?: number
): PropertyFilterConfig {
    return source === 'group' && groupTypeIndex !== undefined ? { key, source, groupTypeIndex } : { key, source }
}

/** One dashboard filter per field, so a group property is told apart by its group type too. */
export function propertyField({ key, source, groupTypeIndex }: PropertyFilterConfig): string {
    return source === 'group' ? `group:${groupTypeIndex}:${key}` : `${source}:${key}`
}
