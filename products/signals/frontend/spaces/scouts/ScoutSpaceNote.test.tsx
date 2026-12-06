import '@testing-library/jest-dom'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import { cleanup, render, screen, waitFor } from '@testing-library/react'

import { TooltipProvider } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import {
    type SignalScoutConfigApi,
    type SpaceApi,
    SpaceSetupStatusEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { mockScoutConfigs } from '../../inbox/__mocks__/scoutConfigs'
import { QuillScoutDetailSummary } from '../../inbox/components/config/scouts/QuillScoutDetailSummary'
import { ScoutDetailView } from '../../inbox/components/config/scouts/ScoutDetailView'
import { ScoutRosterCard } from '../../inbox/components/config/scouts/ScoutRosterCard'
import { spacesListLogic } from '../spacesListLogic'
import { inboxSpaceUrl } from '../spaceUrls'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'
const DELETED_SPACE_ID = '99999999-9999-4999-8999-999999999999'

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

const MOCK_SPACE: SpaceApi = {
    id: SPACE_ID,
    name: 'Checkout',
    description: 'Cart, payment form, and receipt emails.',
    collection_id: '22222222-2222-4222-8222-222222222222',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-checkout',
    goals: [],
    counts: { open_reports: 4, scouts: 1, open_specs: 0 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

function makeScout(overrides: Partial<SignalScoutConfigApi> = {}): SignalScoutConfigApi {
    return {
        ...mockScoutConfigs[0],
        ...overrides,
    }
}

describe('ScoutSpaceNote on scout surfaces', () => {
    beforeEach(() => {
        jest.useFakeTimers()
        jest.setSystemTime(new Date('2026-12-05T12:00:00Z'))
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        cleanup()
        spacesListLogic.findMounted()?.unmount()
        jest.useRealTimers()
    })

    it.each([
        [
            'self-driving-spaces is off',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
            },
        ],
        [
            'self-driving-quill-ui is control',
            {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'control',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
            },
        ],
    ])(
        'renders no space note and sends no spaces request on the scout page or roster row when %s',
        async (_label, flags) => {
            let spacesRequests = 0
            const scout = makeScout({ space_id: SPACE_ID })

            useMocks({
                get: {
                    '/api/projects/:team_id/signals/scout/configs/': () => [200, [scout]],
                    '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                    '/api/projects/:team_id/signals/scout/runs/': () => [200, []],
                    '/api/projects/:team_id/signals/scout/runs/emissions/recent/': () => [200, []],
                    '/api/projects/:team_id/signals/scout/runs/findings/summary/': () => [200, null],
                    '/api/projects/:team_id/signals/scout/metadata/current/': () => [200, null],
                    '/api/projects/:team_id/signals/scout/scratchpad/': () => [200, []],
                    '/api/projects/:team_id/signals/scout/notes/': () => [200, []],
                    '/api/projects/:team_id/signals/spaces/': () => {
                        spacesRequests += 1
                        return [200, { count: 1, next: null, previous: null, results: [MOCK_SPACE] }]
                    },
                    '/api/projects/:team_id/signals/spaces/setup/': () => {
                        spacesRequests += 1
                        return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                    },
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], flags)

            const { container } = render(
                <TooltipProvider>
                    <ScoutDetailView skillName={scout.skill_name} />
                </TooltipProvider>
            )

            expect(await screen.findByText('Canonical')).toBeInTheDocument()
            expect(container.querySelector('[data-attr="scout-detail-space-note"]')).toBeNull()
            expect(screen.queryByText('Checkout')).not.toBeInTheDocument()
            expect(spacesRequests).toBe(0)

            cleanup()

            const roster = render(<ScoutRosterCard row={{ config: scout, group: 'watching' }} />)
            expect(screen.getByText('Error tracking')).toBeInTheDocument()
            expect(roster.container.querySelector('[data-attr="inbox-scout-card-space"]')).toBeNull()
            expect(spacesRequests).toBe(0)
        }
    )

    it('shows the space link on the scout page and space label on the roster row when enabled', async () => {
        const scout = makeScout({ space_id: SPACE_ID })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/scout/configs/': () => [200, [scout]],
                '/api/projects/:team_id/signals/scout/runs/recent-per-scout/': () => [200, []],
                '/api/projects/:team_id/signals/scout/runs/': () => [200, []],
                '/api/projects/:team_id/signals/scout/runs/emissions/recent/': () => [200, []],
                '/api/projects/:team_id/signals/scout/runs/findings/summary/': () => [200, null],
                '/api/projects/:team_id/signals/scout/metadata/current/': () => [200, null],
                '/api/projects/:team_id/signals/scout/scratchpad/': () => [200, []],
                '/api/projects/:team_id/signals/scout/notes/': () => [200, []],
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_SPACE] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        render(
            <TooltipProvider>
                <ScoutDetailView skillName={scout.skill_name} />
            </TooltipProvider>
        )

        const spaceLink = await screen.findByText('Checkout')
        const href = spaceLink.closest('a')?.getAttribute('href') ?? ''
        expect(href.endsWith(inboxSpaceUrl(SPACE_ID))).toBe(true)

        cleanup()

        render(<ScoutRosterCard row={{ config: scout, group: 'watching' }} />)
        expect(await screen.findByText('In Checkout')).toBeInTheDocument()
    })

    it('renders nothing and sends no spaces request when the scout runs project-wide', () => {
        let spacesRequests = 0
        const scout = makeScout({ space_id: null })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    spacesRequests += 1
                    return [200, { count: 1, next: null, previous: null, results: [MOCK_SPACE] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    spacesRequests += 1
                    return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <QuillScoutDetailSummary config={scout} rollup={undefined} noteCount={0} learnedCount={0} />
            </TooltipProvider>
        )

        expect(container.querySelector('[data-attr="scout-detail-space-note"]')).toBeNull()
        expect(spacesRequests).toBe(0)
    })

    it('renders no space note when the scout space_id names a deleted space', async () => {
        const scout = makeScout({ space_id: DELETED_SPACE_ID })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_SPACE] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <QuillScoutDetailSummary config={scout} rollup={undefined} noteCount={0} learnedCount={0} />
            </TooltipProvider>
        )

        const listLogic = spacesListLogic.findMounted()
        expect(listLogic).not.toBeNull()
        await waitFor(() => {
            expect(listLogic!.values.spacesLoaded).toBe(true)
            expect(listLogic!.values.spaces).toEqual([MOCK_SPACE])
        })
        expect(container.querySelector('[data-attr="scout-detail-space-note"]')).toBeNull()
    })

    it('shrinks and truncates a 100-character unbroken space name in the scout page note and roster row', async () => {
        const longSpaceName =
            'CheckoutPaymentsSubscriptionsTaxCalculationInvoicingReceiptDeliveryReliabilityTeamPlatformEngineering'.slice(
                0,
                100
            )
        expect(longSpaceName).toHaveLength(100)
        expect(longSpaceName).not.toContain(' ')
        const scout = makeScout({ space_id: SPACE_ID })

        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [{ ...MOCK_SPACE, name: longSpaceName }] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const { container } = render(
            <TooltipProvider>
                <div className="w-[360px]">
                    <QuillScoutDetailSummary config={scout} rollup={undefined} noteCount={0} learnedCount={0} />
                </div>
            </TooltipProvider>
        )

        const link = await screen.findByTitle(longSpaceName)
        const note = container.querySelector('[data-attr="scout-detail-space-note"]')
        const label = link.querySelector('span')

        expect(note).toHaveClass('min-w-0', 'max-w-full')
        expect(link).toHaveClass('min-w-0', 'max-w-full', 'shrink')
        expect(link).not.toHaveClass('shrink-0')
        expect(label).toHaveClass('min-w-0', 'truncate')

        cleanup()

        const roster = render(
            <div className="w-[360px]">
                <ScoutRosterCard row={{ config: scout, group: 'watching' }} />
            </div>
        )
        const rosterLabel = await screen.findByText(`In ${longSpaceName}`)
        expect(rosterLabel).toHaveAttribute('data-attr', 'inbox-scout-card-space')
        expect(rosterLabel).toHaveAttribute('title', longSpaceName)
        expect(rosterLabel).toHaveClass('min-w-0', 'truncate')
        expect(rosterLabel.parentElement).toHaveClass('inline-flex', 'min-w-0', 'max-w-full')
        expect(roster.container.querySelector('[data-attr="inbox-scout-card-space"]')).toBe(rosterLabel)
    })
})
