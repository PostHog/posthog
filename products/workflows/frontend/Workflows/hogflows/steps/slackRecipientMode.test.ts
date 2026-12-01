import { switchSlackRecipientMode } from './slackRecipientMode'

const CHANNEL_INPUTS = {
    slack_workspace: { value: 7 },
    channel: { value: 'C123' },
    blocks: { value: [] },
    text: { value: 'Ticket needs you' },
}

describe('switchSlackRecipientMode', () => {
    it('a channel step switched to a team member keeps only its workspace and message', () => {
        expect(switchSlackRecipientMode(CHANNEL_INPUTS, 'team_member')).toEqual({
            template_id: 'template-posthog-slack-dm-team-member',
            inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
        })
    })

    it('a team member step switched to a channel keeps its workspace and message but not its recipient', () => {
        const teamMemberInputs = {
            slack_workspace: { value: 7 },
            recipient: { value: 'ada@example.com' },
            text: { value: 'Edited' },
        }

        expect(switchSlackRecipientMode(teamMemberInputs, 'channel')).toEqual({
            template_id: 'template-slack',
            inputs: { slack_workspace: { value: 7 }, text: { value: 'Edited' } },
        })
    })
})
