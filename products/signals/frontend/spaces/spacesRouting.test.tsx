/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

jest.mock('@pierre/diffs', () => ({ parsePatchFiles: jest.fn() }), { virtual: true })
jest.mock('@pierre/diffs/react', () => ({ FileDiff: () => null }), { virtual: true })

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { getPluginContext } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { appLogic } from 'scenes/appLogic'
import { urls } from 'scenes/urls'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { type SpaceApi, SpaceSetupStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { makeReport } from '../inbox/__mocks__/inboxMocks'
import { QuillInboxHeader } from '../inbox/components/shell/QuillInboxHeader'
import { InboxScene } from '../inbox/InboxScene'
import { inboxSceneLogic } from '../inbox/inboxSceneLogic'
import { SPACES_LABEL } from '../inbox/types'
import { inboxReportBackLabel } from '../inbox/utils/inboxReportUrls'
import { isSelfDrivingSpacesEnabled } from './selfDrivingSpaces'
import { spaceLogic } from './spaceLogic'
import { SpacePage } from './SpacePage'
import { SpacesList } from './SpacesList'
import { spacesListLogic } from './spacesListLogic'
import { inboxSpacesUrl, inboxSpaceSpecUrl, inboxSpaceUrl } from './spaceUrls'

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'
const SPEC_UUID = '22222222-2222-4222-8222-222222222222'
const COLLECTION_UUID = '33333333-3333-4333-8333-333333333333'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_UUID,
    name: 'Checkout',
    description: 'Cart and payment flow.',
    collection_id: COLLECTION_UUID,
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-1',
    goals: [],
    counts: { open_reports: 2, scouts: 1, open_specs: 1 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

const DISABLED_FLAG_COMBINATIONS: Array<[string, Record<string, boolean | string>]> = [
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
    [
        'today-rail-nav is off',
        {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: false,
            [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
            [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
        },
    ],
]

describe('Self-driving spaces gating and routing', () => {
    let logic: ReturnType<typeof inboxSceneLogic.build> | null = null
    let spaceListRequests = 0
    let spaceRetrieveIds: string[] = []
    let spaceSetupRequests = 0

    beforeEach(() => {
        spaceListRequests = 0
        spaceRetrieveIds = []
        spaceSetupRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/reports/available_reviewers': {},
                '/api/projects/:team_id/signals/reports/': { results: [], count: 0, next: null, previous: null },
                '/api/projects/:team_id/signals/source_configs/': { results: [] },
                '/api/projects/:team_id/signals/scout/configs/': [],
                '/api/projects/:team_id/signals/onboarding/': {
                    completed: true,
                    draft: null,
                    first_report: null,
                },
                '/api/projects/:team_id/signals/spaces/': () => {
                    spaceListRequests += 1
                    return [200, { count: 1, next: null, previous: null, results: [MOCK_SPACE] }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => {
                    spaceSetupRequests += 1
                    return [200, { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null }]
                },
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    spaceRetrieveIds.push(String(params.id))
                    return [200, MOCK_SPACE]
                },
            },
        })
        window.sessionStorage.clear()
        initKeaTests()
        featureFlagLogic.mount()
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        logic = null
    })

    it.each(DISABLED_FLAG_COMBINATIONS)('gating helper returns false when %s', (_label, flags) => {
        expect(isSelfDrivingSpacesEnabled(flags)).toBe(false)
    })

    it('gating helper returns true only when Quill UI and self-driving-spaces are both on', () => {
        expect(isSelfDrivingSpacesEnabled(BOTH_FLAGS_ON)).toBe(true)
    })

    it.each(DISABLED_FLAG_COMBINATIONS)('hides the Spaces tab in QuillInboxHeader when %s', (_label, flags) => {
        featureFlagLogic.actions.setFeatureFlags([], flags)
        logic = inboxSceneLogic()
        logic.mount()
        render(<QuillInboxHeader />)
        expect(screen.queryByText(SPACES_LABEL)).not.toBeInTheDocument()
        expect(spaceListRequests + spaceRetrieveIds.length + spaceSetupRequests).toBe(0)
    })

    it('shows the Spaces tab in QuillInboxHeader when both flags are on', () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        logic = inboxSceneLogic()
        logic.mount()
        render(<QuillInboxHeader />)
        expect(screen.getByText(SPACES_LABEL)).toBeInTheDocument()
    })

    it.each<{
        surface: string
        flags: Record<string, boolean | string>
        pane: 'home' | 'automate'
        route: string
    }>([
        {
            surface: 'Home pane hides tabs',
            flags: {
                ...BOTH_FLAGS_ON,
                [FEATURE_FLAGS.TODAY_HOME_PANE]: true,
                [FEATURE_FLAGS.TODAY_HOME_INBOX_TABS]: false,
            },
            pane: 'home',
            route: urls.inbox('reports'),
        },
        {
            surface: 'Scouts opened from Automate pane',
            flags: {
                ...BOTH_FLAGS_ON,
                [FEATURE_FLAGS.DATA_AREA]: true,
            },
            pane: 'automate',
            route: urls.inbox('scouts'),
        },
    ])('shows a Spaces link in QuillInboxHeader when $surface and the feature is on', ({ flags, pane, route }) => {
        featureFlagLogic.actions.setFeatureFlags([], flags)
        todayShellLogic.mount()
        todayShellLogic.actions.pickPane(pane)
        logic = inboxSceneLogic()
        logic.mount()
        router.actions.push(route)

        render(<QuillInboxHeader />)

        expect(document.querySelector('[data-attr="inbox-tabs"]')).not.toBeInTheDocument()
        const link = document.querySelector<HTMLAnchorElement>('[data-attr="inbox-header-spaces-link"]')
        expect(link).toBeInTheDocument()
        expect(link).toHaveTextContent(SPACES_LABEL)
        expect(removeProjectIdIfPresent(link?.getAttribute('href') ?? '')).toBe(inboxSpacesUrl())
    })

    it.each<{
        surface: string
        flags: Record<string, boolean | string>
        pane: 'home' | 'automate'
        route: string
    }>([
        {
            surface: 'Home pane hides tabs',
            flags: {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                [FEATURE_FLAGS.TODAY_HOME_PANE]: true,
                [FEATURE_FLAGS.TODAY_HOME_INBOX_TABS]: false,
            },
            pane: 'home',
            route: urls.inbox('reports'),
        },
        {
            surface: 'Scouts opened from Automate pane',
            flags: {
                [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
                [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
                [FEATURE_FLAGS.SELF_DRIVING_SPACES]: false,
                [FEATURE_FLAGS.DATA_AREA]: true,
            },
            pane: 'automate',
            route: urls.inbox('scouts'),
        },
    ])('omits the Spaces header link when $surface and the feature is off', ({ flags, pane, route }) => {
        featureFlagLogic.actions.setFeatureFlags([], flags)
        todayShellLogic.mount()
        todayShellLogic.actions.pickPane(pane)
        logic = inboxSceneLogic()
        logic.mount()
        router.actions.push(route)

        render(<QuillInboxHeader />)

        expect(document.querySelector('[data-attr="inbox-header-spaces-link"]')).not.toBeInTheDocument()
        expect(screen.queryByText(SPACES_LABEL)).not.toBeInTheDocument()
    })

    it.each([
        ['/inbox/spaces', DISABLED_FLAG_COMBINATIONS[0][1]],
        ['/inbox/spaces', DISABLED_FLAG_COMBINATIONS[1][1]],
        ['/inbox/spaces', DISABLED_FLAG_COMBINATIONS[2][1]],
        [`/inbox/spaces/${SPACE_UUID}`, DISABLED_FLAG_COMBINATIONS[0][1]],
        [`/inbox/spaces/${SPACE_UUID}`, DISABLED_FLAG_COMBINATIONS[1][1]],
        [`/inbox/spaces/${SPACE_UUID}/specs?spec=${SPEC_UUID}`, DISABLED_FLAG_COMBINATIONS[0][1]],
        [`/inbox/spaces/${SPACE_UUID}/reports`, DISABLED_FLAG_COMBINATIONS[2][1]],
    ])(
        'redirects %s to Inbox and sends no spaces request through the mounted InboxScene when a gating flag is off',
        async (path, flags) => {
            featureFlagLogic.actions.setFeatureFlags([], flags)
            router.actions.push(path)
            logic = inboxSceneLogic()
            logic.mount()

            render(<InboxScene />)

            await waitFor(() => {
                expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
            })
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.activeTab).toBe('reports')
            expect(logic.values.selectedSpaceId).toBeNull()
            expect(spaceListRequests).toBe(0)
            expect(spaceRetrieveIds).toEqual([])
            expect(spaceSetupRequests).toBe(0)
        }
    )

    it('holds a spaces deep link until feature flags arrive, then loads it with ?spec= intact', async () => {
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        // Before flags arrive: URL stays put, nothing of Spaces renders, and no spaces request goes out.
        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
        expect(router.values.searchParams.spec).toBe(SPEC_UUID)
        expect(logic.values.pendingSpacesRoute).toBe(true)
        expect(logic.values.selectedSpaceId).toBeNull()
        expect(document.querySelector('[data-attr="inbox-space-page"]')).not.toBeInTheDocument()
        expect(spaceListRequests).toBe(0)
        expect(spaceRetrieveIds).toEqual([])

        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        await waitFor(() => {
            expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
        })
        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
        expect(router.values.searchParams.spec).toBe(SPEC_UUID)
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
        expect(logic.values.selectedSpaceSection).toBe('specs')
        expect(spaceRetrieveIds).toEqual([SPACE_UUID])
    })

    it('holds a spaces deep link until flags arrive off, then redirects to Inbox without spaces requests', async () => {
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
        expect(spaceListRequests).toBe(0)
        expect(spaceRetrieveIds).toEqual([])

        featureFlagLogic.actions.setFeatureFlags([], DISABLED_FLAG_COMBINATIONS[0][1])

        await waitFor(() => {
            expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
        })
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.activeTab).toBe('reports')
        expect(logic.values.selectedSpaceId).toBeNull()
        expect(spaceListRequests).toBe(0)
        expect(spaceRetrieveIds).toEqual([])
        expect(spaceSetupRequests).toBe(0)
    })

    it('redirects away and clears selection when flags turn off while a space is open', async () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        await waitFor(() => {
            expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
        })
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)

        featureFlagLogic.actions.setFeatureFlags([], DISABLED_FLAG_COMBINATIONS[0][1])

        await waitFor(() => {
            expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
        })
        expect(logic.values.activeTab).toBe('reports')
        expect(logic.values.selectedSpaceId).toBeNull()
        expect(document.querySelector('[data-attr="inbox-space-page"]')).not.toBeInTheDocument()
    })

    it('keeps /inbox/spaces on the spaces tab when both flags are on', () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        logic = inboxSceneLogic()
        logic.mount()

        router.actions.push(inboxSpacesUrl())

        expect(router.values.location.pathname.endsWith('/inbox/spaces')).toBe(true)
        expect(logic.values.activeTab).toBe('spaces')
        expect(logic.values.selectedSpaceId).toBeNull()
    })

    it('opens a space on overview for /inbox/spaces/:spaceId without rewriting to a report URL', () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        logic = inboxSceneLogic()
        logic.mount()

        router.actions.push(inboxSpaceUrl(SPACE_UUID))

        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}`)).toBe(true)
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
        expect(logic.values.selectedSpaceSection).toBe('overview')
        expect(logic.values.selectedReportId).toBeNull()
    })

    it.each(['/inbox/spaces/setup', '/inbox/spaces/not-a-uuid', '/inbox/spaces/not-a-uuid/reports'])(
        'redirects non-UUID space path %s to the Spaces list and never calls the API with it',
        async (invalidPath) => {
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            router.actions.push(invalidPath)
            logic = inboxSceneLogic()
            logic.mount()
            render(<InboxScene />)

            await waitFor(() => {
                expect(router.values.location.pathname.endsWith('/inbox/spaces')).toBe(true)
            })
            expect(logic.values.activeTab).toBe('spaces')
            expect(logic.values.selectedSpaceId).toBeNull()
            expect(spaceRetrieveIds).toEqual([])
        }
    )

    it('falls back to overview when a space URL has an unknown section', () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        logic = inboxSceneLogic()
        logic.mount()

        router.actions.push(`/inbox/spaces/${SPACE_UUID}/unknown-section`)

        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}`)).toBe(true)
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
        expect(logic.values.selectedSpaceSection).toBe('overview')
    })

    it.each(['reports', 'scouts', 'specs', 'context'] as const)(
        'preserves /inbox/spaces/:spaceId/%s when both flags are on',
        (section) => {
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
            logic = inboxSceneLogic()
            logic.mount()

            router.actions.push(inboxSpaceUrl(SPACE_UUID, section))

            expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/${section}`)).toBe(true)
            expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
            expect(logic.values.selectedSpaceSection).toBe(section)
        }
    )

    it('preserves browser history on Reports -> space -> Back -> Forward without pushing /inbox/spaces', async () => {
        window.history.replaceState({}, '', '/')
        Object.assign(getPluginContext('router'), { history: window.history, location: window.location })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        logic = inboxSceneLogic()
        logic.mount()

        router.actions.push(urls.inbox('reports'))
        expect(logic.values.activeTab).toBe('reports')
        const historyLength = window.history.length

        router.actions.push(inboxSpaceUrl(SPACE_UUID))
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
        expect(window.history.length).toBe(historyLength + 1)

        window.history.back()
        await waitFor(() => {
            expect(logic?.values.selectedSpaceId).toBeNull()
            expect(logic?.values.activeTab).toBe('reports')
            expect(window.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
        })
        expect(window.history.length).toBe(historyLength + 1)

        window.history.forward()
        await waitFor(() => {
            expect(logic?.values.selectedSpaceId).toBe(SPACE_UUID)
            expect(window.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}`)).toBe(true)
        })
        expect(window.history.length).toBe(historyLength + 1)
    })

    it('keeps ?spec=<id> intact when switching tabs in SpacePage', async () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()

        render(<SpacePage spaceId={SPACE_UUID} />)

        const reportsTab = await waitFor(() => {
            const tab = document.querySelector<HTMLElement>('[data-attr="inbox-space-tab-reports"]')
            if (!tab) {
                throw new Error('Reports tab not rendered yet')
            }
            return tab
        })

        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
        expect(router.values.searchParams.spec).toBe(SPEC_UUID)

        fireEvent.click(reportsTab)

        await waitFor(() => {
            expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/reports`)).toBe(true)
        })
        expect(router.values.searchParams.spec).toBe(SPEC_UUID)
    })

    it('labels report back links returning to Spaces or a Space only when spaces is enabled', () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        expect(inboxReportBackLabel('/inbox/spaces')).toBe(SPACES_LABEL)
        expect(inboxReportBackLabel(`/inbox/spaces/${SPACE_UUID}/reports`)).toBe('Space')

        for (const [, disabledFlags] of DISABLED_FLAG_COMBINATIONS) {
            featureFlagLogic.actions.setFeatureFlags([], disabledFlags)
            expect(inboxReportBackLabel('/inbox/spaces')).toBe('Back')
            expect(inboxReportBackLabel(`/inbox/spaces/${SPACE_UUID}/reports`)).toBe('Back')
        }
    })

    function recordHistoryLocations(): string[] {
        const history = getPluginContext('router').history as {
            pushState: (...args: unknown[]) => unknown
            replaceState: (...args: unknown[]) => unknown
        }
        const locations: string[] = []
        const origPush = history.pushState.bind(history)
        const origReplace = history.replaceState.bind(history)
        jest.spyOn(history, 'pushState').mockImplementation((...args: unknown[]) => {
            const pathname = String(args[2] ?? '').split(/[?#]/)[0]
            locations.push(removeProjectIdIfPresent(pathname))
            return origPush(...args)
        })
        jest.spyOn(history, 'replaceState').mockImplementation((...args: unknown[]) => {
            const pathname = String(args[2] ?? '').split(/[?#]/)[0]
            if (locations.length > 0) {
                locations[locations.length - 1] = removeProjectIdIfPresent(pathname)
            }
            return origReplace(...args)
        })
        return locations
    }

    it.each<[boolean, Record<string, boolean | string>]>([
        [false, DISABLED_FLAG_COMBINATIONS[0][1]],
        [true, BOTH_FLAGS_ON],
    ])(
        'writes /inbox/scouts when leaving /inbox/scouts/<name> for /inbox outside Automate (spaces enabled: %s)',
        (expectedEnabled, flags) => {
            expect(isSelfDrivingSpacesEnabled(flags)).toBe(expectedEnabled)
            featureFlagLogic.actions.setFeatureFlags([], flags)
            logic = inboxSceneLogic()
            logic.mount()

            const locations = recordHistoryLocations()
            router.actions.push(urls.inboxScout('signals-scout-web-vitals'))
            router.actions.push(urls.inbox())

            expect(locations).toEqual(['/inbox/scouts/signals-scout-web-vitals', '/inbox', '/inbox/scouts'])
            expect(logic.values.selectedScoutSkillName).toBeNull()
            expect(logic.values.activeTab).toBe('scouts')
        }
    )

    it.each<[boolean, Record<string, boolean | string>]>([
        [false, DISABLED_FLAG_COMBINATIONS[0][1]],
        [true, BOTH_FLAGS_ON],
    ])(
        'writes /inbox/reports before /inbox/sources when leaving /inbox/reports/<id> for /inbox/sources (spaces enabled: %s)',
        (expectedEnabled, flags) => {
            expect(isSelfDrivingSpacesEnabled(flags)).toBe(expectedEnabled)
            featureFlagLogic.actions.setFeatureFlags([], flags)
            logic = inboxSceneLogic()
            logic.mount()

            const locations = recordHistoryLocations()
            router.actions.push(urls.inboxReport('reports', 'report-1'))
            router.actions.push(urls.inbox('sources'))

            expect(locations).toEqual(['/inbox/reports/report-1', '/inbox/sources', '/inbox/reports', '/inbox/sources'])
            expect(logic.values.selectedReportId).toBeNull()
            expect(logic.values.activeTab).toBe('sources')
        }
    )

    it.each<[string, string, 'beforeMount' | 'afterMount']>([
        ['list route after mount', '/inbox/spaces', 'afterMount'],
        ['detail route after mount', inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID), 'afterMount'],
        ['list route when shell already timed out before mount', '/inbox/spaces', 'beforeMount'],
        [
            'detail route when shell already timed out before mount',
            inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID),
            'beforeMount',
        ],
    ])(
        'shows Reports fallback without changing the URL or fetching Spaces when the app shell stops waiting for flags (%s)',
        async (_label, path, timing) => {
            if (timing === 'beforeMount') {
                appLogic.mount()
                appLogic.actions.ignoreFeatureFlags()
            }

            const locations = recordHistoryLocations()
            router.actions.push(path)
            const expectedPathname = path.split('?')[0]
            const expectedSpec = path.includes('?spec=') ? SPEC_UUID : undefined
            logic = inboxSceneLogic()
            logic.mount()
            render(<InboxScene />)

            if (timing === 'afterMount') {
                expect(logic.values.pendingSpacesRoute).toBe(true)
                expect(spaceListRequests + spaceRetrieveIds.length + spaceSetupRequests).toBe(0)
                appLogic.actions.ignoreFeatureFlags()
            }

            await waitFor(() => {
                expect(screen.getByText('Self-driving inbox')).toBeInTheDocument()
            })
            await expectLogic(logic).toFinishAllListeners()
            expect(locations).toEqual([expectedPathname])
            expect(router.values.location.pathname.endsWith(expectedPathname)).toBe(true)
            expect(router.values.searchParams.spec).toBe(expectedSpec)
            expect(logic.values.pendingSpacesRoute).toBe(false)
            expect(logic.values.activeTab).toBe('reports')
            expect(logic.values.selectedSpaceId).toBeNull()
            expect(document.querySelector('[data-attr="inbox-space-page"]')).not.toBeInTheDocument()
            expect(spaceListRequests).toBe(0)
            expect(spaceRetrieveIds).toEqual([])
            expect(spaceSetupRequests).toBe(0)
        }
    )

    const mountTimedOutSpaceSpecDeepLink = async (timing: 'afterMount' | 'beforeMount'): Promise<string[]> => {
        if (timing === 'beforeMount') {
            appLogic.mount()
            appLogic.actions.ignoreFeatureFlags()
        }

        const locations = recordHistoryLocations()
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        if (timing === 'afterMount') {
            appLogic.actions.ignoreFeatureFlags()
        }

        await waitFor(() => {
            expect(screen.getByText('Self-driving inbox')).toBeInTheDocument()
        })
        expect(locations).toEqual([`/inbox/spaces/${SPACE_UUID}/specs`])
        expect(router.values.searchParams.spec).toBe(SPEC_UUID)
        expect(spaceListRequests + spaceRetrieveIds.length + spaceSetupRequests).toBe(0)
        return locations
    }

    it.each<['afterMount' | 'beforeMount']>([['afterMount'], ['beforeMount']])(
        'loads the spaces deep link with section and ?spec= intact when flags arrive on after a timeout (%s)',
        async (timing) => {
            const locations = await mountTimedOutSpaceSpecDeepLink(timing)

            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            await waitFor(() => {
                expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
            })
            await expectLogic(logic!).toFinishAllListeners()
            expect(locations).toEqual([`/inbox/spaces/${SPACE_UUID}/specs`])
            expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
            expect(router.values.searchParams.spec).toBe(SPEC_UUID)
            expect(logic!.values.selectedSpaceId).toBe(SPACE_UUID)
            expect(logic!.values.selectedSpaceSection).toBe('specs')
            expect(spaceRetrieveIds).toEqual([SPACE_UUID])
        }
    )

    it.each<['afterMount' | 'beforeMount']>([['afterMount'], ['beforeMount']])(
        'redirects a timed-out spaces deep link to Inbox only when flags arrive off (%s)',
        async (timing) => {
            await mountTimedOutSpaceSpecDeepLink(timing)

            featureFlagLogic.actions.setFeatureFlags([], DISABLED_FLAG_COMBINATIONS[0][1])

            await waitFor(() => {
                expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
            })
            await expectLogic(logic!).toFinishAllListeners()
            expect(logic!.values.activeTab).toBe('reports')
            expect(logic!.values.selectedSpaceId).toBeNull()
            expect(spaceListRequests).toBe(0)
            expect(spaceRetrieveIds).toEqual([])
            expect(spaceSetupRequests).toBe(0)
        }
    )

    it.each<[string, Record<string, boolean | string>]>([
        ['on', BOTH_FLAGS_ON],
        ['off', DISABLED_FLAG_COMBINATIONS[0][1]],
    ])(
        'does nothing when flags arrive %s after a timeout if the person already navigated away',
        async (_state, flags) => {
            router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
            logic = inboxSceneLogic()
            logic.mount()
            render(<InboxScene />)

            appLogic.actions.ignoreFeatureFlags()
            await waitFor(() => {
                expect(screen.getByText('Self-driving inbox')).toBeInTheDocument()
            })

            const locations = recordHistoryLocations()
            router.actions.push(urls.inbox('scouts'))
            expect(locations).toEqual([urls.inbox('scouts')])

            featureFlagLogic.actions.setFeatureFlags([], flags)
            await expectLogic(logic).toFinishAllListeners()

            expect(locations).toEqual([urls.inbox('scouts')])
            expect(router.values.location.pathname.endsWith(urls.inbox('scouts'))).toBe(true)
            expect(logic.values.activeTab).toBe('scouts')
            expect(logic.values.selectedSpaceId).toBeNull()
            expect(spaceListRequests).toBe(0)
            expect(spaceRetrieveIds).toEqual([])
            expect(spaceSetupRequests).toBe(0)
        }
    )

    it('keeps a spaces deep link loaded if flags arrive before the app shell timeout fires', async () => {
        router.actions.push(inboxSpaceSpecUrl(SPACE_UUID, SPEC_UUID))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        await waitFor(() => {
            expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
        })

        // The app shell's timeout timer still fires later even after flags arrived; it must be a no-op.
        appLogic.actions.ignoreFeatureFlags()

        expect(router.values.location.pathname.endsWith(`/inbox/spaces/${SPACE_UUID}/specs`)).toBe(true)
        expect(logic.values.selectedSpaceId).toBe(SPACE_UUID)
        expect(logic.values.selectedSpaceSection).toBe('specs')
        expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
    })

    it('clears stored Spaces tab state when the gate turns off so re-enabling keeps Reports at /inbox/reports', async () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpacesUrl())
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        expect(logic.values.activeTab).toBe('spaces')
        expect(logic.values.activeTabState).toBe('spaces')

        featureFlagLogic.actions.setFeatureFlags([], DISABLED_FLAG_COMBINATIONS[0][1])

        await waitFor(() => {
            expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
        })
        expect(logic.values.activeTab).toBe('reports')
        expect(logic.values.activeTabState).toBe('reports')

        // Re-enabling without navigating must keep Reports active at `/inbox/reports`.
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        expect(router.values.location.pathname.endsWith(urls.inbox('reports'))).toBe(true)
        expect(logic.values.activeTab).toBe('reports')
        expect(logic.values.activeTabState).toBe('reports')
    })

    it('clears the stored Spaces tab without navigating when the gate turns off on a non-Inbox route', async () => {
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(inboxSpacesUrl())
        logic = inboxSceneLogic()
        logic.mount()

        expect(logic.values.activeTab).toBe('spaces')
        expect(logic.values.activeTabState).toBe('spaces')

        const nonInboxPath = urls.settings('project')
        const locations = recordHistoryLocations()
        router.actions.push(nonInboxPath)
        expect(locations).toEqual([nonInboxPath])

        featureFlagLogic.actions.setFeatureFlags([], DISABLED_FLAG_COMBINATIONS[0][1])
        await expectLogic(logic).toFinishAllListeners()

        expect(locations).toEqual([nonInboxPath])
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(nonInboxPath)
        expect(logic.values.activeTabState).not.toBe('spaces')
        expect(logic.values.activeTab).toBe('reports')
    })

    it.each<[string, Record<string, boolean | string>, 'spaces' | 'reports']>([
        ['enabled', BOTH_FLAGS_ON, 'spaces'],
        ['disabled', DISABLED_FLAG_COMBINATIONS[0][1], 'reports'],
    ])(
        'reconciles encoded /inbox/%73paces the same as /inbox/spaces when delayed flags arrive %s',
        async (_state, flags, expectedTab) => {
            router.actions.push('/inbox/%73paces')
            logic = inboxSceneLogic()
            logic.mount()

            expect(logic.values.pendingSpacesRoute).toBe(true)

            featureFlagLogic.actions.setFeatureFlags([], flags)

            await waitFor(() => {
                expect(router.values.location.pathname.endsWith(urls.inbox(expectedTab))).toBe(true)
            })
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.pendingSpacesRoute).toBe(false)
            expect(logic.values.activeTab).toBe(expectedTab)
            if (expectedTab === 'reports') {
                expect(spaceListRequests).toBe(0)
            }
        }
    )

    it('closes an open report and restores the Reports fallback on Back to a timed-out spaces deep link', async () => {
        const reportTitle = 'Checkout API timeout'
        const mockReport = makeReport({ id: 'report-1', title: reportTitle })
        useMocks({
            get: {
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/`]: mockReport,
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/artefacts/`]: { results: [] },
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/signals/`]: { signals: [] },
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/feedback_state/`]: {},
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/checks/`]: { results: [] },
            },
            post: {
                [`/api/projects/:team_id/signals/reports/${mockReport.id}/viewed/`]: [204, null],
            },
        })
        const captureSpy = jest.spyOn(posthog, 'capture')
        try {
            window.history.replaceState({}, '', '/')
            Object.assign(getPluginContext('router'), { history: window.history, location: window.location })

            const spacesPath = inboxSpaceUrl(SPACE_UUID, 'scouts')
            router.actions.push(spacesPath)
            logic = inboxSceneLogic()
            logic.mount()
            render(<InboxScene />)

            appLogic.actions.ignoreFeatureFlags()
            await waitFor(() => {
                expect(screen.getByText('Self-driving inbox')).toBeInTheDocument()
            })
            const historyLength = window.history.length

            const reportPath = urls.inboxReport('reports', mockReport.id)
            router.actions.push(reportPath)
            await waitFor(() => {
                expect(logic?.values.selectedReport?.id).toBe(mockReport.id)
                expect(screen.getByText(reportTitle)).toBeInTheDocument()
            })
            expect(logic.values.selectedReportId).toBe(mockReport.id)
            expect(window.location.pathname.endsWith(reportPath)).toBe(true)
            expect(window.history.length).toBe(historyLength + 1)

            window.history.back()
            await waitFor(() => {
                expect(window.location.pathname.endsWith(spacesPath)).toBe(true)
                expect(logic?.values.selectedReportId).toBeNull()
            })
            await expectLogic(logic).toFinishAllListeners()

            expect(router.values.location.pathname.endsWith(spacesPath)).toBe(true)
            expect(window.history.length).toBe(historyLength + 1)
            expect(logic.values.activeTab).toBe('reports')
            expect(logic.values.selectedSpaceId).toBeNull()
            expect(captureSpy).toHaveBeenCalledWith(
                'Inbox report closed',
                expect.objectContaining({ report_id: mockReport.id, close_method: 'deselected' }),
                undefined
            )
            expect(screen.queryByText(reportTitle)).not.toBeInTheDocument()
            expect(screen.getByText('Self-driving inbox')).toBeInTheDocument()
            expect(spaceListRequests).toBe(0)
            expect(spaceRetrieveIds).toEqual([])
            expect(spaceSetupRequests).toBe(0)
        } finally {
            captureSpy.mockRestore()
        }
    })

    it('renders refresh failures inline on SpacesList and non-Overview SpacePage tabs when rows are already on screen', async () => {
        let listCalls = 0
        let spaceCalls = 0
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => {
                    listCalls += 1
                    return listCalls === 1
                        ? [200, { count: 1, next: null, previous: null, results: [MOCK_SPACE] }]
                        : [500, { detail: 'Spaces refresh failed' }]
                },
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
                '/api/projects/:team_id/signals/spaces/:id/': () => {
                    spaceCalls += 1
                    return spaceCalls === 1 ? [200, MOCK_SPACE] : [500, { detail: 'Space refresh failed' }]
                },
                '/api/projects/:team_id/signals/spaces/:id/specs/': () => [
                    200,
                    { count: 0, next: null, previous: null, results: [] },
                ],
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

        const listRender = render(<SpacesList />)
        await waitFor(() => {
            expect(listRender.container.querySelector('[data-attr="inbox-spaces-list"]')).not.toBeNull()
            expect(screen.getByText(MOCK_SPACE.name)).toBeInTheDocument()
        })

        const listLogic = spacesListLogic()
        listLogic.actions.loadSpaces()
        await expectLogic(listLogic).toDispatchActions(['loadSpacesFailure']).toFinishAllListeners()
        await waitFor(() => {
            expect(listRender.container.querySelector('[data-attr="inbox-spaces-refresh-error"]')).not.toBeNull()
        })
        expect(screen.getByText(MOCK_SPACE.name)).toBeInTheDocument()
        listRender.unmount()

        router.actions.push(inboxSpaceUrl(SPACE_UUID, 'specs'))
        const pageRender = render(<SpacePage spaceId={SPACE_UUID} />)
        await waitFor(() => {
            expect(pageRender.container.querySelector('[data-attr="inbox-space-page"]')).not.toBeNull()
        })

        const pageLogic = spaceLogic({ spaceId: SPACE_UUID })
        pageLogic.actions.loadSpace()
        await expectLogic(pageLogic).toDispatchActions(['loadSpaceFailure']).toFinishAllListeners()
        await waitFor(() => {
            expect(pageRender.container.querySelector('[data-attr="inbox-space-refresh-error"]')).not.toBeNull()
        })
    })

    it.each<[string, number, string]>([
        ['fails with 500', 500, 'This space didn’t load'],
        ['returns 404', 404, 'Space not found'],
    ])(
        'keeps the Spaces back link mounted and focused when the initial SpacePage load %s',
        async (_label, status, heading) => {
            let resolveSpace!: (value: [number, Record<string, any>]) => void
            let notifySpaceStarted!: () => void
            const spaceStarted = new Promise<void>((resolve) => {
                notifySpaceStarted = resolve
            })
            useMocks({
                get: {
                    '/api/projects/:team_id/signals/spaces/:id/': () =>
                        new Promise<[number, Record<string, any>]>((resolve) => {
                            resolveSpace = resolve
                            notifySpaceStarted()
                        }),
                },
            })
            featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)

            const { container } = render(<SpacePage spaceId={SPACE_UUID} />)
            await spaceStarted
            const backLinkBefore = container.querySelector<HTMLElement>('[data-attr="inbox-space-back"]')
            expect(backLinkBefore).not.toBeNull()
            backLinkBefore!.focus()
            expect(document.activeElement).toBe(backLinkBefore)

            resolveSpace([status, { detail: 'Unavailable' }])

            await waitFor(() => {
                expect(screen.getByText(heading)).toBeInTheDocument()
            })
            const backLinkAfter = container.querySelector<HTMLElement>('[data-attr="inbox-space-back"]')
            expect(backLinkAfter).toBe(backLinkBefore)
            expect(document.activeElement).toBe(backLinkBefore)
        }
    )

    it('unmounts spaceLogic when switching between spaces and when leaving a space', async () => {
        const secondSpaceId = '44444444-4444-4444-8444-444444444444'
        const secondSpace: SpaceApi = {
            ...MOCK_SPACE,
            id: secondSpaceId,
            name: 'Billing',
            collection_path: 'Billing',
        }
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    const id = String(params.id)
                    spaceRetrieveIds.push(id)
                    return [200, id === secondSpaceId ? secondSpace : MOCK_SPACE]
                },
            },
        })
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
        router.actions.push(urls.inbox('reports'))
        logic = inboxSceneLogic()
        logic.mount()
        render(<InboxScene />)

        expect(spaceLogic.findMounted({ spaceId: SPACE_UUID })).toBeNull()
        expect(spaceLogic.findMounted({ spaceId: secondSpaceId })).toBeNull()

        router.actions.push(inboxSpaceUrl(SPACE_UUID))
        await waitFor(() => {
            expect(document.querySelector('[data-attr="inbox-space-page"]')).toBeInTheDocument()
            expect(screen.getByText(MOCK_SPACE.name)).toBeInTheDocument()
        })
        expect(spaceLogic.findMounted({ spaceId: SPACE_UUID })).not.toBeNull()
        expect(spaceRetrieveIds).toEqual([SPACE_UUID])

        router.actions.push(inboxSpaceUrl(secondSpaceId))
        await waitFor(() => {
            expect(screen.getByText(secondSpace.name)).toBeInTheDocument()
        })
        expect(spaceLogic.findMounted({ spaceId: secondSpaceId })).not.toBeNull()
        expect(spaceLogic.findMounted({ spaceId: SPACE_UUID })).toBeNull()
        expect(spaceRetrieveIds).toEqual([SPACE_UUID, secondSpaceId])

        router.actions.push(urls.inbox('reports'))
        await waitFor(() => {
            expect(document.querySelector('[data-attr="inbox-space-page"]')).not.toBeInTheDocument()
        })
        expect(spaceLogic.findMounted({ spaceId: SPACE_UUID })).toBeNull()
        expect(spaceLogic.findMounted({ spaceId: secondSpaceId })).toBeNull()
        expect(spaceRetrieveIds).toEqual([SPACE_UUID, secondSpaceId])
    })
})
