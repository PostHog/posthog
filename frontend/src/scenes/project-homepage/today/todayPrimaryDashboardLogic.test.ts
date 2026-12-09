import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { todayLogic } from './todayLogic'
import { todayPrimaryDashboardLogic } from './todayPrimaryDashboardLogic'
import { makeHighlights } from './todayTestFixtures'

describe('todayPrimaryDashboardLogic', () => {
    let dashboardStatus: number
    let homeSettings: { primary_dashboard: number | null; primary_dashboard_is_personal: boolean }
    let savedSettings: Record<string, unknown> | undefined

    beforeEach(() => {
        // useSampleData persists to localStorage, so sample mode from one case would leak into the next
        localStorage.clear()
        dashboardStatus = 200
        homeSettings = { primary_dashboard: null, primary_dashboard_is_personal: false }
        savedSettings = undefined
        useMocks({
            get: {
                '/api/projects/:team_id/today/highlights/': [200, makeHighlights()],
                '/api/projects/:team_id/today/pulse_pins/': [200, { pins: [] }],
                '/api/projects/:team_id/dashboards/:id/': ({ params }) =>
                    dashboardStatus === 200
                        ? [200, { id: Number(params.id), name: 'Growth', description: 'Weekly **signups**' }]
                        : [dashboardStatus, { detail: 'Not found.' }],
                '/api/user_home_settings/@me/': () => [200, { tabs: [], homepage: null, ...homeSettings }],
            },
            patch: {
                '/api/user_home_settings/@me/': async ({ request }) => {
                    savedSettings = (await request.json()) as Record<string, unknown>
                    return [
                        200,
                        {
                            tabs: [],
                            homepage: null,
                            primary_dashboard: savedSettings.primary_dashboard,
                            primary_dashboard_is_personal: true,
                        },
                    ]
                },
            },
        })
        initKeaTests()
    })

    afterEach(async () => {
        await expectLogic(todayPrimaryDashboardLogic).toFinishAllListeners()
    })

    async function mountWithProjectDashboard(
        projectDashboardId: number
    ): Promise<ReturnType<typeof todayPrimaryDashboardLogic>> {
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, primary_dashboard: projectDashboardId })
        const logic = todayPrimaryDashboardLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadHomeSettingsSuccess'])
        return logic
    }

    it.each([
        { name: 'shows the project dashboard', personal: null, isPersonal: false, useSampleData: false, expected: 7 },
        {
            name: 'hides the project dashboard in sample mode',
            personal: null,
            isPersonal: false,
            useSampleData: true,
            expected: null,
        },
        {
            name: "shows the user's own dashboard over the project's",
            personal: 9,
            isPersonal: true,
            useSampleData: false,
            expected: 9,
        },
        {
            name: 'shows no dashboard when the user chose none',
            personal: null,
            isPersonal: true,
            useSampleData: false,
            expected: null,
        },
    ])('$name', async ({ personal, isPersonal, useSampleData, expected }) => {
        homeSettings = { primary_dashboard: personal, primary_dashboard_is_personal: isPersonal }
        const logic = await mountWithProjectDashboard(7)
        todayLogic.actions.setUseSampleData(useSampleData)

        expect(logic.values.primaryDashboardId).toBe(expected)
    })

    it('saves a new pick for the user only, leaving the project dashboard alone', async () => {
        const logic = await mountWithProjectDashboard(7)

        logic.actions.setPrimaryDashboard(9, 'edit')

        await expectLogic(logic).toDispatchActions(['savePersonalPrimaryDashboardSuccess'])
        expect(savedSettings).toEqual({ primary_dashboard: 9 })
        expect(logic.values.primaryDashboardId).toBe(9)
        expect(teamLogic.values.currentTeam?.primary_dashboard).toBe(7)
    })

    it('keeps a pick saved while the first load is still in flight', async () => {
        let releaseLoad = (): void => {}
        const loadReleased = new Promise<void>((resolve) => {
            releaseLoad = resolve
        })
        useMocks({
            get: {
                '/api/user_home_settings/@me/': async () => {
                    await loadReleased
                    return [200, { tabs: [], homepage: null, ...homeSettings }]
                },
            },
        })
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, primary_dashboard: 7 })
        const logic = todayPrimaryDashboardLogic()
        logic.mount()

        logic.actions.setPrimaryDashboard(9, 'edit')
        await expectLogic(logic).toDispatchActions(['savePersonalPrimaryDashboardSuccess'])
        releaseLoad()
        await expectLogic(logic).toDispatchActions(['loadHomeSettingsSuccess'])

        expect(logic.values.primaryDashboardId).toBe(9)
    })

    it.each([
        { name: 'loads the name and description for the row', status: 200, expected: 'Growth' },
        { name: 'leaves the row out when the dashboard is gone', status: 404, expected: null },
    ])('$name', async ({ status, expected }) => {
        dashboardStatus = status
        const logic = await mountWithProjectDashboard(7)

        await expectLogic(logic).toDispatchActions(['loadPrimaryDashboardResponseSuccess'])
        expect(logic.values.primaryDashboard?.name ?? null).toBe(expected)
    })

    it('does not show the previous dashboard after the primary dashboard changes', async () => {
        const logic = await mountWithProjectDashboard(7)
        await expectLogic(logic).toDispatchActions(['loadPrimaryDashboardResponseSuccess'])

        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, primary_dashboard: 8 })

        expect(logic.values.primaryDashboard).toBeNull()
        await expectLogic(logic).toDispatchActions(['loadPrimaryDashboardResponseSuccess'])
        expect(logic.values.primaryDashboard?.id).toBe(8)
    })
})
