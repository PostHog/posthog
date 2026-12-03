import { savesOutput, switchSlackStep } from './slackRecipientMode'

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
}

describe('switchSlackStep', () => {
    it('a channel step switched to a team member keeps only its workspace and message', () => {
        expect(switchSlackStep(channelStep, 'team_member')).toEqual({
            id: 'slack_1',
            config: {
                template_id: 'template-posthog-slack-dm-team-member',
                inputs: { slack_workspace: { value: 7 }, text: { value: 'Ticket needs you' } },
            },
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
        }

        expect(switchSlackStep(teamMemberStep, 'channel')).toEqual({
            id: 'slack_1',
            config: {
                template_id: 'template-slack',
                inputs: { slack_workspace: { value: 7 }, text: { value: 'Edited' }, blocks: { value: [] } },
            },
        })
    })

    it.each([
        ['no', ''],
        ['a blank', '  \n '],
    ])('a team member step with %s message switched to a channel keeps the template default message', (_, text) => {
        const teamMemberStep = {
            id: 'slack_1',
            config: {
                template_id: 'template-posthog-slack-dm-team-member',
                inputs: {
                    slack_workspace: { value: 7 },
                    recipient: { value: 'ada@example.com' },
                    text: { value: text },
                },
            },
        }

        expect(switchSlackStep(teamMemberStep, 'channel').config.inputs).toEqual({ slack_workspace: { value: 7 } })
    })

    it('a plain-text channel step switched to a team member and back still sends its message as plain text', () => {
        const roundTrip = switchSlackStep(switchSlackStep(channelStep, 'team_member'), 'channel')

        expect(roundTrip.config.inputs).toEqual({
            slack_workspace: { value: 7 },
            text: { value: 'Ticket needs you' },
            blocks: { value: [] },
        })
    })

    it('a channel step with input mappings switched to a team member drops them, so they cannot override its workspace', () => {
        const mappedStep = {
            ...channelStep,
            config: { ...channelStep.config, mappings: [{ inputs: { slack_workspace: { value: 9 } } }] },
        }

        expect(switchSlackStep(mappedStep, 'team_member').config).not.toHaveProperty('mappings')
    })
})

describe('savesOutput', () => {
    it.each([
        ['a list of mappings', [{ key: 'slack_ts', result_path: 'ts' }]],
        ['one mapping', { key: 'slack_ts', result_path: 'ts' }],
        ['an older plain string', 'slack_ts'],
    ])('counts %s as saving the result', (_, outputVariable) => {
        expect(savesOutput(outputVariable)).toBe(true)
    })

    it.each([
        ['null', null],
        ['undefined', undefined],
        ['an empty list', []],
    ])('counts %s as saving nothing', (_, outputVariable) => {
        expect(savesOutput(outputVariable)).toBe(false)
    })
})
