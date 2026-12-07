import { z } from 'zod'

import {
    hoverOptions,
    legendOptions,
    lineAxisOptions,
    lineStyleOptions,
    valueLabelOptions,
} from '../../options/timeSeriesOptions'
import type { VizSpec } from '../../vizTypes'

export const lineOptionsSchema = z.strictObject({
    cumulative: z.boolean().optional().meta({ title: 'Cumulative', default: false }),
    ...valueLabelOptions,
    ...legendOptions,
    ...lineAxisOptions,
    ...lineStyleOptions,
    ...hoverOptions,
})

export type LineOptions = z.infer<typeof lineOptionsSchema>

export const lineSpec: VizSpec<LineOptions> = {
    type: 'line',
    label: 'Line chart',
    section: 'Time series',
    icon: 'line',
    size: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
    drawsAnnotations: true,
    optionsSchema: lineOptionsSchema,
    drawsPrevious: true,
}
