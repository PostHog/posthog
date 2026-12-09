import { z } from 'zod'

import { PropertyOperator } from '~/types'

import type { FilterSpec } from '../filterSpec'
import type { OptionsLoader } from '../pickers/useSearchedOptions'
import type { ValueOption } from '../pickers/ValueList'
import type { PropertyCondition } from './propertyOperators'

/** A cohort's `key` is the cohort's ID. */
export type PropertyFilterSource = 'event' | 'person' | 'cohort'

export type PropertyFilterConfig = {
    key: string
    source: PropertyFilterSource
}

/** The conditions a person picked, such as "is not Chrome" and "contains Safari". All of them must hold. */
export type PropertyFilterValue = PropertyCondition[]

export type FeaturedProperty = {
    key: string
    label: string
    source?: PropertyFilterSource
}

/** The value search of one property, or nothing when the host has no values to suggest for it and they are typed. */
export type PropertyValues = (config: PropertyFilterConfig) => OptionsLoader<ValueOption> | undefined

export const PROPERTY_FILTER_TYPE = 'property'

const COHORT_ID = /^[0-9]{1,18}$/

export function propertyFilterSpec(
    featured: FeaturedProperty[],
    pickerLabel?: string
): FilterSpec<PropertyFilterConfig> {
    return {
        type: PROPERTY_FILTER_TYPE,
        addFilterOptions: featured.map(({ key, label, source = 'event' }) => ({
            label,
            create: () => ({ type: PROPERTY_FILTER_TYPE, label, config: { key, source } }),
        })),
        pickerLabel,
        configSchema: z
            .strictObject({ key: z.string().min(1), source: z.enum(['event', 'person', 'cohort']) })
            // The query endpoint rejects a whole batch over one bad cohort ID, so a bad one stops here.
            .refine((config) => config.source !== 'cohort' || COHORT_ID.test(config.key), {
                path: ['key'],
                message: "A cohort's key is its ID.",
            }),
        valueSchema: z.array(
            z.strictObject({
                operator: z.enum(PropertyOperator),
                value: z.union([z.array(z.string()), z.string(), z.number()]).optional(),
            })
        ),
        fieldOf: (config) => `${config.source}:${config.key}`,
        // A cohort needs no value to compare against, so it narrows as soon as it is picked.
        defaultValue: (config) => (config.source === 'cohort' ? [{ operator: PropertyOperator.In }] : undefined),
        clearedValue: (config) => (config.source === 'cohort' ? [] : undefined),
    }
}
