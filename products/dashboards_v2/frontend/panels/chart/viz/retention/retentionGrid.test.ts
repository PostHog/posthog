import type { DataFrame } from '../../../../query/queryTypes'
import { limitRetentionGrid, retentionGridFromFrames } from './retentionGrid'

const WEEK_MS = 7 * 24 * 60 * 60 * 1000
const FIRST_COHORT = Date.UTC(2026, 10, 2)

// Shaped as the query batch backend sends a RetentionQuery: a time field of cohort starts, then one number field per
// period named by its label, with null where a newer cohort has no data yet.
const retentionFrame = (counts: (number | null)[][], name?: string): DataFrame => ({
    ...(name ? { name, labels: { breakdown_value: name } } : {}),
    fields: [
        { name: 'cohort', type: 'time', values: counts.map((_, row) => FIRST_COHORT + row * WEEK_MS) },
        ...counts[0].map((_, period) => ({
            name: `Week ${period}`,
            type: 'number' as const,
            values: counts.map((row) => row[period]),
        })),
    ],
})

describe('retentionGridFromFrames', () => {
    it('measures each period against its own cohort and leaves the periods past the end blank', () => {
        const grid = retentionGridFromFrames([
            retentionFrame([
                [200, 50, 20],
                [80, 40, null],
                [10, null, null],
            ]),
        ])

        expect(grid.periods).toEqual(['Week 0', 'Week 1', 'Week 2'])
        expect(grid.groups).toEqual([
            {
                name: null,
                cohorts: [
                    { start: FIRST_COHORT, size: 200, shares: [1, 0.25, 0.1] },
                    { start: FIRST_COHORT + WEEK_MS, size: 80, shares: [1, 0.5, null] },
                    { start: FIRST_COHORT + 2 * WEEK_MS, size: 10, shares: [1, null, null] },
                ],
            },
        ])
    })

    it('keeps a breakdown value per group, with headers from the group with the most periods', () => {
        const grid = retentionGridFromFrames([
            retentionFrame([[4, 1]], 'Chrome'),
            retentionFrame([[10, 5, 0]], 'Safari'),
        ])

        expect(grid.periods).toEqual(['Week 0', 'Week 1', 'Week 2'])
        expect(grid.groups.map((group) => [group.name, group.cohorts[0].shares])).toEqual([
            ['Chrome', [1, 0.25]],
            ['Safari', [1, 0.5, 0]],
        ])
    })

    it.each([
        { case: 'a cohort nobody entered', counts: [[0, 0]], shares: [0, 0] },
        { case: 'a missing first period', counts: [[null, 3]], shares: [null, null] },
    ])('draws no NaN for $case', ({ counts, shares }) => {
        expect(retentionGridFromFrames([retentionFrame(counts)]).groups[0].cohorts[0].shares).toEqual(shares)
    })

    it.each([
        { case: 'no frames', frames: [] },
        { case: 'no cohorts', frames: [{ fields: [{ name: 'cohort', type: 'time', values: [] }] }] },
        {
            case: 'a total without a time field',
            frames: [{ fields: [{ name: 'count', type: 'number', values: [3] }] }],
        },
    ] as { case: string; frames: DataFrame[] }[])('has no groups for $case', ({ frames }) => {
        expect(retentionGridFromFrames(frames).groups).toEqual([])
    })

    it.each([
        {
            case: 'everything fits',
            maxCells: 100,
            shown: [
                ['Chrome', 2],
                ['Safari', 3],
            ],
            hidden: 0,
        },
        {
            case: 'the cap ends inside the second group',
            maxCells: 9,
            shown: [
                ['Chrome', 2],
                ['Safari', 1],
            ],
            hidden: 2,
        },
        { case: 'one row is wider than the cap', maxCells: 1, shown: [['Chrome', 1]], hidden: 4 },
    ])('keeps the first cohorts until their cells reach the cap when $case', ({ maxCells, shown, hidden }) => {
        const grid = retentionGridFromFrames([
            retentionFrame(
                [
                    [4, 1, 0],
                    [3, 1, 0],
                ],
                'Chrome'
            ),
            retentionFrame(
                [
                    [10, 5, 0],
                    [8, 2, 0],
                    [6, 1, 0],
                ],
                'Safari'
            ),
        ])

        const limited = limitRetentionGrid(grid, maxCells)

        expect(limited.grid.groups.map((group) => [group.name, group.cohorts.length])).toEqual(shown)
        expect(limited.hiddenCohorts).toEqual(hidden)
    })

    it('carries the cohort period the frames name', () => {
        const frame = { ...retentionFrame([[4, 1]]), meta: { interval: 'hour' } }

        expect(retentionGridFromFrames([frame]).interval).toEqual('hour')
    })
})
