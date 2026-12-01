import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'

interface MountOptions {
    cloud?: boolean
    region?: Region
    ingestedEvent?: boolean
}

describe('onboardingWelcomeLogic', () => {
    let logic: ReturnType<typeof onboardingWelcomeLogic.build>
    let captured: [string, unknown][]

    async function mountWith({ cloud = true, region, ingestedEvent = false }: MountOptions = {}): Promise<void> {
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ cloud, region } as PreflightStatus)
        await expectLogic(teamLogic).toFinishAllListeners()
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, ingested_event: ingestedEvent })

        logic = onboardingWelcomeLogic()
        logic.mount()
    }

    function welcomeEvents(): [string, unknown][] {
        return captured.filter(([event]) => event.startsWith('onboarding welcome'))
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

    it.each<[string, MountOptions, boolean]>([
        ['shows the reminder while the project has no events', {}, true],
        ['hides the reminder once the project has events', { ingestedEvent: true }, false],
        ['shows nothing on self-hosted', { cloud: false }, false],
    ])('%s', async (_, options, expectedReminder) => {
        await mountWith(options)

        expect(logic.values.showsSetupReminder).toBe(expectedReminder)
    })

    it.each<[string, Region, string | null]>([
        ['US Cloud', Region.US, 'US Cloud'],
        ['EU Cloud', Region.EU, 'EU Cloud'],
        ['no cloud for a dev instance', Region.DEV, null],
    ])('the prompt names %s, so hog logs in where the account is', async (_, region, expectedCloud) => {
        await mountWith({ region })

        const accountLines = logic.values.hogSetupPrompt.match(/My PostHog account is on [^.]+\./g)
        expect(accountLines).toEqual(expectedCloud ? [`My PostHog account is on ${expectedCloud}.`] : null)
    })

    it('reports the reminder once per visit', async () => {
        await mountWith()

        logic.actions.reportSetupReminderShown()
        logic.actions.reportSetupReminderShown()

        expect(welcomeEvents()).toEqual([['onboarding welcome setup reminder shown', undefined]])
    })
})
