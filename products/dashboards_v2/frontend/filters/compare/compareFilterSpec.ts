import { z } from 'zod'

import type { FilterSpec } from '../filterSpec'

/**
 * Compares each chart with an earlier period. A chart gets this filter only when its kind of chart sets
 * `comparesPeriods`, because the runner then returns a second frame for each series, marked `meta.previous`.
 */
export const COMPARE_FILTER_TYPE = 'compare'

const compareFilterConfigSchema = z.strictObject({})

export type CompareFilterConfig = z.infer<typeof compareFilterConfigSchema>

/** The period to compare with. `previous` is the period of the same length just before the chart's range. */
export type CompareFilterValue = 'previous'

export const COMPARE_FILTER_SPEC: FilterSpec<CompareFilterConfig> = {
    type: COMPARE_FILTER_TYPE,
    addFilterOptions: [
        {
            label: 'Compare to previous period',
            create: () => ({ type: COMPARE_FILTER_TYPE, label: 'Compare to previous period', config: {} }),
        },
    ],
    configSchema: compareFilterConfigSchema,
    valueSchema: z.literal('previous'),
    fieldOf: () => COMPARE_FILTER_TYPE,
    pinned: true,
}
