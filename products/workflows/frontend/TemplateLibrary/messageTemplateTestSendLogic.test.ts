import { expectLogic } from 'kea-test-utils'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { messageTemplateLogic } from './messageTemplateLogic'
import { messageTemplateTestSendLogic } from './messageTemplateTestSendLogic'

jest.mock('lib/lemon-ui/LemonToast', () => ({
    lemonToast: {
        success: jest.fn(),
        warning: jest.fn(),
        error: jest.fn(),
    },
}))

const mockToast = require('lib/lemon-ui/LemonToast').lemonToast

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

    it('previews and sends with a chosen person and variables while keeping the test recipient', async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/persons/': {
                    results: [
                        {
                            id: 42,
                            uuid: 'preview-person',
                            distinct_ids: ['preview-id'],
                            name: 'Alex',
                            properties: { name: 'Alex', email: 'alex@example.com' },
                        },
                    ],
                },
            },
        })
        logic.actions.setModalOpen(true)
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hello {{person.properties.name}}')
        templateLogic.actions.setTemplateValue('content.email.text', '{{variables.task_output.summary}}')
        logic.actions.setVariables('{"task_output":{"summary":"A sample result"}}')
        logic.actions.setRecipientEmail('tester@example.com')
        await expectLogic(logic, () => logic.actions.setPreviewDistinctId('preview-id')).toDispatchActions([
            'setPreviewDistinctIdSuccess',
        ])

        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail).toMatchObject({ subject: 'Hello Alex', text: 'A sample result' })
        await expectLogic(logic, () => logic.actions.sendTestEmail()).toDispatchActions(['sendTestEmailSuccess'])
        expect(capturedBody.globals).toMatchObject({
            event: { distinct_id: 'preview-id' },
            person: { id: 'preview-person', properties: { email: 'alex@example.com', name: 'Alex' } },
            variables: { task_output: { summary: 'A sample result' } },
        })
        expect(capturedBody.globals.person.url).toContain('/person/preview-id')
        expect(
            capturedBody.configuration.actions.find((action: any) => action.id === 'send_test_email').config.inputs
                .email.value
        ).toMatchObject({
            to: { email: 'tester@example.com', name: '' },
            cc: '',
            bcc: '',
        })
    })

    it('previews subject and text as plain text and escapes only the html body', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hi {{variables.team}}')
        templateLogic.actions.setTemplateValue('content.email.text', 'Team: {{variables.team}}')
        templateLogic.actions.setTemplateValue('content.email.html', '<p>{{variables.team}}</p>')
        logic.actions.setVariables('{"team":"R&D <b>"}')
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail).toMatchObject({
            subject: 'Hi R&D <b>',
            text: 'Team: R&D <b>',
            html: '<p>R&amp;D &lt;b&gt;</p>',
        })
    })

    it('renders no preview until the test modal opens', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hi {{variables.team}}')
        logic.actions.setVariables('{"team":"Ops"}')

        expect(logic.values.previewEmail).toMatchObject({ subject: '', html: '', text: '' })

        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail.subject).toBe('Hi Ops')
    })

    it('previews the now global that the worker supplies', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Year {{ now | date: "%Y" }}')
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail.subject).toMatch(/^Year \d{4}$/)
    })

    it('does not re-render the preview until typing in the variables field pauses', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hi {{variables.team}}')
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        logic.actions.setVariables('{"team":"A"}')
        logic.actions.setVariables('{"team":"AB"}')

        expect(logic.values.previewEmail.subject).toBe('Hi {{variables.team}}')
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])
        expect(logic.values.previewEmail.subject).toBe('Hi AB')
    })

    it('shows the source of a variable that does not resolve instead of a blank', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hi {{variables.task_outpt.summary}}')
        logic.actions.setVariables('{"task_output":{"summary":"A sample result"}}')
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail.subject).toBe('Hi {{variables.task_outpt.summary}}')
    })

    it('says a template that exceeds the render limit is too large instead of calling it invalid', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', '{% for i in (1..9999999) %}x{% endfor %}')
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail.error).toContain('too large')
    })

    it('refuses a recipient that carries template syntax', () => {
        logic.actions.setRecipientEmail('{{variables.secret}}@example.com')

        expect(logic.values.sendDisabledReason).toContain('valid email')
    })

    it('does not preview output that expands past the size cap', async () => {
        templateLogic.actions.setTemplateValue('content.email.subject', 'Hi')
        templateLogic.actions.setTemplateValue(
            'content.email.html',
            `{% for i in (1..20000) %}${'<b>x</b>'.repeat(128)}{% endfor %}`
        )
        logic.actions.setModalOpen(true)
        await expectLogic(logic).toDispatchActions(['setPreviewInputs'])

        expect(logic.values.previewEmail).toMatchObject({ html: '', error: expect.stringContaining('too large') })
    })

    it.each(['', '   '])('treats cleared variables %j as no overrides', (variables) => {
        logic.actions.setVariables(variables)
        logic.actions.setRecipientEmail('tester@example.com')

        expect(logic.values.variablesError).toBeUndefined()
        expect(logic.values.sendDisabledReason).toBeUndefined()
        expect(logic.values.testGlobals.variables).toEqual({})
    })

    it('keeps a chosen person usable when the selected id is beyond the first returned distinct ids', async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/persons/': {
                    results: [
                        {
                            id: 7,
                            uuid: 'merged-person',
                            distinct_ids: ['first-id', 'second-id'],
                            name: 'Sam',
                            properties: { name: 'Sam' },
                        },
                    ],
                },
            },
        })
        logic.actions.setRecipientEmail('tester@example.com')
        await expectLogic(logic, () => logic.actions.setPreviewDistinctId('late-id')).toDispatchActions([
            'setPreviewDistinctIdSuccess',
        ])

        expect(logic.values.previewPersonDisabledReason).toBeUndefined()
        expect(logic.values.testGlobals).toMatchObject({
            event: { distinct_id: 'late-id' },
            person: { id: 'merged-person' },
        })
    })

    it.each(['{', 'null', '[]', '"text"'])('blocks invalid variables %s before sending', async (variables) => {
        logic.actions.setVariables(variables)
        logic.actions.setRecipientEmail('tester@example.com')
        expect(logic.values.sendDisabledReason).toContain('JSON object')
        await expectLogic(logic, () => logic.actions.sendTestEmail()).toDispatchActions(['sendTestEmailFailure'])
        expect(capturedBody).toBeNull()
    })

    it('blocks a send when a newly selected person could not be loaded', async () => {
        useMocks({ get: { '/api/environments/:team_id/persons/': { results: [] } } })
        await expectLogic(logic, () => logic.actions.setPreviewDistinctId('missing-id')).toDispatchActions([
            'setPreviewDistinctIdSuccess',
        ])
        expect(logic.values.sendDisabledReason).toContain('Choose a person')
        await expectLogic(logic, () => logic.actions.sendTestEmail()).toDispatchActions(['sendTestEmailFailure'])
        expect(capturedBody).toBeNull()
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

    it('does not crash when a template has no email content, and disables sending', async () => {
        templateLogic.actions.setTemplateValue('content.email', undefined)

        await expectLogic(logic).toMatchValues({ sendDisabledReason: 'Add a subject first' })
    })
})
