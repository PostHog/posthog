import { getAsyncFunctionHandler } from '../async-function-registry'
import { MinimalLogEntry } from '../types'
import './slack-dm-team-member'

describe('postHogSlackDmTeamMember in the step test panel', () => {
    const invokeMock = (recipient: unknown): any =>
        getAsyncFunctionHandler('postHogSlackDmTeamMember')!.mock(
            [{ integration_id: 42, recipient, text: 'Ticket needs you' }],
            [] as MinimalLogEntry[]
        )

    it('reports a skip for an empty recipient, as the real step does', () => {
        expect(invokeMock('  ').body).toEqual({
            outcome: 'skipped',
            detail: 'The recipient is empty, so no Slack message was sent.',
        })
    })

    it('says no message went out for a real recipient', () => {
        expect(invokeMock('ada@example.com').body).toMatchObject({
            outcome: 'sent',
            detail: 'Mocked: no message was sent.',
        })
    })

    it('rejects a recipient that is neither an email address nor a PostHog user ID', () => {
        expect(() => invokeMock({ email: 'ada@example.com' })).toThrow(
            'The team member must be an email address or a PostHog user ID'
        )
    })
})
