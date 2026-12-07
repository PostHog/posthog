import type { SignalReportCheckApi } from 'products/signals/frontend/generated/api.schemas'

import { reportChecksLine, reportRunsLine } from './reportDetailLines'

describe('reportDetailLines', () => {
    const check = (status: string): SignalReportCheckApi => ({ status }) as SignalReportCheckApi

    it('puts a failed check in the closed line, so nobody has to open it', () => {
        expect(reportChecksLine([check('passed'), check('failed'), check('active')], '3 · next Aug 30')).toEqual({
            name: 'Check details',
            text: '1 of 3 failed',
            tone: 'risk',
        })
    })

    it('says what the checks wait for when none failed', () => {
        expect(reportChecksLine([check('pending')], '1 · waiting for resolve')).toEqual({
            name: 'Check details',
            text: '1 check · Waiting for resolve',
        })
    })

    test.each([
        [[['completed', '2026-01-01T00:00:00Z']], '1 run · Finished'],
        [
            [
                ['completed', '2026-01-02T00:00:00Z'],
                ['live', '2026-01-03T00:00:00Z'],
            ],
            '2 runs · The last one: in progress',
        ],
        [
            [
                ['live', null],
                ['failed', '2026-01-01T00:00:00Z'],
            ],
            '2 runs · The last one: failed',
        ],
        [[], '0 runs'],
    ] as const)('summarizes runs %j', (runs, expected) => {
        expect(reportRunsLine(runs.map(([variant, latestRunAt]) => ({ variant, latestRunAt })))).toBe(expected)
    })
})
