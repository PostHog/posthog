import type { ClusteringJobApi, GenerationTrendDayApi, GenerationTrendGroupApi } from '../generated/api.schemas'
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
        baseline_only: false,
        unassigned: sampled - groups.reduce((n, g) => n + g.count, 0),
        groups,
    })
    const earlier = day('2026-02-05', 50, [group('a', 15), group('b', 10)])
    const later = day('2026-02-06', 100, [group('a', 40), group('c', 10), group('d', 10, '2026-02-06')])

    it('opens the first available daily result when another configured job has no runs', () => {
        const jobs: ClusteringJobApi[] = [
            { id: 'empty', name: 'Other job', analysis_level: 'generation', created_at: '', updated_at: '' },
        ]
        expect(clusterSelection('generation', jobs, [], [earlier, later], null, null, {}).today).toBe(later)
    })

    it('preserves an explicit rolling run and offers both snapshots from the same day', () => {
        const id = '00000000-0000-4000-8000-000000000001'
        const traceDays = [earlier, later].map((d) => ({ ...d, analysis_level: 'trace' as const, job_id: id }))
        const rolling = {
            runId: `1_trace_20260205_120000_${id}`,
            timestamp: '2026-02-05T12:00:00Z',
            windowEnd: '2026-02-05T12:00:00Z',
            label: 'Feb 5',
        }
        const history = [later, ...traceDays]
        expect(clusterSelection('trace', [], [], history, rolling.runId, null, {}).today).toBeUndefined()
        const selection = clusterSelection('trace', [], [rolling], history, rolling.runId, null, {
            clusterDate: earlier.day,
        })
        expect(selection.today).toBeUndefined()
        expect(selection.options.map((o) => o.value)).toEqual([later.run_id, rolling.runId, earlier.run_id])
        expect(clusterSelection('trace', [], [rolling], history, null, null, {}).today).toEqual(traceDays[1])
        expect(clusterSelection('trace', [], [rolling], history, earlier.run_id, null, {}).today).toEqual(traceDays[0])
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

    it('compares the oldest selectable date without offering its baseline as another run', () => {
        const baseline = { ...earlier, baseline_only: true }
        const selected = clusterSelection('generation', [], [], [later, baseline], later.run_id, null, {})
        expect(selected.options.map((option) => option.value)).toEqual([later.run_id])
        expect(selected.days).toEqual([later])
        expect(compareClusterDays(later, selected.previous)[0].change).toBe(10)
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
