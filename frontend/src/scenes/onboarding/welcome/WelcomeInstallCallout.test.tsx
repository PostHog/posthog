import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { HOG_SETUP_COMMAND } from './hogSetupCommand'
import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'
import { WelcomeInstallCallout } from './WelcomeInstallCallout'

describe('WelcomeInstallCallout', () => {
    const originalClipboard = navigator.clipboard
    let captured: [string, unknown][]
    let clipboard: string[]

    beforeEach(async () => {
        initKeaTests()
        captured = []
        clipboard = []
        jest.spyOn(posthog, 'capture').mockImplementation((event, properties) => {
            captured.push([event, properties])
            return undefined
        })
        const writeText = (text: string): Promise<void> => {
            clipboard.push(text)
            return Promise.resolve()
        }
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ cloud: true, region: Region.EU } as PreflightStatus)
        featureFlagLogic.mount()
        onboardingWelcomeLogic.mount()
    })

    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
        Object.defineProperty(navigator, 'clipboard', { value: originalClipboard, configurable: true })
    })

    it('shows the test arm once flags arrive, records its exposure, and reports each copy', async () => {
        render(
            <Provider>
                <WelcomeInstallCallout />
            </Provider>
        )
        expect(screen.queryByText('Copy prompt for your agent')).toBeNull()

        act(() => {
            featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WELCOME_HOG_SETUP]: 'test' })
        })
        fireEvent.click(await screen.findByText('Copy prompt for your agent'))
        fireEvent.click(screen.getByLabelText('Copy hog setup command'))

        expect(clipboard).toEqual([onboardingWelcomeLogic.values.hogSetupPrompt, HOG_SETUP_COMMAND])
        expect(
            captured.filter(([event]) => event === '$feature_flag_called' || event.startsWith('onboarding'))
        ).toEqual([
            [
                '$feature_flag_called',
                { $feature_flag: FEATURE_FLAGS.WELCOME_HOG_SETUP, $feature_flag_response: 'test' },
            ],
            ['onboarding welcome install shown', { variant: 'test' }],
            ['onboarding welcome install copied', { variant: 'test', copied: 'prompt' }],
            ['onboarding welcome install copied', { variant: 'test', copied: 'command' }],
        ])
    })
})
