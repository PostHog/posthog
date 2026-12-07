import { render, screen, waitFor } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, type AppContext } from '~/types'

import { replayScannerLogic } from '../replayScannerLogic'
import { ExperimentScopeFilter } from './ExperimentScopeFilter'

const SCANNER_ID = '01a014ea-854f-72b5-8192-bb6ac9f212a5'

function useScannerMocks(overrides: Record<string, unknown>): void {
    useMocks({
        get: {
            '/api/projects/:team/vision/scanners/:id/': [
                200,
                {
                    id: SCANNER_ID,
                    name: 'Checkout friction',
                    scanner_type: 'summarizer',
                    scanner_config: { prompt: 'Summarize the session.' },
                    sampling_rate: 1,
                    enabled: true,
                    user_access_level: AccessControlLevel.Editor,
                    ...overrides,
                },
            ],
            '/api/projects/:team/vision/scanners/:id/observations/': [200, { results: [], count: 0 }],
            '/api/projects/:team/experiments/': [200, { results: [], count: 0 }],
        },
    })
}

// The API redacts `scope` to null for a caller who cannot open the targeted experiment and sends
// `scope_summary` instead. Without the summary branch the banner disappears for that caller, so the
// scanner's narrowed session counts get no explanation anywhere on the page.
describe('ExperimentScopeFilter', () => {
    beforeEach(() => {
        initKeaTests()
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            resource_access_control: {
                ...window.POSTHOG_APP_CONTEXT?.resource_access_control,
                [AccessControlResourceType.ReplayScanner]: AccessControlLevel.Editor,
            },
        } as AppContext
    })

    afterEach(() => {
        delete (window as { POSTHOG_APP_CONTEXT?: AppContext }).POSTHOG_APP_CONTEXT
    })

    it('tells a caller denied the experiment that one narrows the scanner', async () => {
        useScannerMocks({ scope: null, scope_summary: 'An experiment' })

        const { container } = render(<ExperimentScopeFilter scannerId={SCANNER_ID} />)

        await waitFor(() => {
            expect(container.querySelector('[data-attr="vision-experiment-scope-filter-redacted"]')).not.toBeNull()
        })
        expect(screen.getByText('People exposed to an experiment')).not.toBeNull()
    })

    it('names the experiment for a caller who can open it', async () => {
        useScannerMocks({
            scope: { kind: 'experiment', experiment_id: 7, variants: ['control', 'test'] },
            scope_summary: 'An experiment, 2 variants',
        })

        const { container } = render(<ExperimentScopeFilter scannerId={SCANNER_ID} />)

        await waitFor(() => {
            expect(container.querySelector('[data-attr="vision-experiment-scope-filter"]')).not.toBeNull()
        })
        expect(container.querySelector('[data-attr="vision-experiment-scope-filter-redacted"]')).toBeNull()
    })

    it('renders nothing for a scanner that watches no experiment', async () => {
        useScannerMocks({ scope: null, scope_summary: null, name: 'No experiment here' })

        const { container } = render(<ExperimentScopeFilter scannerId={SCANNER_ID} />)

        // Both banners are absent while the fetch is in flight, so an absence alone would pass on
        // the first tick and keep passing if every loaded scanner rendered the redacted banner.
        // Wait for the logic to hold the loaded scanner, then assert neither banner is there.
        await waitFor(() => {
            expect(replayScannerLogic({ id: SCANNER_ID }).values.scanner?.name).toEqual('No experiment here')
        })
        expect(container.querySelector('[data-attr="vision-experiment-scope-filter"]')).toBeNull()
        expect(container.querySelector('[data-attr="vision-experiment-scope-filter-redacted"]')).toBeNull()
    })
})
