import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { SetupStepArm, onboardingWelcomeLogic } from './onboardingWelcomeLogic'

interface MountOptions {
    cloud?: boolean
    region?: Region
    ingestedEvent?: boolean
}

describe('onboardingWelcomeLogic', () => {
    let logic: ReturnType<typeof onboardingWelcomeLogic.build>
    let captured: [string, unknown][]

    async function mountWith(
        flagValue: string | boolean,
        { cloud = true, region, ingestedEvent = false }: MountOptions = {}
    ): Promise<void> {
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ cloud, region } as PreflightStatus)
        await expectLogic(teamLogic).toFinishAllListeners()
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, ingested_event: ingestedEvent })
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.OAUTH_CONNECT_SETUP_STEP]: flagValue })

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

    it.each<[string, string | boolean, MountOptions, boolean, SetupStepArm | null]>([
        ['shows the reminder to the test arm', 'test', {}, true, 'test'],
        ["keeps today's page for the control arm", 'control', {}, false, 'control'],
        ["keeps today's page outside the experiment", false, {}, false, null],
        ["keeps today's page for a variant outside the experiment", 'holdout', {}, false, null],
        ['shows nothing on self-hosted', 'test', { cloud: false }, false, 'test'],
        ['hides the reminder once the project has events', 'test', { ingestedEvent: true }, false, 'test'],
    ])('%s', async (_, flagValue, options, expectedReminder, expectedArm) => {
        await mountWith(flagValue, options)

        expect(logic.values.showsSetupReminder).toBe(expectedReminder)
        expect(logic.values.setupStepArm).toBe(expectedArm)
        expect(experimentEvents()).toEqual([])
    })

    it.each<[string, Region, string | null]>([
        ['US Cloud', Region.US, 'US Cloud'],
        ['EU Cloud', Region.EU, 'EU Cloud'],
        ['no cloud for a dev instance', Region.DEV, null],
    ])('the prompt names %s, so hog logs in where the account is', async (_, region, expectedCloud) => {
        await mountWith('test', { region })

        const accountLines = logic.values.hogSetupPrompt.match(/My PostHog account is on [^.]+\./g)
        expect(accountLines).toEqual(expectedCloud ? [`My PostHog account is on ${expectedCloud}.`] : null)
    })

    it('reports the reminder once with the arm, and records no exposure, which the consent page owns', async () => {
        await mountWith('test')

        logic.actions.reportSetupReminderShown()
        logic.actions.reportSetupReminderShown()

        expect(experimentEvents()).toEqual([['onboarding welcome setup reminder shown', { variant: 'test' }]])
    })
})
