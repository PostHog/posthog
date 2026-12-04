import type { DataFrame } from '../../query/queryTypes'
import { recordingRows } from './sessionRecordingsSpec'

function frame(columns: Record<string, unknown[]>): DataFrame[] {
    return [{ fields: Object.entries(columns).map(([name, values]) => ({ name, type: 'other', values })) }]
}

describe('recordingRows', () => {
    it('names a person by email, then distinct id, then Anonymous, and drops rows it cannot open', () => {
        const rows = recordingRows(
            frame({
                id: ['a', 'b', 'c', null],
                email: ['ada@example.com', '', null, 'x@example.com'],
                distinct_id: ['d1', 'd2', null, 'd4'],
                start_time: [
                    '2026-12-01T00:00:00Z',
                    '2026-12-01T00:00:00Z',
                    '2026-12-01T00:00:00Z',
                    '2026-12-01T00:00:00Z',
                ],
                recording_duration: [60, 30, null, 10],
                console_error_count: [2, 0, null, 0],
            })
        )
        expect(
            rows.map(({ id, person, durationSeconds, consoleErrorCount }) => [
                id,
                person,
                durationSeconds,
                consoleErrorCount,
            ])
        ).toEqual([
            ['a', 'ada@example.com', 60, 2],
            ['b', 'd2', 30, 0],
            ['c', 'Anonymous', 0, 0],
        ])
    })
})
