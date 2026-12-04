import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { ProductKey } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import type { TeamType } from '~/types'

import { new01SetupLogic } from './new01SetupLogic'

describe('new01SetupLogic', () => {
    let logic: ReturnType<typeof new01SetupLogic.build>
    let team: TeamType
    let failProjectPatch: boolean
    const completionRequests = jest.fn()
    const projectPatches = jest.fn()

    beforeEach(async () => {
        completionRequests.mockClear()
        projectPatches.mockClear()
        team = {
            ...MOCK_DEFAULT_TEAM,
            ingested_event: false,
            completed_snippet_onboarding: false,
            has_completed_onboarding_for: { [ProductKey.FEATURE_FLAGS]: true },
        }
        failProjectPatch = false
        useMocks({
            get: { '/api/projects/:id/': () => [200, team] },
            patch: {
                '/api/environments/:id/complete_product_onboarding': async ({ request }) => {
                    completionRequests(await request.json())
                    team = {
                        ...team,
                        product_intents: [
                            {
                                product_type: ProductKey.PRODUCT_ANALYTICS,
                                created_at: team.created_at,
                                onboarding_completed_at: team.created_at,
                            },
                        ],
                    }
                    return [200, team]
                },
                '/api/organizations/:organization_id/projects/:id/': async ({ request }) => {
                    const patch = (await request.json()) as Partial<TeamType>
                    projectPatches(patch)
                    if (failProjectPatch) {
                        return [400, { detail: 'Settings unavailable' }]
                    }
                    team = { ...team, ...patch }
                    return [200, team]
                },
            },
        })
        initKeaTests(true, team)
        logic = new01SetupLogic({ teamId: team.id })
        logic.mount()
        await expectLogic(teamLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it('does not complete onboarding before the project has an event', async () => {
        await expectLogic(logic, () => logic.actions.verifyInstallation()).toFinishAllListeners()

        expect(completionRequests).not.toHaveBeenCalled()
        expect(projectPatches).not.toHaveBeenCalled()
    })

    it.each([false, true])(
        'completes only product analytics once, including when saving verification needs a retry (%s)',
        async (retry) => {
            const capture = jest.spyOn(posthog, 'capture')
            failProjectPatch = retry
            team = { ...team, ingested_event: true }
            await expectLogic(logic, () => teamLogic.actions.loadCurrentTeam()).toFinishAllListeners()
            await expectLogic(logic).toFinishAllListeners()

            expect(capture.mock.calls.filter(([event]) => event === 'onboarding data verified')).toHaveLength(
                retry ? 0 : 1
            )
            expect(logic.values.currentTeam?.completed_snippet_onboarding).toBe(!retry)
            failProjectPatch = false

            await expectLogic(logic, () => logic.actions.verifyInstallation()).toFinishAllListeners()

            expect(completionRequests.mock.calls).toEqual([[{ product_type: ProductKey.PRODUCT_ANALYTICS }]])
            const completionPatch = {
                completed_snippet_onboarding: true,
                has_completed_onboarding_for: {
                    [ProductKey.FEATURE_FLAGS]: true,
                    [ProductKey.PRODUCT_ANALYTICS]: true,
                },
            }
            expect(projectPatches.mock.calls).toEqual(
                retry ? [[completionPatch], [completionPatch]] : [[completionPatch]]
            )
            expect(logic.values.currentTeam).toMatchObject(completionPatch)
            expect(capture.mock.calls.filter(([event]) => event === 'onboarding data verified')).toHaveLength(1)
        }
    )

    it('keeps the pending settings after a rejected save', async () => {
        failProjectPatch = true
        const draft = { autocapture_opt_out: !team.autocapture_opt_out }
        logic.actions.setDraft(draft)
        await expectLogic(logic, () => logic.actions.saveSettings()).toFinishAllListeners()

        expect(projectPatches.mock.calls).toEqual([[draft]])
        expect(logic.values).toMatchObject({ draft, hasChanges: true, saving: false })
        expect(logic.values.saveError).toBeTruthy()
    })

    it('leaves the project untouched when the environment ID differs from the project ID', async () => {
        team = { ...team, project_id: team.id + 1, ingested_event: true }
        await expectLogic(teamLogic, () => teamLogic.actions.loadCurrentTeam()).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        const draft = { autocapture_opt_out: !team.autocapture_opt_out }
        logic.actions.setDraft(draft)
        await expectLogic(logic, () => logic.actions.saveSettings()).toFinishAllListeners()

        expect(completionRequests).not.toHaveBeenCalled()
        expect(projectPatches).not.toHaveBeenCalled()
        expect(logic.values).toMatchObject({ draft, hasChanges: true, saving: false })
        expect(logic.values.saveError).toBeTruthy()
    })
})
