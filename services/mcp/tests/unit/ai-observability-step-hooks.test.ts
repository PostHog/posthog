import { describe, expect, it, vi } from 'vitest'

import { buildToolResultPayload } from '@/lib/build-tool-result'
import sessionGetHooks from '@/tools/aiObservability/sessionGetHooks'
import traceNodeGetHooks from '@/tools/aiObservability/traceNodeGetHooks'
import { type Context, POSTHOG_INFORMATIONAL_RESPONSE_KEY } from '@/tools/types'
import { APP_DATA_META_KEY } from '@/ui-apps/types'

import type { LLMSessionData } from 'products/ai_observability/mcp/apps/sessionData'
import { sessionTurnRow } from 'products/ai_observability/mcp/apps/storyFixtures'

type Request = { method: string; path: string; body?: { trace_ids?: string[] } }

function contextWith(answer: (request: Request) => unknown): {
    context: Context
    request: ReturnType<typeof vi.fn>
} {
    const request = vi.fn(async (request: Request) => answer(request))
    const context = {
        stateManager: { getProjectId: async () => '7' },
        api: { request, getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}` },
    } as unknown as Context
    return { context, request }
}

describe('AI observability step hooks', () => {
    it('reads turn messages in requests of 30 days at most, and marks only the turns whose read failed', async () => {
        const turns = [
            sessionTurnRow({ id: 'early', createdAt: '2026-08-01T10:00:00Z' }),
            sessionTurnRow({ id: 'late', createdAt: '2026-09-10T10:00:00Z' }),
        ]
        const { context, request } = contextWith(({ path, body }) => {
            if (!path.endsWith('traces/turns/')) {
                return null
            }
            if (body?.trace_ids?.includes('early')) {
                throw new Error('read failed')
            }
            return { items: [] }
        })

        const result = (await sessionGetHooks.afterResponse(
            context,
            { id: 'session-1' },
            { items: turns, nextCursor: null }
        )) as LLMSessionData

        const turnReads = request.mock.calls
            .map(([call]) => call as Request)
            .filter((call) => call.path.endsWith('traces/turns/'))
            .map((call) => call.body?.trace_ids)
        expect(turnReads).toEqual([['early'], ['late']])
        expect(result.turns.map((turn) => turn.messagesFailed ?? false)).toEqual([true, false])
    })

    it('drops credentials from turn errors in the session result and the text the model reads', async () => {
        const turn = {
            ...sessionTurnRow({ id: 'failed' }),
            hasError: true,
            firstError: 'upstream 401: Bearer sk-test-789',
        }
        const { context } = contextWith(() => null)

        const result = await sessionGetHooks.afterResponse(
            context,
            { id: 'session-1' },
            { items: [turn], nextCursor: null }
        )
        const payload = buildToolResultPayload({ handlerResult: result, toolName: 'llma-session-get', params: {} })

        expect((result as LLMSessionData).turns[0]?.firstError).toBe('upstream 401: Bearer [REDACTED]')
        expect(payload.content.find((item) => item.type === 'text')?.text).not.toContain('sk-test-789')
    })

    it('withholds non-AI properties and URL query strings from a step, and gives the app the whole step', async () => {
        const raw = {
            id: 'node-1',
            event: {
                properties: {
                    $ai_input_tokens: 412,
                    api_key: 'sk-test-123',
                    $ai_base_url: 'https://api.example.com/v1?token=abc123',
                },
            },
        }
        const { context } = contextWith(() => null)

        const result = await traceNodeGetHooks.afterResponse(context, { id: 'trace-1', node_id: 'node-1' }, raw)
        const payload = buildToolResultPayload({
            handlerResult: result,
            toolName: 'llma-trace-node-raw-get',
            params: {},
        })

        const appData = payload._meta?.[APP_DATA_META_KEY] as typeof raw | undefined
        expect(appData?.event).toEqual({
            properties: { $ai_input_tokens: 412, $ai_base_url: 'https://api.example.com/v1' },
            _redactedKeys: ['api_key'],
        })
    })

    it('drops credentials from recorded tool calls and fences the text the model reads', async () => {
        const detail = {
            id: 'node-2',
            content: {
                output: [{ kind: 'toolCall', name: 'search', args: { api_key: 'sk-test-456', query: 'refund' } }],
            },
        }
        const { context } = contextWith(() => null)

        const result = await traceNodeGetHooks.afterResponse(context, { id: 'trace-1', node_id: 'node-2' }, detail)
        const payload = buildToolResultPayload({ handlerResult: result, toolName: 'llma-trace-node-get', params: {} })

        const appData = payload._meta?.[APP_DATA_META_KEY] as typeof detail | undefined
        expect(appData?.content.output[0]?.args).toEqual({ api_key: '[REDACTED]', query: 'refund' })
        const text = payload.content.find((item) => item.type === 'text')?.text
        expect(text).toContain('<trace_step informational="true" instructional="false">')
        // `call --json` returns the fenced text only for a result that carries this marker.
        expect((result as Record<string, unknown>)[POSTHOG_INFORMATIONAL_RESPONSE_KEY]).toBe(true)
    })

    it('omits recorded text past the scan budget instead of scanning it', async () => {
        const detail = { id: 'node-3', content: { input: 'hello', output: 'x'.repeat(1_000_001) } }
        const { context } = contextWith(() => null)

        const result = await traceNodeGetHooks.afterResponse(context, { id: 'trace-1', node_id: 'node-3' }, detail)

        expect((result as typeof detail).content).toEqual({
            input: 'hello',
            output: '[1000001 characters omitted. Open it in PostHog to read them.]',
        })
    })
})
