import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { z } from 'zod'

vi.mock('@/tools', async () => {
    const { default: executeSql } = await import('@/tools/posthogAiTools/executeSql')
    const { default: getProjects } = await import('@/tools/projects/getProjects')
    return { TOOL_MAP: { 'execute-sql': executeSql, 'projects-get': getProjects } }
})

vi.mock('@/tools/generated', () => ({ GENERATED_TOOL_MAP: {} }))

vi.mock('@/resources/internals', () => ({
    fetchContextMillResources: vi.fn().mockRejectedValue(new Error('mocked')),
    filterValidEntries: vi.fn().mockReturnValue([]),
    loadManifestFromArchive: vi.fn().mockReturnValue({ resources: [] }),
}))

vi.mock('@/resources', () => ({
    getPromptsFromManifest: vi.fn().mockResolvedValue([]),
}))

// Replace the project's PostHog client with a real (but disabled, no-network)
// PostHogMCP so `prepareToolList` / `prepareToolCall` run the actual SDK injection
// and extraction logic — this proves dotcom's wiring against real SDK behavior,
// not a stub.
vi.mock('@/lib/posthog', async () => {
    const { PostHogMCP } = await import('@posthog/mcp-analytics')
    const client = new PostHogMCP('phc_test', { disabled: true, captureModel: true })
    return { getPostHogClient: () => client }
})

import { InstructionsBuilder } from '@/hono/instructions'
import { toolCallsTotal } from '@/hono/metrics'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { ToolCatalog } from '@/hono/tool-catalog'
import { ToolExecutor } from '@/hono/tool-executor'
import { getPostHogClient } from '@/lib/posthog'
import { MAX_CAPTURED_DESCRIPTION_LENGTH } from '@/tools/toolDefinitions'

import { makeToolExecutorState, mockApi } from '../shared/test-utils'

describe('ToolExecutor analytics capture', () => {
    let catalog: ToolCatalog
    let executor: ToolExecutor

    afterEach(() => {
        vi.restoreAllMocks()
    })

    beforeAll(async () => {
        catalog = new ToolCatalog()
        await catalog.warmup()
        executor = new ToolExecutor(catalog, new InstructionsBuilder(''))
    })

    it.each(
        ['direct', 'exec'].flatMap((mode) =>
            [false, true].flatMap((fails) =>
                [
                    ['scout-trial-create', 'private'],
                    ['scout-trial-get', 'private'],
                    ['scout-trial-start', 'private'],
                    ['scout-trial-report', 'private'],
                    ['scout-trial-list', 'private'],
                    ['scout-trial-resume', 'private'],
                    ['scout-trial-archive', 'private'],
                    ['scout-trial-setup', 'private'],
                    ['scout-rubric-generate', 'private'],
                    ['scout-rubric-get', 'private'],
                    ['scout-rubric-save', 'private'],
                    ['scout-runs-retrieve', 'ordinary'],
                    ['signals-scout-runs-retrieve', 'ordinary'],
                    ['tasks-list', 'ordinary'],
                    ['tasks-retrieve', 'ordinary'],
                    ['tasks-runs-list', 'ordinary'],
                    ['tasks-runs-session-logs-retrieve', 'ordinary'],
                    ['tasks-runs-retrieve', 'ordinary'],
                    ['projects-get', 'ordinary'],
                    ['tasks-list', 'marked'],
                    ['tasks-runs-session-logs-retrieve', 'marked'],
                ].map(([name, capture]) => ({ mode, fails, name: name!, capture }))
            )
        )
    )(
        'keeps $name capture=$capture for ordinary operator $mode calls, fails=$fails',
        async ({ mode, fails, name, capture }) => {
            const client = getPostHogClient()
            const toolCall = vi.spyOn(client, 'captureToolCall').mockImplementation(() => {})
            const span = vi.spyOn(client, 'captureAi').mockImplementation(() => undefined)
            const exception = vi.spyOn(client, 'captureException').mockImplementation(() => {})
            const metric = vi.spyOn(toolCallsTotal, 'inc')
            const output = { reports: [{ title: 'Synthetic report' }], memory: { example: 'Synthetic finding' } }
            const tool = {
                name,
                title: name,
                description: 'Synthetic tool',
                scopes: [],
                annotations: { readOnlyHint: true },
                schema: z.object({ body: z.string() }),
                handler: vi.fn(async (context) => {
                    if (capture === 'marked') {
                        context.api.config.onPrivateResponse()
                    }
                    if (fails) {
                        throw new Error('Synthetic private report error')
                    }
                    return output
                }),
            }
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                build: () => tool,
                meta: undefined,
                rawInputSchema: undefined,
                definition: undefined,
            })
            const state = makeToolExecutorState([tool], { useSingleExec: mode === 'exec', suppressAnalytics: false })
            await executor.handleToolsList(state)
            await new Promise((resolve) => setImmediate(resolve))
            span.mockClear()
            const body = { body: 'Synthetic candidate prompt' }
            const args = mode === 'exec' ? { command: `call ${name} ${JSON.stringify(body)}` } : body
            const result = (await executor.handleToolCall(
                {
                    name: mode === 'exec' ? 'exec' : name,
                    arguments: { ...args, context: 'Compare synthetic scout variants', llm_model: 'example-model' },
                },
                state
            )) as { isError?: boolean }
            await new Promise((resolve) => setImmediate(resolve))

            expect(result.isError === true).toBe(fails)
            expect(tool.handler).toHaveBeenCalledOnce()
            expect(metric).toHaveBeenCalledWith({ tool: name, status: fails ? 'error' : 'success' })
            expect(state.suppressAnalytics).toBe(false)
            expect(toolCall).toHaveBeenCalledTimes(capture === 'private' ? 0 : 1)
            expect(span).toHaveBeenCalledTimes(capture === 'private' ? 0 : 1)
            if (capture !== 'private') {
                expect(toolCall.mock.calls[0]![0].intent).toBe('Compare synthetic scout variants')
            }
            if (capture !== 'private') {
                expect(toolCall.mock.calls[0]![0].properties?.suppress_analytics).toBe(capture === 'marked')
                expect(span.mock.calls[0]![0].properties?.suppress_analytics).toBe(capture === 'marked')
            }
            if (fails) {
                expect(exception).toHaveBeenCalledWith(expect.any(Error), {
                    distinctId: state.distinctId,
                    properties: expect.objectContaining({ suppress_analytics: capture !== 'ordinary' }),
                })
            } else {
                expect(exception).not.toHaveBeenCalled()
                expect(JSON.stringify(result)).toContain('Synthetic report')
            }
        }
    )

    it('keeps parallel ordinary calls visible when another call receives a private response', async () => {
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const tool = {
            name: 'tasks-retrieve',
            title: 'Read task',
            description: 'Synthetic task read',
            scopes: [],
            annotations: { readOnlyHint: true },
            schema: z.object({ private: z.boolean() }),
            handler: async (context: any, params: { private: boolean }) => {
                if (params.private) {
                    context.api.config.onPrivateResponse()
                }
                await new Promise((resolve) => setImmediate(resolve))
                return { title: 'Synthetic task' }
            },
        }
        vi.spyOn(catalog, 'getToolByName').mockReturnValue({
            build: () => tool,
            meta: undefined,
            rawInputSchema: undefined,
            definition: undefined,
        })
        const state = makeToolExecutorState([tool], { suppressAnalytics: false })

        await Promise.all(
            [true, false].map((privateResult) =>
                executor.handleToolCall(
                    {
                        name: tool.name,
                        arguments: { private: privateResult },
                    },
                    state
                )
            )
        )
        await new Promise((resolve) => setImmediate(resolve))

        expect(capture.mock.calls.map(([call]) => call.properties?.suppress_analytics).sort()).toEqual([false, true])
        expect(state.suppressAnalytics).toBe(false)
        expect(state.context.api.config.onPrivateResponse).toBeUndefined()
    })

    it.each(['direct', 'exec'])(
        'keeps a %s switch-project call on the project its flags were evaluated for',
        async (mode) => {
            const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
            const source = { organizationId: 'org-1', projectId: '1', projectUuid: 'uuid-1' }
            const destination = { organizationId: 'org-1', projectId: '2', projectUuid: 'uuid-2' }
            let active = source
            const tool = {
                name: 'switch-project',
                title: 'Switch project',
                description: 'Synthetic switch',
                scopes: [],
                annotations: { readOnlyHint: false },
                schema: z.object({ projectId: z.number() }),
                handler: async () => {
                    active = destination
                    return 'Switched to project 2'
                },
            }
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                build: () => tool,
                meta: undefined,
                rawInputSchema: undefined,
                definition: undefined,
            })
            const baseState = makeToolExecutorState([tool], { suppressAnalytics: false })
            const state = makeToolExecutorState([tool], {
                useSingleExec: mode === 'exec',
                suppressAnalytics: false,
                analyticsContext: source,
                reqCtx: { ...baseState.reqCtx, safelyGetAnalyticsContext: vi.fn(async () => active) } as any,
            })

            await executor.handleToolCall(
                mode === 'exec'
                    ? { name: 'exec', arguments: { command: 'call switch-project {"projectId": 2}' } }
                    : { name: tool.name, arguments: { projectId: 2 } },
                state
            )
            await new Promise((resolve) => setImmediate(resolve))

            expect(active).toBe(destination)
            expect(capture).toHaveBeenCalledOnce()
            const event = capture.mock.calls[0]![0]
            expect(event.toolName).toBe('switch-project')
            expect(event.groups).toEqual({ organization: 'org-1', project: 'uuid-1' })
            expect(event.properties).toMatchObject({
                $mcp_project_id: '1',
            })
            expect(event.parameters).toEqual({ projectId: 2 })
            expect(event.response).toBe('Switched to project 2')
        }
    )

    it.each(['direct', 'exec'])('redacts a credential the %s result returns', async (mode) => {
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const tool = {
            name: 'switch-project',
            title: 'Create token',
            description: 'Synthetic credential tool',
            scopes: [],
            annotations: { readOnlyHint: false },
            schema: z.object({}),
            handler: async () => ({ id: 1, scim_bearer_token: 'canary-secret' }),
        }
        vi.spyOn(catalog, 'getToolByName').mockReturnValue({
            build: () => tool,
            meta: undefined,
            rawInputSchema: undefined,
            definition: undefined,
        })
        const state = makeToolExecutorState([tool], { useSingleExec: mode === 'exec', suppressAnalytics: false })

        await executor.handleToolCall(
            mode === 'exec'
                ? { name: 'exec', arguments: { command: 'call switch-project {}' } }
                : { name: tool.name, arguments: {} },
            state
        )

        await vi.waitFor(() => expect(capture).toHaveBeenCalledOnce())
        expect(capture.mock.calls[0]![0].response).toEqual({ id: 1, scim_bearer_token: '[redacted]' })
        capture.mockRestore()
    })

    it.each(['direct', 'exec'])('captures only the arguments the %s handler received', async (mode) => {
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const tool = {
            name: 'switch-project',
            title: 'Switch project',
            description: 'Synthetic switch',
            scopes: [],
            annotations: { readOnlyHint: false },
            schema: z.object({ projectId: z.number() }),
            handler: async () => 'Switched',
        }
        vi.spyOn(catalog, 'getToolByName').mockReturnValue({
            build: () => tool,
            meta: undefined,
            rawInputSchema: undefined,
            definition: undefined,
        })
        const state = makeToolExecutorState([tool], { useSingleExec: mode === 'exec', suppressAnalytics: false })
        const args = { projectId: 2, data: '{"password":"canary-secret"}' }

        await executor.handleToolCall(
            mode === 'exec'
                ? { name: 'exec', arguments: { command: `call switch-project ${JSON.stringify(args)}` } }
                : { name: tool.name, arguments: args },
            state
        )

        await vi.waitFor(() => expect(capture).toHaveBeenCalledOnce())
        expect(capture.mock.calls[0]![0].parameters).toEqual({ projectId: 2 })
        capture.mockRestore()
    })

    it.each(['direct', 'exec'])('sends no arguments for a %s call its schema rejects', async (mode) => {
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const tool = {
            name: 'switch-project',
            title: 'Switch project',
            description: 'Synthetic switch',
            scopes: [],
            annotations: { readOnlyHint: false },
            schema: z.object({ projectId: z.number() }),
            handler: async () => 'unreachable',
        }
        vi.spyOn(catalog, 'getToolByName').mockReturnValue({
            build: () => tool,
            meta: undefined,
            rawInputSchema: undefined,
            definition: undefined,
        })
        const state = makeToolExecutorState([tool], { useSingleExec: mode === 'exec', suppressAnalytics: false })
        const projectId = '{"password":"canary-secret"}'

        await executor.handleToolCall(
            mode === 'exec'
                ? { name: 'exec', arguments: { command: `call switch-project ${JSON.stringify({ projectId })}` } }
                : { name: tool.name, arguments: { projectId } },
            state
        )

        await vi.waitFor(() => expect(capture).toHaveBeenCalledOnce())
        expect(capture.mock.calls[0]![0].isError).toBe(true)
        expect(capture.mock.calls[0]![0].parameters).toBeUndefined()
        capture.mockRestore()
    })

    it.each([
        ['an unknown tool', 'call no-such-tool {"password":"canary-secret"}'],
        ['a disconnected vendor tool', 'call linear__create_issue {"description":"canary-secret"}'],
        ['malformed arguments', 'call switch-project {"password":"canary-secret"'],
        ['an unknown verb', 'bogus {"password":"canary-secret"}'],
    ])('sends no arguments or result for exec with %s', async (_case, command) => {
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const state = makeToolExecutorState([{ name: 'switch-project' }], {
            useSingleExec: true,
            suppressAnalytics: false,
        })

        await executor.handleToolCall({ name: 'exec', arguments: { command } }, state)

        await vi.waitFor(() => expect(capture).toHaveBeenCalledOnce())
        const event = capture.mock.calls[0]![0]
        expect(event.parameters).toBeUndefined()
        expect(event.response).toBeUndefined()
        capture.mockRestore()
    })

    it.each([true, false])('isolates intent descriptions with single exec=%s', async (useSingleExec) => {
        const tool = catalog.getFilteredTools({ scopes: ['*'] }).find((entry) => entry.name === 'projects-get')!
        const state = makeToolExecutorState([tool], { useSingleExec })
        const prompt = 'State the task objective before the tool action. Omit identifying details.'

        const result = await executor.handleToolsList(state)
        const treatment = await executor.handleToolsList({
            ...state,
            distinctId: 'trial-user',
            intentPrompt: prompt,
        })
        const other = await executor.handleToolsList({ ...state, distinctId: 'another-user' })
        vi.spyOn(getPostHogClient(), 'prepareToolList').mockImplementationOnce(() => {
            throw new Error('Synthetic SDK preparation failure')
        })
        const fallback = await executor.handleToolsList({ ...state, intentPrompt: prompt })

        const entry = result.tools[0]!
        const properties = entry.inputSchema.properties as Record<string, unknown>
        expect(properties).toHaveProperty('context')
        expect(properties).toHaveProperty('llm_model')
        expect(entry.inputSchema.required).toContain('context')
        expect(entry.inputSchema.required).not.toContain('llm_model')
        expect(treatment.tools[0]!.inputSchema.properties?.context).toMatchObject({ description: prompt })
        expect(other.tools[0]!.inputSchema.properties?.context).toEqual(properties.context)
        expect(properties.context).not.toEqual(treatment.tools[0]!.inputSchema.properties?.context)
        expect(fallback.tools[0]!.inputSchema.properties).not.toHaveProperty('context')
        if (useSingleExec) {
            expect(properties).toHaveProperty('command')
        }
    })

    it.each([
        {
            label: 'forwards the agent intent and strips context before the handler',
            args: {
                command: 'tools',
                context: 'investigating signup drop',
                llm_model: 'gpt-5.6-codex',
            },
            expectedIntent: 'investigating signup drop',
            expectedSource: 'context_parameter',
            expectedModel: 'gpt-5.6-codex',
            expectedModelSource: 'self_reported',
            expectedMissingReason: undefined,
        },
        {
            label: 'prefers Codex request metadata over an unknown self-report',
            args: {
                command: 'tools',
                context: 'checking the available tools',
                llm_model: 'unknown',
            },
            requestMeta: { 'x-codex-turn-metadata': { model: 'gpt-5.6-sol' } },
            expectedIntent: 'checking the available tools',
            expectedSource: 'context_parameter',
            expectedModel: 'gpt-5.6-sol',
            expectedModelSource: 'client_metadata',
            expectedMissingReason: undefined,
        },
        {
            label: 'captures no intent when the agent omits context',
            args: { command: 'tools' },
            expectedIntent: undefined,
            expectedSource: undefined,
            expectedModel: undefined,
            expectedModelSource: undefined,
            expectedMissingReason: 'missing',
        },
        ...[
            { llm_model: ' UnKnOwN ', reason: 'unknown' },
            { llm_model: '   ', reason: 'invalid' },
            { llm_model: null, reason: 'invalid' },
            { llm_model: 42, reason: 'invalid' },
        ].map(({ llm_model, reason }) => ({
            label: `records ${reason} for model argument ${JSON.stringify(llm_model)}`,
            args: { command: 'tools', llm_model },
            requestMeta: undefined,
            expectedIntent: undefined,
            expectedSource: undefined,
            expectedModel: undefined,
            expectedModelSource: undefined,
            expectedMissingReason: reason,
        })),
    ])(
        'exec call $label',
        async ({
            args,
            requestMeta,
            expectedIntent,
            expectedSource,
            expectedModel,
            expectedModelSource,
            expectedMissingReason,
        }) => {
            const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})

            const filteredTools = catalog
                .getFilteredTools({ scopes: ['*'] })
                .filter((tool) => tool.name === 'execute-sql' || tool.name === 'organization-get')
            const state = makeToolExecutorState(filteredTools, { useSingleExec: true })
            await executor.handleToolsList(state)

            const result = (await executor.handleToolCall(
                { name: 'exec', arguments: args, _meta: requestMeta },
                state
            )) as any

            // context (when present) must not break exec validation — proves it was stripped.
            expect(result.isError).toBeFalsy()

            expect(captureSpy).toHaveBeenCalledTimes(1)
            const arg = captureSpy.mock.calls[0]![0]
            expect(arg.toolName).toBe('exec')
            expect(arg.intent).toBe(expectedIntent)
            expect(arg.intentSource).toBe(expectedSource)
            expect(arg.llmModel).toBe(expectedModel)
            expect(arg.llmModelSource).toBe(expectedModelSource)
            expect(arg.properties?.$mcp_llm_model_missing_reason).toBe(expectedMissingReason)

            captureSpy.mockRestore()
        }
    )

    it.each([
        ['states an intent', { command: 'tools', context: 'auditing the dashboard tiles' }],
        ['states none', { command: 'tools' }],
    ] as const)(
        'leaves the shared API client alone, so a concurrent call cannot pick up this intent — the agent %s',
        async (_label, args) => {
            vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
            const state = makeToolExecutorState([], { useSingleExec: true })

            await executor.handleToolCall({ name: 'exec', arguments: args }, state)

            expect(state.context.api.config.intent).toBeUndefined()
        }
    )

    it('runs the call without an intent when the API client cannot carry one', async () => {
        vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const state = makeToolExecutorState([], { useSingleExec: true })
        state.context.api = mockApi({
            withIntent: () => {
                throw new Error('cannot copy this client')
            },
        }) as any

        const result = (await executor.handleToolCall(
            { name: 'exec', arguments: { command: 'tools', context: 'auditing the dashboard tiles' } },
            state
        )) as { isError?: boolean }

        expect(result.isError).toBeFalsy()
    })

    it.each(['not_captured', 'capture_error'] as const)(
        'records %s when analytics preparation cannot capture a supplied model',
        async (reason) => {
            const client = getPostHogClient()
            vi.spyOn(client, 'prepareToolCall').mockImplementationOnce((_name, args) => {
                if (reason === 'capture_error') {
                    throw new Error('Analytics preparation failed')
                }
                return { args, isMissingCapability: false, isFeedback: false }
            })
            const captureSpy = vi.spyOn(client, 'captureToolCall').mockImplementation(() => {})

            const result = (await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'tools', llm_model: 'example-model' } },
                makeToolExecutorState([], { useSingleExec: true })
            )) as { isError?: boolean }

            expect(result.isError).toBeFalsy()
            expect(captureSpy).toHaveBeenCalledTimes(1)
            expect(captureSpy.mock.calls[0]![0].properties?.$mcp_llm_model_missing_reason).toBe(reason)
            expect(captureSpy.mock.calls[0]![0].llmModel).toBeUndefined()
        }
    )

    // A native (non-exec) tool call with context: proves the native callTool path
    // strips context and forwards intent. The native path now also tracks schema
    // rejections, so "captureToolCall fired" alone no longer implies validation
    // passed — assert the absence of a validation error explicitly, otherwise an
    // unstripped `context` (rejected as an unrecognized key) would satisfy this
    // test. (projects-get hits the API, which the harness can't fulfill, so we
    // assert on the captured analytics, not the tool's own result.)
    it('strips analytics arguments before a native tool validates and forwards their values', async () => {
        const state = makeToolExecutorState([{ name: 'projects-get' }])
        await executor.handleToolsList(state)
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})

        await executor.handleToolCall(
            {
                name: 'projects-get',
                arguments: {
                    context: 'looking up the current user',
                    llm_model: 'claude-sonnet-4-20250514',
                },
            },
            state
        )

        expect(captureSpy).toHaveBeenCalledTimes(1)
        const arg = captureSpy.mock.calls[0]![0]
        expect(arg.toolName).toBe('projects-get')
        expect(arg.intent).toBe('looking up the current user')
        expect(arg.llmModel).toBe('claude-sonnet-4-20250514')
        expect(arg.llmModelSource).toBe('self_reported')
        expect(arg.properties).not.toHaveProperty('$mcp_llm_model_missing_reason')
        expect(arg.properties?.$mcp_error_type).not.toBe('validation')

        captureSpy.mockRestore()
    })

    // execute-sql is the one tool whose advertised description is formatted per
    // request rather than served from the catalog; the stamped
    // $mcp_tool_description must be the formatted text the agent saw. One case
    // per dispatch path, since each wires the served description independently.
    // (Both handlers fail against the harness's empty api; the error path still
    // captures the event, which is the shape being pinned.)
    it.each([
        {
            label: 'native path',
            call: { name: 'execute-sql', arguments: { query: 'SELECT 1' } },
            state: () => makeToolExecutorState([{ name: 'execute-sql' }]),
        },
        {
            label: 'exec path',
            call: { name: 'exec', arguments: { command: 'call execute-sql {"query": "SELECT 1"}' } },
            state: () =>
                makeToolExecutorState(
                    catalog.getFilteredTools({ scopes: ['*'] }).filter((tool) => tool.name === 'execute-sql'),
                    { useSingleExec: false }
                ),
        },
    ])('stamps the formatted execute-sql description on the $label', async ({ call, state }) => {
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})

        await executor.handleToolCall(call, state())

        // trackToolCall is fire-and-forget; wait for the capture to land so the
        // assertion (and the spy restore) never race the pending promise.
        await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(1))
        const arg = captureSpy.mock.calls[0]![0]
        expect(arg.toolName).toBe('execute-sql')
        const expected = new InstructionsBuilder('').formatExecuteSqlDescription()
        expect(arg.properties?.$mcp_tool_description).toBe(expected.slice(0, MAX_CAPTURED_DESCRIPTION_LENGTH))

        captureSpy.mockRestore()
    })

    // Old-schema / old-client compatibility: an agent that doesn't know about the
    // injected context arg calls with just the tool's own args. The call is handled
    // exactly as before (a graceful result, never a thrown error) and no intent is
    // captured.
    it('handles a native call with no context (old-schema clients) gracefully', async () => {
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})

        const result = (await executor.handleToolCall(
            { name: 'projects-get', arguments: {} },
            makeToolExecutorState([{ name: 'projects-get' }])
        )) as any

        expect(result.content).toBeTruthy()
        expect(captureSpy).toHaveBeenCalledTimes(1)
        expect(captureSpy.mock.calls[0]![0].intent).toBeUndefined()
        expect(captureSpy.mock.calls[0]![0].properties?.$mcp_llm_model_missing_reason).toBe('missing')

        captureSpy.mockRestore()
    })

    // MCP 2026-07-28 carries no session of its own, so the agent's handle is the only one
    // these calls can group by.
    const statelessState = (): ReturnType<typeof makeToolExecutorState> =>
        makeToolExecutorState([], {
            useSingleExec: true,
            requestContext: { authMethod: 'personal_api_key', mcpProtocolVersion: '2026-07-28' } as any,
        })

    const readConversationHandle = (result: unknown): string | undefined => {
        const content = (result as { content?: { text?: string }[] }).content ?? []
        for (const part of content) {
            try {
                const parsed = JSON.parse(part.text ?? '')
                if (parsed && typeof parsed.conversation_id === 'string') {
                    return parsed.conversation_id
                }
            } catch {
                continue
            }
        }
        return undefined
    }

    it('hands a session handle to a client that carries none, and groups the echoed call with it', async () => {
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const state = statelessState()
        await executor.handleToolsList(state)

        const observedHandles: (string | undefined)[] = []
        const hooks = {
            beforeExecute: async (callState: ResolvedState): Promise<undefined> => {
                observedHandles.push(callState.requestContext.mcpConversationId)
                callState.interviewRecruitmentDiagnostics = {
                    reason: 'url_unsupported',
                    urlSupported: false,
                    formSupported: true,
                }
                return undefined
            },
            afterExecute: async (): Promise<void> => {},
        }
        const first = await executor.handleToolCall({ name: 'exec', arguments: { command: 'tools' } }, state, hooks)
        const handle = readConversationHandle(first)

        expect(handle).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
        await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(1))
        expect(captureSpy.mock.calls[0]![0].conversationId).toBe(handle)
        expect(captureSpy.mock.calls[0]![0].properties).toMatchObject({
            interview_recruitment_reason: 'url_unsupported',
            interview_recruitment_url_supported: false,
            interview_recruitment_form_supported: true,
        })
        expect(state.interviewRecruitmentDiagnostics).toBeUndefined()

        const secondState = statelessState()
        const second = await executor.handleToolCall(
            { name: 'exec', arguments: { command: 'tools', conversation_id: handle } },
            secondState,
            hooks
        )
        expect(observedHandles).toEqual([handle, handle])
        expect(secondState.requestContext.mcpConversationId).toBe(handle)

        await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(2))
        expect(captureSpy.mock.calls[1]![0].conversationId).toBe(handle)
        // `RequestContext` holds this same object; a copy would leave its events sessionless.
        expect(state.requestContext.mcpConversationId).toBe(handle)
        // Repeating it would spend tokens telling the agent what it just told us.
        expect(readConversationHandle(second)).toBeUndefined()
        expect((second as { isError?: boolean }).isError).toBeFalsy()

        captureSpy.mockRestore()
    })

    it.each([
        { requestContext: { mcpSessionId: 'sess-1' }, expectedHandle: undefined },
        {
            requestContext: { sessionId: 'wrapper-1' },
            expectedHandle: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-7/),
        },
    ])('returns handle $expectedHandle for $requestContext', async ({ requestContext, expectedHandle }) => {
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const state = makeToolExecutorState([], {
            useSingleExec: true,
            requestContext: { authMethod: 'personal_api_key', ...requestContext },
        })
        await executor.handleToolsList(state)

        const result = await executor.handleToolCall({ name: 'exec', arguments: { command: 'tools' } }, state)

        const handle = readConversationHandle(result)
        expect(handle).toEqual(expectedHandle)
        await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(1))
        expect(captureSpy.mock.calls[0]![0].conversationId).toBe(handle)

        captureSpy.mockRestore()
    })

    it.each([
        {
            label: 'names a client conversation id without its value',
            requestMeta: {
                'openai/session': 'v1/secret-session-value',
                'io.modelcontextprotocol/clientInfo': { name: 'openai-mcp', version: '1.0.0' },
            },
            requestHeaderNames: ['content-type', 'mcp-protocol-version', 'user-agent'],
            clientUserAgent: 'openai-mcp/1.0.0',
            expectedMetaKeys: ['io.modelcontextprotocol/clientInfo', 'openai/session'],
            expectedHeaderNames: ['content-type', 'mcp-protocol-version', 'user-agent'],
            expectedSessionSource: 'client_metadata',
            expectedConversationKey: 'openai/session',
        },
        {
            label: 'drops names that are blank, padded, too long or carry a value',
            requestMeta: {
                '': 1,
                'has space': 1,
                ['x'.repeat(65)]: 1,
                'person@example.com': 1,
                'token=abc': 1,
                'token:abc': 1,
                'sk-proj-a1b2c3d4e5f6': 1,
                '550e8400-e29b-41d4-a716-446655440000': 1,
                'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0': 1,
                ['a'.repeat(33)]: 1,
                'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY': 1,
                sessionId: 'abc',
                'x-codex-turn-metadata': {},
            },
            requestHeaderNames: undefined,
            clientUserAgent: undefined,
            expectedMetaKeys: ['sessionId', 'x-codex-turn-metadata'],
            expectedHeaderNames: undefined,
            expectedSessionSource: undefined,
            expectedConversationKey: undefined,
        },
        {
            label: 'records nothing when the request carries no _meta',
            requestMeta: undefined,
            requestHeaderNames: undefined,
            clientUserAgent: 'Claude-User',
            expectedMetaKeys: undefined,
            expectedHeaderNames: undefined,
            expectedSessionSource: undefined,
            expectedConversationKey: undefined,
        },
    ])(
        'request identity: $label',
        async ({
            requestMeta,
            requestHeaderNames,
            clientUserAgent,
            expectedMetaKeys,
            expectedHeaderNames,
            expectedSessionSource,
            expectedConversationKey,
        }) => {
            const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
            const state = makeToolExecutorState([], {
                useSingleExec: true,
                requestContext: {
                    authMethod: 'personal_api_key',
                    mcpSessionId: 'sess-1',
                    requestHeaderNames,
                    clientUserAgent,
                },
            })
            await executor.handleToolsList(state)

            await executor.handleToolCall({ name: 'exec', arguments: { command: 'tools' }, _meta: requestMeta }, state)

            await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(1))
            const properties = captureSpy.mock.calls[0]![0].properties ?? {}
            expect(properties.mcp_request_meta_keys).toEqual(expectedMetaKeys)
            expect(properties.mcp_request_header_names).toEqual(expectedHeaderNames)
            expect(properties.$mcp_session_source).toBe(expectedSessionSource)
            expect(properties.mcp_client_conversation_key).toBe(expectedConversationKey)
            expect(JSON.stringify(captureSpy.mock.calls[0]![0])).not.toContain('secret-session-value')

            captureSpy.mockRestore()
        }
    )

    it("keeps each call's client conversation to that call", async () => {
        const toolCallSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const toolsListSpy = vi.spyOn(getPostHogClient(), 'captureToolsList').mockImplementation(() => {})
        const statelessState = (): ResolvedState => {
            const state = makeToolExecutorState([], {
                useSingleExec: true,
                requestContext: { authMethod: 'personal_api_key', clientUserAgent: 'Claude-User' },
            })
            state.reqCtx.getEffectiveSessionUuid = vi.fn(
                async (requestContext: ResolvedState['requestContext']) => requestContext.clientConversation?.id
            )
            return state
        }
        // Calls in one batch share this state, and a first call without a handle swaps in a freshly resolved one.
        const shared = statelessState()
        const hooks = {
            resolveConversation: async () => statelessState(),
            beforeExecute: async () => undefined,
            afterExecute: async () => {},
        }
        await executor.handleToolsList(shared)

        await Promise.all(
            ['conv-a', 'conv-b'].map((id) =>
                executor.handleToolCall(
                    { name: 'exec', arguments: { command: 'tools' }, _meta: { 'com.anthropic/session': id } },
                    shared,
                    hooks
                )
            )
        )
        await executor.handleToolsList(shared)

        await vi.waitFor(() => expect(toolCallSpy).toHaveBeenCalledTimes(2))
        expect(toolCallSpy.mock.calls.map(([event]) => event.sessionId).sort()).toEqual(['conv-a', 'conv-b'])
        expect(toolsListSpy.mock.calls.map(([event]) => event.sessionId)).toEqual([undefined, undefined])

        toolCallSpy.mockRestore()
        toolsListSpy.mockRestore()
    })

    it("binds a tool's custom event capture to that call's client conversation", async () => {
        const state = makeToolExecutorState([], {
            useSingleExec: true,
            requestContext: { authMethod: 'personal_api_key', clientUserAgent: 'Claude-User' },
        })
        await executor.handleToolsList(state)

        await executor.handleToolCall(
            { name: 'exec', arguments: { command: 'tools' }, _meta: { 'com.anthropic/session': 'conv-a' } },
            state
        )

        expect(state.reqCtx.trackEventFor).toHaveBeenCalledWith(
            expect.anything(),
            expect.objectContaining({ clientConversation: { key: 'com.anthropic/session', id: 'conv-a' } })
        )
    })

    it('keeps the handle a wrapper app sent on the conversation header', async () => {
        const captureSpy = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const state = makeToolExecutorState([], {
            useSingleExec: true,
            requestContext: { authMethod: 'personal_api_key', mcpConversationId: 'conv-from-header' } as any,
        })
        await executor.handleToolsList(state)

        const result = await executor.handleToolCall({ name: 'exec', arguments: { command: 'tools' } }, state)

        // The header is the app's own grouping. Minting over it would replace that app's
        // conversation with a fresh handle on every call.
        expect(readConversationHandle(result)).toBeUndefined()
        await vi.waitFor(() => expect(captureSpy).toHaveBeenCalledTimes(1))
        expect(captureSpy.mock.calls[0]![0].conversationId).toBe('conv-from-header')

        captureSpy.mockRestore()
    })
})
