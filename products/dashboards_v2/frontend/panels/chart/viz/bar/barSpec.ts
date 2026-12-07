import { z } from 'zod'

import {
    barAxisOptions,
    barStyleOptions,
    hoverOptions,
    legendOptions,
    valueLabelOptions,
} from '../../options/timeSeriesOptions'
import type { VizSpec } from '../../vizTypes'

export const barOptionsSchema = z.strictObject({
    stack: z.boolean().optional().describe('Stack bars'),
    orientation: z.enum(['vertical', 'horizontal']).optional().meta({
        title: 'Orientation',
        description: 'Horizontal draws one bar per category, such as a breakdown value, instead of one per time',
    }),
    ...valueLabelOptions,
    ...legendOptions,
    ...barAxisOptions,
    ...barStyleOptions,
    ...hoverOptions,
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
    // Horizontal bars draw one bar per category: no time axis, no series to name, and a value beside each bar.
    unusedOptions: (options) =>
        options.orientation === 'horizontal'
            ? ['stack', 'valueLabels', 'legend', 'xAxis', 'yAxis', 'showCrosshair', 'tooltip']
            : [],
}
