import { z } from 'zod'

import type { FilterSpec } from '../filterSpec'

/** A property to split by. `type` says where it lives, such as `event` or `person`; the host's query runner reads it. */
export type BreakdownOption = { type: string; key: string; label: string }

export type BreakdownFilterConfig = {
    /** The properties a person can split charts by. Saved with the filter, so a dashboard written as code carries them. */
    options: BreakdownOption[]
}

export type BreakdownPick = { type: string; key: string }

/** The properties to split by, in order. One pick on its own is the shape saved before charts could split by several. */
export type BreakdownFilterValue = BreakdownPick[] | BreakdownPick

/** Trends splits by at most three properties. */
export const MAX_BREAKDOWNS = 3

export function breakdownPicks(value: BreakdownFilterValue | undefined): BreakdownPick[] {
    if (!value) {
        return []
    }
    return Array.isArray(value) ? value : [value]
}

export const BREAKDOWN_FILTER_TYPE = 'breakdown'

const PICK_SCHEMA = z.strictObject({ type: z.string().min(1), key: z.string().min(1) })

export function breakdownFilterSpec(options: BreakdownOption[]): FilterSpec<BreakdownFilterConfig> {
    return {
        type: BREAKDOWN_FILTER_TYPE,
        splits: true,
        addFilterOptions: [
            {
                label: 'Breakdown',
                create: () => ({ type: BREAKDOWN_FILTER_TYPE, label: 'Breakdown', config: { options } }),
            },
        ],
        configSchema: z.strictObject({
            options: z
                .array(z.strictObject({ type: z.string().min(1), key: z.string().min(1), label: z.string().min(1) }))
                .min(1),
        }),
        valueSchema: z.union([PICK_SCHEMA, z.array(PICK_SCHEMA).min(1).max(MAX_BREAKDOWNS)]),
        // A query takes one breakdown, however many properties it splits by, so a dashboard holds one.
        fieldOf: () => BREAKDOWN_FILTER_TYPE,
    }
}
