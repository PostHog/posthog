import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import { HttpResponse } from 'msw'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { organizationLogic } from 'scenes/organizationLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { FeatureFlagType } from '~/types'

import { featureFlagDeleteInProjectsLogic } from './featureFlagDeleteInProjectsLogic'
import { NEW_FLAG, featureFlagLogic } from './featureFlagLogic'

const FLAG_ID = 7
const OTHER_PROJECT_ID = MOCK_DEFAULT_TEAM.id + 1
const FAILING_PROJECT_ID = MOCK_DEFAULT_TEAM.id + 2
const FLAG = { ...NEW_FLAG, id: FLAG_ID, key: 'test-flag' } as FeatureFlagType

describe('featureFlagDeleteInProjectsLogic', () => {
    let requestBody: Record<string, any> | null

    beforeEach(() => {
        requestBody = null
        useMocks({
            get: {
                '/api/organizations/:organization_id/feature_flags/:feature_flag_key': () => [200, []],
                '/api/projects/:team_id/feature_flags/:id/': () => [200, FLAG],
            },
            patch: {
                '/api/projects/:team_id/feature_flags/:id/': () => [200, { ...FLAG, deleted: true }],
            },
            post: {
                '/api/organizations/:organization_id/feature_flags/delete_in_projects': async ({ request }) => {
                    requestBody = (await request.json()) as Record<string, any>
                    return [
                        200,
                        {
                            // Each project holds its own copy of the flag, so only this project returns FLAG_ID.
                            deleted: requestBody!.project_ids
                                .filter((id: number) => id !== FAILING_PROJECT_ID)
                                .map((id: number) => ({
                                    project_id: id,
                                    flag_id: id === MOCK_DEFAULT_TEAM.id ? FLAG_ID : 1000 + id,
                                })),
                            failed: requestBody!.project_ids
                                .filter((id: number) => id === FAILING_PROJECT_ID)
                                .map((id: number) => ({ project_id: id, error_message: 'Feature flag not found.' })),
                        },
                    ]
                },
            },
        })
        initKeaTests()
        organizationLogic.mount()
        organizationLogic.actions.loadCurrentOrganizationSuccess(MOCK_DEFAULT_ORGANIZATION)
    })

    it.each([
        { projectIds: [MOCK_DEFAULT_TEAM.id, FAILING_PROJECT_ID], leavesPage: true },
        { projectIds: [OTHER_PROJECT_ID], leavesPage: false },
    ])(
        'sends the key and projects, and leaves the page on close only when it deleted this flag ($projectIds)',
        async ({ projectIds, leavesPage }) => {
            router.actions.push(urls.featureFlag(FLAG_ID))
            const flagLogic = featureFlagLogic({ id: FLAG_ID })
            flagLogic.mount()
            await expectLogic(flagLogic).toDispatchActions(['loadFeatureFlagSuccess'])
            const logic = featureFlagDeleteInProjectsLogic({ id: FLAG_ID })
            logic.mount()

            await expectLogic(logic, () => logic.actions.deleteInProjects(projectIds))
                .toDispatchActions(['deleteInProjectsSuccess', flagLogic.actionTypes.loadProjectsWithCurrentFlag])
                .toMatchValues({ deleteInProjectsResultVisible: true, currentFlagDeleted: leavesPage })
            expect(requestBody).toEqual({ feature_flag_key: 'test-flag', project_ids: projectIds })

            logic.actions.closeDeleteInProjectsResult()
            expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(
                leavesPage ? urls.featureFlags() : urls.featureFlag(FLAG_ID)
            )
        }
    )

    it('does not delete the open flag when it failed here and succeeded in another project', async () => {
        useMocks({
            post: {
                '/api/organizations/:organization_id/feature_flags/delete_in_projects': () => [
                    200,
                    {
                        deleted: [{ project_id: OTHER_PROJECT_ID, flag_id: 1000 + OTHER_PROJECT_ID }],
                        failed: [{ project_id: MOCK_DEFAULT_TEAM.id, error_message: 'Feature flag not found.' }],
                    },
                ],
            },
        })
        router.actions.push(urls.featureFlag(FLAG_ID))
        const flagLogic = featureFlagLogic({ id: FLAG_ID })
        flagLogic.mount()
        await expectLogic(flagLogic).toDispatchActions(['loadFeatureFlagSuccess'])
        const logic = featureFlagDeleteInProjectsLogic({ id: FLAG_ID })
        logic.mount()

        await expectLogic(logic, () => logic.actions.deleteInProjects([MOCK_DEFAULT_TEAM.id, OTHER_PROJECT_ID]))
            .toDispatchActions(['deleteInProjectsSuccess'])
            .toNotHaveDispatchedActions([flagLogic.actionTypes.deleteFlag])
        expect(logic.values.currentFlagDeleted).toBe(false)
    })

    it('reloads the projects and tells the user the outcome is unknown when the connection drops', async () => {
        const toastSpy = jest.spyOn(lemonToast, 'error')
        useMocks({
            post: {
                '/api/organizations/:organization_id/feature_flags/delete_in_projects': () => HttpResponse.error(),
            },
        })
        router.actions.push(urls.featureFlag(FLAG_ID))
        const flagLogic = featureFlagLogic({ id: FLAG_ID })
        flagLogic.mount()
        await expectLogic(flagLogic).toDispatchActions(['loadFeatureFlagSuccess'])
        const logic = featureFlagDeleteInProjectsLogic({ id: FLAG_ID })
        logic.mount()

        await expectLogic(logic, () => logic.actions.deleteInProjects([OTHER_PROJECT_ID]))
            .toDispatchActions(['deleteInProjectsFailure', flagLogic.actionTypes.loadProjectsWithCurrentFlag])
            .toMatchValues({ deleteInProjectsResultVisible: false })
        expect(toastSpy).toHaveBeenCalledWith(expect.stringContaining("Couldn't confirm"))
    })
})
