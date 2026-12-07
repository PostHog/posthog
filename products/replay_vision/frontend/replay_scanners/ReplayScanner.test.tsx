import '@testing-library/jest-dom'

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { router } from 'kea-router'

import { FEATURE_FLAGS } from 'lib/constants'

import { featureFlagLogic } from '~/lib/logic/featureFlagLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ReplayScannerSceneComponent } from './ReplayScanner'
import { replayScannerSceneLogic } from './replayScannerSceneLogic'
import { scannerObservationsLogic } from './scannerObservationsLogic'
import { scannerObservationStatsLogic } from './scannerObservationStatsLogic'

const mockImportedTabs: string[] = []

jest.mock('./components/ScannerOverview', () => ({ ScannerOverview: () => <div>Overview content</div> }))
jest.mock('./components/ScannerScoutCard', () => ({ ScannerScoutCard: () => null }))

jest.mock('./components/ScannerScanTab', () => {
    mockImportedTabs.push('Run')
    return { ScannerScanTab: ({ scannerId }: { scannerId: string }) => <div>Run content {scannerId}</div> }
})
jest.mock('./components/ScannerScoutsTab', () => {
    mockImportedTabs.push('Scouts')
    return { ScannerScoutsTab: ({ scannerId }: { scannerId: string }) => <div>Scouts content {scannerId}</div> }
})
jest.mock('./components/ScannerAlertsTab', () => {
    mockImportedTabs.push('Alerts')
    return { ScannerAlertsTab: ({ scannerId }: { scannerId: string }) => <div>Alerts content {scannerId}</div> }
})
jest.mock('./components/variants/VariantsTab', () => ({
    VariantsTab: ({ scannerId }: { scannerId: string }) => <div>Variants content {scannerId}</div>,
}))

describe('ReplayScanner', () => {
    let observationRequests: URLSearchParams[]

    beforeEach(() => {
        observationRequests = []
        useMocks({
            get: {
                '/api/projects/:team/vision/scanners/:id/': {
                    id: 'scanner-example',
                    name: 'Example scanner',
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Find navigation failures.' },
                    sampling_rate: 1,
                    enabled: true,
                },
                '/api/projects/:team/vision/scanners/:id/observations/': ({ request }) => {
                    observationRequests.push(new URL(request.url).searchParams)
                    return [200, { results: [], count: 0 }]
                },
                '/api/projects/:team/vision/scanners/:id/observations/stats/': {
                    status_counts: { total: 0, succeeded: 0, failed: 0, ineligible: 0, in_flight: 0 },
                    coverage: { recent_sessions: 0, total_sessions: 0, recent_days: 14 },
                    available_tags: [],
                    labels: { version_markers: [] },
                },
            },
        })
        initKeaTests()
        replayScannerSceneLogic.mount()
        router.actions.push('/replay-vision/scanner-example')
    })

    afterEach(() => replayScannerSceneLogic.unmount())

    it('imports secondary tabs on selection and loads rows only while the observations table is mounted', async () => {
        const { unmount } = render(<ReplayScannerSceneComponent />)
        await screen.findByText('Overview content')
        expect(mockImportedTabs).toEqual([])
        const tableLogicMounted = (): boolean => !!scannerObservationsLogic.findMounted({ id: 'scanner-example' })
        expect(tableLogicMounted()).toBe(false)

        const backfillId = '12345678-1234-4000-8000-123456789abc'
        act(() => {
            router.actions.push('/replay-vision/scanner-example', { tab: 'observations', backfill_id: backfillId })
        })
        await screen.findByText('Backfill 12345678')
        await waitFor(() => expect(observationRequests).toHaveLength(1))
        expect(observationRequests[0].get('backfill_id')).toBe(backfillId)
        expect(mockImportedTabs).toEqual([])

        const tabKeys: [string, string][] = [
            ['Run', 'run'],
            ['Scouts', 'scouts'],
            ['Alerts', 'alerts'],
        ]
        const tabs = tabKeys.map(([label]) => label)
        for (const [index, [tab, key]] of tabKeys.entries()) {
            fireEvent.click(screen.getByText(tab, { exact: true }))
            expect(screen.getByText('Observations', { exact: true })).toBeInTheDocument()
            await screen.findByText(`${tab} content scanner-example`)
            expect(mockImportedTabs).toEqual(tabs.slice(0, index + 1))
            expect(router.values.searchParams.tab).toBe(key)
            expect(tableLogicMounted()).toBe(false)
        }

        fireEvent.click(screen.getByText('Observations', { exact: true }))
        await waitFor(() => expect(observationRequests).toHaveLength(2))
        expect(tableLogicMounted()).toBe(true)
        expect(observationRequests[1].get('backfill_id')).toBe(backfillId)
        fireEvent.click(screen.getByText('Scouts', { exact: true }))
        await screen.findByText('Scouts content scanner-example')
        expect(tableLogicMounted()).toBe(false)
        expect(scannerObservationStatsLogic.findMounted({ id: 'scanner-example' })).toBeTruthy()
        expect(mockImportedTabs).toEqual(tabs)

        fireEvent.click(screen.getByText('Observations', { exact: true }))
        await waitFor(() => expect(tableLogicMounted()).toBe(true))
        unmount()
        expect(tableLogicMounted()).toBe(false)
    })

    it('offers the variants tab to a scoped scanner, whatever answer format it is', async () => {
        useMocks({
            get: {
                '/api/projects/:team/vision/scanners/:id/': {
                    id: 'scanner-example',
                    name: 'Example scanner',
                    scanner_type: 'monitor',
                    scanner_config: { prompt: 'Find navigation failures.' },
                    scope: { kind: 'experiment', experiment_id: 7, variants: ['control', 'test'] },
                    sampling_rate: 1,
                    enabled: true,
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.VISION_EXPERIMENT_SCANNER]: true,
            [FEATURE_FLAGS.VISION_SCANNER_SCOPE]: true,
        })

        render(<ReplayScannerSceneComponent />)

        await screen.findByText('Variants', { exact: true })
    })
})
