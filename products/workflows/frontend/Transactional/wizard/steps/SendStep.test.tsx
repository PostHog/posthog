import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { EditorRef, emailTemplaterLogic } from 'scenes/hog-functions/email-templater/emailTemplaterLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { TEST_SENDER_SENSITIVE_REASON } from '../../../Channels/testSenderOffer'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'
import { NameStep } from './NameStep'
import { SendStep } from './SendStep'

const { ToastContainer, toast } = jest.requireActual('react-toastify')

const TEST_SENDER_STATUS = {
    integration_id: null,
    from_address: 'team-997@test-sender.example.com',
    display_name: 'Your team via PostHog',
    organization_blocked: false,
    adoption_enabled: true,
}

describe('SendStep', () => {
    let logic: ReturnType<typeof transactionalEmailWizardLogic.build>
    let invocations: { url: string; body: Record<string, any> }[]
    let testResult: Record<string, any>
    let events: { event: string; properties: unknown }[]

    beforeEach(async () => {
        invocations = []
        events = []
        jest.mocked(posthog.capture).mockImplementation((event, properties) => {
            if (event.startsWith('workflows')) {
                events.push({ event, properties })
            }
            return undefined
        })
        useMocks({
            get: {
                '/api/environments/:team_id/integrations/': { results: [] },
                '/api/projects/:team_id/workflow_email_sandbox/status/': TEST_SENDER_STATUS,
                '/api/projects/:team_id/hog_flows/email_sending_suspension/': {
                    email_sending_suspended: false,
                    email_sending_suspension_reason: '',
                },
            },
            post: {
                '/api/projects/:team_id/workflow_email_sandbox/provision/': { integration_id: 42 },
                '/api/environments/:team_id/hog_flows/:id/invocations/': async ({ request }) => {
                    invocations.push({ url: request.url, body: (await request.json()) as Record<string, any> })
                    return [200, testResult]
                },
            },
        })
        initKeaTests()
        router.actions.push('/transactional/new')
        logic = transactionalEmailWizardLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.updateDraft({ name: 'Password reset' })
        logic.actions.chooseTestSender()
        logic.actions.updateEmail({
            subject: 'Reset your password, {{ variables.first_name }}',
            html: '<p>Hi {{ variables.first_name }}</p>',
            cc: 'observer@example.com',
        })
        logic.actions.setStep('send')
        render(
            <Provider>
                <SendStep />
            </Provider>
        )
    })

    afterEach(() => {
        jest.useRealTimers()
        cleanup()
        toast.dismiss()
        logic.unmount()
    })

    it('sends the draft from the PostHog test sender to the signed-in person and reports the accepted test', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }

        fireEvent.click(await screen.findByText('Send me a test'))
        await screen.findByText('Sent from the PostHog test sender.')

        expect(invocations).toHaveLength(1)
        expect(new URL(invocations[0].url).pathname).toMatch(/\/hog_flows\/new\/invocations\/$/)
        const { configuration, globals, current_action_id, mock_async_functions } = invocations[0].body
        expect(mock_async_functions).toBe(false)
        expect(configuration.origin_product ?? null).toBeNull()
        const sandboxStep = configuration.actions.find((action: any) => action.id === current_action_id)
        expect(sandboxStep).toMatchObject({
            type: 'email_sandbox',
            config: {
                inputs: {
                    email: {
                        templating: 'liquid',
                        value: {
                            subject: 'Reset your password, {{ variables.first_name }}',
                            to: { email: 'john.doe@posthog.com' },
                        },
                    },
                },
            },
        })
        expect(sandboxStep.config.message_category_type).toEqual('transactional')
        expect(sandboxStep.config.inputs.email.value).not.toHaveProperty('cc')
        expect(globals.variables).toEqual({ first_name: expect.any(String) })
        expect(events).toEqual([
            { event: 'workflows sandbox sender provisioned', properties: { surface: 'transactional_test' } },
            {
                event: 'workflows sandbox test sent',
                properties: { status: 'accepted', reason: null, surface: 'transactional_wizard' },
            },
            {
                event: 'workflows test email sent',
                properties: { step_type: 'email_sandbox', sender_kind: 'sandbox', surface: 'transactional_wizard' },
            },
        ])
    })

    it('hides the earlier result when a retry fails', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }
        fireEvent.click(await screen.findByText('Send me a test'))
        await screen.findByText('Sent from the PostHog test sender.')

        useMocks({
            post: { '/api/environments/:team_id/hog_flows/:id/invocations/': () => [500, { detail: 'Server error' }] },
        })
        await expectLogic(logic, () => {
            fireEvent.click(screen.getByText('Send me a test'))
        }).toDispatchActions(['sendTestEmailFailure'])

        expect(screen.queryByText('Sent from the PostHog test sender.')).not.toBeInTheDocument()
    })

    it('hides the result once the email changes after the test', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }
        fireEvent.click(await screen.findByText('Send me a test'))
        await screen.findByText('Sent from the PostHog test sender.')

        logic.actions.updateDraft({ email: { ...logic.values.draft.email, subject: 'Reset your password now' } })

        await waitFor(() => expect(screen.queryByText('Sent from the PostHog test sender.')).not.toBeInTheDocument())
    })

    it('does not show a result for an email that changed while its test was sending', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }
        let release = (): void => {}
        const held = new Promise<void>((resolve) => (release = resolve))
        useMocks({
            post: {
                '/api/environments/:team_id/hog_flows/:id/invocations/': async ({ request }) => {
                    invocations.push({ url: request.url, body: (await request.json()) as Record<string, any> })
                    await held
                    return [200, testResult]
                },
            },
        })

        fireEvent.click(await screen.findByText('Send me a test'))
        await waitFor(() => expect(invocations).toHaveLength(1))
        logic.actions.updateDraft({ email: { ...logic.values.draft.email, subject: 'Reset your password now' } })
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(screen.queryByText('Sent from the PostHog test sender.')).not.toBeInTheDocument()
    })

    it('sends nothing when the email is marked sensitive right after the click', async () => {
        fireEvent.click(await screen.findByText('Send me a test'))
        logic.actions.updateDraft({ sensitive: true })
        await expectLogic(logic).toFinishAllListeners()

        expect(invocations).toEqual([])
    })

    it.each([
        { then: 'stays in the wizard', leaveAndReopen: false, shownReason: TEST_SENDER_SENSITIVE_REASON },
        { then: 'leaves and reopens the wizard', leaveAndReopen: true, shownReason: null },
    ])(
        'sends nothing when the email is marked sensitive while the test sender is being set up and the person $then',
        async ({ leaveAndReopen, shownReason }) => {
            let release = (): void => {}
            const held = new Promise<void>((resolve) => (release = resolve))
            let statusRequests = 0
            useMocks({
                get: {
                    '/api/projects/:team_id/workflow_email_sandbox/status/': async () => {
                        statusRequests++
                        await held
                        return [200, TEST_SENDER_STATUS]
                    },
                },
            })
            const { container } = render(
                <Provider>
                    <ToastContainer />
                    <NameStep />
                </Provider>
            )

            fireEvent.click(await screen.findByText('Send me a test'))
            await waitFor(() => expect(statusRequests).toBe(1))
            fireEvent.click(screen.getByRole('switch'))
            if (leaveAndReopen) {
                cleanup()
                logic.unmount()
                logic.mount()
            }
            release()
            await expectLogic(logic).toFinishAllListeners()

            expect(invocations).toEqual([])
            if (shownReason) {
                expect(
                    await within(container.querySelector<HTMLElement>('.Toastify')!).findByText(shownReason)
                ).toBeInTheDocument()
            }
        }
    )

    it("keeps a reopened wizard's test running when the closed wizard's test ends", async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }
        const heldSends: (() => void)[] = []
        useMocks({
            post: {
                '/api/environments/:team_id/hog_flows/:id/invocations/': async ({ request }) => {
                    invocations.push({ url: request.url, body: (await request.json()) as Record<string, any> })
                    if (invocations.length <= 2) {
                        await new Promise<void>((resolve) => heldSends.push(resolve))
                    }
                    return [200, testResult]
                },
            },
        })
        fireEvent.click(await screen.findByText('Send me a test'))
        await waitFor(() => expect(invocations).toHaveLength(1))

        cleanup()
        logic.unmount()
        logic.mount()
        logic.actions.updateDraft({ name: 'Password reset' })
        logic.actions.chooseTestSender()
        logic.actions.updateEmail({ subject: 'Reset your password', html: '<p>Hi</p>' })
        logic.actions.setStep('send')
        render(
            <Provider>
                <SendStep />
            </Provider>
        )
        fireEvent.click(await screen.findByText('Send me a test'))
        await waitFor(() => expect(invocations).toHaveLength(2))
        heldSends[0]()
        await waitFor(() =>
            expect(events).toContainEqual(expect.objectContaining({ event: 'workflows test email sent' }))
        )
        await act(async () => {})
        fireEvent.click(screen.getByText('Send me a test'))
        heldSends[1]()
        await expectLogic(logic).toFinishAllListeners()

        expect(invocations).toHaveLength(2)
    })

    it('takes the person back to the content step instead of testing an email without a subject', async () => {
        logic.actions.updateDraft({ email: { ...logic.values.draft.email, subject: '' } })

        fireEvent.click(await screen.findByText('Send me a test'))
        await expectLogic(logic).toFinishAllListeners()

        expect(invocations).toEqual([])
        expect(events).toEqual([])
        expect(logic.values.currentStep).toEqual('content')
    })

    it('sends the edit the email editor has not handed over yet', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }
        const editorListeners: Record<string, () => void> = {}
        let editorHtml = '<p>Hi {{ variables.first_name }}</p>'
        const templater = emailTemplaterLogic({
            value: logic.values.draft.email,
            onChange: (email) => logic.actions.updateDraft({ email }),
            type: 'native_email_template',
            layout: 'inline',
        })
        templater.mount()
        templater.actions.setEmailEditorRef({
            editor: {
                loadDesign: jest.fn(),
                registerProvider: jest.fn(),
                registerCallback: jest.fn(),
                addEventListener: (event: string, callback: () => void) => {
                    editorListeners[event] = callback
                },
                exportHtml: (callback: (data: any) => void) =>
                    callback({ html: editorHtml, design: { body: { id: editorHtml, rows: [] } } }),
                exportPlainText: (callback: (data: any) => void) => callback({ text: editorHtml }),
            },
        } as unknown as EditorRef)
        templater.actions.onEmailEditorReady()
        editorListeners['design:loaded']?.()
        await expectLogic(templater).toFinishAllListeners()

        jest.useFakeTimers({ advanceTimers: true })
        editorHtml = '<p>Hello {{ variables.first_name }}</p>'
        editorListeners['design:updated']()
        fireEvent.click(await screen.findByText('Send me a test'))
        await waitFor(() => expect(invocations).toHaveLength(1))

        const { configuration, current_action_id } = invocations[0].body
        const sandboxStep = configuration.actions.find((action: any) => action.id === current_action_id)
        expect(sandboxStep.config.inputs.email.value.html).toEqual('<p>Hello {{ variables.first_name }}</p>')
        templater.unmount()
    })

    it('shows why the PostHog test sender skipped the test and reports no test sent', async () => {
        testResult = {
            status: 'success',
            logs: [],
            nextActionId: null,
            execResult: { status: 'skipped', reason: 'not_member' },
        }

        fireEvent.click(await screen.findByText('Send me a test'))

        await screen.findByText(
            'Not sent. The PostHog test sender only delivers to verified members of your organization.'
        )
        expect(events.filter(({ event }) => event !== 'workflows sandbox sender provisioned')).toEqual([
            {
                event: 'workflows sandbox test sent',
                properties: { status: 'skipped', reason: 'not_member', surface: 'transactional_wizard' },
            },
        ])
    })
})
