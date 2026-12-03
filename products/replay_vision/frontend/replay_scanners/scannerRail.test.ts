import type { ReplayScannerApi } from '../generated/api.schemas'
import { scannerRailEntries } from './scannerRail'

function scanner(id: string, createdAt: string, overrides: Partial<ReplayScannerApi> = {}): ReplayScannerApi {
    return {
        id,
        name: id,
        created_at: createdAt,
        status: 'running',
        status_reason: null,
        sweep_interval_minutes: 5,
        last_swept_at: '2026-05-12T11:00:00Z',
        filter_error: null,
        sampling_rate: 1,
        ...overrides,
    } as ReplayScannerApi
}

describe('scannerRailEntries', () => {
    const scanners = [
        scanner('oldest', '2026-01-01T00:00:00Z'),
        scanner('newest', '2026-05-01T00:00:00Z', { status: 'off', status_reason: 'no_ai_consent' }),
        scanner('middle', '2026-03-01T00:00:00Z'),
    ]

    test.each([
        ['with counts', { oldest: 9 }, 9],
        ['before counts load', null, null],
    ])('keeps newest-first order %s', (_, counts, oldestCount) => {
        const entries = scannerRailEntries(scanners, counts)
        expect(entries.map((entry) => entry.scanner.id)).toEqual(['newest', 'middle', 'oldest'])
        expect(entries.find((entry) => entry.scanner.id === 'oldest')?.highlightCount).toBe(oldestCount)
    })
})
