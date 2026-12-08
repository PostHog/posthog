import { z } from 'zod'

import {
    areaFillOptions,
    hoverOptions,
    legendOptions,
    lineAxisOptions,
    lineStyleOptions,
    valueLabelOptions,
} from '../../options/timeSeriesOptions'
import type { VizSpec } from '../../vizTypes'

export const areaOptionsSchema = z.strictObject({
    ...valueLabelOptions,
    ...legendOptions,
    ...lineAxisOptions,
    ...lineStyleOptions,
    ...areaFillOptions,
    ...hoverOptions,
})

export type AreaOptions = z.infer<typeof areaOptionsSchema>

export const areaSpec: VizSpec<AreaOptions> = {
    type: 'area',
    label: 'Area chart',
    section: 'Time series',
    icon: 'area',
    size: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
    drawsAnnotations: true,
    optionsSchema: areaOptionsSchema,
}
