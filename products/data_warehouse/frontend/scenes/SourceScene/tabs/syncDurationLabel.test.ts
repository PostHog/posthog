import { dayjs } from 'lib/dayjs'

import { ExternalDataJobStatus } from '~/types'

import { ExternalDataJobSerializersApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import { syncDurationLabel } from './syncDurationLabel'

const STARTED_AT = '2026-01-10T10:00:00Z'
const NOW = dayjs('2026-01-10T10:07:30Z')

describe('syncDurationLabel', () => {
    test.each<[string, Pick<ExternalDataJobSerializersApi, 'status' | 'created_at' | 'finished_at'>, string | null]>([
        [
            'completed run',
            { status: ExternalDataJobStatus.Completed, created_at: STARTED_AT, finished_at: '2026-01-10T10:03:25Z' },
            '3m\u00a025s',
        ],
        [
            'long run keeps the two largest units',
            { status: ExternalDataJobStatus.Completed, created_at: STARTED_AT, finished_at: '2026-01-10T12:15:40Z' },
            '2h\u00a015m',
        ],
        [
            'failed run with an end time',
            { status: ExternalDataJobStatus.Failed, created_at: STARTED_AT, finished_at: '2026-01-10T10:00:42Z' },
            '42s',
        ],
        [
            'running run shows elapsed time',
            { status: ExternalDataJobStatus.Running, created_at: STARTED_AT, finished_at: null },
            '7m\u00a030s so far',
        ],
        [
            'end time before the start clamps to zero',
            { status: ExternalDataJobStatus.Completed, created_at: STARTED_AT, finished_at: '2026-01-10T09:59:59Z' },
            '0s',
        ],
        [
            'finished run without an end time',
            { status: ExternalDataJobStatus.Failed, created_at: STARTED_AT, finished_at: null },
            null,
        ],
    ])('%s', (_, job, expected) => {
        expect(syncDurationLabel(job, NOW)).toEqual(expected)
    })
})
