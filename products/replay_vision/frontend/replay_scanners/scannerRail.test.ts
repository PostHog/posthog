import type { ReplayScannerApi } from '../generated/api.schemas'
import { type ScannerRailSort, arrangeScannerRail, scannerRailEntries, scannerRailView } from './scannerRail'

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

    const me = { uuid: 'me' } as ReplayScannerApi['created_by']
    const arrangeable = scannerRailEntries(
        [
            scanner('beta', '2026-01-01T00:00:00Z', { observations_this_period: 40, created_by: me }),
            scanner('alpha', '2026-05-01T00:00:00Z', { observations_this_period: 5 }),
            scanner('gamma', '2026-03-01T00:00:00Z', { observations_this_period: 90, created_by: me }),
        ],
        null
    )

    test.each<[ScannerRailSort, string | null, string[]]>([
        ['newest', null, ['alpha', 'gamma', 'beta']],
        ['oldest', null, ['beta', 'gamma', 'alpha']],
        ['observations', null, ['gamma', 'beta', 'alpha']],
        ['name', null, ['alpha', 'beta', 'gamma']],
        ['newest', 'me', ['gamma', 'beta']],
    ])('arranges by %s for creator %s', (sort, onlyCreatedBy, expected) => {
        expect(arrangeScannerRail(arrangeable, { onlyCreatedBy, sort }).map((entry) => entry.scanner.id)).toEqual(
            expected
        )
    })

    test('sorts names with numbers in number order', () => {
        const numbered = scannerRailEntries(
            ['Scanner 10', 'Scanner 2', 'Scanner 1'].map((name) => scanner(name, '2026-01-01T00:00:00Z')),
            null
        )
        expect(arrangeScannerRail(numbered, { onlyCreatedBy: null, sort: 'name' }).map((e) => e.scanner.name)).toEqual([
            'Scanner 1',
            'Scanner 2',
            'Scanner 10',
        ])
    })

    test.each([
        ['some of them are mine', 'me', true, true],
        ['none are mine', 'someone-else', false, false],
        ['the viewer is unknown', null, false, false],
    ])('offers only mine when %s', (_, viewer, canFilterMine, showsFilter) => {
        const view = scannerRailView(arrangeable, viewer, { onlyMine: true, sort: 'newest' })
        expect([view.canFilterMine, view.onlyMine, view.showsFilter]).toEqual([
            canFilterMine,
            canFilterMine,
            showsFilter,
        ])
    })

    test('falls back to newest for a saved sort that no longer exists', () => {
        expect(scannerRailView(arrangeable, null, { onlyMine: false, sort: 'retired' }).sort).toBe('newest')
    })
})
