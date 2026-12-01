import { switchSlackRecipientMode } from './slackRecipientMode'

const CHANNEL_INPUTS = {
    slack_workspace: { value: 7 },
    channel: { value: 'C123' },
    blocks: { value: [] },
    text: { value: 'Ticket needs you' },
}

describe('switchSlackRecipientMode', () => {
    it('a channel step keeps its workspace and message when it switches to a team member', () => {
        expect(switchSlackRecipientMode(CHANNEL_INPUTS, 'team_member')).toEqual({
            template_id: 'template-posthog-slack-dm-team-member',
            inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
        })
    })

    it('a step switched to a team member and back gets its channel settings back', () => {
        const asTeamMember = switchSlackRecipientMode(CHANNEL_INPUTS, 'team_member')
        const teamMemberInputs = { ...asTeamMember.inputs, recipient: { value: 'ada@example.com' } }

        expect(switchSlackRecipientMode(teamMemberInputs, 'channel', CHANNEL_INPUTS)).toEqual({
            template_id: 'template-slack',
            inputs: CHANNEL_INPUTS,
        })
    })

    it('a message edited while messaging a team member carries back to the channel', () => {
        const edited = {
            slack_workspace: { value: 7 },
            text: { value: 'Edited' },
            recipient: { value: 'ada@example.com' },
        }

        expect(switchSlackRecipientMode(edited, 'channel', CHANNEL_INPUTS).inputs).toEqual({
            ...CHANNEL_INPUTS,
            text: { value: 'Edited' },
        })
    })
})
