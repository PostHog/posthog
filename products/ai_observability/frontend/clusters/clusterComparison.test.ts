import type { ClusteringJobApi, ClusterTrendDayApi } from '../generated/api.schemas'
import { clusterSelection } from './clusterComparison'

describe('daily cluster comparisons', () => {
    const day = (date: string): ClusterTrendDayApi => ({
        day: date,
        jobId: 'a',
        jobName: 'Test',
        runId: `day-${date}`,
        analysisLevel: 'generation',
        sampled: 50,
        unassigned: 50,
        clustered: true,
        previousDay: null,
        groups: [],
    })
    const earlier = day('2026-02-05')
    const later = day('2026-02-06')

    it('opens the first available daily result when another configured job has no runs', () => {
        const jobs: ClusteringJobApi[] = [
            { id: 'empty', name: 'Other job', analysis_level: 'generation', created_at: '', updated_at: '' },
        ]
        expect(clusterSelection('generation', jobs, [], [earlier, later], null, null, {}).today).toBe(later)
    })

    it('preserves an explicit rolling run and offers both snapshots from the same day', () => {
        const id = '00000000-0000-4000-8000-000000000001'
        const traceDays = [earlier, later].map((d) => ({ ...d, analysisLevel: 'trace' as const, jobId: id }))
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
        expect(selection.options.map((o) => o.value)).toEqual([later.runId, rolling.runId, earlier.runId])
        expect(clusterSelection('trace', [], [rolling], history, null, null, {}).today).toEqual(traceDays[1])
        expect(clusterSelection('trace', [], [rolling], history, earlier.runId, null, {}).today).toEqual(traceDays[0])
    })
})
