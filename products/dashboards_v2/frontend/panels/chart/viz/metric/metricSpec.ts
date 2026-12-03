import { z } from 'zod'

import { humanFriendlyDuration } from 'lib/utils/durations'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { VizSpec } from '../../vizTypes'

export const metricOptionsSchema = z.strictObject({
    format: z.enum(['number', 'currency', 'percentage', 'duration']).optional().describe('Format'),
    lowerIsBetter: z.boolean().optional().describe('Lower is better'),
    thresholds: z
        .array(z.strictObject({ above: z.number(), color: z.enum(['green', 'yellow', 'red']) }))
        .max(10)
        .optional(),
})

export type MetricOptions = z.infer<typeof metricOptionsSchema>

export const METRIC_FORMATTERS: Record<NonNullable<MetricOptions['format']>, (value: number) => string> = {
    number: (value) => value.toLocaleString(undefined, { maximumFractionDigits: 2 }),
    currency: (value) => value.toLocaleString(undefined, { style: 'currency', currency: 'USD' }),
    percentage: (value) => `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`,
    duration: (value) => humanFriendlyDuration(value),
}

export const metricSpec: VizSpec<MetricOptions> = {
    type: 'metric',
    label: 'Metric',
    // Eight rows fit the title, the number, its date and the sparkline. Any shorter and the sparkline goes.
    size: { w: 6, h: 8, minW: 4, minH: 8 },
    optionsSchema: metricOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
}
