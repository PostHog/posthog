import { droppedSlackSettings, savesOutput, switchSlackStep } from './slackRecipientMode'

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

const CHANNEL_SCHEMA = [
    { key: 'slack_workspace', type: 'integration', label: 'Slack workspace' },
    { key: 'channel', type: 'integration_field', label: 'Channel to post to' },
    { key: 'icon_emoji', type: 'string', label: 'Emoji icon', default: ':hedgehog:' },
    { key: 'blocks', type: 'json', label: 'Blocks', default: [{ type: 'section', text: { text: 'Hi' } }] },
    { key: 'text', type: 'string', label: 'Plain text message', default: 'Hi' },
    { key: 'thread_ts', type: 'string', label: 'Reply in thread' },
] as const

const TEAM_MEMBER_SCHEMA = [
    { key: 'slack_workspace', type: 'integration', label: 'Slack workspace' },
    { key: 'recipient', type: 'string', label: 'Team member' },
    { key: 'text', type: 'string', label: 'Message' },
] as const

describe('switchSlackStep', () => {
    it('a channel step switched to a team member keeps only its workspace and message', () => {
        expect(switchSlackStep(channelStep, 'team_member', [...TEAM_MEMBER_SCHEMA])).toEqual({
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

        expect(switchSlackStep(teamMemberStep, 'channel', [...CHANNEL_SCHEMA])).toEqual({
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

        expect(switchSlackStep(teamMemberStep, 'channel', [...CHANNEL_SCHEMA]).config.inputs).toEqual({
            slack_workspace: { value: 7 },
        })
    })

    it('a plain-text channel step switched to a team member and back still sends its message as plain text', () => {
        const roundTrip = switchSlackStep(
            switchSlackStep(channelStep, 'team_member', [...TEAM_MEMBER_SCHEMA]),
            'channel',
            [...CHANNEL_SCHEMA]
        )

        expect(roundTrip.config.inputs).toEqual({
            slack_workspace: { value: 7 },
            text: { value: 'Ticket needs you' },
            blocks: { value: [] },
        })
    })

    it('a channel step with the default message switched to a team member and back seeds no Blocks, so it gets the default ones', () => {
        const defaultMessageStep = {
            ...channelStep,
            config: {
                ...channelStep.config,
                inputs: {
                    ...channelStep.config.inputs,
                    blocks: { value: [{ type: 'section', text: { text: 'Hi' } }] },
                    text: { value: 'Hi' },
                },
            },
        }

        const roundTrip = switchSlackStep(
            switchSlackStep(defaultMessageStep, 'team_member', [...TEAM_MEMBER_SCHEMA]),
            'channel',
            [...CHANNEL_SCHEMA]
        )

        expect(roundTrip.config.inputs).toEqual({ slack_workspace: { value: 7 }, text: { value: 'Hi' } })
    })

    it('a channel step with input mappings switched to a team member drops them, so they cannot override its workspace', () => {
        const mappedStep = {
            ...channelStep,
            config: { ...channelStep.config, mappings: [{ inputs: { slack_workspace: { value: 9 } } }] },
        }

        expect(switchSlackStep(mappedStep, 'team_member', [...TEAM_MEMBER_SCHEMA]).config).not.toHaveProperty(
            'mappings'
        )
    })
})

const stepWith = (templateId: string, inputs: Record<string, unknown>): Parameters<typeof switchSlackStep>[0] => ({
    config: {
        template_id: templateId,
        inputs: Object.fromEntries(Object.entries(inputs).map(([key, value]) => [key, { value }])),
    },
})

describe('droppedSlackSettings', () => {
    it('names the channel a switch to a team member would drop', () => {
        const step = stepWith('template-slack', {
            slack_workspace: 7,
            channel: 'C123',
            icon_emoji: ':hedgehog:',
            blocks: [{ type: 'section', text: { text: 'Hi' } }],
            text: 'Hi',
        })

        expect(droppedSlackSettings(step, [...CHANNEL_SCHEMA])).toEqual(['Channel to post to'])
    })

    it('names default Blocks under a message of its own, since a switch back seeds none', () => {
        const step = stepWith('template-slack', {
            slack_workspace: 7,
            blocks: [{ type: 'section', text: { text: 'Hi' } }],
            text: 'Ticket needs you',
        })

        expect(droppedSlackSettings(step, [...CHANNEL_SCHEMA])).toEqual(['Blocks'])
    })

    it('names every edited channel setting, in the order the step shows them', () => {
        const step = stepWith('template-slack', {
            slack_workspace: 7,
            channel: 'C123',
            icon_emoji: ':rocket:',
            blocks: [{ type: 'section', text: { text: 'Edited' } }],
            thread_ts: '{variables.slack_ts}',
        })

        expect(droppedSlackSettings(step, [...CHANNEL_SCHEMA])).toEqual([
            'Channel to post to',
            'Emoji icon',
            'Blocks',
            'Reply in thread',
        ])
    })

    it.each([
        ['a fresh channel step', { slack_workspace: 7, icon_emoji: ':hedgehog:', text: 'Hi' }],
        ['a blank channel and thread', { channel: '  ', thread_ts: '' }],
        ['a plain-text step with no blocks', { channel: null, blocks: [] }],
        ['Blocks cleared in the editor and not yet saved', { blocks: '[]' }],
        [
            'default Blocks retyped in the editor',
            { blocks: JSON.stringify([{ type: 'section', text: { text: 'Hi' } }]) },
        ],
    ])('names nothing for %s', (_, inputs) => {
        expect(droppedSlackSettings(stepWith('template-slack', inputs), [...CHANNEL_SCHEMA])).toEqual([])
    })

    it('names Blocks edited in the editor and not yet saved', () => {
        const step = stepWith('template-slack', { blocks: '[{"type": "divider"}]' })

        expect(droppedSlackSettings(step, [...CHANNEL_SCHEMA])).toEqual(['Blocks'])
    })

    it('names the recipient a switch to a channel would drop, but not the message it keeps', () => {
        const step = stepWith('template-posthog-slack-dm-team-member', {
            slack_workspace: 7,
            recipient: 'ada@example.com',
            text: 'Edited',
        })

        expect(droppedSlackSettings(step, [...TEAM_MEMBER_SCHEMA])).toEqual(['Team member'])
    })

    it('names nothing for a team member step without a recipient', () => {
        const step = stepWith('template-posthog-slack-dm-team-member', { slack_workspace: 7, recipient: '' })

        expect(droppedSlackSettings(step, [...TEAM_MEMBER_SCHEMA])).toEqual([])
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
