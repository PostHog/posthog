import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { HogFlowApi, WorkflowEmailSandboxStatusApi } from 'products/workflows/frontend/generated/api.schemas'

import { sandboxSenderLogic } from '../../Channels/sandboxSenderLogic'
import { workflowsEmailSuspensionLogic } from '../../workflowsEmailSuspensionLogic'
import { broadcastTestSendLogic } from '../broadcastTestSendLogic'
import { DEFAULT_BROADCAST_EMAIL, broadcastWizardLogic } from '../broadcastWizardLogic'
import { BroadcastContentStep } from './BroadcastContentStep'

const ADOPTABLE: WorkflowEmailSandboxStatusApi = {
    integration_id: null,
    from_address: 'test@sandbox.example.com',
    display_name: 'Acme via PostHog',
    organization_blocked: false,
    adoption_enabled: true,
} as WorkflowEmailSandboxStatusApi
const VERIFIED_SENDER = { id: 3, kind: 'email', display_name: 'team@example.com', config: { verified: true } }
const TEST_EVENTS = ['workflows sandbox test sent', 'workflows test email sent']

describe('BroadcastContentStep', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/integrations': { results: [] },
                '/api/projects/:team_id/integrations': { results: [] },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    const renderStep = (): void => {
        render(
            <BindLogic logic={broadcastWizardLogic} props={{ id: 'new' }}>
                <BindLogic logic={broadcastTestSendLogic} props={{ id: 'new' }}>
                    <BroadcastContentStep />
                </BindLogic>
            </BindLogic>
        )
    }

    it.each([
        {
            trackingEnabled: true,
            sensitive: false,
            shown: /Connect clicks to sessions/,
            hidden: /Links stay as written/,
        },
        {
            trackingEnabled: false,
            sensitive: false,
            shown: /Links stay as written/,
            hidden: /Connect clicks to sessions/,
        },
        {
            trackingEnabled: true,
            sensitive: true,
            shown: /Track opens and link clicks/,
            hidden: /Connect clicks to sessions/,
        },
    ])(
        'with tracking $trackingEnabled and sensitive $sensitive shows $shown',
        async ({ trackingEnabled, sensitive, shown, hidden }) => {
            const wizard = broadcastWizardLogic({ id: 'new' })
            wizard.mount()
            wizard.actions.setEmailSettings({ trackingEnabled })
            if (sensitive) {
                wizard.actions.draftAutosaved({
                    id: 'broadcast-1',
                    status: 'draft',
                    actions: [{ id: 'email', type: 'function_email', config: { sensitive: true } }],
                } as unknown as HogFlowApi)
            }

            renderStep()

            expect(await screen.findByText(shown)).toBeInTheDocument()
            expect(screen.queryByText(hidden)).not.toBeInTheDocument()
        }
    )

    describe('with only the PostHog test sender', () => {
        let submitted: Record<string, any>[]
        let provisioned: number

        const boundary = ({
            senders = [] as object[],
            status = ADOPTABLE,
            suspended = false,
            execResult = { status: 'accepted' } as Record<string, unknown>,
        } = {}): Parameters<typeof useMocks>[0] => {
            submitted = []
            provisioned = 0
            return {
                get: {
                    '/api/environments/:team_id/integrations': { results: senders },
                    '/api/projects/:team_id/integrations': { results: senders },
                    '/api/projects/:team_id/workflow_email_sandbox/status/': status,
                    '/api/projects/:team_id/hog_flows/email_sending_suspension/': {
                        email_sending_suspended: suspended,
                        email_sending_suspension_reason: '',
                    },
                },
                post: {
                    '/api/projects/:team_id/workflow_email_sandbox/provision/': () => {
                        provisioned++
                        return [200, { integration_id: 41 }]
                    },
                    '/api/projects/:team_id/hog_flows/new/invocations': async ({ request }) => {
                        submitted.push((await request.json()) as Record<string, any>)
                        return [200, { status: 'success', logs: [], nextActionId: null, execResult }]
                    },
                },
            }
        }

        const openDraftFrom = (source: string): void => {
            userLogic.actions.loadUserSuccess(MOCK_DEFAULT_USER)
            const wizard = broadcastWizardLogic({ id: 'new' })
            wizard.mount()
            wizard.actions.prefillFromLink({ properties: [], source })
            wizard.actions.setEmail({
                ...DEFAULT_BROADCAST_EMAIL,
                subject: 'Thanks for answering',
                html: '<p>Hi {{ person.properties.name }}</p>',
                replyTo: 'support@example.com',
                cc: 'boss@example.com',
            })
            renderStep()
        }

        const capturedTestEvents = (): unknown[][] =>
            jest.mocked(posthog.capture).mock.calls.filter(([event]) => TEST_EVENTS.includes(event))

        it.each([
            {
                outcome: 'accepted',
                execResult: { status: 'accepted' },
                shown: /Sent from the PostHog test sender/,
                events: [
                    [
                        'workflows sandbox test sent',
                        { status: 'accepted', reason: null, surface: 'broadcast', source: 'survey_respondents' },
                    ],
                    [
                        'workflows test email sent',
                        {
                            step_type: 'email_sandbox',
                            sender_kind: 'sandbox',
                            surface: 'broadcast',
                            source: 'survey_respondents',
                        },
                    ],
                ],
            },
            {
                outcome: 'skipped',
                execResult: { status: 'skipped', reason: 'not_member' },
                shown: /only delivers to verified members of your organization/,
                events: [
                    [
                        'workflows sandbox test sent',
                        { status: 'skipped', reason: 'not_member', surface: 'broadcast', source: 'survey_respondents' },
                    ],
                ],
            },
        ])('sends the signed-in person a test and reports it when $outcome', async ({ execResult, shown, events }) => {
            useMocks(boundary({ execResult }))
            jest.mocked(posthog.capture).mockClear()
            openDraftFrom('survey_respondents')

            await userEvent.click(await screen.findByText('Send me a test'))

            expect(await screen.findByText(shown)).toBeInTheDocument()
            expect(provisioned).toBe(1)
            expect(submitted).toHaveLength(1)
            const [{ configuration, current_action_id }] = submitted
            expect(configuration.origin_product).toBeUndefined()
            expect(configuration.actions.find((action: any) => action.id === current_action_id)).toMatchObject({
                type: 'email_sandbox',
                config: {
                    inputs: {
                        email: {
                            templating: 'liquid',
                            value: {
                                to: { email: MOCK_DEFAULT_USER.email },
                                subject: 'Thanks for answering',
                                html: '<p>Hi {{ person.properties.name }}</p>',
                            },
                        },
                    },
                },
            })
            const step = configuration.actions.find((action: any) => action.id === current_action_id)
            expect(Object.keys(step.config)).toEqual(['inputs'])
            for (const ownOnly of ['from', 'replyTo', 'cc', 'bcc']) {
                expect(step.config.inputs.email.value).not.toHaveProperty(ownOnly)
            }
            expect(capturedTestEvents()).toEqual(events)
        })

        it.each([
            { case: 'a verified sender', senders: [VERIFIED_SENDER], status: ADOPTABLE, suspended: false },
            {
                case: 'a blocked organization',
                senders: [],
                status: { ...ADOPTABLE, organization_blocked: true },
                suspended: false,
            },
            { case: 'suspended sending', senders: [], status: ADOPTABLE, suspended: true },
        ])('offers no test sender test with $case', async ({ senders, status, suspended }) => {
            useMocks(boundary({ senders, status, suspended }))
            sandboxSenderLogic.mount()
            workflowsEmailSuspensionLogic.mount()
            openDraftFrom('cohort_persons_table')

            await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
            await expectLogic(sandboxSenderLogic).toDispatchActions(['loadSandboxStatusSuccess'])
            await expectLogic(workflowsEmailSuspensionLogic).toDispatchActions(['loadSuspensionStatusSuccess'])

            expect(await screen.findByText(/Track opens and link clicks/)).toBeInTheDocument()
            expect(screen.queryByText('Send me a test')).not.toBeInTheDocument()
            expect(provisioned).toBe(0)
        })
    })
})
