import type { GenerationTrendDayApi, GenerationTrendGroupApi } from '../generated/api.schemas'
import { clusterSelection, compareClusterDays } from './clusterComparison'

describe('daily cluster comparisons', () => {
    const group = (id: string, count: number, first_seen = '2026-02-01'): GenerationTrendGroupApi => ({
        id,
        title: 'Same title',
        examples: [],
        count,
        first_seen,
    })
    const day = (date: string, sampled: number, groups: GenerationTrendGroupApi[]): GenerationTrendDayApi => ({
        day: date,
        job_id: 'a',
        job_name: 'Test',
        run_id: `day-${date}`,
        analysis_level: 'generation',
        sampled,
        clustered: true,
        unassigned: sampled - groups.reduce((n, g) => n + g.count, 0),
        groups,
    })
    const earlier = day('2026-02-05', 50, [group('a', 15), group('b', 10)])
    const later = day('2026-02-06', 100, [group('a', 40), group('c', 10), group('d', 10, '2026-02-06')])

    it('opens the linked day on a cold trace page and excludes generations from its comparison', () => {
        const id = '00000000-0000-4000-8000-000000000001'
        const traceDays = [earlier, later].map((d) => ({ ...d, analysis_level: 'trace' as const, job_id: id }))
        const selection = clusterSelection(
            'trace',
            [],
            [],
            [later, ...traceDays],
            `1_trace_20260205_120000_${id}`,
            null,
            {}
        )
        expect(selection.today?.day).toBe(earlier.day)
        expect(selection.previous).toBeUndefined()
        expect(selection.days).toHaveLength(2)
    })

    it('compares to the immediately preceding clustered run even when an old link specifies another day', () => {
        const skipped = { ...day('2026-02-07', 3, []), clustered: false }
        const newest = day('2026-02-08', 60, [group('a', 30)])
        const oldLink = { clusterJob: 'a', compareDate: earlier.day }
        const selection = clusterSelection(
            'generation',
            [],
            [],
            [earlier, newest, skipped, later],
            newest.run_id,
            null,
            oldLink
        )
        expect(selection.previous).toBe(later)
    })

    it('compares stable IDs and all sampled generations, including groups missing from either day', () => {
        const changes = compareClusterDays(later, earlier).map((r) => [r.group.id, r.status, r.change])
        expect(changes).toEqual([
            ['a', 'Continuing', 10],
            ['c', 'Returning', 10],
            ['d', 'New', 10],
            ['b', 'Disappeared', -20],
        ])
    })

    it('withholds deltas for missing, ineligible, future or unrelated baselines', () => {
        for (const previous of [undefined, { ...earlier, clustered: false }, { ...earlier, job_id: 'b' }, later]) {
            expect(compareClusterDays(later, previous).map((r) => r.change)).toEqual([null, null, null])
        }
        expect(compareClusterDays({ ...later, clustered: false }, earlier)).toEqual([])
    })
})
