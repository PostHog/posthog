import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { HOG_SETUP_COMMAND } from './hogSetupCommand'
import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'
import { WelcomeSetupReminder } from './WelcomeSetupReminder'

describe('WelcomeSetupReminder', () => {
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
        await expectLogic(teamLogic).toFinishAllListeners()
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, ingested_event: false })
        onboardingWelcomeLogic.mount()
    })

    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
        Object.defineProperty(navigator, 'clipboard', { value: originalClipboard, configurable: true })
    })

    it('reports itself shown, and reports each copy with what was copied', () => {
        render(
            <Provider>
                <WelcomeSetupReminder />
            </Provider>
        )

        fireEvent.click(screen.getByText('Copy prompt for your agent'))
        fireEvent.click(screen.getByLabelText('Copy hog setup command'))

        expect(clipboard).toEqual([onboardingWelcomeLogic.values.hogSetupPrompt, HOG_SETUP_COMMAND])
        expect(captured.filter(([event]) => event.startsWith('onboarding welcome'))).toEqual([
            ['onboarding welcome setup reminder shown', undefined],
            ['onboarding welcome install copied', { copied: 'prompt' }],
            ['onboarding welcome install copied', { copied: 'hog_command' }],
        ])
    })
})
