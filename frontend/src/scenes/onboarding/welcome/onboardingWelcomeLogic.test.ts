import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { teamLogic } from 'scenes/teamLogic'

import type { ConnectedAppApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { PreflightStatus, Region } from '~/types'

import { onboardingWelcomeLogic, signupConnectedApp } from './onboardingWelcomeLogic'

const CLAUDE: ConnectedAppApi = {
    id: 'claude',
    name: 'Claude',
    logo_uri: null,
    scopes: ['*'],
    authorized_at: '2026-11-30T10:00:00Z',
    is_verified: true,
    is_first_party: false,
    requires_access_confirmation: false,
    is_self_registered: true,
}
const CURSOR: ConnectedAppApi = { ...CLAUDE, id: 'cursor', name: 'Cursor', authorized_at: '2026-12-01T10:00:00Z' }
const WIZARD: ConnectedAppApi = {
    ...CLAUDE,
    id: 'wizard',
    name: 'PostHog Wizard',
    authorized_at: '2026-11-29T10:00:00Z',
    is_first_party: true,
    is_self_registered: false,
}

describe('onboardingWelcomeLogic', () => {
    const originalClipboard = navigator.clipboard
    let logic: ReturnType<typeof onboardingWelcomeLogic.build>
    let captured: [string, unknown][]
    let clipboard: string[]
    let firstEventSent: boolean
    let teamRequests: number

    async function mountWith({
        region,
        fakeTimers = false,
    }: { region?: Region; fakeTimers?: boolean } = {}): Promise<void> {
        await expectLogic(preflightLogic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ cloud: true, region } as PreflightStatus)
        await expectLogic(teamLogic).toFinishAllListeners()
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, ingested_event: false })

        if (fakeTimers) {
            jest.useFakeTimers()
        }
        logic = onboardingWelcomeLogic()
        logic.mount()
    }

    beforeEach(() => {
        firstEventSent = false
        teamRequests = 0
        useMocks({
            get: {
                '/api/oauth/connected-apps/': [CLAUDE],
                '/api/projects/:team_id/': () => {
                    teamRequests++
                    return [200, { ...MOCK_DEFAULT_TEAM, ingested_event: firstEventSent }]
                },
            },
        })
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
    })

    afterEach(() => {
        logic?.unmount()
        jest.useRealTimers()
        jest.restoreAllMocks()
        Object.defineProperty(navigator, 'clipboard', { value: originalClipboard, configurable: true })
    })

    it.each<[string, ConnectedAppApi[], string | null]>([
        ['names the first app the person authorized', [CURSOR, CLAUDE], 'Claude'],
        ["skips PostHog's own apps", [WIZARD, CURSOR], 'Cursor'],
        ['names no app when only PostHog apps are connected', [WIZARD], null],
    ])('%s', (_, connectedApps, expectedName) => {
        expect(signupConnectedApp(connectedApps)?.name ?? null).toBe(expectedName)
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

    it('shows the first event once it arrives, then stops reloading the team', async () => {
        await mountWith({ fakeTimers: true })

        firstEventSent = true
        await jest.advanceTimersByTimeAsync(5000)
        expect(logic.values.hasFirstEvent).toBe(true)

        const requestsAfterFirstEvent = teamRequests
        await jest.advanceTimersByTimeAsync(30_000)
        expect(teamRequests).toBe(requestsAfterFirstEvent)
    })

    it.each<[string, (actions: typeof logic.actions) => void, [string, unknown], string[]]>([
        [
            'copying the setup prompt',
            (actions) => actions.copyHogSetupPrompt(),
            ['onboarding welcome install copied', { copied: 'prompt' }],
            ['PROMPT'],
        ],
        [
            'copying a question',
            (actions) => actions.copyQuestion('top_pages', 'Which pages get the most views?'),
            ['onboarding welcome question copied', { question: 'top_pages' }],
            ['Which pages get the most views?'],
        ],
        [
            'opening the website builder guides',
            (actions) => actions.reportSiteBuilderGuidesOpened(),
            ['onboarding welcome site builder guides opened', undefined],
            [],
        ],
    ])('reports %s', async (_, act, expectedEvent, expectedClipboard) => {
        await mountWith()

        act(logic.actions)

        expect(captured.filter(([event]) => event.startsWith('onboarding welcome'))).toEqual([expectedEvent])
        expect(clipboard).toEqual(
            expectedClipboard.map((text) => (text === 'PROMPT' ? logic.values.hogSetupPrompt : text))
        )
    })
})
