import { z } from 'zod'

import { humanFriendlyDuration } from 'lib/utils/durations'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { VizSpec } from '../../vizTypes'

export const THRESHOLD_COLOR_NAMES = ['green', 'yellow', 'red'] as const

export const thresholdsSchema = z
    .array(z.strictObject({ above: z.number(), color: z.enum(THRESHOLD_COLOR_NAMES) }))
    .max(10)

export type Threshold = z.infer<typeof thresholdsSchema>[number]

export const metricOptionsSchema = z.strictObject({
    format: z.enum(['number', 'currency', 'percentage', 'duration']).optional().describe('Format'),
    lowerIsBetter: z.boolean().optional().describe('Show decreases as good (green)'),
    thresholds: thresholdsSchema.optional(),
    summary: z.enum(['latest', 'average', 'total']).optional().describe('Summary'),
})

export type MetricOptions = z.infer<typeof metricOptionsSchema>

export const METRIC_FORMATTERS: Record<NonNullable<MetricOptions['format']>, (value: number) => string> = {
    number: (value) => value.toLocaleString(undefined, { maximumFractionDigits: 2 }),
    currency: (value) => value.toLocaleString(undefined, { style: 'currency', currency: 'USD' }),
    percentage: (value) => `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`,
    duration: (value) => humanFriendlyDuration(value),
}

/** The full value when `fits` accepts it, otherwise a compact one such as 1.02B or $81.6M. */
export function formatMetricValue(
    value: number,
    format: MetricOptions['format'] = 'number',
    fits: (text: string) => boolean = () => true
): string {
    const full = METRIC_FORMATTERS[format](value)
    if (format === 'percentage' || Math.abs(value) < 10_000 || fits(full)) {
        return full
    }
    return value.toLocaleString(undefined, {
        notation: 'compact',
        maximumSignificantDigits: 3,
        ...(format === 'currency' ? { style: 'currency', currency: 'USD' } : {}),
    })
}

export const metricSpec: VizSpec<MetricOptions> = {
    type: 'metric',
    label: 'Metric',
    section: 'Total value',
    icon: 'metric',
    // Eight rows fit the title, the number, its date and the sparkline. Any shorter and the sparkline goes.
    size: { w: 6, h: 8, minW: 4, minH: 8 },
    optionsSchema: metricOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
    drawsPrevious: true,
}

export const THRESHOLD_COLORS = {
    green: 'var(--success-foreground)',
    yellow: 'var(--warning-foreground)',
    red: 'var(--destructive-foreground)',
} as const

export function thresholdColor(value: number, thresholds: Threshold[]): string | undefined {
    const reached = thresholds.filter((threshold) => value > threshold.above)
    if (reached.length === 0) {
        return undefined
    }
    return THRESHOLD_COLORS[reached.reduce((top, next) => (next.above > top.above ? next : top)).color]
}
