import type { ReplayScannerApi } from '../generated/api.schemas'
import { feedNoteRows } from './feedNoteRows'

const scanner = (id: string, overrides: Partial<ReplayScannerApi> = {}): ReplayScannerApi =>
    ({
        id,
        name: id,
        enabled: true,
        limit_reached: false,
        status: 'running',
        status_reason: null,
        last_swept_at: '2026-05-12T11:00:00Z',
        ...overrides,
    }) as unknown as ReplayScannerApi

describe('feedNoteRows', () => {
    it('lists every scanner that cannot scan with its own fix, and leaves out the ones scanning', () => {
        const rows = feedNoteRows('stuck', [
            scanner('broken', { status: 'filter_error', filter_error: 'Cohort is gone' }),
            scanner('consent', { enabled: false, status: 'off', status_reason: 'no_ai_consent' }),
            scanner('waiting', {
                status: 'paused',
                status_reason: 'experiment_not_running',
                experiment_targeting: { experiment_id: 7 } as ReplayScannerApi['experiment_targeting'],
            }),
            scanner('fine'),
        ])

        expect(rows.map((row) => [row.scanner.id, row.meta, row.action])).toEqual([
            ['broken', 'Cohort is gone', { label: 'Edit filters', kind: 'link', to: '/replay-vision/broken/triggers' }],
            ['consent', 'Needs AI consent', { label: 'Allow AI', kind: 'turn-on' }],
            ['waiting', "Its experiment isn't running", { label: 'Open', kind: 'link', to: '/experiments/7' }],
        ])
    })

    it('offers nothing for an experiment that was deleted, since it cannot come back', () => {
        const [row] = feedNoteRows('all-disabled', [
            scanner('gone', { enabled: false, status: 'off', status_reason: 'experiment_deleted' }),
        ])
        expect(row.action).toBeNull()
    })
})
