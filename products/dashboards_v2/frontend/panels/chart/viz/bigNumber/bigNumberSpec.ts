import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { VizSpec } from '../../vizTypes'
import { metricOptionsSchema } from '../metric/metricSpec'

// The trend options read the sparkline this chart does not draw.
const bigNumberOptionsSchema = metricOptionsSchema
    .pick({ format: true, lowerIsBetter: true, thresholds: true })
    .extend({ value: z.enum(['latest', 'average']).optional().describe('Value') })

export type BigNumberOptions = z.infer<typeof bigNumberOptionsSchema>

export const bigNumberSpec: VizSpec<BigNumberOptions> = {
    type: 'big-number',
    label: 'Big number',
    section: 'Total value',
    icon: 'number',
    size: { w: 4, h: 8, minW: 3, minH: 6 },
    optionsSchema: bigNumberOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
    drawsPrevious: true,
}
