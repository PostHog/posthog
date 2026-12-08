import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { ProductKey } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { exploreOnboardingLogic } from './exploreOnboardingLogic'

describe('exploreOnboardingLogic', () => {
    let logic: ReturnType<typeof exploreOnboardingLogic.build>
    let patchedPayloads: Record<string, unknown>[]

    beforeEach(() => {
        patchedPayloads = []
        useMocks({
            patch: {
                '/api/environments/:team_id/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, unknown>
                    patchedPayloads.push(body)
                    return [200, { ...teamLogic.values.currentTeam, ...body }]
                },
                '/api/environments/:team_id/add_product_intent/': () => [200, {}],
                '/api/environments/:team_id/complete_product_onboarding/': () => [200, {}],
            },
        })
        initKeaTests()
        router.actions.push(urls.onboarding())
        logic = exploreOnboardingLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('steps linearly through chapters and reaches the area picker step', async () => {
        expect(logic.values.stepIndex).toBe(0)
        expect(logic.values.isFirstStep).toBe(true)
        expect(logic.values.isLandingStep).toBe(false)

        await expectLogic(logic, () => {
            logic.actions.setStepIndex(4)
        }).toMatchValues({
            stepIndex: 4,
            isFirstStep: false,
            isLandingStep: true,
            chapter: null,
        })
    })

    it('marks onboarding complete for the selected area and redirects there', async () => {
        logic.actions.setStepIndex(4)
        logic.actions.selectArea('monitor')

        await expectLogic(logic, () => {
            logic.actions.completeExploreOnboarding()
        }).toFinishAllListeners()

        expect(patchedPayloads).toEqual(
            expect.arrayContaining([
                expect.objectContaining({
                    completed_snippet_onboarding: true,
                    has_completed_onboarding_for: expect.objectContaining({
                        [ProductKey.ERROR_TRACKING]: true,
                    }),
                }),
            ])
        )
        expect(router.values.location.pathname).toContain(urls.errorTracking())
    })

    it('redirects to the project homepage when skipped early', async () => {
        await expectLogic(logic, () => {
            logic.actions.completeExploreOnboarding({ skipped: true })
        }).toFinishAllListeners()

        expect(patchedPayloads).toEqual(
            expect.arrayContaining([
                expect.objectContaining({
                    completed_snippet_onboarding: true,
                }),
            ])
        )
        expect(router.values.location.pathname).toContain(urls.projectHomepage())
    })
})
