import { z } from 'zod'

import type { VizSpec } from '../../vizTypes'

export const barOptionsSchema = z.strictObject({
    stack: z.boolean().optional().describe('Stack bars'),
    orientation: z.enum(['vertical', 'horizontal']).optional().meta({
        title: 'Orientation',
        description: 'Horizontal draws one bar per category, such as a breakdown value, instead of one per time',
    }),
})

export type BarOptions = z.infer<typeof barOptionsSchema>

export const barSpec: VizSpec<BarOptions> = {
    type: 'bar',
    label: 'Bar chart',
    section: 'Time series',
    icon: 'bar',
    size: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
    drawsAnnotations: true,
    optionsSchema: barOptionsSchema,
}
