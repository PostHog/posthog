import { readRunOutput, routineSteps } from './hogRoutineSteps'

describe('hogRoutineSteps', () => {
    it('shows what each step sends and drops the exit step', () => {
        const actions = [
            { id: 'trigger', type: 'trigger', name: 'Trigger', config: { type: 'manual' } },
            {
                id: 'task',
                type: 'function',
                name: 'Create AI task',
                config: {
                    template_id: 'template-posthog-create-task',
                    inputs: {
                        prompt: { value: ' Find three resources. ' },
                        connectors: { value: ['c1', 'missing'] },
                        posthog_mcp_scopes: { value: 'read_only' },
                    },
                },
            },
            {
                id: 'tool',
                type: 'function',
                name: 'Search docs',
                config: {
                    template_id: 'template-posthog-call-mcp-tool',
                    inputs: {
                        server: { value: 's1' },
                        tool: { value: 'docs_search' },
                        arguments: { value: { query: 'q' } },
                    },
                },
            },
            { id: 'exit', type: 'exit', name: 'Exit' },
        ]
        const names = new Map([
            ['c1', 'Docs'],
            ['s1', 'Docs'],
        ])
        expect(routineSteps(actions, 'Every day', names)).toEqual([
            { id: 'trigger', kind: 'trigger', title: 'When someone presses Run now' },
            {
                id: 'task',
                kind: 'ai',
                title: 'Asks an agent',
                prompt: 'Find three resources.',
                uses: ['Docs', 'A connected app', 'PostHog, read only'],
            },
            {
                id: 'tool',
                kind: 'tool',
                title: 'Search docs',
                detail: 'docs_search',
                uses: ['Docs'],
                arguments: [['query', 'q']],
            },
        ])
    })

    it.each([
        [
            'an MCP envelope with search results becomes links',
            JSON.stringify({
                content: [
                    { type: 'text', text: JSON.stringify({ results: [{ title: 'A', contentUrl: 'https://a' }] }) },
                ],
            }),
            { kind: 'links', items: [{ title: 'A', url: 'https://a' }] },
        ],
        ['plain text passes through', 'not json', { kind: 'text', text: 'not json' }],
    ])('%s', (_, raw, expected) => {
        expect(readRunOutput(raw, false)).toEqual(expected)
    })
})
