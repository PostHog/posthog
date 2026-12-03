import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { IntegrationType } from '~/types'

import type { InboxOnboardingStateApi } from '../../generated/api.schemas'
import { INBOX_EVENTS } from '../inboxAnalytics'
import { inboxActivationSlackPromptLogic } from './inboxActivationSlackPromptLogic'
import { inboxSetupLogic } from './inboxSetupLogic'

const ACTIVATED_AT = '2026-10-14T12:00:00Z'

function makeSlackIntegration(id: number, createdByUuid: string): IntegrationType {
    return {
        id,
        kind: 'slack',
        display_name: 'Acme Slack',
        config: { team: { id: 'T12345', name: 'Acme' } },
        created_at: ACTIVATED_AT,
        created_by: {
            id: 1,
            uuid: createdByUuid,
            distinct_id: createdByUuid,
            first_name: 'Test',
            email: 'test@example.com',
        },
        icon_url: '',
    }
}

describe('inboxActivationSlackPromptLogic', () => {
    let logic: ReturnType<typeof inboxActivationSlackPromptLogic.build>
    let unmount: (() => void) | null = null
    let onboardingState: InboxOnboardingStateApi
    let integrationsResponse: () => [number, unknown]

    function mountLogic(): void {
        userLogic.mount()
        inboxSetupLogic.mount()
        logic = inboxActivationSlackPromptLogic()
        unmount = logic.mount()
    }

    beforeEach(() => {
        window.localStorage.clear()
        initKeaTests()
        unmount = null
        onboardingState = {
            completed_at: ACTIVATED_AT,
            draft: null,
            slack_prompt: {
                show_prompt: true,
            },
        }
        integrationsResponse = () => [200, { results: [], next: null, count: 0 }]
        useMocks({
            get: {
                '/api/projects/:id/signals/onboarding/': () => [200, onboardingState],
                '/api/projects/:id/integrations/': () => integrationsResponse(),
                '/api/projects/:id/signals/scout/configs/': [],
                '/api/projects/:id/signals/scout/suggestions/': {
                    status: 'empty',
                    generated_at: null,
                    model: '',
                    fleet_snapshot: [],
                    items: [],
                },
            },
        })
    })

    afterEach(() => {
        unmount?.()
        window.localStorage.clear()
        jest.restoreAllMocks()
    })

    async function settle(): Promise<void> {
        await expectLogic(inboxSetupLogic).toFinishAllListeners()
        await expectLogic(integrationsLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()
    }

    it.each([
        ['unenrolled (null slack_prompt)', null, [], 'hidden'],
        ['already connected on backend', { show_prompt: false }, [], 'hidden'],
        ['slack integration already loaded', { show_prompt: true }, [makeSlackIntegration(10, 'other-user')], 'hidden'],
        ['test arm without Slack', { show_prompt: true }, [], 'prompt'],
    ] as const)('resolves promptState for %s', async (_label, slackPrompt, integrations, expected) => {
        onboardingState = { ...onboardingState, slack_prompt: slackPrompt }
        integrationsResponse = () => [200, { results: integrations, next: null, count: integrations.length }]
        mountLogic()

        inboxSetupLogic.actions.loadSetup()
        await settle()

        expect(logic.values.promptState).toBe(expected)
    })

    it('emits viewed once per team and returns to prompt when waiting is cancelled', async () => {
        const capture = jest.spyOn(posthog, 'capture')
        mountLogic()
        inboxSetupLogic.actions.loadSetup()
        await settle()

        expect(logic.values.promptState).toBe('prompt')
        logic.actions.reportPromptViewed()
        logic.actions.reportPromptViewed()
        expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.SLACK_PROMPT_VIEWED)).toHaveLength(1)
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_VIEWED,
            expect.objectContaining({ surface: 'onboarding', inbox_client: 'cloud' }),
            undefined
        )

        logic.actions.clickConnectSlack()
        await settle()
        expect(logic.values.promptState).toBe('waiting')

        logic.actions.cancelWaiting()
        await settle()
        expect(logic.values.promptState).toBe('prompt')
    })

    it('transitions through waiting and connected when Slack OAuth completes', async () => {
        const capture = jest.spyOn(posthog, 'capture')
        mountLogic()
        await expectLogic(userLogic).toFinishAllListeners()
        const currentUserUuid = userLogic.values.user?.uuid ?? 'current-user-uuid'

        inboxSetupLogic.actions.loadSetup()
        await settle()
        expect(logic.values.promptState).toBe('prompt')

        logic.actions.clickConnectSlack()
        await settle()
        expect(logic.values.promptState).toBe('waiting')
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_CONNECT_CLICKED,
            expect.objectContaining({ surface: 'onboarding', inbox_client: 'cloud' }),
            undefined
        )

        onboardingState = {
            ...onboardingState,
            slack_prompt: { show_prompt: false },
        }
        integrationsResponse = () => [
            200,
            { results: [makeSlackIntegration(42, currentUserUuid)], next: null, count: 1 },
        ]
        integrationsLogic.actions.loadIntegrations()
        await settle()

        expect(logic.values.promptState).toBe('connected')
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_CONNECTED,
            expect.objectContaining({ surface: 'onboarding', inbox_client: 'cloud' }),
            undefined
        )
    })

    it('shows error state when integrations fail to load and recovers on retry', async () => {
        integrationsResponse = () => [503, { detail: 'Unavailable' }]
        mountLogic()

        inboxSetupLogic.actions.loadSetup()
        await settle()

        expect(logic.values.promptState).toBe('error')

        integrationsResponse = () => [200, { results: [], next: null, count: 0 }]
        logic.actions.retryLoadIntegrations()
        await settle()

        expect(logic.values.promptState).toBe('prompt')
    })
})
