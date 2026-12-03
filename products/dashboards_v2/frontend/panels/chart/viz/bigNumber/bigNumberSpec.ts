import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { VizSpec } from '../../vizTypes'
import { metricOptionsSchema } from '../metric/metricSpec'

// Only the format: the trend and threshold options read the sparkline and colors this chart does not draw.
const bigNumberOptionsSchema = metricOptionsSchema.pick({ format: true })

export type BigNumberOptions = z.infer<typeof bigNumberOptionsSchema>

export const bigNumberSpec: VizSpec<BigNumberOptions> = {
    type: 'big-number',
    label: 'Big number',
    section: 'Total value',
    icon: 'number',
    size: { w: 4, h: 8, minW: 2, minH: 4 },
    optionsSchema: bigNumberOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
}
