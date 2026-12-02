import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { ApiConfig } from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { waitForExpect } from '~/test/waitForExpect'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { savedDashboardLogic } from '../dashboard/saved/savedDashboardLogic'
import { dashboardSceneLogic } from './dashboardSceneLogic'

describe('dashboardSceneLogic', () => {
    let logic: ReturnType<typeof dashboardSceneLogic.build>

    beforeEach(() => {
        initKeaTests()
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT!,
            resource_access_control: {
                ...window.POSTHOG_APP_CONTEXT!.resource_access_control,
                [AccessControlResourceType.Dashboard]: AccessControlLevel.Editor,
            },
        }
        logic = dashboardSceneLogic({})
        logic.mount()
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.DASHBOARD_V2]: true,
            [FEATURE_FLAGS.DASHBOARD_V2_USERS]: true,
        })
        router.actions.push(urls.dashboardV2())
    })

    afterEach(() => logic.unmount())

    it('keeps the shown tab when tabs are reordered, and shows a tab once it is added', () => {
        const shown = logic.values.activeTab!.id
        logic.actions.applyDashboardEdit({ edit: 'moveTab', id: shown, before: null })

        expect(logic.values.dashboard!.tabs.at(-1)!.id).toBe(shown)
        expect(logic.values.activeTab!.id).toBe(shown)

        logic.actions.applyDashboardEdit({ edit: 'addTab', title: 'New tab' })

        expect(logic.values.activeTab!.title).toBe('New tab')
    })

    it('goes back to the tab that was showing when an opened board is undone', () => {
        logic.actions.applyDashboardEdit({ edit: 'addTab', title: 'New tab' })
        const shown = logic.values.activeTab!.id
        const tab = logic.values.dashboard!.tabs.find((candidate) => candidate.id === shown)!
        logic.actions.openDashboard({
            ...logic.values.dashboard!,
            tabs: [
                { ...tab, id: 'imported-1' },
                { ...tab, id: 'imported-2' },
            ],
        })
        expect(logic.values.activeTabId).toBe('imported-1')
        logic.actions.setActiveTab('imported-2')

        logic.actions.undo()
        expect(logic.values.activeTabId).toBe(shown)

        logic.actions.redo()
        expect(logic.values.activeTabId).toBe('imported-2')
    })

    it('keeps the tab asked for in the URL while the board loads', async () => {
        const spec = { version: 2, title: 'Board', tabs: [{ id: 'main', title: 'Main', tiles: [] }] }
        useMocks({
            get: {
                '/api/projects/:team_id/dashboard_v2/boards/:uid/': () => ({
                    uid: 'b1',
                    version: 1,
                    managed_by: 'native',
                    spec,
                }),
            },
        })
        logic.unmount()
        router.actions.push('/dashboard-v2/b1', { tab: 'main' })
        logic = dashboardSceneLogic({ uid: 'b1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.searchParams.tab).toBe('main')

        router.actions.push('/dashboard-v2/b1')

        expect(logic.values.activeTabId).toBeNull()
    })
    it('keeps filters and the time range in the URL, beside the tab', () => {
        router.actions.push(urls.dashboardV2(), {
            tab: 'web-analytics',
            filters: { $time: { from: 'now-30d', to: 'now' } },
        })
        expect(logic.values.filterValues).toEqual({ $time: { from: 'now-30d', to: 'now' } })

        logic.actions.setFilterValue('browser', ['Chrome'])
        expect(router.values.searchParams).toEqual({
            tab: 'web-analytics',
            filters: { $time: { from: 'now-30d', to: 'now' }, browser: ['Chrome'] },
        })

        logic.actions.setFilterValue('$time', undefined)
        logic.actions.setFilterValue('browser', undefined)
        expect(router.values.searchParams).toEqual({ tab: 'web-analytics' })
    })

    it('creates one board from the edited document and opens it through the saved board loader', async () => {
        const stored: Record<string, unknown>[] = []
        const postedProjectIds: string[] = []
        let finish!: () => void
        const pending = new Promise<void>((resolve) => {
            finish = resolve
        })
        useMocks({
            post: {
                '/api/projects/:team_id/dashboard_v2/boards/': async ({ request, params }) => {
                    const { spec } = (await request.json()) as { spec: Record<string, unknown> }
                    postedProjectIds.push(String(params.team_id))
                    stored.push(spec)
                    await pending
                    return [201, { uid: 'created', version: 1, managed_by: 'native', spec }]
                },
            },
            get: {
                '/api/projects/:team_id/dashboard_v2/boards/created/': () => ({
                    uid: 'created',
                    version: 1,
                    managed_by: 'native',
                    spec: stored[0],
                }),
            },
        })
        const saved = savedDashboardLogic({})
        const editedDocument = {
            ...logic.values.dashboard!,
            title: 'My edited board',
            future: { preserved: true },
            user_access_level: AccessControlLevel.Editor,
        }
        saved.actions.commitDashboard(editedDocument)
        logic.actions.applyDashboardEdit({ edit: 'addTab', title: 'My tab' })
        const document = logic.values.dashboard
        const tabId = logic.values.activeTabId
        // A child environment's team id differs from its root project id, and only the project id is accepted.
        const rootProjectId = logic.values.currentTeamId! + 1000
        ApiConfig.setCurrentProjectId(rootProjectId)
        logic.actions.saveAsBoard()
        logic.actions.saveAsBoard()
        logic.actions.applyDashboardEdit({ edit: 'addTab', title: 'During creation' })
        logic.actions.undo()
        logic.actions.redo()
        await waitForExpect(() => expect(stored).toHaveLength(1))
        expect(logic.values.isCreatingBoard).toBe(true)
        expect(logic.values.disabledReasonFor('addTab')).toBeTruthy()
        expect(logic.values.dashboard).toBe(document)
        expect(stored[0]).toMatchObject({ title: 'My edited board', future: { preserved: true } })
        expect(stored[0]).not.toHaveProperty('user_access_level')
        expect(postedProjectIds).toEqual([String(rootProjectId)])
        finish()
        await expectLogic(logic).toFinishAllListeners()
        expect(router.values.location.pathname).toMatch(/\/dashboard-v2\/created$/)
        expect(router.values.searchParams.tab).toBe(tabId)
        logic.unmount()
        logic = dashboardSceneLogic({ uid: 'created' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.dashboard).toMatchObject({ title: 'My edited board', future: { preserved: true } })
        expect(logic.values.activeTab?.title).toBe('My tab')
    })

    it('keeps edits and re-enables creation after an API failure', async () => {
        let attempts = 0
        useMocks({
            post: {
                '/api/projects/:team_id/dashboard_v2/boards/': () => {
                    attempts++
                    return attempts === 1 ? [500, { detail: 'Unavailable' }] : [201, { uid: 'retried' }]
                },
            },
        })
        logic.actions.applyDashboardEdit({ edit: 'addTab', title: 'Keep me' })
        const edited = logic.values.dashboard
        await expectLogic(logic, () => logic.actions.saveAsBoard()).toFinishAllListeners()
        expect(logic.values.boardCreationStatus).toBe('failed')
        expect(logic.values.dashboard).toBe(edited)
        expect(logic.values.disabledReasonFor('addTab')).toBeNull()
        expect(router.values.location.pathname).toMatch(/\/dashboard-v2$/)
        await expectLogic(logic, () => logic.actions.saveAsBoard()).toFinishAllListeners()
        expect(attempts).toBe(2)
        expect(router.values.location.pathname).toMatch(/\/dashboard-v2\/retried$/)
    })

    it.each(['viewer', FEATURE_FLAGS.DASHBOARD_V2, FEATURE_FLAGS.DASHBOARD_V2_USERS, 'already saved'])(
        'refuses creation for %s',
        async (reason) => {
            let creates = 0
            const spec = { version: 2, title: 'Saved board', tabs: [{ id: 'main', title: 'Main', tiles: [] }] }
            useMocks({
                get: {
                    '/api/projects/:team_id/dashboard_v2/boards/existing/': () => ({
                        uid: 'existing',
                        version: 1,
                        managed_by: 'native',
                        spec,
                    }),
                },
                post: {
                    '/api/projects/:team_id/dashboard_v2/boards/': () => {
                        creates++
                        return [201, { uid: 'unexpected' }]
                    },
                },
            })
            if (reason === 'viewer') {
                window.POSTHOG_APP_CONTEXT!.resource_access_control![AccessControlResourceType.Dashboard] =
                    AccessControlLevel.Viewer
            } else if (reason !== 'already saved') {
                featureFlagLogic.actions.setFeatureFlags([], {
                    ...featureFlagLogic.values.featureFlags,
                    [reason]: false,
                })
            } else {
                logic.unmount()
                logic = dashboardSceneLogic({ uid: 'existing' })
                logic.mount()
                await expectLogic(logic).toFinishAllListeners()
            }
            await expectLogic(logic, () => logic.actions.saveAsBoard()).toFinishAllListeners()
            expect(creates).toBe(0)
            expect(router.values.location.pathname).toMatch(/\/dashboard-v2$/)
        }
    )

    it.each(['navigate away', 'return to the fixture'])('does not redirect after %s during creation', async (leave) => {
        const unmountTeam = teamLogic.mount()
        const capture = jest.spyOn(posthog, 'capture').mockClear()
        let finish!: () => void
        let received = false
        const pending = new Promise<void>((resolve) => {
            finish = resolve
        })
        useMocks({
            post: {
                '/api/projects/:team_id/dashboard_v2/boards/': async () => {
                    received = true
                    await pending
                    return [201, { uid: 'late' }]
                },
            },
        })
        logic.actions.saveAsBoard()
        await waitForExpect(() => expect(received).toBe(true))
        if (leave === 'return to the fixture') {
            logic.unmount()
            logic.mount()
        } else {
            router.actions.push('/insights')
        }
        const pathname = router.values.location.pathname
        finish()
        await waitForExpect(() =>
            expect(capture).toHaveBeenCalledWith('dashboard v2 board creation', { status: 'succeeded' })
        )
        capture.mockRestore()
        unmountTeam()
        expect(router.values.location.pathname).toBe(pathname)
    })
})
