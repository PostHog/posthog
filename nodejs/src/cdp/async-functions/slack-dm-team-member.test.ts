import { getAsyncFunctionHandler } from '../async-function-registry'
import { MinimalLogEntry } from '../types'
import './slack-dm-team-member'

describe('postHogSlackDmTeamMember in the step test panel', () => {
    const invokeMock = (recipient: unknown): { result: any; logs: MinimalLogEntry[] } => {
        const logs: MinimalLogEntry[] = []
        const result = getAsyncFunctionHandler('postHogSlackDmTeamMember')!.mock(
            [{ integration_id: 1, recipient, text: 'Ticket needs you' }],
            logs
        )
        return { result, logs }
    }

    it('reports a mocked send to a team member and says nobody got a message', () => {
        const { result, logs } = invokeMock('ada@example.com')

        expect(result).toEqual({
            status: 200,
            body: { outcome: 'sent', detail: 'Mocked: no message was sent.', slack_user_id: 'U0MOCK' },
        })
        expect(logs.map((log) => log.message)).toEqual([
            'Message team member on Slack was mocked. Nobody was sent a message.',
        ])
    })

    it('reports the skip result Django gives for an empty recipient', () => {
        expect(invokeMock('  ').result.body).toEqual({
            outcome: 'skipped',
            detail: 'The recipient is empty, so no Slack message was sent.',
            slack_user_id: null,
        })
    })

    it('rejects a recipient that is neither an email address nor a user ID', () => {
        expect(() => invokeMock({ id: 1 })).toThrow('The team member must be an email address or a PostHog user ID')
    })
})
