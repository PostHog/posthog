import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js'
import { describe, expect, it, type Mock, vi } from 'vitest'

import { withInformationalResponse } from '@/tools/tool-utils'
import { POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY } from '@/tools/types'
import { AppToolError, callAppTool } from '@/ui-apps/lib/callAppTool'
import { APP_DATA_META_KEY } from '@/ui-apps/types'

type Answer = CallToolResult | Error

function fakeApp(answers: Record<string, Answer>): {
    callServerTool: Mock<(request: { name: string }) => Promise<CallToolResult>>
} {
    return {
        callServerTool: vi.fn(async ({ name }: { name: string }): Promise<CallToolResult> => {
            const answer = answers[name] ?? new Error(`unknown tool ${name}`)
            if (answer instanceof Error) {
                throw answer
            }
            return answer
        }),
    }
}

const text = (value: string): CallToolResult => ({ content: [{ type: 'text', text: value }] })
const fenced = withInformationalResponse({ id: 't1' }, 'trace_step')[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]

describe('callAppTool', () => {
    it.each<[string, Record<string, Answer>]>([
        [
            'app data in _meta from a direct call',
            { 'llma-trace-get': { content: [], _meta: { [APP_DATA_META_KEY]: { id: 't1' } } } },
        ],
        ['JSON text from a direct call', { 'llma-trace-get': text('{"id":"t1"}') }],
        [
            'call --json through exec-read when the host refuses the direct call',
            { 'llma-trace-get': new Error('tool not listed'), 'exec-read': text('{"id":"t1"}') },
        ],
        [
            'call --json through exec-read when the host refuses the direct call with an error result',
            {
                'llma-trace-get': { isError: true, content: [{ type: 'text', text: 'Tool not found' }] },
                'exec-read': text('{"id":"t1"}'),
            },
        ],
        [
            'fenced JSON from call --json through exec-read',
            { 'llma-trace-get': new Error('tool not listed'), 'exec-read': text(JSON.stringify({ content: fenced })) },
        ],
        [
            'exec when the connection has no exec-read and the direct answer is not JSON',
            { 'llma-trace-get': text('id: t1'), exec: text('{"id":"t1"}') },
        ],
    ])('reads %s', async (_label, answers) => {
        await expect(callAppTool(fakeApp(answers), 'llma-trace-get', { id: 't1' })).resolves.toEqual({ id: 't1' })
    })

    it('reports the tool error when no route returns data', async () => {
        const app = fakeApp({
            'llma-trace-get': { isError: true, content: [{ type: 'text', text: 'Not found (404)' }] },
        })

        await expect(callAppTool(app, 'llma-trace-get', { id: 't1' })).rejects.toThrow(
            new AppToolError('Not found (404)')
        )
    })
})
