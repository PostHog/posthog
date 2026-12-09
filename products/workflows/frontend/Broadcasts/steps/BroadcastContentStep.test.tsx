import { MOCK_DEFAULT_PROJECT, MOCK_DEFAULT_USER } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { projectLogic } from 'scenes/projectLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { HogFlowApi, WorkflowEmailSandboxStatusApi } from 'products/workflows/frontend/generated/api.schemas'

import { FakeEmailDomainBackend } from '../../Channels/EmailDomain/__mocks__/fakeEmailDomainBackend'
import { sandboxSenderLogic } from '../../Channels/sandboxSenderLogic'
import { workflowsEmailSuspensionLogic } from '../../workflowsEmailSuspensionLogic'
import { broadcastTestSendLogic } from '../broadcastTestSendLogic'
import { saveEntrySource } from '../broadcastUsage'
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
const PARENT_PROJECT_ID = 9001
const SAVED_DRAFT = {
    id: 'broadcast-1',
    status: 'draft',
    actions: [],
    variables: [{ key: 'coupon', type: 'string', label: 'Coupon', default: 'WELCOME10' }],
}
const NEW_SENDER_ID = 42
const SENDER_EMAIL = 'hello@mail.acme.com'

const element = (attr: string): HTMLElement => {
    const found = document.querySelector<HTMLElement>(`[data-attr="${attr}"]`)
    if (!found) {
        throw new Error(`No element with data-attr ${attr} on the page`)
    }
    return found
}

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

    const renderStep = (id = 'new'): void => {
        render(
            <BindLogic logic={broadcastWizardLogic} props={{ id }}>
                <BindLogic logic={broadcastTestSendLogic} props={{ id }}>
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
        let statusReads: number
        let suspensionReads: number
        let provisionWorks: boolean
        let provisionGate: Promise<void>

        const boundary = ({
            senders = [] as object[],
            status = ADOPTABLE,
            suspended = false,
            execResult = { status: 'accepted' } as Record<string, unknown>,
        } = {}): Parameters<typeof useMocks>[0] => {
            submitted = []
            provisioned = 0
            statusReads = 0
            suspensionReads = 0
            provisionWorks = true
            provisionGate = Promise.resolve()
            return {
                get: {
                    '/api/environments/:team_id/integrations': { results: senders },
                    '/api/projects/:team_id/integrations': { results: senders },
                    '/api/projects/:team_id/hog_flows/broadcast-1/': SAVED_DRAFT,
                    '/api/projects/:team_id/workflow_email_sandbox/status/': () => {
                        statusReads++
                        return [200, status]
                    },
                    '/api/projects/:team_id/hog_flows/email_sending_suspension/': () => {
                        suspensionReads++
                        return [200, { email_sending_suspended: suspended, email_sending_suspension_reason: '' }]
                    },
                },
                patch: {
                    '/api/projects/:team_id/hog_flows/broadcast-1/': async ({ request }) => [
                        200,
                        { ...SAVED_DRAFT, ...((await request.json()) as object) },
                    ],
                },
                post: {
                    '/api/projects/:team_id/workflow_email_sandbox/provision/': async () => {
                        provisioned++
                        await provisionGate
                        return provisionWorks ? [200, { integration_id: 41 }] : [500, {}]
                    },
                    '/api/projects/:team_id/hog_flows/new/invocations': async ({ request }) => {
                        submitted.push((await request.json()) as Record<string, any>)
                        return [200, { status: 'success', logs: [], nextActionId: null, execResult }]
                    },
                },
            }
        }

        const EMAIL = {
            ...DEFAULT_BROADCAST_EMAIL,
            subject: 'Thanks for answering',
            html: '<p>Hi {{ person.properties.name }}</p>',
            replyTo: 'support@example.com',
            cc: 'boss@example.com',
        }

        const openDraftFrom = async (
            source: string,
            draft: 'new' | 'saved' = 'new',
            user = MOCK_DEFAULT_USER
        ): Promise<void> => {
            userLogic.actions.loadUserSuccess(user)
            if (draft === 'new') {
                const wizard = broadcastWizardLogic({ id: 'new' })
                wizard.mount()
                wizard.actions.prefillFromLink({ properties: [], source })
                wizard.actions.setEmail(EMAIL)
                renderStep()
                return
            }
            saveEntrySource(SAVED_DRAFT.id, source)
            const wizard = broadcastWizardLogic({ id: SAVED_DRAFT.id })
            wizard.mount()
            await expectLogic(wizard).toDispatchActions(['loadBroadcastSuccess'])
            wizard.actions.setEmail(EMAIL)
            renderStep(SAVED_DRAFT.id)
        }

        const capturedTestEvents = (): unknown[][] =>
            jest.mocked(posthog.capture).mock.calls.filter(([event]) => TEST_EVENTS.includes(event))

        it.each([
            {
                outcome: 'accepted',
                draft: 'new' as const,
                execResult: { status: 'accepted' },
                variables: {},
                shown: /Sent from the PostHog test sender/,
                domainPrompt: true,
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
                draft: 'new' as const,
                execResult: { status: 'skipped', reason: 'not_member' },
                variables: {},
                shown: /only delivers to verified members of your organization/,
                domainPrompt: false,
                events: [
                    [
                        'workflows sandbox test sent',
                        { status: 'skipped', reason: 'not_member', surface: 'broadcast', source: 'survey_respondents' },
                    ],
                ],
            },
            {
                outcome: 'accepted from a saved draft',
                draft: 'saved' as const,
                execResult: { status: 'accepted' },
                variables: { coupon: 'WELCOME10' },
                shown: /Sent from the PostHog test sender/,
                domainPrompt: true,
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
        ])(
            'sends the signed-in person a test and reports it when $outcome',
            async ({ draft, execResult, variables, shown, domainPrompt, events }) => {
                useMocks(boundary({ execResult }))
                jest.mocked(posthog.capture).mockClear()
                await openDraftFrom('survey_respondents', draft)

                await userEvent.click(await screen.findByText('Send me a test'))

                expect(await screen.findByText(shown)).toBeInTheDocument()
                expect(!!document.querySelector('[data-attr="broadcast-sandbox-test-set-up-domain"]')).toBe(
                    domainPrompt
                )
                expect(provisioned).toBe(1)
                expect(submitted).toHaveLength(1)
                const [{ configuration, current_action_id, globals }] = submitted
                expect(globals.variables).toEqual(variables)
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
            }
        )

        it.each([
            { case: 'no sender', seeded: false },
            { case: 'an unverified sender on the draft', seeded: true },
        ])('sets up the domain in place after a sent test with $case, keeping the draft', async ({ seeded }) => {
            const domains = new FakeEmailDomainBackend()
            domains.hostDnsAt('acme.com', 'cloudflare')
            const existing = seeded ? domains.addSender({ email: SENDER_EMAIL }) : null
            const listed = (): [number, object] => [
                200,
                { results: [NEW_SENDER_ID, NEW_SENDER_ID + 1].map((id) => domains.sender(id)).filter(Boolean) },
            ]
            useMocks(domains.mocks())
            useMocks(boundary())
            useMocks({
                get: {
                    '/api/environments/:team_id/integrations': listed,
                    '/api/projects/:team_id/integrations': listed,
                },
            })
            await openDraftFrom('survey_respondents')
            if (existing) {
                broadcastWizardLogic({ id: 'new' }).actions.setEmail({ ...EMAIL, from: { integrationId: existing.id } })
            }
            await userEvent.click(await screen.findByText('Send me a test'))
            await waitFor(() => element('broadcast-sandbox-test-set-up-domain'))
            fireEvent.click(element('broadcast-sandbox-test-set-up-domain'))

            const dnsRecordsShown = (): void => {
                expect(
                    document.querySelector(
                        '[data-attr="email-domain-records-added"], [data-attr="email-domain-auto-configure"]'
                    )
                ).toBeTruthy()
            }
            if (existing) {
                await waitFor(dnsRecordsShown)
            } else {
                await waitFor(() => element('email-domain-use-custom-domain'))
                fireEvent.change(document.getElementById('email-domain-another-domain') as HTMLInputElement, {
                    target: { value: 'acme.com' },
                })
                fireEvent.click(element('email-domain-use-custom-domain'))
                fireEvent.click(element('email-domain-continue'))
                await waitFor(dnsRecordsShown)
            }
            fireEvent.click(screen.getByLabelText('close'))

            expect(
                await screen.findByText(`${SENDER_EMAIL} is not verified yet.`, { exact: false })
            ).toBeInTheDocument()
            expect(domains.requestsTo('integration_create')).toHaveLength(existing ? 0 : 1)
            expect(broadcastWizardLogic({ id: 'new' }).values.email).toMatchObject({
                subject: EMAIL.subject,
                html: EMAIL.html,
            })
        })

        it('offers no test to an account address the template engine would rewrite', async () => {
            useMocks(boundary())
            await openDraftFrom('survey_respondents', 'new', {
                ...MOCK_DEFAULT_USER,
                email: "{{'teammate'|downcase}}@example.com",
            })

            const button = (await screen.findByText('Send me a test')).closest('button') as HTMLElement
            expect(button).toHaveAttribute('aria-disabled', 'true')
            await userEvent.click(button)

            expect(provisioned).toBe(0)
            expect(submitted).toHaveLength(0)
        })

        it.each([
            { case: 'a verified sender', senders: [VERIFIED_SENDER], childEnvironment: false },
            { case: 'no sender in a child environment', senders: [], childEnvironment: true },
        ])('reads no test sender status with $case', async ({ senders, childEnvironment }) => {
            useMocks(boundary({ senders }))
            if (childEnvironment) {
                projectLogic.actions.loadCurrentProjectSuccess({ ...MOCK_DEFAULT_PROJECT, id: PARENT_PROJECT_ID })
            }
            await openDraftFrom('cohort_persons_table')

            await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])

            expect(await screen.findByText(/Track opens and link clicks/)).toBeInTheDocument()
            expect(screen.queryByText('Send me a test')).not.toBeInTheDocument()
            expect(statusReads).toBe(0)
            expect(suspensionReads).toBe(0)
        })

        it('drops the sent banner once the email changes or a retry starts', async () => {
            useMocks(boundary())
            await openDraftFrom('survey_respondents')
            await userEvent.click(await screen.findByText('Send me a test'))
            expect(await screen.findByText(/Sent from the PostHog test sender/)).toBeInTheDocument()

            broadcastWizardLogic({ id: 'new' }).actions.setEmail({ ...EMAIL, subject: 'Thanks again' })
            await waitFor(() => expect(screen.queryByText(/Sent from the PostHog test sender/)).not.toBeInTheDocument())

            broadcastWizardLogic({ id: 'new' }).actions.setEmail(EMAIL)
            expect(await screen.findByText(/Sent from the PostHog test sender/)).toBeInTheDocument()
            provisionWorks = false
            let releaseProvision = (): void => {}
            provisionGate = new Promise((resolve) => {
                releaseProvision = resolve
            })
            await userEvent.click(screen.getByText('Send me a test'))
            await waitFor(() => expect(provisioned).toBe(2))
            expect(screen.queryByText(/Sent from the PostHog test sender/)).not.toBeInTheDocument()
            releaseProvision()
            await expectLogic(broadcastTestSendLogic({ id: 'new' })).toDispatchActions(['sendSandboxTestFailure'])
            expect(screen.queryByText(/Sent from the PostHog test sender/)).not.toBeInTheDocument()
            expect(submitted).toHaveLength(1)
        })

        it('sends the email as it was when the person clicked', async () => {
            useMocks(boundary())
            let releaseProvision = (): void => {}
            provisionGate = new Promise((resolve) => {
                releaseProvision = resolve
            })
            await openDraftFrom('survey_respondents')
            await userEvent.click(await screen.findByText('Send me a test'))
            await waitFor(() => expect(provisioned).toBe(1))

            broadcastWizardLogic({ id: 'new' }).actions.setEmail({ ...EMAIL, subject: 'Half-typed' })
            releaseProvision()

            await waitFor(() => expect(submitted).toHaveLength(1))
            const [{ configuration, current_action_id }] = submitted
            const step = configuration.actions.find((action: any) => action.id === current_action_id)
            expect(step.config.inputs.email.value.subject).toBe('Thanks for answering')
        })

        it.each([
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
            await openDraftFrom('cohort_persons_table')

            await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
            await expectLogic(sandboxSenderLogic).toDispatchActions(['loadSandboxStatusSuccess'])
            await expectLogic(workflowsEmailSuspensionLogic).toDispatchActions(['loadSuspensionStatusSuccess'])

            expect(await screen.findByText(/Track opens and link clicks/)).toBeInTheDocument()
            expect(screen.queryByText('Send me a test')).not.toBeInTheDocument()
            expect(provisioned).toBe(0)
        })
    })
})
