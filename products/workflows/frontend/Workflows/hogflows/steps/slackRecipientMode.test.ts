import { switchSlackStep } from './slackRecipientMode'

const channelStep = {
    id: 'slack_1',
    config: {
        template_id: 'template-slack',
        inputs: {
            slack_workspace: { value: 7 },
            channel: { value: 'C123' },
            blocks: { value: [] },
            text: { value: 'Ticket needs you' },
        },
    },
    output_variable: { key: 'slack_ts', result_path: 'body.ts' },
}

describe('switchSlackStep', () => {
    it('a channel step switched to a team member keeps only its workspace and message', () => {
        expect(switchSlackStep(channelStep, 'team_member')).toEqual({
            id: 'slack_1',
            config: {
                template_id: 'template-posthog-slack-dm-team-member',
                inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
            },
            output_variable: null,
        })
    })

    it('a team member step switched to a channel keeps its workspace and message but not its recipient', () => {
        const teamMemberStep = {
            id: 'slack_1',
            config: {
                template_id: 'template-posthog-slack-dm-team-member',
                inputs: {
                    slack_workspace: { value: 7 },
                    recipient: { value: 'ada@example.com' },
                    text: { value: 'Edited' },
                },
            },
            output_variable: { key: 'dm_outcome', result_path: 'outcome' },
        }

        expect(switchSlackStep(teamMemberStep, 'channel')).toEqual({
            id: 'slack_1',
            config: {
                template_id: 'template-slack',
                inputs: { slack_workspace: { value: 7 }, text: { value: 'Edited' }, blocks: { value: [] } },
            },
            output_variable: null,
        })
    })

    it('a plain-text channel step switched to a team member and back still sends its message as plain text', () => {
        const roundTrip = switchSlackStep(switchSlackStep(channelStep, 'team_member'), 'channel')

        expect(roundTrip.config.inputs).toEqual({
            slack_workspace: { value: 7 },
            text: { value: 'Ticket needs you' },
            blocks: { value: [] },
        })
    })
})
