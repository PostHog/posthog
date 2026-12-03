import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'
import { ContentStep } from './ContentStep'
import { SenderStep } from './SenderStep'

jest.mock('lib/lemon-ui/LemonToast', () => ({ lemonToast: { success: jest.fn(), error: jest.fn() } }))

const ADOPTABLE_TEST_SENDER = {
    integration_id: null,
    from_address: 'team-997@test-sender.example.com',
    display_name: 'Your team via PostHog',
    organization_blocked: false,
    adoption_enabled: true,
}

describe('SenderStep', () => {
    let logic: ReturnType<typeof transactionalEmailWizardLogic.build>
    let createdTemplates: Record<string, any>[]
    let makeTransactionalCalls: number
    let testSender: typeof ADOPTABLE_TEST_SENDER
    let emailSendingSuspended: boolean

    beforeEach(() => {
        createdTemplates = []
        makeTransactionalCalls = 0
        testSender = ADOPTABLE_TEST_SENDER
        emailSendingSuspended = false
        useMocks({
            get: {
                '/api/environments/:team_id/integrations/': { results: [] },
                '/api/projects/:team_id/workflow_email_sandbox/status/': () => [200, testSender],
                '/api/projects/:team_id/hog_flows/email_sending_suspension/': () => [
                    200,
                    { email_sending_suspended: emailSendingSuspended, email_sending_suspension_reason: '' },
                ],
            },
            post: {
                '/api/projects/:team_id/messaging_templates/': async ({ request }) => {
                    createdTemplates.push((await request.json()) as Record<string, any>)
                    return [201, { id: 'created-id' }]
                },
                '/api/projects/:team_id/messaging_templates/:id/make_transactional/': () => {
                    makeTransactionalCalls++
                    return [200, { id: 'created-id', transactional_hog_flow_id: 'flow-id' }]
                },
            },
        })
    })

    const openSenderStep = async (): Promise<void> => {
        initKeaTests()
        router.actions.push('/transactional/new')
        logic = transactionalEmailWizardLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.updateDraft({ name: 'Password reset' })
        logic.actions.setStep('sender')
        render(
            <Provider>
                <SenderStep />
            </Provider>
        )
        await screen.findByText('Set up a sending domain')
    }

    afterEach(() => {
        cleanup()
        logic?.unmount()
    })

    it('lets a project with no verified domain write the email on the PostHog test sender and save it for later', async () => {
        await openSenderStep()

        fireEvent.click(await screen.findByText('Use the PostHog test sender'))
        expect(logic.values.currentStepErrors).toEqual([])

        cleanup()
        render(
            <Provider>
                <ContentStep />
            </Provider>
        )
        expect(await screen.findByText('Once you verify a sending domain, this email can go to anyone.')).toBeVisible()
        expect(screen.queryByText('No email senders yet')).not.toBeInTheDocument()

        logic.actions.updateEmail({ subject: 'Reset your password', html: '<p>Reset it here.</p>' })
        await expectLogic(logic, () => logic.actions.createTransactionalEmail()).toFinishAllListeners()

        expect(createdTemplates).toEqual([expect.objectContaining({ name: 'Password reset' })])
        expect(createdTemplates[0].content.email.from ?? {}).not.toHaveProperty('integrationId')
        expect(makeTransactionalCalls).toBe(0)
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toEqual(
            '/transactional/library/templates/created-id'
        )
    })

    it.each([
        ['the organization cannot adopt it', { ...ADOPTABLE_TEST_SENDER, adoption_enabled: false }, false],
        ['email sending is suspended', ADOPTABLE_TEST_SENDER, true],
    ])('does not offer the PostHog test sender when %s', async (_, sender, suspended) => {
        testSender = sender
        emailSendingSuspended = suspended
        await openSenderStep()
        await expectLogic(logic).toFinishAllListeners()

        expect(screen.queryByText('Use the PostHog test sender')).not.toBeInTheDocument()
        expect(logic.values.currentStepErrors).toEqual(['Choose who the email comes from'])
    })
})
