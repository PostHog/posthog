import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { IntegrationType } from '~/types'

import { TEST_SENDER_SENSITIVE_REASON } from '../../../Channels/testSenderOffer'
import { TransactionalEmailWizard } from '../TransactionalEmailWizard'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'

jest.mock('lib/lemon-ui/LemonToast', () => ({ lemonToast: { success: jest.fn(), error: jest.fn() } }))

const ADOPTABLE_TEST_SENDER = {
    integration_id: null,
    from_address: 'team-997@test-sender.example.com',
    display_name: 'Your team via PostHog',
    organization_blocked: false,
    adoption_enabled: true,
}

const UNVERIFIED_SENDER = {
    id: 7,
    kind: 'email',
    display_name: 'mail.example.com',
    config: { email: 'hello@mail.example.com', verified: false },
}

type Reply = [number, unknown]

describe('the transactional email wizard without a verified sender', () => {
    let logic: ReturnType<typeof transactionalEmailWizardLogic.build>
    let createdTemplates: Record<string, any>[]
    let makeTransactionalCalls: number
    let integrationsReply: () => Reply
    let sandboxStatusReply: () => Reply
    let suspensionStatusReply: () => Reply
    let emailSendingSuspended: boolean
    let inSecondEnvironment: boolean

    beforeEach(() => {
        createdTemplates = []
        makeTransactionalCalls = 0
        integrationsReply = () => [200, { results: [UNVERIFIED_SENDER] }]
        sandboxStatusReply = () => [200, ADOPTABLE_TEST_SENDER]
        emailSendingSuspended = false
        inSecondEnvironment = false
        suspensionStatusReply = () => [
            200,
            { email_sending_suspended: emailSendingSuspended, email_sending_suspension_reason: '' },
        ]
        useMocks({
            get: {
                '/api/environments/:team_id/integrations/': () => integrationsReply(),
                '/api/projects/:team_id/workflow_email_sandbox/status/': () => sandboxStatusReply(),
                '/api/projects/:team_id/hog_flows/email_sending_suspension/': () => suspensionStatusReply(),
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
        initKeaTests(
            true,
            inSecondEnvironment ? { ...MOCK_DEFAULT_TEAM, id: MOCK_DEFAULT_TEAM.id + 1 } : MOCK_DEFAULT_TEAM
        )
        router.actions.push('/transactional/new')
        logic = transactionalEmailWizardLogic()
        logic.mount()
        render(
            <Provider>
                <TransactionalEmailWizard />
            </Provider>
        )
        await expectLogic(logic).toFinishAllListeners()
        fireEvent.change(screen.getByTestId('transactional-email-wizard-name'), { target: { value: 'Password reset' } })
        fireEvent.click(screen.getByTestId('transactional-email-wizard-next'))
        await screen.findByText('Set up a sending domain')
    }

    const nextButton = (): HTMLElement => screen.getByTestId('transactional-email-wizard-next')

    afterEach(() => {
        cleanup()
        logic?.unmount()
    })

    it.each<[string, () => void]>([
        ['', () => {}],
        [
            ' when the picked sender verifies while the save waits on the editor',
            () =>
                integrationsLogic.actions.loadIntegrationsSuccess([
                    { ...UNVERIFIED_SENDER, config: { ...UNVERIFIED_SENDER.config, verified: true } },
                ] as IntegrationType[]),
        ],
    ])(
        'writes the email on the PostHog test sender and makes it transactional without a sender%s',
        async (_, duringSave) => {
            await openSenderStep()
            logic.actions.updateEmail({ from: { integrationId: UNVERIFIED_SENDER.id } })

            fireEvent.click(await screen.findByText('Use the PostHog test sender'))
            expect(nextButton()).not.toHaveAttribute('aria-disabled', 'true')
            fireEvent.click(nextButton())

            expect(await screen.findByText('Once you verify a sending domain, this email moves to it.')).toBeVisible()
            expect(screen.queryByText('No email senders yet')).not.toBeInTheDocument()

            // The email editor is a third-party iframe, so the content arrives as the editor would report it.
            logic.actions.updateEmail({ subject: 'Reset your password', html: '<p>Reset it here.</p>' })
            await waitFor(() => expect(nextButton()).not.toHaveAttribute('aria-disabled', 'true'))
            fireEvent.click(nextButton())
            fireEvent.click(await screen.findByText('Create transactional email'))
            duringSave()

            await waitFor(() =>
                expect(removeProjectIdIfPresent(router.values.location.pathname)).toEqual(
                    '/transactional/library/templates/created-id'
                )
            )
            expect(createdTemplates).toEqual([expect.objectContaining({ name: 'Password reset' })])
            expect(createdTemplates[0].content.email).toMatchObject({
                subject: 'Reset your password',
                html: '<p>Reset it here.</p>',
            })
            expect(createdTemplates[0].content.email.from).toEqual({})
            expect(makeTransactionalCalls).toBe(1)
        }
    )

    it('blocks a sensitive email on the PostHog test sender, because the server would refuse it', async () => {
        await openSenderStep()
        logic.actions.updateDraft({ sensitive: true })

        fireEvent.click(await screen.findByText('Use the PostHog test sender'))

        expect(nextButton()).toHaveAttribute('aria-disabled', 'true')
        expect(await screen.findByText(TEST_SENDER_SENSITIVE_REASON, { exact: false })).toBeVisible()
    })

    it.each<[string, () => void]>([
        [
            'the organization cannot adopt it',
            () => {
                sandboxStatusReply = () => [200, { ...ADOPTABLE_TEST_SENDER, adoption_enabled: false }]
            },
        ],
        ['email sending is suspended', () => (emailSendingSuspended = true)],
        ['the senders could not be loaded', () => (integrationsReply = () => [500, { detail: 'Server error' }])],
        ["the environment is not the project's first one", () => (inSecondEnvironment = true)],
    ])('does not offer the PostHog test sender when %s', async (_, setUp) => {
        setUp()
        await openSenderStep()
        await expectLogic(logic).toFinishAllListeners()

        expect(screen.queryByText('Use the PostHog test sender')).not.toBeInTheDocument()
        expect(nextButton()).toHaveAttribute('aria-disabled', 'true')
    })

    it.each([
        {
            failed: 'test sender status',
            fail: () => {
                sandboxStatusReply = () => [500, { detail: 'Server error' }]
            },
            recover: () => {
                sandboxStatusReply = () => [200, ADOPTABLE_TEST_SENDER]
            },
        },
        {
            failed: 'sending suspension status',
            fail: () => {
                suspensionStatusReply = () => [500, { detail: 'Server error' }]
            },
            recover: () => {
                suspensionStatusReply = () => [
                    200,
                    { email_sending_suspended: false, email_sending_suspension_reason: '' },
                ]
            },
        },
    ])(
        'offers the PostHog test sender after Check again when the $failed failed to load at first',
        async ({ fail, recover }) => {
            fail()
            await openSenderStep()
            await expectLogic(logic).toFinishAllListeners()
            expect(screen.queryByText('Use the PostHog test sender')).not.toBeInTheDocument()

            recover()
            fireEvent.click(screen.getByText('Check again'))

            expect(await screen.findByText('Use the PostHog test sender')).toBeInTheDocument()
        }
    )
})
