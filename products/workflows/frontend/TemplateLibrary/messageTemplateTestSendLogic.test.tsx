import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider, useValues } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { TEST_SENDER_SENSITIVE_REASON } from '../Channels/testSenderOffer'
import { messageTemplateLogic } from './messageTemplateLogic'
import { messageTemplateTestSendLogic } from './messageTemplateTestSendLogic'
import { SendTestEmailModal } from './SendTestEmailModal'

jest.mock('lib/lemon-ui/LemonToast', () => ({
    lemonToast: {
        success: jest.fn(),
        warning: jest.fn(),
        error: jest.fn(),
    },
}))

const mockToast = require('lib/lemon-ui/LemonToast').lemonToast

const SAVED_TEMPLATE_ID = '0193a6f2-6b1e-7c3a-9d42-5e8f1a2b3c4d'
const CATEGORY_ID = '0193a6f2-8e31-7f52-9c24-7d0e1f2a3b4c'

describe('messageTemplateTestSendLogic', () => {
    let logic: ReturnType<typeof messageTemplateTestSendLogic.build>
    let templateLogic: ReturnType<typeof messageTemplateLogic.build>
    let capturedBody: any

    beforeEach(async () => {
        jest.clearAllMocks()
        capturedBody = null

        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': {
                    results: [
                        {
                            id: 4,
                            kind: 'email',
                            display_name: 'Unverified sender <unverified@example.com>',
                            config: { verified: false },
                        },
                        {
                            id: 5,
                            kind: 'email',
                            display_name: 'Sender <sender@example.com>',
                            config: { verified: true },
                        },
                        { id: 6, kind: 'slack', display_name: 'Slack' },
                        {
                            id: 7,
                            kind: 'email',
                            display_name: 'Security <security@example.com>',
                            config: { verified: true },
                        },
                    ],
                },
                '/api/projects/:team_id/workflow_email_sandbox/status/': {
                    integration_id: 42,
                    from_address: 'team-997@test-sender.example.com',
                    display_name: 'Your team via PostHog',
                    organization_blocked: false,
                    adoption_enabled: true,
                },
                '/api/projects/:team_id/hog_flows/email_sending_suspension/': {
                    email_sending_suspended: false,
                    email_sending_suspension_reason: '',
                },
            },
            post: {
                '/api/environments/:team_id/hog_flows/:id/invocations/': async ({ request }: { request: Request }) => {
                    capturedBody = await request.json()
                    return [200, { status: 'success', nextActionId: null }]
                },
            },
        })

        initKeaTests()

        templateLogic = messageTemplateLogic({ id: 'new' })
        templateLogic.mount()
        templateLogic.actions.setTemplateValue('content.email.subject', 'Welcome')

        logic = messageTemplateTestSendLogic({ id: 'new' })
        logic.mount()

        // The sender select defaults to the first email integration once it loads.
        await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
    })

    afterEach(() => {
        cleanup()
        logic?.unmount()
        templateLogic?.unmount()
    })

    it('prefills the recipient with the current user email when the modal opens', async () => {
        await expectLogic(logic, () => {
            logic.actions.setModalOpen(true)
        }).toMatchValues({ recipientEmail: 'john.doe@posthog.com' })
    })

    it('defaults the sender to the first verified email integration, excluding unverified and non-email kinds', async () => {
        await expectLogic(logic).toMatchValues({
            senderIntegrationId: 5,
            emailIntegrations: [expect.objectContaining({ id: 5 }), expect.objectContaining({ id: 7 })],
        })
    })

    it('sends a one-step synthetic workflow carrying the typed recipient and template content, stripping any cc/bcc', async () => {
        templateLogic.actions.setTemplateValue('content.email.from', {
            integrationId: 7,
            name: 'Security team',
            email: 'alerts@example.com',
        })
        templateLogic.actions.setTemplateValue('content.email.cc', 'observer@example.com')
        templateLogic.actions.setTemplateValue('content.email.bcc', 'archive@example.com')
        logic.actions.setRecipientEmail('recipient@example.com')

        await expectLogic(logic, () => {
            logic.actions.sendTestEmail()
        }).toDispatchActions(['sendTestEmailSuccess'])

        expect(capturedBody.mock_async_functions).toBe(false)
        expect(capturedBody.current_action_id).toBe('send_test_email')
        expect(capturedBody.configuration.actions.filter((a: any) => a.type === 'trigger')).toHaveLength(1)

        const emailAction = capturedBody.configuration.actions.find((a: any) => a.type === 'function_email')
        expect(emailAction.config.inputs.email.value).toMatchObject({
            subject: 'Welcome',
            to: { email: 'recipient@example.com', name: '' },
            // The test defaults to the template's own sender and keeps its custom name and address.
            from: { integrationId: 7, name: 'Security team', email: 'alerts@example.com' },
            cc: '',
            bcc: '',
        })

        expect(mockToast.success).toHaveBeenCalledWith('Test email sent to recipient@example.com')
        expect(logic.values.isModalOpen).toBe(false)
    })

    it.each([
        [
            'the worker declines the recipient',
            {
                status: 'success',
                emailSendResult: {
                    status: 'skipped',
                    reason: 'Skipping send: the domain "example.com" has no reachable mail servers, so this message would hard bounce.',
                },
            },
            'Skipping send: the domain "example.com" has no reachable mail servers, so this message would hard bounce.',
        ],
        [
            'the workflow skips the step',
            { status: 'skipped', logs: [{ message: 'Recipient has opted out.' }] },
            'Recipient has opted out.',
        ],
    ])('reports a skipped send as skipped when %s', async (_name, response, expectedReason) => {
        useMocks({
            post: {
                '/api/environments/:team_id/hog_flows/:id/invocations/': () => [200, response],
            },
        })

        logic.actions.setModalOpen(true)
        logic.actions.setRecipientEmail('someone@example.com')

        await expectLogic(logic, () => {
            logic.actions.sendTestEmail()
        }).toDispatchActions(['sendTestEmailSuccess'])

        expect(mockToast.warning).toHaveBeenCalledWith('Test email skipped, see details below')
        expect(mockToast.success).not.toHaveBeenCalled()
        expect(mockToast.error).not.toHaveBeenCalled()
        expect(logic.values.isModalOpen).toBe(true)
        expect(logic.values.testSendSkipReason).toBe(expectedReason)
    })

    it('keeps the modal open and surfaces the error when the send fails', async () => {
        useMocks({
            post: {
                '/api/environments/:team_id/hog_flows/:id/invocations/': () => [
                    200,
                    { status: 'error', errors: ['The selected email integration domain is not verified'] },
                ],
            },
        })

        logic.actions.setModalOpen(true)
        logic.actions.setRecipientEmail('recipient@example.com')

        await expectLogic(logic, () => {
            logic.actions.sendTestEmail()
        }).toDispatchActions(['sendTestEmailSuccess'])

        expect(mockToast.error).toHaveBeenCalledWith('Failed to send test email')
        expect(logic.values.isModalOpen).toBe(true)
        expect(logic.values.testSendResult?.errors).toEqual(['The selected email integration domain is not verified'])
    })

    it('disables sending until subject, body, recipient, and sender are all valid', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', '')
        await expectLogic(logic).toMatchValues({ sendDisabledReason: 'Add a subject first' })

        templateLogic.actions.setTemplateValue('content.email.subject', 'Welcome')
        templateLogic.actions.setTemplateValue('content.email.text', '')
        templateLogic.actions.setTemplateValue('content.email.html', '')
        await expectLogic(logic).toMatchValues({ sendDisabledReason: 'Add email content first' })

        templateLogic.actions.setTemplateValue('content.email.text', 'Hello!')
        logic.actions.setRecipientEmail('not-an-email')
        await expectLogic(logic).toMatchValues({ sendDisabledReason: 'Enter a valid email address' })

        logic.actions.setRecipientEmail('recipient@example.com')
        await expectLogic(logic).toMatchValues({ sendDisabledReason: undefined })
    })

    describe('with no verified sender', () => {
        const TemplatePageModal = (): JSX.Element => (
            <SendTestEmailModal id="new" isOpen={useValues(logic).isModalOpen} />
        )

        beforeEach(async () => {
            useMocks({
                get: { '/api/projects/:team_id/integrations/': { results: [] } },
                post: {
                    '/api/environments/:team_id/hog_flows/:id/invocations/': async ({
                        request,
                    }: {
                        request: Request
                    }) => {
                        capturedBody = await request.json()
                        return [200, { status: 'success', logs: [], execResult: { status: 'accepted' } }]
                    },
                },
            })
            integrationsLogic.actions.loadIntegrations()
            await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
            logic.actions.setModalOpen(true)
        })

        it('sends from the PostHog test sender and reports a template test', async () => {
            const events: { event: string; properties: unknown }[] = []
            jest.mocked(posthog.capture).mockImplementation((event, properties) => {
                events.push({ event, properties })
                return undefined
            })

            render(
                <Provider>
                    <TemplatePageModal />
                </Provider>
            )
            fireEvent.click(await screen.findByText('Send test email', { selector: 'button *' }))

            await expectLogic(logic).toDispatchActions(['sendTestEmailSuccess']).toFinishAllListeners()

            expect(capturedBody.mock_async_functions).toBe(false)
            expect(capturedBody.message_template_id).toBeUndefined()
            const testStep = capturedBody.configuration.actions.find(
                (a: any) => a.id === capturedBody.current_action_id
            )
            expect(testStep).toMatchObject({
                type: 'email_sandbox',
                config: { inputs: { email: { value: { subject: 'Welcome', to: { email: 'john.doe@posthog.com' } } } } },
            })
            expect(events.filter(({ event }) => event === 'workflows test email sent')).toEqual([
                {
                    event: 'workflows test email sent',
                    properties: { step_type: 'email_sandbox', sender_kind: 'sandbox', surface: 'message_template' },
                },
            ])
            await waitFor(() =>
                expect(screen.queryByText('Send test email', { selector: 'button *' })).not.toBeInTheDocument()
            )
        })

        it('shows a skipped result when the template turns sensitive while the test sends', async () => {
            let release = (): void => {}
            const held = new Promise<void>((resolve) => (release = resolve))
            useMocks({
                post: {
                    '/api/environments/:team_id/hog_flows/:id/invocations/': async ({
                        request,
                    }: {
                        request: Request
                    }) => {
                        capturedBody = await request.json()
                        await held
                        return [
                            200,
                            { status: 'success', logs: [], execResult: { status: 'skipped', reason: 'opted_out' } },
                        ]
                    },
                },
            })
            render(
                <Provider>
                    <TemplatePageModal />
                </Provider>
            )

            fireEvent.click(await screen.findByText('Send test email', { selector: 'button *' }))
            await waitFor(() => expect(capturedBody).not.toBeNull())
            templateLogic.actions.setTemplateValue('sensitive', true)
            release()

            expect(
                await screen.findByText('Not sent. The recipient opted out of this message category.')
            ).toBeInTheDocument()
            expect(logic.values.isModalOpen).toBe(true)
        })
    })

    describe('a saved template with no verified sender', () => {
        let savedLogic: ReturnType<typeof messageTemplateTestSendLogic.build>
        let savedTemplateLogic: ReturnType<typeof messageTemplateLogic.build>
        let serverTemplate: Record<string, any>
        let invocationResponse: () => unknown
        let releaseSetup = (): void => {}
        let setupRequests = 0

        const settingsSaveThatNeverAnswers = (): Promise<never> => new Promise(() => {})

        const SavedTemplateModal = (): JSX.Element => (
            <SendTestEmailModal id={SAVED_TEMPLATE_ID} isOpen={useValues(savedLogic).isModalOpen} />
        )

        const renderModal = (): void => {
            render(
                <Provider>
                    <SavedTemplateModal />
                </Provider>
            )
        }

        const clickSend = async (): Promise<void> => {
            renderModal()
            fireEvent.click(await screen.findByText('Send test email', { selector: 'button *' }))
        }

        const loadSavedTemplate = async (): Promise<void> => {
            savedTemplateLogic.actions.loadTemplate()
            await expectLogic(savedTemplateLogic).toDispatchActions(['loadTemplateSuccess'])
        }

        beforeEach(async () => {
            serverTemplate = {
                id: SAVED_TEMPLATE_ID,
                name: 'Reset password',
                sensitive: false,
                message_category: CATEGORY_ID,
                updated_at: '2026-01-01T00:00:00Z',
                content: { templating: 'liquid', email: { subject: 'Reset', text: 'Hi', html: '<p>Hi</p>' } },
            }
            invocationResponse = () => [200, { status: 'success', logs: [], execResult: { status: 'accepted' } }]
            const setupHeld = new Promise<void>((resolve) => (releaseSetup = resolve))
            setupRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/integrations/': { results: [] },
                    '/api/environments/:team_id/messaging_templates/:id/': () => [200, serverTemplate],
                    '/api/projects/:team_id/workflow_email_sandbox/status/': async () => {
                        setupRequests++
                        await setupHeld
                        return [
                            200,
                            {
                                integration_id: 42,
                                from_address: 'team-997@test-sender.example.com',
                                display_name: 'Your team via PostHog',
                                organization_blocked: false,
                                adoption_enabled: true,
                            },
                        ]
                    },
                },
                patch: { '/api/environments/:team_id/messaging_templates/:id/': settingsSaveThatNeverAnswers },
                post: {
                    '/api/environments/:team_id/hog_flows/:id/invocations/': async ({
                        request,
                    }: {
                        request: Request
                    }) => {
                        capturedBody = await request.json()
                        return invocationResponse()
                    },
                },
            })
            integrationsLogic.actions.loadIntegrations()
            await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
            savedTemplateLogic = messageTemplateLogic({ id: SAVED_TEMPLATE_ID })
            savedTemplateLogic.mount()
            await expectLogic(savedTemplateLogic).toDispatchActions(['loadTemplateSuccess'])
            savedLogic = messageTemplateTestSendLogic({ id: SAVED_TEMPLATE_ID })
            savedLogic.mount()
            savedLogic.actions.setModalOpen(true)
        })

        afterEach(() => {
            releaseSetup()
            savedLogic?.unmount()
            savedTemplateLogic?.unmount()
        })

        it('names the saved template so the server sends the test in its saved category', async () => {
            releaseSetup()
            await clickSend()
            await waitFor(() => expect(capturedBody).not.toBeNull())

            const testStep = capturedBody.configuration.actions.find(
                (a: any) => a.id === capturedBody.current_action_id
            )
            expect(capturedBody.message_template_id).toEqual(SAVED_TEMPLATE_ID)
            expect(testStep.type).toEqual('email_sandbox')
            expect(testStep.config.message_category_id).toBeUndefined()
            expect(testStep.config.message_category_type).toBeUndefined()
        })

        it('shows the server refusal of a retry after another tab protected the template', async () => {
            invocationResponse = () => [200, { status: 'success', logs: [], execResult: { status: 'skipped' } }]
            releaseSetup()
            await clickSend()
            expect(await screen.findByText(/Not sent\./)).toBeInTheDocument()

            invocationResponse = () => [
                400,
                { type: 'validation_error', attr: 'message_template_id', detail: TEST_SENDER_SENSITIVE_REASON },
            ]
            fireEvent.click(screen.getByText('Send test email', { selector: 'button *' }))

            await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith(TEST_SENDER_SENSITIVE_REASON))
            expect(screen.queryByText(/Not sent\./)).not.toBeInTheDocument()
            expect(savedLogic.values.isModalOpen).toBe(true)
        })

        it('does not offer the PostHog test sender for a protected template', async () => {
            serverTemplate.sensitive = true
            await loadSavedTemplate()
            renderModal()

            expect(await screen.findByText('No email senders configured yet')).toBeInTheDocument()
            expect(screen.queryByText('PostHog test sender')).not.toBeInTheDocument()
            expect(screen.getByText('Send test email', { selector: 'button *' }).closest('button')).toHaveAttribute(
                'aria-disabled',
                'true'
            )
        })

        it('sends nothing when the protect switch is still saving as the test sender gets ready', async () => {
            await clickSend()
            await waitFor(() => expect(setupRequests).toBe(1))
            savedTemplateLogic.actions.setSensitive(true)
            releaseSetup()

            await waitFor(() => expect(mockToast.error).toHaveBeenCalledWith(TEST_SENDER_SENSITIVE_REASON))
            expect(capturedBody).toBeNull()
        })
    })

    it('does not crash when a template has no email content, and disables sending', async () => {
        templateLogic.actions.setTemplateValue('content.email', undefined)

        await expectLogic(logic).toMatchValues({ sendDisabledReason: 'Add a subject first' })
    })
})
