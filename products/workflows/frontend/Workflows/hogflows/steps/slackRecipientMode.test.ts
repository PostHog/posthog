import type { HogFlowAction } from '../types'
import { stepReadingOutputOf, switchSlackStep } from './slackRecipientMode'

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

describe('stepReadingOutputOf', () => {
    const step = (id: string, fields: Record<string, unknown>): HogFlowAction =>
        ({
            id,
            name: id,
            description: '',
            type: 'function',
            config: { template_id: 'template-slack', inputs: {} },
            ...fields,
        }) as HogFlowAction

    const replyWithThread = (threadTs: string): HogFlowAction =>
        step('reply', { config: { template_id: 'template-slack', inputs: { thread_ts: { value: threadTs } } } })

    it.each([
        ['a dot lookup', { key: 'slack_ts' }, '{variables.slack_ts}'],
        ['a single-quoted bracket lookup', { key: 'slack_ts' }, "{variables['slack_ts']}"],
        ['a double-quoted bracket lookup', { key: 'slack_ts' }, '{variables["slack_ts"]}'],
        ['a spread field', { key: 'message', spread: true }, '{variables.message_ts}'],
        ['a bracketed spread field', { key: 'message', spread: true }, "{variables['message_ts']}"],
    ])('names a later step that reads the output through %s', (_, mapping, threadTs) => {
        const steps = [step('post', { output_variable: [mapping] }), replyWithThread(threadTs)]

        expect(stepReadingOutputOf(steps, 'post')).toEqual({ name: 'reply', key: mapping.key })
    })

    it.each([
        ['another variable that starts with the same name', { key: 'slack_ts' }, '{variables.slack_ts_old}'],
        [
            'another variable that starts with the same name in brackets',
            { key: 'slack_ts' },
            "{variables['slack_ts_old']}",
        ],
        ['a field of an unspread output', { key: 'message' }, '{variables.message_ts}'],
    ])('ignores %s', (_, mapping, threadTs) => {
        const steps = [step('post', { output_variable: [mapping] }), replyWithThread(threadTs)]

        expect(stepReadingOutputOf(steps, 'post')).toBeNull()
    })

    it('ignores a step that only mentions the output in its name or description', () => {
        const steps = [
            step('post', { output_variable: { key: 'slack_ts', result_path: 'ts' } }),
            step('note', { name: 'Uses variables.slack_ts', description: 'Replies in {variables.slack_ts} later' }),
        ]

        expect(stepReadingOutputOf(steps, 'post')).toBeNull()
    })

    it.each([
        ['a plain string', 'slack_ts'],
        ['a mapping without a key', [{ result_path: 'ts' }]],
    ])('finds no reader for an older output stored as %s', (_, output) => {
        const steps = [step('post', { output_variable: output }), replyWithThread('{variables.slack_ts}')]

        expect(stepReadingOutputOf(steps, 'post')).toBeNull()
    })

    it('still names a reader of a keyed output stored next to a mapping without a key', () => {
        const steps = [
            step('post', { output_variable: [{ result_path: 'ok' }, { key: 'slack_ts', result_path: 'ts' }] }),
            replyWithThread('{variables.slack_ts}'),
        ]

        expect(stepReadingOutputOf(steps, 'post')).toEqual({ name: 'reply', key: 'slack_ts' })
    })
})
