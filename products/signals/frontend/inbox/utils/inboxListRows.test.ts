import { SignalReport, SignalReportStatus } from '../types'
import type { MergedReportRow } from './flatReportList'
import { firstUnscoredRowId } from './inboxListRows'

function row(id: string, probability: number | null, slotProbability?: number | null): MergedReportRow {
    const report = (reportId: string, score: number | null): SignalReport => ({
        id: reportId,
        title: reportId,
        summary: null,
        status: SignalReportStatus.READY,
        total_weight: 0,
        signal_count: 1,
        artefact_count: 0,
        is_suggested_reviewer: false,
        priority: 'P2',
        created_at: '2026-06-01T10:00:00Z',
        updated_at: '2026-06-01T10:00:00Z',
        ranking:
            score === null
                ? null
                : {
                      status: 'scored',
                      model: 'report_embeddings@2026-06-01',
                      scored_at: '2026-06-01T00:00:00Z',
                      predictions: [{ outcome: 'fix', probability: score, lift: null, readable: true }],
                  },
    })
    return {
        sectionKey: 'needs-decision',
        report: report(id, probability),
        ...(slotProbability !== undefined ? { slotReport: report(`${id}-slot`, slotProbability) } : {}),
    }
}

describe('firstUnscoredRowId', () => {
    test.each([
        ['marks the first unscored row after a scored one', [row('a', 0.5), row('b', null), row('c', null)], 'b'],
        ['marks nothing when the rows start unscored', [row('a', null), row('b', 0.5)], null],
        ['marks nothing when every row is scored', [row('a', 0.5), row('b', 0.2)], null],
        ['reads the place a collapsed card took', [row('a', 0.5), row('b', 0.4, null)], 'b'],
    ])('%s', (_name, rows, expected) => {
        expect(firstUnscoredRowId(rows, 'ranking_fix')).toBe(expected)
    })

    it('marks nothing without a model sort', () => {
        expect(firstUnscoredRowId([row('a', 0.5), row('b', null)], null)).toBeNull()
    })
})
