import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'
import { SendStep } from './SendStep'

jest.mock('lib/lemon-ui/LemonToast', () => ({ lemonToast: { success: jest.fn(), error: jest.fn() } }))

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
                '/api/projects/:team_id/workflow_email_sandbox/status/': {
                    integration_id: null,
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
        cleanup()
        logic.unmount()
    })

    it('sends the draft from the PostHog test sender to the signed-in person and reports the accepted test', async () => {
        testResult = { status: 'success', logs: [], nextActionId: null, execResult: { status: 'accepted' } }

        fireEvent.click(await screen.findByText('Send me a test'))
        await screen.findByText('Sent from the PostHog test sender.')

        expect(invocations).toHaveLength(1)
        expect(new URL(invocations[0].url).pathname).toMatch(/\/hog_flows\/new\/invocations\/$/)
        const { configuration, globals, current_action_id } = invocations[0].body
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
