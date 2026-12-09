import { z } from 'zod'

import type { FilterSpec } from '../filterSpec'

export const COMPARE_PREVIOUS = 'previous'

/** `previous` is the period just before the time range, as long as it. A relative date such as `-1w` moves the range back. */
export type CompareTo = typeof COMPARE_PREVIOUS | `-${number}${'d' | 'w' | 'm' | 'y'}`

export const compareToSchema = z.union([
    z.literal(COMPARE_PREVIOUS),
    z.custom<CompareTo>((value) => typeof value === 'string' && /^-\d+[dwmy]$/.test(value)),
])

export type CompareOption = { value: CompareTo; label: string }

export const DEFAULT_COMPARE_OPTIONS: CompareOption[] = [
    { value: COMPARE_PREVIOUS, label: 'Previous period' },
    { value: '-1w', label: '1 week earlier' },
    { value: '-1m', label: '1 month earlier' },
    { value: '-1y', label: '1 year earlier' },
]

export function compareLabel(value: CompareTo, options: CompareOption[] = DEFAULT_COMPARE_OPTIONS): string {
    return options.find((option) => option.value === value)?.label ?? value
}

/**
 * Runs each chart's query over an earlier period too, for the charts that draw one. A dashboard holds one, added from the
 * filter menu rather than shown on the bar, because few people compare.
 */
export const COMPARE_FILTER_TYPE = 'compare'

export type CompareFilterConfig = {
    /** The periods a person can pick. Left out, the default periods. */
    options?: CompareOption[]
}

export const COMPARE_FILTER_SPEC: FilterSpec<CompareFilterConfig> = {
    type: COMPARE_FILTER_TYPE,
    addFilterOptions: [
        {
            label: 'Compare to an earlier period',
            create: () => ({ type: COMPARE_FILTER_TYPE, label: 'Compare', config: {} }),
        },
    ],
    configSchema: z.strictObject({
        options: z
            .array(z.strictObject({ value: compareToSchema, label: z.string().min(1) }))
            .min(1)
            .optional(),
    }),
    valueSchema: compareToSchema,
    fieldOf: () => COMPARE_FILTER_TYPE,
    addMenuGroup: 'Time',
}
