import type { ExternalDataJobSerializersApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import { syncDurationLabel } from './syncDurationLabel'

const STARTED_AT = '2026-01-10T10:00:00Z'

describe('syncDurationLabel', () => {
    test.each<[string, Pick<ExternalDataJobSerializersApi, 'created_at' | 'finished_at'>, string | null]>([
        ['finished run', { created_at: STARTED_AT, finished_at: '2026-01-10T10:03:25Z' }, '3m\u00a025s'],
        [
            'long run keeps the two largest units',
            { created_at: STARTED_AT, finished_at: '2026-01-10T12:15:40Z' },
            '2h\u00a015m',
        ],
        ['short run', { created_at: STARTED_AT, finished_at: '2026-01-10T10:00:42Z' }, '42s'],
        [
            'end time before the start clamps to zero',
            { created_at: STARTED_AT, finished_at: '2026-01-10T09:59:59Z' },
            '0s',
        ],
        ['run without an end time', { created_at: STARTED_AT, finished_at: null }, null],
    ])('%s', (_, job, expected) => {
        expect(syncDurationLabel(job)).toEqual(expected)
    })
})
