import { cleanup, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { workflowLogic } from './workflowLogic'

const CHANNEL_TEMPLATE = {
    id: 'template-slack',
    name: 'Slack',
    inputs_schema: [
        { key: 'slack_workspace', type: 'integration', label: 'Slack workspace' },
        { key: 'channel', type: 'integration_field', label: 'Channel to post to' },
        { key: 'text', type: 'string', label: 'Plain text message' },
    ],
}

const TEAM_MEMBER_TEMPLATE = {
    id: 'template-posthog-slack-dm-team-member',
    name: 'Message team member on Slack',
    inputs_schema: [
        { key: 'slack_workspace', type: 'integration', label: 'Slack workspace' },
        { key: 'recipient', type: 'string', label: 'Team member' },
        { key: 'text', type: 'string', label: 'Message' },
    ],
}

const SWITCH_DIALOG = 'Switch to a team member?'

describe('workflowLogic Slack recipient switch', () => {
    let logic: ReturnType<typeof workflowLogic.build>

    const slackWorkflowMocks = (channel: string): Parameters<typeof useMocks>[0] => ({
        get: {
            '/api/environments/:team_id/hog_flows/:id/': {
                id: 'slack-workflow',
                name: 'Slack',
                actions: [
                    {
                        id: 'slack',
                        name: 'Slack',
                        type: 'function',
                        config: {
                            template_id: 'template-slack',
                            inputs: { slack_workspace: { value: 7 }, channel: { value: channel } },
                        },
                    },
                ],
            },
            '/api/projects/:team_id/hog_function_templates/': {
                results: [CHANNEL_TEMPLATE, TEAM_MEMBER_TEMPLATE],
                count: 2,
            },
        },
        patch: {
            '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
        },
    })

    const mountEditor = async (): Promise<void> => {
        initKeaTests()
        logic = workflowLogic({ id: 'slack-workflow' })
        logic.mount()
        await waitFor(() => expect(logic.values.hogFunctionTemplatesById[TEAM_MEMBER_TEMPLATE.id]).toBeTruthy())
        await waitFor(() => expect(logic.values.workflow.actions).toHaveLength(1))
    }

    const templateId = (): string | undefined => {
        const config = logic.values.workflow.actions[0].config
        return 'template_id' in config ? config.template_id : undefined
    }

    afterEach(() => {
        cleanup()
        // LemonDialog.open mounts its own root on the body, which cleanup() does not remove.
        document.body.innerHTML = ''
    })

    it('asks before a switch drops a filled channel, and switches once confirmed', async () => {
        useMocks(slackWorkflowMocks('C123'))
        await mountEditor()

        logic.actions.switchSlackRecipientMode('slack', 'team_member')

        expect(await screen.findByText(SWITCH_DIALOG)).toBeTruthy()
        expect(screen.getByText(/Channel to post to/)).toBeTruthy()
        expect(templateId()).toBe('template-slack')

        await userEvent.click(screen.getByText('Switch'))

        await waitFor(() => expect(templateId()).toBe('template-posthog-slack-dm-team-member'))
    })

    it('keeps the channel when the switch is cancelled', async () => {
        useMocks(slackWorkflowMocks('C123'))
        await mountEditor()

        logic.actions.switchSlackRecipientMode('slack', 'team_member')
        await userEvent.click(await screen.findByText('Cancel'))

        await waitFor(() => expect(screen.queryByText(SWITCH_DIALOG)).toBeNull())
        expect(templateId()).toBe('template-slack')
    })

    it('switches without asking when the channel is empty', async () => {
        useMocks(slackWorkflowMocks(''))
        await mountEditor()

        logic.actions.switchSlackRecipientMode('slack', 'team_member')

        expect(templateId()).toBe('template-posthog-slack-dm-team-member')
        expect(screen.queryByText(SWITCH_DIALOG)).toBeNull()
    })
})
