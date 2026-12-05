import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { IntegrationType, UserType } from '~/types'

import type { InboxOnboardingStateApi } from '../../generated/api.schemas'
import { INBOX_EVENTS } from '../inboxAnalytics'
import { inboxExistingOrgSlackBannerLogic } from './inboxExistingOrgSlackBannerLogic'
import { inboxSetupLogic } from './inboxSetupLogic'

const COMPLETED_AT = '2026-10-01T12:00:00Z'

function makeSlackIntegration(id: number, createdByUuid: string): IntegrationType {
    return {
        id,
        kind: 'slack',
        display_name: 'Acme Slack',
        config: { team: { id: 'T12345', name: 'Acme' } },
        created_at: COMPLETED_AT,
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

describe('inboxExistingOrgSlackBannerLogic', () => {
    let logic: ReturnType<typeof inboxExistingOrgSlackBannerLogic.build>
    let unmount: (() => void) | null = null
    let onboardingState: InboxOnboardingStateApi
    let integrationsResponse: () => [number, unknown]

    function mountLogic(flagValue?: string | boolean): void {
        userLogic.mount()
        featureFlagLogic.mount()
        if (flagValue !== undefined) {
            featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.SELF_DRIVING_SLACK_PROMPT_EXISTING], {
                [FEATURE_FLAGS.SELF_DRIVING_SLACK_PROMPT_EXISTING]: flagValue,
            })
        } else {
            featureFlagLogic.actions.setFeatureFlags([], {})
        }
        inboxSetupLogic.mount()
        logic = inboxExistingOrgSlackBannerLogic()
        unmount = logic.mount()
    }

    beforeEach(() => {
        window.localStorage.clear()
        initKeaTests()
        unmount = null
        onboardingState = {
            completed_at: COMPLETED_AT,
            draft: null,
            slack_prompt: null,
            existing_org_slack_prompt_eligible: true,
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
        await expectLogic(userLogic).toFinishAllListeners()
        await expectLogic(inboxSetupLogic).toFinishAllListeners()
        await expectLogic(integrationsLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()
    }

    it.each([
        ['ineligible project (not onboarded / enrolled / has Slack)', false, 'test', 'hidden', false],
        ['eligible control arm', true, 'control', 'hidden', true],
        ['eligible without flag assigned', true, undefined, 'hidden', true],
        ['eligible test arm', true, 'test', 'prompt', true],
    ] as const)(
        'handles eligibility, exposure, and state for %s',
        async (_label, eligible, flagValue, expectedState, expectsExposure) => {
            const getFlagSpy = jest.spyOn(posthog, 'getFeatureFlag')
            onboardingState = { ...onboardingState, existing_org_slack_prompt_eligible: eligible }
            mountLogic(flagValue)

            inboxSetupLogic.actions.loadSetup()
            await settle()

            expect(logic.values.bannerState).toBe(expectedState)
            const flagCalls = getFlagSpy.mock.calls.filter(
                ([flagKey]) => flagKey === FEATURE_FLAGS.SELF_DRIVING_SLACK_PROMPT_EXISTING
            )
            expect(flagCalls).toHaveLength(expectsExposure ? 1 : 0)
        }
    )

    it('dismisses per person in localStorage without hiding the banner for another teammate', async () => {
        const capture = jest.spyOn(posthog, 'capture')
        mountLogic('test')
        inboxSetupLogic.actions.loadSetup()
        await settle()

        expect(logic.values.bannerState).toBe('prompt')
        logic.actions.reportBannerViewed()
        logic.actions.reportBannerViewed()
        expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.SLACK_PROMPT_VIEWED)).toHaveLength(1)
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_VIEWED,
            expect.objectContaining({ surface: 'existing_org', inbox_client: 'cloud' }),
            undefined
        )

        logic.actions.dismiss()
        await settle()

        expect(logic.values.bannerState).toBe('hidden')
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_DISMISSED,
            expect.objectContaining({ surface: 'existing_org', prompt_state: 'prompt', inbox_client: 'cloud' }),
            undefined
        )

        // Remounting for the same user stays dismissed.
        unmount?.()
        logic = inboxExistingOrgSlackBannerLogic()
        unmount = logic.mount()
        await settle()
        expect(logic.values.bannerState).toBe('hidden')

        // Switching to a different user in the same org still sees the banner.
        const currentUser = userLogic.values.user
        userLogic.actions.loadUserSuccess({ ...(currentUser as UserType), uuid: 'other-teammate-uuid' })
        await settle()
        expect(logic.values.bannerState).toBe('prompt')
    })

    it('transitions through waiting, cancel, and connected states', async () => {
        const capture = jest.spyOn(posthog, 'capture')
        mountLogic('test')
        await expectLogic(userLogic).toFinishAllListeners()
        const currentUserUuid = userLogic.values.user?.uuid ?? 'current-user-uuid'

        inboxSetupLogic.actions.loadSetup()
        await settle()
        expect(logic.values.bannerState).toBe('prompt')

        logic.actions.clickConnectSlack()
        await settle()
        expect(logic.values.bannerState).toBe('waiting')
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_CONNECT_CLICKED,
            expect.objectContaining({ surface: 'existing_org', inbox_client: 'cloud' }),
            undefined
        )

        logic.actions.cancelWaiting()
        await settle()
        expect(logic.values.bannerState).toBe('prompt')

        logic.actions.clickConnectSlack()
        await settle()
        expect(logic.values.bannerState).toBe('waiting')

        onboardingState = { ...onboardingState, existing_org_slack_prompt_eligible: false }
        integrationsResponse = () => [
            200,
            { results: [makeSlackIntegration(77, currentUserUuid)], next: null, count: 1 },
        ]
        integrationsLogic.actions.loadIntegrations()
        await settle()

        expect(logic.values.bannerState).toBe('connected')
        expect(capture).toHaveBeenCalledWith(
            INBOX_EVENTS.SLACK_PROMPT_CONNECTED,
            expect.objectContaining({ surface: 'existing_org', inbox_client: 'cloud' }),
            undefined
        )

        // Closing the connected confirmation hides it without emitting a prompt dismissal event.
        logic.actions.dismiss()
        await settle()
        expect(logic.values.bannerState).toBe('hidden')
        expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.SLACK_PROMPT_DISMISSED)).toHaveLength(0)
    })

    it('shows error state when integrations fail to load and recovers on retry', async () => {
        integrationsResponse = () => [503, { detail: 'Unavailable' }]
        mountLogic('test')

        inboxSetupLogic.actions.loadSetup()
        await settle()

        expect(logic.values.bannerState).toBe('error')

        integrationsResponse = () => [200, { results: [], next: null, count: 0 }]
        logic.actions.retryLoadIntegrations()
        await settle()

        expect(logic.values.bannerState).toBe('prompt')
    })
})
