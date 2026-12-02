import { gunzipSync } from 'node:zlib'
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { trackExecuteSqlGeneration, trackToolSpan } from '@/hono/analytics'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { getPostHogClient } from '@/lib/posthog'

const requests: { path: string; events: string[] }[] = []

function eventNames(body: unknown): string[] {
    const raw = typeof body === 'string' ? Buffer.from(body) : Buffer.from(body as Uint8Array)
    let text: string
    try {
        text = gunzipSync(raw).toString()
    } catch {
        text = raw.toString()
    }
    return JSON.parse(text).batch.map((event: { event: string }) => event.event)
}

function makeState(overrides: Partial<ResolvedState>): ResolvedState {
    return {
        reqCtx: {
            safelyGetAnalyticsContext: async () => undefined,
            getSessionUuid: async () => 'session-uuid',
            getEffectiveSessionUuid: async () => 'session-uuid',
        } as any,
        context: { stateManager: {} } as any,
        useSingleExec: true,
        splitWrites: false,
        toolFeatureFlags: undefined,
        apiKeyScopes: [],
        oauthClientId: undefined,
        clientProfile: {} as any,
        requestContext: {
            authMethod: 'personal_api_key',
            sessionId: 'sess-1',
            requestStartTime: Date.now(),
            transport: 'streamable-http',
            mode: 'cli',
            region: 'us',
        } as any,
        sessionContext: {} as any,
        allTools: [],
        scopeGatedTools: [],
        findScopeGatedTool: () => undefined,
        supportsStepUp: false,
        flagGatedTools: [],
        gatewayToolsEnabled: false,
        distinctId: 'distinct-id',
        renderUiEnabled: false,
        stepSeconds: {},
        ...overrides,
    }
}

// Drives the production client, so the `beforeSend` in `src/lib/posthog/client.ts` decides what is sent.
describe('MCP $ai_* events from impersonated or suppressed sessions', () => {
    beforeAll(() => {
        vi.stubEnv('POSTHOG_ANALYTICS_API_KEY', 'phc_test')
        vi.stubEnv('POSTHOG_ANALYTICS_HOST', 'https://capture.posthog.invalid')
        vi.stubGlobal('fetch', async (url: string | URL, init?: RequestInit) => {
            requests.push({ path: new URL(String(url)).pathname, events: eventNames(init?.body) })
            return new Response(JSON.stringify({ results: {} }), {
                status: 200,
                headers: { 'Content-Type': 'application/json' },
            })
        })
    })

    beforeEach(() => {
        requests.length = 0
    })

    it.each([
        ['an ordinary session', {}, ['$ai_span', '$ai_generation']],
        ['an impersonated session', { isImpersonated: true }, []],
        ['a session with analytics suppressed', { suppressAnalytics: true }, []],
    ])('sends %s to the AI endpoint only when allowed', async (_case, overrides, expected) => {
        const state = makeState(overrides as Partial<ResolvedState>)

        await trackToolSpan('user-get', state, { input: {}, output: {}, durationMs: 1, isError: false })
        await trackExecuteSqlGeneration('execute-sql', { query: 'SELECT 1' }, state, {
            durationMs: 1,
            isError: false,
        })
        await getPostHogClient().flush()

        const sent = requests.filter((request) => request.path === '/i/v1/ai/events').flatMap((r) => r.events)
        expect(sent.sort()).toEqual([...expected].sort())
    })
})
