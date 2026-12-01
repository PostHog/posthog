import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { WelcomeInstallOption, WelcomeInstallVariant, onboardingWelcomeLogic } from './onboardingWelcomeLogic'

describe('onboardingWelcomeLogic', () => {
    let logic: ReturnType<typeof onboardingWelcomeLogic.build>
    let captured: [string, unknown][]

    async function mountWith(flagValue: string | boolean | null, preflight: Partial<PreflightStatus>): Promise<void> {
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess(preflight as PreflightStatus)
        featureFlagLogic.mount()
        if (flagValue !== null) {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WELCOME_HOG_SETUP]: flagValue })
        }

        logic = onboardingWelcomeLogic()
        logic.mount()
    }

    function experimentEvents(): [string, unknown][] {
        return captured.filter(([event]) => event === '$feature_flag_called' || event.startsWith('onboarding welcome'))
    }

    beforeEach(() => {
        initKeaTests()
        captured = []
        jest.spyOn(posthog, 'capture').mockImplementation((event, properties) => {
            captured.push([event, properties])
            return undefined
        })
    })

    afterEach(() => {
        logic?.unmount()
        jest.restoreAllMocks()
    })

    it.each<[string, string | boolean | null, boolean, WelcomeInstallOption | null, WelcomeInstallVariant | null]>([
        ['offers hog setup to the test arm', 'test', true, 'hog-setup', 'test'],
        ['offers the Wizard to the control arm', 'control', true, 'wizard', 'control'],
        ['offers the Wizard outside the experiment', false, true, 'wizard', null],
        ['offers the Wizard for a variant outside the experiment', 'holdout', true, 'wizard', null],
        ['offers nothing until flags arrive', null, true, null, null],
        ['offers nothing on self-hosted', 'test', false, null, 'test'],
    ])('%s', async (_, flagValue, cloud, expectedOption, expectedVariant) => {
        await mountWith(flagValue, { cloud })

        expect(logic.values.installOption).toBe(expectedOption)
        expect(logic.values.installVariant).toBe(expectedVariant)
        expect(experimentEvents()).toEqual([])
    })

    it.each<[string, Region, string | null]>([
        ['US Cloud', Region.US, 'US Cloud'],
        ['EU Cloud', Region.EU, 'EU Cloud'],
        ['no cloud for a dev instance', Region.DEV, null],
    ])('the prompt names %s, so hog logs in where the account is', async (_, region, expectedCloud) => {
        await mountWith('test', { cloud: true, region })

        const accountLines = logic.values.hogSetupPrompt.match(/My PostHog account is on [^.]+\./g)
        expect(accountLines).toEqual(expectedCloud ? [`My PostHog account is on ${expectedCloud}.`] : null)
    })

    it('records the exposure with the shown arm once, and again only when the arm changes', async () => {
        await mountWith('control', { cloud: true })

        logic.actions.reportInstallShown()
        logic.actions.reportInstallShown()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WELCOME_HOG_SETUP]: false })
        logic.actions.reportInstallShown()

        expect(experimentEvents()).toEqual([
            [
                '$feature_flag_called',
                { $feature_flag: FEATURE_FLAGS.WELCOME_HOG_SETUP, $feature_flag_response: 'control' },
            ],
            ['onboarding welcome install shown', { variant: 'control' }],
            ['onboarding welcome install shown', { variant: null }],
        ])
    })

    it('reports nothing on self-hosted, where nothing shows', async () => {
        await mountWith('test', { cloud: false })

        logic.actions.reportInstallShown()

        expect(experimentEvents()).toEqual([])
    })
})
