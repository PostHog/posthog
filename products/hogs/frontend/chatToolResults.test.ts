import { chatToolResults } from './chatToolResults'

it('links the completed visual tool result and skips incomplete and non-web destinations', () => {
    const event = (id: string, status: string, url: string): string =>
        JSON.stringify({
            notification: {
                method: 'session/update',
                params: {
                    update: {
                        sessionUpdate: 'tool_call_update',
                        toolCallId: id,
                        title: 'Weekly trend',
                        status,
                        rawOutput: JSON.stringify({
                            _meta: { ui: { resourceUri: 'ui://posthog/trends.html' } },
                            structuredContent: { _posthogUrl: url },
                        }),
                    },
                },
            },
        })
    expect(
        chatToolResults(
            [
                event('a', 'in_progress', 'https://example.com/a'),
                event('b', 'completed', 'javascript:void(0)'),
                event('a', 'completed', 'https://example.com/result'),
            ].join('\n')
        )
    ).toEqual([{ id: 'a', title: 'Weekly trend', url: 'https://example.com/result' }])
})
