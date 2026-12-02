import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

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

    it('reports itself shown, and copies the prompt with its own copy event', () => {
        render(
            <Provider>
                <WelcomeSetupReminder />
            </Provider>
        )

        fireEvent.click(screen.getByText('Copy setup prompt'))

        expect(clipboard).toEqual([onboardingWelcomeLogic.values.hogSetupPrompt])
        expect(captured.filter(([event]) => event.startsWith('onboarding welcome'))).toEqual([
            ['onboarding welcome setup reminder shown', undefined],
            ['onboarding welcome install copied', { copied: 'prompt' }],
        ])
    })
})
