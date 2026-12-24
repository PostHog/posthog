import type { DataFrame } from '../../../query/queryTypes'

const DAYS = ['2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20', '2026-11-21', '2026-11-22', '2026-11-23']

const series = (name: string, values: number[]): DataFrame => ({
    name,
    fields: [
        { name: 'time', type: 'time', values: DAYS },
        { name: 'value', type: 'number', values },
    ],
})

/** Made-up frames every kind of chart can draw, so a sample looks like the chart it stands in for. */
export const SAMPLE_FRAMES: DataFrame[] = [
    series('Pageviews', [34, 27, 41, 38, 52, 46, 61]),
    series('Sign-ups', [12, 16, 14, 22, 19, 26, 31]),
]

const WEEK_MS = 7 * 24 * 60 * 60 * 1000
const FIRST_COHORT = Date.UTC(2026, 8, 28)
const COHORT_SIZES = [966, 302, 358, 689, 378, 471, 311, 627]
const WEEKLY_RETURN = [1, 0.45, 0.32, 0.27, 0.25, 0.22, 0.19, 0.18]

/** Made-up weekly retention cohorts, shaped as the query batch backend sends a RetentionQuery's result. */
export const RETENTION_SAMPLE_FRAMES: DataFrame[] = [
    {
        fields: [
            { name: 'cohort', type: 'time', values: COHORT_SIZES.map((_, row) => FIRST_COHORT + row * WEEK_MS) },
            ...WEEKLY_RETURN.map((share, week) => ({
                name: `Week ${week}`,
                type: 'number' as const,
                values: COHORT_SIZES.map((size, row) =>
                    week < COHORT_SIZES.length - row ? Math.round(size * share * (1 + ((row + week) % 3) * 0.05)) : null
                ),
            })),
        ],
    },
]

const SAMPLE_COUNTRIES: Record<string, number> = { US: 412, GB: 168, DE: 121, IN: 97, BR: 74, FR: 58, JP: 43, AU: 29 }

export const WORLD_MAP_SAMPLE_FRAMES: DataFrame[] = [
    {
        fields: [
            { name: 'country', type: 'string', values: Object.keys(SAMPLE_COUNTRIES) },
            { name: 'visitors', type: 'number', values: Object.values(SAMPLE_COUNTRIES) },
        ],
    },
]
