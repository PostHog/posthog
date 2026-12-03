import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { VizSpec } from '../../vizTypes'
import { metricOptionsSchema } from '../metric/metricSpec'

// No thresholds: they color the sparkline and value this chart does not draw. `lowerIsBetter` colors the change
// against the previous period.
const bigNumberOptionsSchema = metricOptionsSchema.pick({ format: true, lowerIsBetter: true })

export type BigNumberOptions = z.infer<typeof bigNumberOptionsSchema>

export const bigNumberSpec: VizSpec<BigNumberOptions> = {
    type: 'big-number',
    label: 'Big number',
    size: { w: 4, h: 8, minW: 2, minH: 4 },
    optionsSchema: bigNumberOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
    comparesPeriods: true,
}
