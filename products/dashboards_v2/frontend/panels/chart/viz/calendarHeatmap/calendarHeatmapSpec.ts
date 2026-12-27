import { z } from 'zod'

import { BREAKDOWN_FILTER_TYPE } from '../../../../filters/breakdown/breakdownFilterSpec'
import type { DataFrame } from '../../../../query/queryTypes'
import type { VizSpec } from '../../vizTypes'

export const calendarHeatmapOptionsSchema = z.strictObject({
    weekStart: z
        .enum(['sunday', 'monday'])
        .optional()
        .meta({ title: 'Week starts on', default: 'sunday', labels: { sunday: 'Sunday', monday: 'Monday' } }),
})

export type CalendarHeatmapOptions = z.infer<typeof calendarHeatmapOptionsSchema>

export const calendarHeatmapSpec: VizSpec<CalendarHeatmapOptions> = {
    type: 'calendar-heatmap',
    label: 'Calendar heatmap',
    section: 'Time series',
    icon: 'calendarHeatmap',
    size: { w: 12, h: 12, minW: 6, minH: 8 },
    optionsSchema: calendarHeatmapOptionsSchema,
    ignoredFilterTypes: [BREAKDOWN_FILTER_TYPE],
}

const sampleCell = (day: number, hour: number): number => {
    const workday = day >= 1 && day <= 5
    const daytime = hour >= 8 && hour <= 18
    return (workday ? 30 : 10) + (daytime ? 50 : 0) + ((day * 7 + hour * 3) % 11)
}

export const CALENDAR_HEATMAP_SAMPLE_FRAMES: DataFrame[] = [
    {
        name: 'Pageviews',
        fields: [
            {
                name: 'day',
                type: 'number',
                values: Array.from({ length: 168 }, (_, cell) => Math.floor(cell / 24) + 1),
            },
            { name: 'hour', type: 'number', values: Array.from({ length: 168 }, (_, cell) => cell % 24) },
            {
                name: 'value',
                type: 'number',
                values: Array.from({ length: 168 }, (_, cell) =>
                    sampleCell((Math.floor(cell / 24) + 1) % 7, cell % 24)
                ),
            },
        ],
    },
]
