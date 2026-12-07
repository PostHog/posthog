import { z } from 'zod'

import {
    barAxisOptions,
    barCornerOptions,
    hoverOptions,
    legendOptions,
    lineStyleOptions,
    valueLabelOptions,
} from '../../options/timeSeriesOptions'
import type { VizSpec } from '../../vizTypes'

export const comboOptionsSchema = z.strictObject({
    ...valueLabelOptions,
    ...legendOptions,
    ...barAxisOptions,
    ...lineStyleOptions,
    ...barCornerOptions,
    ...hoverOptions,
})

export type ComboOptions = z.infer<typeof comboOptionsSchema>

export const comboSpec: VizSpec<ComboOptions> = {
    type: 'combo',
    label: 'Bar and line chart',
    section: 'Time series',
    icon: 'bar',
    size: { w: 12, h: 16, minW: 4, minH: 8, stackedRows: { min: 10, max: 16 } },
    optionsSchema: comboOptionsSchema,
}
