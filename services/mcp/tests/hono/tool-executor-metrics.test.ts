import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

const {
    mockToolCallsInc,
    mockToolDurationObserve,
    mockToolDurationStartTimer,
    mockToolErrorsInc,
    mockRedisOperationsInc,
} = vi.hoisted(() => {
    const mockStop = vi.fn()
    return {
        mockToolCallsInc: vi.fn(),
        mockToolDurationObserve: vi.fn(),
        mockToolDurationStartTimer: vi.fn(() => mockStop),
        mockToolErrorsInc: vi.fn(),
        mockRedisOperationsInc: vi.fn(),
    }
})

vi.mock('@/hono/metrics', () => ({
    toolCallsTotal: { inc: mockToolCallsInc },
    toolCallDurationSeconds: {
        observe: mockToolDurationObserve,
        startTimer: mockToolDurationStartTimer,
    },
    toolErrorsTotal: { inc: mockToolErrorsInc },
    redisOperationsTotal: { inc: mockRedisOperationsInc },
}))

vi.mock('@/hono/analytics', () => ({
    trackToolCall: vi.fn(),
    trackExecuteSqlGeneration: vi.fn(),
    trackToolSpan: vi.fn(),
}))

vi.mock('@/resources/internals', () => ({
    fetchContextMillResources: vi.fn().mockRejectedValue(new Error('mocked')),
    filterValidEntries: vi.fn().mockReturnValue([]),
    loadManifestFromArchive: vi.fn().mockReturnValue({ resources: [] }),
}))

vi.mock('@/resources', () => ({
    getPromptsFromManifest: vi.fn().mockResolvedValue([]),
}))

import { z } from 'zod'

import { ApiClient } from '@/api/client'
import { trackExecuteSqlGeneration, trackToolCall, trackToolSpan } from '@/hono/analytics'
import type { HomeAccess } from '@/hono/home'
import { HomeRevisions } from '@/hono/home-revision'
import { InstructionsBuilder } from '@/hono/instructions'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { ToolCatalog } from '@/hono/tool-catalog'
import { ToolExecutor } from '@/hono/tool-executor'
import {
    MCPToolResultError,
    PostHogApiError,
    PostHogRateLimitError,
    PostHogTransportError,
    PostHogValidationError,
    ToolInputValidationError,
    wrapError,
} from '@/lib/errors'
import { getPostHogClient } from '@/lib/posthog'
import { URI_MAP } from '@/resources/ui-apps.generated'
import { normalizeParamAliases } from '@/tools/cast-helpers'
import { isReadOnlyDefinition } from '@/tools/exec'

import { makeToolExecutorState, mockApi, toolFromPreBuilt } from '../shared/test-utils'

const mockTrackToolCall = vi.mocked(trackToolCall)

/** Extra-properties bag passed to the 5th arg of `trackToolCall` for a given tool. */
function trackToolCallExtras(tool: string): Record<string, unknown> | undefined {
    const call = mockTrackToolCall.mock.calls.find((c) => c[0] === tool)
    return call?.[4]
}

function makeState(tools: { name: string }[], overrides: Partial<ResolvedState> = {}): ResolvedState {
    return makeToolExecutorState(tools as any, overrides)
}

type FakeToolBase = { schema: z.ZodObject<Record<string, never>>; handler: ReturnType<typeof vi.fn>; _meta: undefined }

function makeFakeTool(
    name: string,
    handler: () => Promise<unknown> = async () => 'ok'
): { name: string; build: () => FakeToolBase; base: FakeToolBase } {
    return {
        name,
        build() {
            return this.base
        },
        base: {
            schema: z.object({}),
            handler: vi.fn().mockImplementation(handler),
            _meta: undefined,
        },
    }
}

function callsFor(mock: ReturnType<typeof vi.fn>, tool: string): any[] {
    return mock.mock.calls.filter((c: any[]) => c[0]?.tool === tool).map((c: any[]) => c[0])
}

describe('ToolExecutor metrics', () => {
    let catalog: ToolCatalog
    let executor: ToolExecutor

    beforeAll(async () => {
        catalog = new ToolCatalog()
        await catalog.warmup()
    })

    beforeEach(() => {
        mockToolCallsInc.mockClear()
        mockToolDurationObserve.mockClear()
        mockToolDurationStartTimer.mockClear()
        mockToolErrorsInc.mockClear()
        mockTrackToolCall.mockClear()
        vi.mocked(trackExecuteSqlGeneration).mockClear()
        vi.mocked(trackToolSpan).mockClear()

        executor = new ToolExecutor(catalog, new InstructionsBuilder(''))
    })

    afterEach(() => {
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it.each([
        { tool: 'execute-sql', useSingleExec: false, type: 'api_5xx' },
        { tool: 'execute-sql', useSingleExec: false, type: 'internal' },
        { tool: 'execute-sql', useSingleExec: true, type: 'internal' },
        { tool: 'execute-sql', useSingleExec: true, type: 'validation' },
        { tool: 'execute-sql', useSingleExec: false, type: 'validation' },
        { tool: 'execute-sql', useSingleExec: false, type: 'memory_limit' },
        { tool: 'execute-sql', useSingleExec: true, type: 'memory_limit' },
        { tool: 'execute-sql', useSingleExec: false, type: 'rate_limited' },
        { tool: 'execute-sql', useSingleExec: true, type: 'rate_limited' },
        { tool: 'execute-sql', useSingleExec: false, type: 'internal', filtered: true },
        { tool: 'execute-sql', useSingleExec: true, type: 'internal', filtered: true },
        { tool: 'posthog-connection-call', useSingleExec: false, type: 'internal', filtered: true },
        { tool: 'posthog-connection-call', useSingleExec: true, type: 'internal', filtered: true },
        { tool: 'posthog-connection-call', useSingleExec: false, type: 'internal', filtered: true, nesting: 'payload' },
        {
            tool: 'posthog-connection-call',
            useSingleExec: false,
            type: 'internal',
            filtered: true,
            nesting: 'arguments',
        },
        { tool: 'read-data-schema', useSingleExec: false, type: 'permission' },
        { tool: 'read-data-schema', useSingleExec: true, type: 'api_5xx' },
    ])(
        'classifies backend result errors without capturing caller content: %j',
        async ({ tool, useSingleExec, type, filtered, nesting }) => {
            const captureException = vi.spyOn(getPostHogClient(), 'captureException').mockImplementation(() => {})
            const capture = vi.spyOn(getPostHogClient(), 'capture').mockImplementation(() => {})
            const captureAi = vi.spyOn(getPostHogClient(), 'captureAi').mockImplementation(() => undefined)
            if (filtered && tool === 'execute-sql') {
                const analytics = await vi.importActual<typeof import('@/hono/analytics')>('@/hono/analytics')
                vi.mocked(trackExecuteSqlGeneration).mockImplementationOnce(analytics.trackExecuteSqlGeneration)
            }
            const tools = catalog
                .getPreBuiltEntries()
                .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))
            const state = makeToolExecutorState(tools, { useSingleExec, suppressAnalytics: false })
            state.context.api = new ApiClient({ apiToken: 'phx_test', baseUrl: 'https://us.posthog.com' })
            state.context.stateManager.getProjectId = vi.fn().mockResolvedValue(2)
            const content = filtered
                ? 'Tool failed: invalid input syntax for type integer: "private-filter@example.com"'
                : 'Tool failed: private caller query. You may retry with adjusted inputs.'
            vi.stubGlobal(
                'fetch',
                vi.fn(async (url) => {
                    if (String(url).endsWith('/target/')) {
                        return new Response(
                            JSON.stringify({
                                project_id: 3,
                                project_name: 'Connected project',
                                organization_id: 'example-org',
                                organization_name: 'Example organization',
                                region: 'US',
                                base_url: 'https://us.posthog.com',
                            })
                        )
                    }
                    const data = {
                        success: false,
                        content,
                        error_type: type,
                        error_code: type === 'validation' ? 'unknown_identifier' : undefined,
                    }
                    return new Response(
                        JSON.stringify(tool === 'posthog-connection-call' ? { status: 200, data } : data)
                    )
                })
            )
            const args = {
                query: filtered || tool === 'execute-sql' ? 'SELECT 1' : { kind: 'events' },
                ...(filtered
                    ? {
                          connectionId: 'example-connection',
                          filters: {
                              properties: [{ key: 'email', type: 'event', value: ['private-filter@example.com'] }],
                          },
                      }
                    : {}),
            }
            const callArgs =
                tool === 'posthog-connection-call'
                    ? { connection_id: '99', tool: 'execute-sql', arguments: nesting ? { [nesting]: args } : args }
                    : args
            const result = await executor.handleToolCall(
                useSingleExec
                    ? { name: 'exec', arguments: { command: `call ${tool} ${JSON.stringify(callArgs)}` } }
                    : { name: tool, arguments: callArgs },
                state
            )

            expect(result).toMatchObject({
                isError: true,
                content: [{ type: 'text', text: `Error: [${tool}]: ${content}` }],
            })
            expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool, error_type: type })
            expect(captureException).toHaveBeenCalledTimes(
                ['validation', 'permission', 'memory_limit', 'rate_limited'].includes(type) ? 0 : 1
            )
            if (filtered) {
                expect(captureException.mock.calls[0]?.[1]?.properties).toMatchObject({ suppress_analytics: true })
            }
            expect(capture).not.toHaveBeenCalled()
            expect(captureAi).not.toHaveBeenCalled()
            const properties = trackToolCallExtras(tool)
            expect(properties).toMatchObject({ $mcp_error_type: type, $mcp_error_message: `Tool failed: ${type}` })
            if (type === 'validation') {
                expect(properties?.$mcp_error_code).toBe('unknown_identifier')
            } else {
                expect(properties).not.toHaveProperty('$mcp_error_code')
            }
            expect(JSON.stringify(properties)).not.toContain('private caller query')
            const errorMetadata = {
                isError: true,
                errorMessage: `Tool failed: ${type}`,
            }
            expect(trackToolSpan).toHaveBeenCalledWith(
                tool,
                expect.objectContaining({
                    distinctId: state.distinctId,
                    requestContext: state.requestContext,
                    suppressAnalytics: false,
                }),
                expect.objectContaining(errorMetadata)
            )
            if (tool === 'execute-sql') {
                expect(trackExecuteSqlGeneration).toHaveBeenCalledOnce()
                expect(vi.mocked(trackExecuteSqlGeneration).mock.calls[0]?.[3]).toMatchObject(errorMetadata)
            }
        }
    )

    it.each<{ status: number; code: string; detail: string; type: string; retryAfter?: string | null }>([
        {
            status: 403,
            code: 'permission_denied',
            detail: 'Your organization restricts MCP access to read-only.',
            type: 'permission',
        },
        { status: 429, code: 'throttled', detail: 'Request was throttled.', type: 'rate_limited' },
        {
            status: 429,
            code: 'api_queries_budget_exceeded',
            detail: 'This project used its hourly query budget.',
            type: 'rate_limited',
        },
        {
            status: 429,
            code: 'scout_spend_limit_reached',
            detail: 'This scout reached its spend limit.',
            type: 'api_4xx',
            retryAfter: null,
        },
        { status: 503, code: 'clickhouse_at_capacity', detail: 'Query service is busy.', type: 'rate_limited' },
        { status: 503, code: 'query_ran_concurrently', detail: 'The query was already running.', type: 'rate_limited' },
        { status: 503, code: 'query_capacity', detail: 'Queries are momentarily at capacity.', type: 'rate_limited' },
        {
            status: 513,
            code: 'clickhouse_memory_limit_exceeded',
            detail: 'Query exceeded its memory limit.',
            type: 'memory_limit',
        },
        { status: 503, code: 'service_unavailable', detail: 'Service unavailable.', type: 'api_5xx' },
    ])('records HTTP $status $code in tool telemetry', async ({ status, code, detail, type, retryAfter = '45' }) => {
        const captureException = vi.spyOn(getPostHogClient(), 'captureException').mockImplementation(() => {})
        const tool = 'execute-sql'
        const entry = catalog.getPreBuiltEntries().find((entry) => entry.name === tool)!
        const state = makeToolExecutorState([toolFromPreBuilt(catalog.getToolByName(tool)!, entry)])
        state.context.api = new ApiClient({ apiToken: 'phx_test', baseUrl: 'https://example.com' })
        state.context.stateManager.getProjectId = vi.fn().mockResolvedValue(2)
        const mockFetch = vi.fn(async () =>
            Response.json(
                { code, detail },
                { status, headers: retryAfter === null ? {} : { 'Retry-After': retryAfter } }
            )
        )
        vi.stubGlobal('fetch', mockFetch)

        const result = await executor.handleToolCall({ name: tool, arguments: { query: 'SELECT 1' } }, state)

        expect(result).toMatchObject({ isError: true })
        if (type === 'api_4xx') {
            expect(result).toMatchObject({ content: [{ text: expect.stringContaining(`code: ${code}`) }] })
            expect(result).not.toMatchObject({ content: [{ text: expect.stringContaining('rate limit exceeded') }] })
            expect(mockFetch).toHaveBeenCalledTimes(1)
        }
        if (type !== 'api_5xx') {
            expect(result).toMatchObject({ content: [{ text: expect.stringContaining(detail) }] })
        }
        if (status === 503) {
            expect(result).toMatchObject({ content: [{ text: expect.stringContaining('Wait at least 45 seconds') }] })
        }
        expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool, error_type: type })
        expect(trackToolCallExtras(tool)).toMatchObject({ $mcp_error_type: type })
        expect(captureException).toHaveBeenCalledTimes(type === 'api_5xx' ? 1 : 0)
    })

    describe('direct tool calls', () => {
        it('records success counter and duration timer', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(makeFakeTool('my-tool') as any)

            await executor.handleToolCall(
                { name: 'my-tool', arguments: {} },
                makeToolExecutorState([{ name: 'my-tool' }])
            )

            expect(mockToolDurationStartTimer).toHaveBeenCalledWith({ tool: 'my-tool' })
            expect(mockToolCallsInc).toHaveBeenCalledWith({ tool: 'my-tool', status: 'success' })
            expect(mockToolDurationStartTimer.mock.results[0]!.value).toHaveBeenCalledWith({ status: 'success' })
        })

        it('records error counter, duration timer, and error classification on failure', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new Error('boom')
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            expect(mockToolCallsInc).toHaveBeenCalledWith({ tool: 'fail-tool', status: 'error' })
            expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool: 'fail-tool', error_type: 'internal' })
            expect(mockToolDurationStartTimer.mock.results[0]!.value).toHaveBeenCalledWith({ status: 'error' })
        })

        it('stamps $mcp_error_type on the analytics event so the dashboard can slice failures by reason', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new Error('boom')
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: { experimentId: 29 } },
                makeState([{ name: 'fail-tool' }])
            )

            // The errored event carries the call's shape too; this is the path the
            // property exists for.
            expect(trackToolCallExtras('fail-tool')).toMatchObject({
                $mcp_error_type: 'internal',
                $mcp_input_keys: ['experimentId'],
            })
        })

        // $mcp_error_message is readable by every analytics viewer in the project, not just
        // the caller that received the tool result — so only messages whose shape WE control
        // are captured. Arbitrary thrown values echo caller input (document previews, SQL
        // fragments, upstream response bodies) and must never reach analytics.
        it.each([
            ['a generic Error', new Error('preview of caller document: SECRET=abc123')],
            ['a thrown string', 'raw string echoing tool input'],
            ['a non-Error object', { secret_payload: 'do not capture' }],
        ])('omits $mcp_error_message when the tool throws %s', async (_label, thrown) => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw thrown
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const extras = trackToolCallExtras('fail-tool')
            expect(extras).toMatchObject({ $mcp_error_type: 'internal' })
            expect(extras).not.toHaveProperty('$mcp_error_message')
            expect(extras).not.toHaveProperty('$mcp_error_code')
            expect(extras).not.toHaveProperty('$mcp_error_field')
        })

        // The code and normalized field path are what make leaf failure modes measurable:
        // $mcp_error_message is free text, so dashboards can't group on it, and the raw
        // attr fragments per array index ("actions__0__...", "actions__3__...").
        it('stamps $mcp_error_code and index-normalized $mcp_error_field for a PostHogValidationError', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new PostHogValidationError({
                        detail: "Email input must contain a 'from' property",
                        attr: 'actions__2__inputs__email',
                        code: 'invalid_input',
                        extra: undefined,
                        url: 'https://us.posthog.com/api/environments/2/hog_flows/',
                        method: 'POST',
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const extras = trackToolCallExtras('fail-tool')
            expect(extras).toMatchObject({
                $mcp_error_type: 'validation',
                $mcp_error_code: 'invalid_input',
                $mcp_error_field: 'actions__N__inputs__email',
            })
            // The detail body echoes caller input, so it must never ride along.
            expect(JSON.stringify(extras)).not.toContain("'from' property")
        })

        // A 4xx that is not a `validation_error` still names its cause in the body. Only
        // identifier-shaped `code` and `attr` values may reach analytics; the free text
        // (`detail`, `message`) echoes caller input and must not.
        it.each<[string, number, string, { $mcp_error_code?: string; $mcp_error_field?: string }]>([
            [
                'a DRF validation body with code and attr',
                400,
                '{"type":"validation_error","code":"invalid_input","detail":"secret-value is bad","attr":"actions__2__config"}',
                { $mcp_error_code: 'invalid_input', $mcp_error_field: 'actions__N__config' },
            ],
            [
                'a {code, message} body',
                400,
                '{"code":"credentials_invalid","message":"secret-value rejected"}',
                { $mcp_error_code: 'credentials_invalid' },
            ],
            [
                'the first item of an error list',
                400,
                '[{"code":"required","attr":"name","detail":"secret-value"},{"code":"other"}]',
                { $mcp_error_code: 'required', $mcp_error_field: 'name' },
            ],
            ['a body without a code', 404, '{"detail":"secret-value not found."}', {}],
            ['a non-JSON body', 400, '<html>secret-value</html>', {}],
            ['a JSON string body', 400, '"secret-value"', {}],
            ['an error list of strings', 400, '["secret-value"]', {}],
            ['a code that is not a string', 400, '{"code":42,"attr":["secret-value"]}', {}],
            ['an overlong code', 400, JSON.stringify({ code: `a${'b'.repeat(64)}`, attr: `f${'g'.repeat(128)}` }), {}],
            ['a code with spaces', 400, '{"code":"secret value here"}', {}],
            ['a code with punctuation', 400, '{"code":"bad-code: secret-value!","attr":"a.b; drop"}', {}],
            ['an uppercase code', 400, '{"code":"INVALID_INPUT"}', {}],
            ['a code with a newline', 400, '{"code":"invalid_input\\n","attr":"name\\n"}', {}],
        ])('records the API error code for a 4xx with %s', async (_label, status, body, expected) => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new PostHogApiError({
                        status,
                        statusText: 'Bad Request',
                        body,
                        url: 'https://us.posthog.com/api/environments/2/hog_functions/?search=secret-value',
                        method: 'POST',
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const extras = trackToolCallExtras('fail-tool')
            expect(extras).toMatchObject({ $mcp_error_type: 'api_4xx', $mcp_error_status: status })
            expect(extras?.$mcp_error_code).toBe(expected.$mcp_error_code)
            expect(extras?.$mcp_error_field).toBe(expected.$mcp_error_field)
            expect(JSON.stringify(extras)).not.toContain('secret-value')
        })

        // A tool that fails inside PostHog's backend answers with an error type and, when the
        // backend knows it, the leaf failure name. Without the name every such failure reads
        // as one `internal` or `validation` bucket.
        it.each([
            ['a code from the backend', 'unknown_identifier', 'unknown_identifier'],
            ['a code with control characters', 'bad\ncode ', 'badcode'],
        ])('stamps $mcp_error_code for an MCPToolResultError with %s', async (_label, errorCode, expected) => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new MCPToolResultError('Tool failed', 'validation', errorCode)
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            expect(trackToolCallExtras('fail-tool')).toMatchObject({
                $mcp_error_type: 'validation',
                $mcp_error_code: expected,
            })
        })

        it('omits $mcp_error_code for an MCPToolResultError without a code', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new MCPToolResultError('Tool failed', 'internal')
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const extras = trackToolCallExtras('fail-tool')
            expect(extras).toMatchObject({ $mcp_error_type: 'internal' })
            expect(extras).not.toHaveProperty('$mcp_error_code')
        })

        it.each([
            [
                'a ToolInputValidationError (value-free field descriptors)',
                new ToolInputValidationError('Invalid input for tool: date_from (invalid_type)', {
                    fields: ['date_from'],
                }),
                'Invalid input for tool: date_from (invalid_type)',
            ],
            [
                'a PostHogValidationError (controlled code + field only, never the detail body)',
                new PostHogValidationError({
                    // detail echoes the caller's offending expression; a query tool caller can
                    // hide a secret here, so it must never reach analytics.
                    detail: 'Unable to resolve field: SECRET=sk_live_abc123',
                    attr: 'query',
                    code: 'invalid_input',
                    extra: undefined,
                    url: 'https://us.posthog.com/api/environments/2/query/',
                    method: 'POST',
                }),
                'Validation error: invalid_input (field: query)',
            ],
            [
                'a TimeoutError',
                Object.assign(new Error('deadline of 30000ms exceeded while calling https://internal.example'), {
                    name: 'TimeoutError',
                }),
                'Tool call timed out',
            ],
        ])('stamps $mcp_error_message for %s', async (_label, thrown, expected) => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw thrown
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            expect(trackToolCallExtras('fail-tool')).toMatchObject({ $mcp_error_message: expected })
        })

        // An API-layer rejection used to carry no structured field, so it was only
        // reachable by string-parsing $mcp_error_message. It now populates the same
        // property a local schema rejection does — the API's free-text `detail` still
        // never reaches analytics.
        it('stamps $mcp_validation_fields for an API validation error, without the detail body', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new PostHogValidationError({
                        detail: 'Unable to resolve field: SECRET=sk_live_abc123',
                        attr: 'series.0.event',
                        code: 'invalid_input',
                        extra: undefined,
                        url: 'https://us.posthog.com/api/environments/2/query/',
                        method: 'POST',
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const extras = trackToolCallExtras('fail-tool')
            expect(extras).toMatchObject({
                $mcp_error_type: 'validation',
                // Array indices collapse here too, matching the schema path.
                $mcp_validation_fields: ['series.N.event:invalid_input'],
            })
            expect(JSON.stringify(extras)).not.toContain('sk_live_abc123')
        })

        it('rebuilds PostHogApiError messages from status + path, never the response body or query string', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new PostHogApiError({
                        status: 502,
                        statusText: 'Bad Gateway',
                        body: '{"secret": "upstream response body must not leak"}',
                        url: 'https://us.posthog.com/api/environments/2/insights/?token=sk_live_secret',
                        method: 'GET',
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            expect(trackToolCallExtras('fail-tool')).toMatchObject({
                $mcp_error_message: 'HTTP 502 Bad Gateway on GET /api/environments/2/insights/',
            })
        })

        it('truncates $mcp_error_message and strips control characters, keeping newlines', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    // ToolInputValidationError.message is passed through verbatim, so it exercises
                    // the sanitizer/truncation path in extractErrorMessage.
                    throw new ToolInputValidationError(`line2\x00\x08${'x'.repeat(3000)}`, { fields: ['date_from'] })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const message = trackToolCallExtras('fail-tool')?.$mcp_error_message as string
            expect(message.startsWith('line2xxx')).toBe(true)
            expect(message).toHaveLength(2048)
        })

        it('carries the upstream status alongside the error type for API failures', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('execute-sql', async () => {
                    throw new PostHogRateLimitError({
                        body: '{}',
                        url: 'https://us.posthog.com/api/environments/2/mcp_tools/execute_sql/',
                        method: 'POST',
                        retryAfterSeconds: 5,
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'execute-sql', arguments: {} },
                makeToolExecutorState([{ name: 'execute-sql' }])
            )

            expect(trackToolCallExtras('execute-sql')).toMatchObject({
                $mcp_error_type: 'rate_limited',
                $mcp_error_status: 429,
                // Subclasses of PostHogApiError get the same rebuilt-safe message shape.
                $mcp_error_message: 'HTTP 429 Too Many Requests on POST /api/environments/2/mcp_tools/execute_sql/',
            })
        })

        it('classifies a downstream 429 as rate_limited, keeping it out of the error rate', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('execute-sql', async () => {
                    throw new PostHogRateLimitError({
                        body: '{}',
                        url: 'https://us.posthog.com/api/environments/2/mcp_tools/execute_sql/',
                        method: 'POST',
                        retryAfterSeconds: 5,
                    })
                }) as any
            )

            await executor.handleToolCall(
                { name: 'execute-sql', arguments: {} },
                makeToolExecutorState([{ name: 'execute-sql' }])
            )

            expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool: 'execute-sql', error_type: 'rate_limited' })
        })

        it('classifies a 429 wrapped in a cause chain as rate_limited', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('execute-sql', async () => {
                    throw wrapError(
                        'Failed to run query',
                        new PostHogRateLimitError({
                            body: '{}',
                            url: 'https://us.posthog.com/api/environments/2/mcp_tools/execute_sql/',
                            method: 'POST',
                            retryAfterSeconds: null,
                        })
                    )
                }) as any
            )

            await executor.handleToolCall(
                { name: 'execute-sql', arguments: {} },
                makeToolExecutorState([{ name: 'execute-sql' }])
            )

            expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool: 'execute-sql', error_type: 'rate_limited' })
        })

        it.each([
            ['a transport error', (error: Error): Error => error],
            [
                'a transport error wrapped in a cause chain',
                (error: Error): Error => wrapError('Failed to get insight', error),
            ],
        ])('classifies a request deadline on %s as timeout', async (_label, wrap) => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('insight-query', async () => {
                    throw wrap(
                        new PostHogTransportError({
                            url: 'https://us.posthog.com/api/environments/2/insights/1/',
                            method: 'GET',
                            attempts: 1,
                            retryable: true,
                            cause: new DOMException('No response within 120 seconds', 'TimeoutError'),
                        })
                    )
                }) as any
            )

            await executor.handleToolCall(
                { name: 'insight-query', arguments: {} },
                makeToolExecutorState([{ name: 'insight-query' }])
            )

            expect(mockToolErrorsInc).toHaveBeenCalledWith({ tool: 'insight-query', error_type: 'timeout' })
        })

        it('records validation_error without starting a timer', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                name: 'strict-tool',
                build() {
                    return this.base
                },
                base: { schema: z.object({ required_field: z.string() }), handler: vi.fn(), _meta: undefined },
            } as any)

            await executor.handleToolCall(
                { name: 'strict-tool', arguments: {} },
                makeToolExecutorState([{ name: 'strict-tool' }])
            )

            expect(mockToolCallsInc).toHaveBeenCalledWith({ tool: 'strict-tool', status: 'validation_error' })
            expect(mockToolDurationStartTimer).not.toHaveBeenCalled()
        })

        // The direct path used to return before tracking, so a schema rejection in
        // 'tools' mode produced no `$mcp_tool_call` at all — leaving every
        // exec-vs-direct error comparison silently flattering direct mode. Pin both
        // the event and the value-free diagnostics that make it actionable.
        it('emits an errored analytics event with the rejected fields on a schema rejection', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                name: 'strict-tool',
                build() {
                    return this.base
                },
                base: { schema: z.object({ required_field: z.string() }), handler: vi.fn(), _meta: undefined },
            } as any)

            await executor.handleToolCall(
                { name: 'strict-tool', arguments: { requiredField: 'sent under the wrong name' } },
                makeToolExecutorState([{ name: 'strict-tool' }])
            )

            // Exactly one event: the rejection returns before the handler runs, so
            // neither the success nor the catch tracker can also fire. A second emit
            // here would double-count the call in every error-rate metric.
            const calls = mockTrackToolCall.mock.calls.filter((c) => c[0] === 'strict-tool')
            expect(calls).toHaveLength(1)
            const call = calls[0]!
            expect(call[2]).toBe(true)
            // No handler ran, so the call carries no duration (mirrors the exec path).
            expect(call[1]).toBe(0)
            expect(trackToolCallExtras('strict-tool')).toMatchObject({
                $mcp_error_type: 'validation',
                $mcp_input_keys: ['requiredField'],
                // `:undefined` is the received type — the param was absent, not
                // mistyped, which is what separates an alias slip from a coercion bug.
                $mcp_validation_fields: ['required_field:invalid_type:undefined'],
            })
        })

        it('stamps the emptiness the response builder recorded', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('query-error-tracking-issues-list', async () => ({ results: [] })) as any
            )

            await executor.handleToolCall(
                { name: 'query-error-tracking-issues-list', arguments: {} },
                makeToolExecutorState([{ name: 'query-error-tracking-issues-list' }])
            )

            expect(trackToolCallExtras('query-error-tracking-issues-list')).toMatchObject({
                mcp_result_empty: true,
            })
        })

        // The shape is read from the raw input, before preprocess folds the alias away.
        it('stamps the input keys and the alias used on a successful direct call', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                name: 'alias-tool',
                build() {
                    return this.base
                },
                base: {
                    schema: z.preprocess(normalizeParamAliases({ id: ['experimentId'] }), z.object({ id: z.number() })),
                    handler: vi.fn().mockResolvedValue('ok'),
                    _meta: undefined,
                },
            } as any)

            await executor.handleToolCall(
                { name: 'alias-tool', arguments: { experimentId: 29, llm_model: 'claude', context: {} } },
                makeState([{ name: 'alias-tool' }])
            )

            const call = mockTrackToolCall.mock.calls.find((c) => c[0] === 'alias-tool')!
            expect(call[2]).toBe(false)
            expect(call[4]).toMatchObject({
                // SDK-injected arguments are not something the agent chose to send.
                $mcp_input_keys: ['experimentId'],
                $mcp_input_aliases_used: ['experimentId:id'],
            })
            expect(JSON.stringify(call[4])).not.toContain('29')
        })

        // `params.arguments` is whatever JSON arrived. A string or array is rejected by
        // the schema, and must not be walked as if it were an argument object first.
        it('records no input keys when arguments is not an object', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(makeFakeTool('ok-tool') as any)

            await executor.handleToolCall(
                { name: 'ok-tool', arguments: 'x'.repeat(10_000) as unknown as Record<string, unknown> },
                makeState([{ name: 'ok-tool' }])
            )

            const call = mockTrackToolCall.mock.calls.find((c) => c[0] === 'ok-tool')!
            expect(call[2]).toBe(true)
            expect(call[4]).not.toHaveProperty('$mcp_input_keys')
        })

        it('stamps the input keys on a rejected direct call, without an alias property', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                name: 'strict-tool',
                build() {
                    return this.base
                },
                base: { schema: z.object({ required_field: z.string() }), handler: vi.fn(), _meta: undefined },
            } as any)

            await executor.handleToolCall(
                { name: 'strict-tool', arguments: { requiredField: 'x' } },
                makeState([{ name: 'strict-tool' }])
            )

            const extras = trackToolCallExtras('strict-tool')
            expect(extras).toMatchObject({ $mcp_input_keys: ['requiredField'] })
            expect(extras).not.toHaveProperty('$mcp_input_aliases_used')
        })

        it('returns the structured tool error when the session lookup fails', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('failing-tool', async () => {
                    throw new Error('boom')
                }) as any
            )
            const state = makeState([{ name: 'failing-tool' }])
            vi.mocked(state.reqCtx.getEffectiveSessionUuid).mockRejectedValue(new Error('redis down'))

            const result = await executor.handleToolCall({ name: 'failing-tool', arguments: {} }, state)

            expect((result as any).isError).toBe(true)
        })

        it('records error for unknown tool', async () => {
            await executor.handleToolCall({ name: 'nonexistent', arguments: {} }, makeToolExecutorState([]))

            expect(mockToolCallsInc).toHaveBeenCalledWith({ tool: 'nonexistent', status: 'error' })
        })
    })

    describe('single-exec mode', () => {
        function execState(): ResolvedState {
            // Mirror getFilteredTools: full tool objects with real schemas and
            // handlers, so exec's inner dispatch (schema validation, handler
            // call) behaves as in production.
            const tools = catalog
                .getPreBuiltEntries()
                .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))
            return makeToolExecutorState(tools as any, { useSingleExec: true })
        }

        it('emits no exec-labelled counter or timer on success', async () => {
            await executor.handleToolCall({ name: 'exec', arguments: { command: 'tools' } }, execState())

            expect(callsFor(mockToolCallsInc, 'exec')).toHaveLength(0)
            expect(callsFor(mockToolDurationStartTimer, 'exec')).toHaveLength(0)
        })

        // Without the verb, every non-`call` command lands in one undifferentiated
        // `exec` bucket — schema discovery, tool search and a mistyped verb become
        // indistinguishable, and `unknown_command` records nothing to diagnose.
        // `$mcp_exec_target_tool` is what links an `info <tool>` to the `call <tool>`
        // that follows it, and is the only trace of an attempted unknown tool.
        it.each([
            ['tools', { $mcp_exec_verb: 'tools' }],
            ['info docs-search', { $mcp_exec_verb: 'info', $mcp_exec_target_tool: 'docs-search' }],
            ['schema docs-search query', { $mcp_exec_verb: 'schema', $mcp_exec_target_tool: 'docs-search' }],
            // A verb or tool name we don't recognize is caller text, so the event
            // records that it was unrecognized rather than the token itself.
            ['frobnicate whatever', { $mcp_exec_verb: 'unrecognized' }],
            ['call not-a-real-tool {}', { $mcp_exec_verb: 'call', $mcp_exec_target_tool: 'unrecognized' }],
            [
                'learn -s "funnel conversion"',
                {
                    $mcp_exec_verb: 'learn',
                    exec_learn_kind: 'search',
                    exec_search_query: 'funnel conversion',
                },
            ],
        ])('stamps the exec verb and target for "%s"', async (command, expected) => {
            await executor.handleToolCall({ name: 'exec', arguments: { command } }, execState())

            const call = mockTrackToolCall.mock.calls.at(-1)
            expect(call?.[4]).toMatchObject(expected)
        })

        it.each([
            ['an empty results envelope', async () => ({ results: [] }), true],
            ['a populated result', async () => ({ results: [{ id: 1 }] }), false],
        ])('reports emptiness of %s on an exec-routed call', async (_label, handler, empty) => {
            const tool = { ...makeFakeTool('query-error-tracking-issues-list', handler).base }
            await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'call query-error-tracking-issues-list {}' } },
                makeToolExecutorState([{ name: 'query-error-tracking-issues-list', ...tool }], { useSingleExec: true })
            )

            const extras = mockTrackToolCall.mock.calls.at(-1)?.[4]
            expect(extras?.mcp_result_empty).toBe(empty ? true : undefined)
        })

        // In exec mode the inner arguments are JSON inside `command`, so the direct
        // path's wiring alone would record nothing about the shape of nearly every call.
        it('stamps the inner input keys and alias on an exec call', async () => {
            await executor.handleToolCall(
                {
                    name: 'exec',
                    arguments: { command: 'call feature-flag-get-definition-by-key {"flagKey": "checkout-v2"}' },
                },
                execState()
            )

            const extras = mockTrackToolCall.mock.calls.at(-1)?.[4]
            expect(extras).toMatchObject({
                $mcp_exec_verb: 'call',
                $mcp_input_keys: ['flagKey'],
                $mcp_input_aliases_used: ['flagKey:key'],
            })
            expect(JSON.stringify(extras)).not.toContain('checkout-v2')
        })

        it.each([
            ['info docs-search'],
            ['schema docs-search query'],
            ['tools'],
            // An unparseable body carries no keys either.
            ['call docs-search {not json'],
        ])('stamps no input keys for "%s"', async (command) => {
            await executor.handleToolCall({ name: 'exec', arguments: { command } }, execState())

            expect(mockTrackToolCall.mock.calls.at(-1)?.[4]).not.toHaveProperty('$mcp_input_keys')
        })

        it.each(['gated_tool', 'tool_not_granted'] as const)('stamps the target tool on %s', async (reason) => {
            const state = execState()
            state.allTools = state.allTools.filter((tool) => tool.name !== 'notebooks-partial-update')
            if (reason === 'gated_tool') {
                state.flagGatedTools = [{ name: 'notebooks-partial-update', supersededBy: ['notebooks-update-cell'] }]
            } else {
                state.scopeGatedTools = []
                state.flagGatedTools = []
                state.heldTools = new Set(['docs-search'])
            }

            await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'call notebooks-partial-update {}' } },
                state
            )

            const [toolName, , , , extras] = mockTrackToolCall.mock.calls.at(-1) ?? []
            expect(toolName).toBe('notebooks-partial-update')
            expect(extras).toMatchObject({
                $mcp_exec_verb: 'call',
                $mcp_exec_target_tool: 'notebooks-partial-update',
                $mcp_error_code: reason,
            })
        })

        it('emits inner tool name for counter and duration on inner tool call', async () => {
            await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'call docs-search {"query": "test"}' } },
                execState()
            )

            const innerCounts = callsFor(mockToolCallsInc, 'docs-search')
            expect(innerCounts.length).toBeGreaterThan(0)
            expect(innerCounts[0].status).toMatch(/^(success|error)$/)

            const innerDurations = mockToolDurationObserve.mock.calls.filter((c: any[]) => c[0]?.tool === 'docs-search')
            expect(innerDurations.length).toBeGreaterThan(0)

            expect(callsFor(mockToolCallsInc, 'exec')).toHaveLength(0)
        })

        it('classifies inner tool errors under the inner tool name, not exec', async () => {
            await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'call docs-search {"query": "test"}' } },
                execState()
            )

            const innerClassifications = callsFor(mockToolErrorsInc, 'docs-search')
            const execClassifications = callsFor(mockToolErrorsInc, 'exec')

            expect(innerClassifications.length).toBeGreaterThan(0)
            expect(innerClassifications[0].error_type).toBeTruthy()
            expect(execClassifications).toHaveLength(0)
        })

        it('records inner validation_error without a duration observation', async () => {
            await executor.handleToolCall({ name: 'exec', arguments: { command: 'call docs-search {}' } }, execState())

            expect(callsFor(mockToolCallsInc, 'docs-search')).toEqual([
                { tool: 'docs-search', status: 'validation_error' },
            ])
            const innerDurations = mockToolDurationObserve.mock.calls.filter((c: any[]) => c[0]?.tool === 'docs-search')
            expect(innerDurations).toHaveLength(0)
            expect(callsFor(mockToolCallsInc, 'exec')).toHaveLength(0)
        })

        it('classifies inner validation failures as validation, not internal', async () => {
            await executor.handleToolCall({ name: 'exec', arguments: { command: 'call docs-search {}' } }, execState())

            expect(callsFor(mockToolErrorsInc, 'docs-search')).toEqual([
                { tool: 'docs-search', error_type: 'validation' },
            ])
            expect(callsFor(mockToolErrorsInc, 'exec')).toHaveLength(0)
        })

        // Dispatcher rejections are agent mistakes, not server faults: they must not
        // land in the `internal` bucket the error-rate alert watches, their server
        // metrics stay on `exec` (no inner tool ran), and they must carry a value-free
        // message so the failure is debuggable from analytics. The analytics event names
        // the tool the agent was trying to call when the command named a known one, so
        // a malformed call shows up against that tool instead of the generic `exec` bucket.
        it.each([
            ['call nonexistent-tool-xyz {}', 'unknown_tool', 'exec'],
            ['frobnicate', 'unknown_command', 'exec'],
            ['docs-search {"query":"funnels"}', 'tool_as_command', 'docs-search'],
            ['call docs-search {not json}', 'invalid_json', 'docs-search'],
            ['call docs-search "funnels"', 'invalid_json', 'docs-search'],
        ])('classifies %s as validation', async (command, reason, analyticsTool) => {
            await executor.handleToolCall({ name: 'exec', arguments: { command } }, execState())

            expect(callsFor(mockToolCallsInc, 'exec')).toEqual([{ tool: 'exec', status: 'validation_error' }])
            expect(callsFor(mockToolErrorsInc, 'exec')).toEqual([{ tool: 'exec', error_type: 'validation' }])
            expect(mockTrackToolCall.mock.calls.map((c) => c[0])).toEqual([analyticsTool])
            expect(trackToolCallExtras(analyticsTool)).toMatchObject({
                $mcp_error_type: 'validation',
                $mcp_error_code: reason,
                $mcp_error_message: `Exec command rejected: ${reason}`,
            })
        })

        it('classifies a scope-gated tool as permission, not validation', async () => {
            // The agent can't fix this by sending different input — the connection has
            // to be reauthorized, which is what the permission-rate alert watches for.
            const state = execState()
            state.scopeGatedTools = [{ name: 'gated-tool', missingScopes: ['insight:read'] }] as any

            await executor.handleToolCall({ name: 'exec', arguments: { command: 'info gated-tool' } }, state)

            expect(callsFor(mockToolErrorsInc, 'exec')).toEqual([{ tool: 'exec', error_type: 'permission' }])
            expect(trackToolCallExtras('exec')).toMatchObject({
                $mcp_error_message: 'Exec command rejected: missing_scope',
            })
        })

        it('emits an errored event when the exec wrapper schema rejects the arguments', async () => {
            const result = await executor.handleToolCall({ name: 'exec', arguments: { cmd: 'tools' } }, execState())

            expect((result as any).isError).toBe(true)
            expect(callsFor(mockToolCallsInc, 'exec')).toEqual([{ tool: 'exec', status: 'validation_error' }])
            const call = mockTrackToolCall.mock.calls.find((c) => c[0] === 'exec')
            expect(call?.[1]).toBe(0)
            expect(call?.[2]).toBe(true)
            expect(call?.[4]).toMatchObject({
                $mcp_input_keys: ['cmd'],
                $mcp_error_type: 'validation',
            })
            expect(call?.[4]).not.toHaveProperty('$mcp_exec_verb')
        })

        // Reading a stored skill is one of the most common tool calls, and nearly all of
        // them arrive here, as JSON inside a command string rather than as tool arguments.
        // Without this the event records that *a* skill was read but never which one.
        describe('skill reads', () => {
            function lastExtras(): Record<string, unknown> {
                return (mockTrackToolCall.mock.calls.at(-1)?.[4] ?? {}) as Record<string, unknown>
            }

            /** A context whose skill fetch resolves, so the success path runs. */
            function contextThatServes(): any {
                return {
                    api: mockApi({ request: vi.fn().mockResolvedValue({ name: 'conductor', body: 'skill body' }) }),
                    cache: {},
                    env: {},
                    stateManager: { getProjectId: vi.fn().mockResolvedValue('2') },
                    sessionManager: {},
                    getDistinctId: vi.fn(),
                    trackEvent: vi.fn(),
                }
            }

            /** A context whose skill fetch 404s — a deleted, renamed, or unreadable skill. */
            function contextThatRejects(): any {
                return {
                    ...contextThatServes(),
                    api: mockApi({
                        request: vi.fn().mockRejectedValue(
                            new PostHogApiError({
                                status: 404,
                                statusText: 'Not Found',
                                body: '{"detail":"Not found."}',
                                url: 'https://us.posthog.com/api/projects/2/llm_skills/name/conductor/',
                                method: 'GET',
                            })
                        ),
                    }),
                }
            }

            /** A context whose skill fetch 404s with the store's own lookup detail,
             *  which is the only 404 the dispatcher rewrites into a plain result. */
            function contextThatMisses(): any {
                return {
                    ...contextThatServes(),
                    api: mockApi({
                        request: vi.fn().mockRejectedValue(
                            new PostHogApiError({
                                status: 404,
                                statusText: 'Not Found',
                                body: '{"detail":"Skill with name \'conductor\' not found."}',
                                url: 'https://us.posthog.com/api/projects/2/llm_skills/name/conductor/',
                                method: 'GET',
                            })
                        ),
                    }),
                }
            }

            function execStateWith(context: any): ResolvedState {
                return { ...execState(), context }
            }

            it.each([
                ['a body read', 'call skill-get {"skill_name":"conductor"}', { $mcp_skill_name: 'conductor' }],
                [
                    'a paged continuation',
                    'call skill-get {"skill_name":"conductor","body_offset":5000}',
                    { $mcp_skill_name: 'conductor', $mcp_skill_body_offset: 5000 },
                ],
                [
                    'a bundled-file read',
                    'call skill-file-get {"skill_name":"conductor","file_path":"references/x.md"}',
                    { $mcp_skill_name: 'conductor' },
                ],
            ])('records the skill when %s succeeds', async (_label, command, expected) => {
                await executor.handleToolCall(
                    { name: 'exec', arguments: { command } },
                    execStateWith(contextThatServes())
                )

                expect(lastExtras()).toMatchObject(expected)
            })

            // A skill that was never delivered is not usage. Stamping it would let a
            // deleted skill that agents keep requesting read as popular.
            it.each([
                ['a body read', 'call skill-get {"skill_name":"conductor","body_offset":5000}'],
                ['a bundled-file read', 'call skill-file-get {"skill_name":"conductor","file_path":"x.md"}'],
            ])('records no skill when %s fails', async (_label, command) => {
                await executor.handleToolCall(
                    { name: 'exec', arguments: { command } },
                    execStateWith(contextThatRejects())
                )

                expect(lastExtras()).not.toHaveProperty('$mcp_skill_name')
                expect(lastExtras()).not.toHaveProperty('$mcp_skill_body_offset')
            })

            // The agent reads a lookup miss as a plain result, but the miss rate has to
            // stay measurable. Recording the rewritten result as a success would hide
            // every deleted or renamed skill agents keep asking for.
            it('records a rewritten lookup miss as a failed call', async () => {
                const response: any = await executor.handleToolCall(
                    { name: 'exec', arguments: { command: 'call skill-get {"skill_name":"conductor"}' } },
                    execStateWith(contextThatMisses())
                )

                expect(response.isError).toBeFalsy()
                expect(mockTrackToolCall.mock.calls.at(-1)?.[2]).toBe(true)
                expect(lastExtras()).not.toHaveProperty('$mcp_skill_name')
                expect(lastExtras()).toMatchObject({ $mcp_error_type: 'api_4xx', $mcp_error_status: 404 })
                expect(callsFor(mockToolErrorsInc, 'skill-get')).toEqual([{ tool: 'skill-get', error_type: 'api_4xx' }])
            })

            // Dropping the skill must not take the exec properties with it — those are
            // stamped on failures by design, and are the only record of what was tried.
            it('keeps the exec verb and target when a skill read fails', async () => {
                await executor.handleToolCall(
                    { name: 'exec', arguments: { command: 'call skill-get {"skill_name":"conductor"}' } },
                    execStateWith(contextThatRejects())
                )

                expect(lastExtras()).toMatchObject({
                    $mcp_exec_verb: 'call',
                    $mcp_exec_target_tool: 'skill-get',
                })
            })

            it.each([
                // The agent's text, not a skill that could exist — same rule the exec
                // verb and target follow.
                ['a skill name outside the store’s own shape', 'call skill-get {"skill_name":"../../etc/passwd"}'],
                ['a non-skill tool', 'call docs-search {"query":"skill_name"}'],
            ])('records no skill for %s', async (_label, command) => {
                await executor.handleToolCall(
                    { name: 'exec', arguments: { command } },
                    execStateWith(contextThatServes())
                )

                expect(lastExtras()).not.toHaveProperty('$mcp_skill_name')
            })

            it('records the skill in direct tools mode too', async () => {
                const tools = catalog
                    .getPreBuiltEntries()
                    .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))

                await executor.handleToolCall(
                    { name: 'skill-get', arguments: { skill_name: 'conductor' } },
                    makeToolExecutorState(tools as any, { context: contextThatServes() })
                )

                expect(trackToolCallExtras('skill-get')).toMatchObject({ $mcp_skill_name: 'conductor' })
            })
        })
    })

    describe('render-ui', () => {
        const uiAppTool = {
            name: 'survey-get',
            annotations: { readOnlyHint: true },
            _meta: { ui: { resourceUri: URI_MAP['survey'] } },
        }

        it('emits an errored event when the wrapper schema rejects the arguments', async () => {
            const result = await executor.handleToolCall(
                { name: 'render-ui', arguments: { toolName: 'survey-get' } },
                makeState([uiAppTool], { useSingleExec: true, renderUiEnabled: true })
            )

            expect((result as any).isError).toBe(true)
            expect(callsFor(mockToolCallsInc, 'render-ui')).toEqual([{ tool: 'render-ui', status: 'validation_error' }])
            const call = mockTrackToolCall.mock.calls.find((c) => c[0] === 'render-ui')
            expect(call?.[1]).toBe(0)
            expect(call?.[2]).toBe(true)
            expect(call?.[4]).toMatchObject({
                $mcp_input_keys: ['toolName'],
                $mcp_error_type: 'validation',
            })
        })
    })

    describe('home revision', () => {
        const servedHome: HomeAccess = { host: 'claude', flag: 'test', audience: true, awaitingFirstEvent: false }

        function fakeRedis(): ConstructorParameters<typeof HomeRevisions>[0] {
            const values = new Map<string, string>()
            return {
                get: vi.fn(async (key: string) => values.get(key) ?? null),
                set: vi.fn(async (key: string, value: string) => {
                    values.set(key, value)
                    return 'OK'
                }),
            }
        }

        function revisionState(
            name: string,
            options: {
                home?: HomeAccess | undefined
                useSingleExec: boolean
                redis: ReturnType<typeof fakeRedis>
                handler?: () => Promise<unknown>
            }
        ): ResolvedState {
            const base = makeToolExecutorState([])
            const fake = makeFakeTool(name, options.handler)
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(fake as any)
            const tool = { name, annotations: { readOnlyHint: isReadOnlyDefinition(name) } }
            return makeToolExecutorState([{ ...tool, ...fake.base }], {
                useSingleExec: options.useSingleExec,
                home: options.home,
                homeRevisions: new HomeRevisions(options.redis),
                context: {
                    ...base.context,
                    getDistinctId: vi.fn().mockResolvedValue('user-1'),
                    stateManager: {
                        getProjectId: vi.fn().mockResolvedValue('7'),
                        getApiKey: vi.fn().mockResolvedValue({ suppress_analytics: false }),
                    },
                } as any,
            })
        }

        async function call(name: string, state: ResolvedState, useSingleExec: boolean): Promise<unknown> {
            const result = await executor.handleToolCall(
                useSingleExec ? { name: 'exec', arguments: { command: `call ${name} {}` } } : { name, arguments: {} },
                state
            )
            await new Promise((resolve) => setTimeout(resolve, 0))
            return result
        }

        function revisionOf(state: ResolvedState, distinctId: string, projectId: number): Promise<number | null> {
            return state.homeRevisions!.read(
                { ...state.context, getDistinctId: vi.fn().mockResolvedValue(distinctId) },
                projectId
            )
        }

        it.each([
            { tool: 'dashboard-update', mode: 'a direct call', useSingleExec: false },
            { tool: 'dashboard-update', mode: 'an exec call', useSingleExec: true },
            { tool: 'insight-create', mode: 'a direct call', useSingleExec: false },
        ])('records a successful $tool through $mode for that user and project', async ({ tool, useSingleExec }) => {
            const redis = fakeRedis()
            const state = revisionState(tool, { home: servedHome, useSingleExec, redis })

            await call(tool, state, useSingleExec)

            expect(await revisionOf(state, 'user-1', 7)).toBeGreaterThan(0)
            expect(await revisionOf(state, 'user-2', 7)).toBe(0)
            expect(await revisionOf(state, 'user-1', 8)).toBe(0)
            expect(redis.set).toHaveBeenCalledWith(expect.any(String), expect.any(String), 'EX', 24 * 60 * 60)
        })

        it.each([
            { tool: 'dashboard-get', change: 'a read-only call' },
            { tool: 'create-feature-flag', change: 'a write the page does not show' },
        ])('does not record $change', async ({ tool }) => {
            const redis = fakeRedis()

            await call(tool, revisionState(tool, { home: servedHome, useSingleExec: false, redis }), false)

            expect(redis.set).not.toHaveBeenCalled()
        })

        it.each([
            { mode: 'a direct call', useSingleExec: false },
            { mode: 'an exec call', useSingleExec: true },
        ])('does not record a failed write through $mode', async ({ useSingleExec }) => {
            const redis = fakeRedis()

            await call(
                'dashboard-update',
                revisionState('dashboard-update', {
                    home: servedHome,
                    useSingleExec,
                    redis,
                    handler: () => Promise.reject(new Error('boom')),
                }),
                useSingleExec
            )

            expect(redis.set).not.toHaveBeenCalled()
        })

        it.each([
            { caller: 'a caller in the control arm', home: { ...servedHome, flag: 'control' as const } },
            { caller: 'a caller outside the audience', home: { ...servedHome, audience: false } },
            { caller: 'a caller with no home access', home: undefined },
        ])('does not record a write from $caller', async ({ home }) => {
            const redis = fakeRedis()

            await call(
                'dashboard-update',
                revisionState('dashboard-update', { home, useSingleExec: false, redis }),
                false
            )

            expect(redis.set).not.toHaveBeenCalled()
        })

        it('answers a write that succeeded when the revision cannot be stored, and counts the Redis error', async () => {
            const redis = fakeRedis()
            redis.set = vi.fn().mockRejectedValue(new Error('redis down'))
            vi.spyOn(console, 'warn').mockImplementation(() => {})
            const captureException = vi.spyOn(getPostHogClient(), 'captureException').mockImplementation(() => {})

            const result = await call(
                'dashboard-update',
                revisionState('dashboard-update', { home: servedHome, useSingleExec: false, redis }),
                false
            )

            expect(result).not.toMatchObject({ isError: true })
            await vi.waitFor(() =>
                expect(mockRedisOperationsInc).toHaveBeenCalledWith({ operation: 'set', status: 'error' })
            )
            expect(captureException).not.toHaveBeenCalled()
        })
    })
})
