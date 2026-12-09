import api from 'lib/api'

import { deriveVerdict, loadTraceSummaries } from './traceSummaryLoader'
import { getDailyClusterSummary } from './types'

describe('loadTraceSummaries', () => {
    it.each([
        ['$ai_trace_trend_day', '2026-02-02T04:00:00Z', '2026-02-02T04:00:00Z'],
        ['$ai_generation_trend_day', undefined, '2026-02-02T06:00:00.000Z'],
        ['$ai_trace_clusters', undefined, undefined],
    ] as const)('uses the summary window for %s with cutoff %s', async (event, stored, expected) => {
        const dayEnd = '2026-02-02T00:00:00Z'
        const jobId = '00000000-0000-4000-8000-000000000099'
        const runId = `1_trace_20260201_000000_${jobId}_scope_daily`
        const daily = getDailyClusterSummary(runId, event, dayEnd, stored, stored ? '{"trace":"chosen"}' : undefined)
        expect(daily?.cutoff).toBe(expected)
        const query = jest.spyOn(api, 'queryHogQL').mockResolvedValue({ results: [] })
        try {
            await loadTraceSummaries(['trace'], {}, '2026-02-01', dayEnd, 'trace', [], daily)
            const sql = query.mock.calls[0][0]
            expect(sql).toContain(
                expected
                    ? `timestamp < parseDateTimeBestEffort('${expected}')`
                    : `timestamp <= parseDateTimeBestEffort('${dayEnd}')`
            )
            if (expected) {
                expect(sql).toContain(`properties.$ai_clustering_job_id = '${jobId}'`)
            } else {
                expect(sql).not.toContain('$ai_clustering_job_id')
            }
            if (stored) {
                expect(sql).toContain("(item_id IN ['trace'] AND properties.$ai_batch_run_id = 'chosen')")
            }
        } finally {
            query.mockRestore()
        }
    })

    it.each([
        ['not-a-uuid', undefined],
        ['', undefined],
        [null, undefined],
        ['0192F200000070008000000000000001', '0192f200-0000-7000-8000-000000000001'],
        ['{0192F200-0000-7000-8000-000000000001}', '0192f200-0000-7000-8000-000000000001'],
        ['urn:uuid:0192f200-0000-7000-8000-000000000001', '0192f200-0000-7000-8000-000000000001'],
    ])('normalizes evaluation target %s before metrics and navigation use it', async (target, expected) => {
        const query = jest.spyOn(api, 'queryHogQL').mockResolvedValue({
            results: [['evaluation', 'Helpfulness', true, true, '', '', target, 'trace', '', 'evaluator']],
        })
        try {
            const summaries = await loadTraceSummaries(['evaluation'], {}, '2026-01-01', '2026-01-07', 'evaluation', [])
            expect(summaries.evaluation.generationId).toBe(expected)
            expect(summaries.evaluation.evaluationVerdict).toBe('pass')
        } finally {
            query.mockRestore()
        }
    })

    it('loads verdicts for every evaluation beyond the default query page', async () => {
        const ids = Array.from({ length: 360 }, (_, i) => `evaluation-${i}`)
        const query = jest.spyOn(api, 'queryHogQL').mockImplementation(async (sql) => {
            const limit = Number(String(sql).match(/LIMIT\s+(\d+)\s*$/i)?.[1] ?? 100)
            return {
                results: ids
                    .slice(0, limit)
                    .map((id, i) => [id, 'Helpfulness', i < 320, true, '', '', '', '', '', 'evaluator']),
            }
        })
        try {
            const summaries = await loadTraceSummaries(ids, {}, '2026-01-01', '2026-01-07', 'evaluation', [])
            const verdicts = Object.values(summaries).map(({ evaluationVerdict }) => evaluationVerdict)
            expect(verdicts).toHaveLength(360)
            expect(verdicts.filter((verdict) => verdict === 'pass')).toHaveLength(320)
            expect(verdicts.filter((verdict) => verdict === 'fail')).toHaveLength(40)
        } finally {
            query.mockRestore()
        }
    })
})

describe('deriveVerdict', () => {
    it.each([
        ['true', 'false'],
        ['TRUE', 'FALSE'],
        [true, false],
    ])('reads %s as a pass and %s as a fail for a normal evaluation', (passing, failing) => {
        expect(deriveVerdict(passing, null, false)).toBe('pass')
        expect(deriveVerdict(failing, null, false)).toBe('fail')
    })

    it.each([
        ['true', 'false'],
        [true, false],
    ])('reads %s as a fail and %s as a pass for a detector', (failing, passing) => {
        expect(deriveVerdict(failing, null, true)).toBe('fail')
        expect(deriveVerdict(passing, null, true)).toBe('pass')
    })

    it.each([
        ['true', 'false', false],
        ['true', 'false', true],
        [true, false, false],
        [true, false, true],
    ])('reports %s as n/a when applicable is %s (detector: %s)', (result, applicable, trueIsFailure) => {
        expect(deriveVerdict(result, applicable, trueIsFailure)).toBe('n/a')
    })

    it('keeps a boolean true applicable from hiding the verdict', () => {
        expect(deriveVerdict(true, true, false)).toBe('pass')
    })

    it.each([false, true])('reports an unreadable result as unknown (detector: %s)', (trueIsFailure) => {
        expect(deriveVerdict(null, null, trueIsFailure)).toBe('unknown')
        expect(deriveVerdict('nonsense', null, trueIsFailure)).toBe('unknown')
    })
})
