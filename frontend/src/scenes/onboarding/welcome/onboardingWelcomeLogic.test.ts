import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { WelcomeInstallOption, WelcomeInstallVariant, onboardingWelcomeLogic } from './onboardingWelcomeLogic'

describe('onboardingWelcomeLogic', () => {
    const originalClipboard = navigator.clipboard
    let logic: ReturnType<typeof onboardingWelcomeLogic.build>

    async function mountWith(flagValue: string | boolean, preflight: Partial<PreflightStatus>): Promise<void> {
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess(preflight as PreflightStatus)
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WELCOME_HOG_SETUP]: flagValue })

        logic = onboardingWelcomeLogic()
        logic.mount()
    }

    function installEvents(): unknown[][] {
        return jest
            .mocked(posthog.capture)
            .mock.calls.filter(([event]) => event.startsWith('onboarding welcome install'))
    }

    beforeEach(() => {
        initKeaTests()
        jest.spyOn(posthog, 'capture')
    })

    afterEach(() => {
        logic?.unmount()
        jest.restoreAllMocks()
        Object.defineProperty(navigator, 'clipboard', { value: originalClipboard, configurable: true })
    })

    it.each<[string, string | boolean, boolean, WelcomeInstallOption | null, WelcomeInstallVariant | null]>([
        ['offers hog setup to the test arm', 'test', true, 'hog-setup', 'test'],
        ['offers the Wizard to the control arm', 'control', true, 'wizard', 'control'],
        ['offers the Wizard outside the experiment', false, true, 'wizard', null],
        ['offers the Wizard for a variant outside the experiment', 'holdout', true, 'wizard', null],
        ['offers nothing on self-hosted', 'test', false, null, 'test'],
    ])('%s', async (_, flagValue, cloud, expectedOption, expectedVariant) => {
        await mountWith(flagValue, { cloud })

        expect(logic.values.installOption).toBe(expectedOption)
        expect(logic.values.installVariant).toBe(expectedVariant)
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

    it.each<[string, boolean, unknown[][]]>([
        ['reports the arm it shows', true, [['onboarding welcome install shown', { variant: 'control' }]]],
        ['reports nothing on self-hosted, where it shows nothing', false, []],
    ])('%s', async (_, cloud, expectedEvents) => {
        await mountWith('control', { cloud })

        logic.actions.reportInstallShown()

        expect(installEvents()).toEqual(expectedEvents)
    })

    it('copies the prompt and reports the copy with the arm', async () => {
        const writeText = jest.fn(() => Promise.resolve())
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
        await mountWith('test', { cloud: true, region: Region.EU })

        logic.actions.copyHogSetupPrompt()
        await expectLogic(logic).toFinishAllListeners()

        expect(writeText).toHaveBeenCalledWith(logic.values.hogSetupPrompt)
        expect(installEvents()).toEqual([['onboarding welcome install copied', { variant: 'test', copied: 'prompt' }]])
    })
})
