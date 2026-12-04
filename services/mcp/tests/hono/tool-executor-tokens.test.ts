import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

const { mockTrackToolCall, mockTrackExecuteSqlGeneration } = vi.hoisted(() => ({
    mockTrackToolCall: vi.fn(),
    mockTrackExecuteSqlGeneration: vi.fn(),
}))

vi.mock('@/hono/analytics', () => ({
    trackToolCall: mockTrackToolCall,
    trackExecuteSqlGeneration: mockTrackExecuteSqlGeneration,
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

import { InstructionsBuilder } from '@/hono/instructions'
import { ToolCatalog } from '@/hono/tool-catalog'
import { ToolExecutor } from '@/hono/tool-executor'
import { estimateTokens } from '@/lib/estimate-tokens'

import { makeToolExecutorState, toolFromPreBuilt } from '../shared/test-utils'

type FakeToolBase = {
    schema: z.ZodObject<Record<string, never>>
    handler: ReturnType<typeof vi.fn>
    _meta?: { ui?: { resourceUri?: string } }
}

function makeFakeTool(
    name: string,
    handler: () => Promise<unknown> = async () => 'ok',
    _meta?: { ui?: { resourceUri?: string } }
): { name: string; build: () => FakeToolBase; base: FakeToolBase } {
    return {
        name,
        build() {
            return this.base
        },
        base: {
            schema: z.object({}),
            handler: vi.fn().mockImplementation(handler),
            _meta,
        },
    }
}

function joinedText(response: { content: Array<{ text: string }> }): string {
    return response.content.map((part) => part.text).join('')
}

describe('ToolExecutor token estimates', () => {
    let catalog: ToolCatalog
    let executor: ToolExecutor

    beforeAll(async () => {
        catalog = new ToolCatalog()
        await catalog.warmup()
    })

    beforeEach(() => {
        mockTrackToolCall.mockClear()
        mockTrackExecuteSqlGeneration.mockClear()
        executor = new ToolExecutor(catalog, new InstructionsBuilder(''))
    })

    afterEach(() => {
        vi.restoreAllMocks()
    })

    describe('direct tool calls', () => {
        it('emits the execute-sql generation with the validated args', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({
                name: 'execute-sql',
                build() {
                    return this.base
                },
                base: {
                    schema: z.object({ query: z.string() }),
                    handler: vi.fn().mockResolvedValue('ok'),
                },
            } as any)

            await executor.handleToolCall(
                { name: 'execute-sql', arguments: { query: 'SELECT 1' } },
                makeToolExecutorState([{ name: 'execute-sql' }])
            )

            expect(mockTrackExecuteSqlGeneration).toHaveBeenCalledTimes(1)
            const [toolName, args, , meta] = mockTrackExecuteSqlGeneration.mock.calls[0]!
            expect(toolName).toBe('execute-sql')
            expect(args).toEqual({ query: 'SELECT 1' })
            expect(meta.isError).toBe(false)
        })

        it('does not emit a generation for other tools', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(makeFakeTool('my-tool') as any)

            await executor.handleToolCall(
                { name: 'my-tool', arguments: {} },
                makeToolExecutorState([{ name: 'my-tool' }])
            )

            expect(mockTrackExecuteSqlGeneration).not.toHaveBeenCalled()
        })

        it('measures output tokens from the returned text, not the re-serialized payload', async () => {
            const handlerResult = {
                rows: [
                    { id: 1, name: 'alpha' },
                    { id: 2, name: 'beta' },
                ],
            }
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('my-tool', async () => handlerResult) as any
            )

            const response = (await executor.handleToolCall(
                { name: 'my-tool', arguments: {} },
                makeToolExecutorState([{ name: 'my-tool' }])
            )) as any

            const [toolName, , isError, , extra] = mockTrackToolCall.mock.calls[0]!
            expect(toolName).toBe('my-tool')
            expect(isError).toBe(false)
            expect(extra.input_tokens).toBe(estimateTokens({}))
            expect(extra.output_tokens).toBe(estimateTokens(joinedText(response)))
            // Regression: the estimate must not measure JSON.stringify of the whole
            // payload — the {content:[...]} wrapper and escaping inflate the count.
            expect(extra.output_tokens).not.toBe(estimateTokens(response))
        })

        it('excludes structuredContent from the output estimate for UI tools', async () => {
            const handlerResult = {
                rows: [
                    { id: 1, name: 'alpha' },
                    { id: 2, name: 'beta' },
                ],
            }
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('ui-tool', async () => handlerResult, { ui: { resourceUri: 'ui://test-app' } }) as any
            )

            const response = (await executor.handleToolCall(
                { name: 'ui-tool', arguments: {} },
                makeToolExecutorState([{ name: 'ui-tool' }])
            )) as any

            // structuredContent rides along for UI tools but must not be double-billed.
            expect(response.structuredContent).not.toBeUndefined()
            const [, , , , extra] = mockTrackToolCall.mock.calls[0]!
            expect(extra.output_tokens).toBe(estimateTokens(joinedText(response)))
        })

        it('omits token estimates on error', async () => {
            vi.spyOn(catalog, 'getToolByName').mockReturnValue(
                makeFakeTool('fail-tool', async () => {
                    throw new Error('boom')
                }) as any
            )

            await executor.handleToolCall(
                { name: 'fail-tool', arguments: {} },
                makeToolExecutorState([{ name: 'fail-tool' }])
            )

            const [toolName, , isError, , extra] = mockTrackToolCall.mock.calls[0]!
            expect(toolName).toBe('fail-tool')
            expect(isError).toBe(true)
            // The error path carries the failure classification ($mcp_error_type) but
            // never token estimates — those only make sense on a successful call.
            expect(extra).not.toHaveProperty('input_tokens')
            expect(extra).not.toHaveProperty('output_tokens')
        })
    })

    describe('exec wrapper event', () => {
        it('measures output tokens from the text returned by exec', async () => {
            const tools = catalog
                .getFilteredTools({ scopes: ['*'] })
                .filter((tool) => tool.name === 'execute-sql' || tool.name === 'organization-get')

            const response = (await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'tools' } },
                makeToolExecutorState(tools, { useSingleExec: true })
            )) as any

            const execCall = mockTrackToolCall.mock.calls.find((call) => call[0] === 'exec')!
            expect(execCall[2]).toBe(false)
            expect(execCall[4].input_tokens).toBe(estimateTokens({ command: 'tools' }))
            expect(execCall[4].output_tokens).toBe(estimateTokens(joinedText(response)))
            expect(execCall[4].output_tokens).not.toBe(estimateTokens(response))
        })

        it.each([
            ['an exec inner call', true],
            ['a direct tool call', false],
        ])('bounds %s to the client limit and records the returned size', async (_, useSingleExec) => {
            const tools = catalog
                .getPreBuiltEntries()
                .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))
            const target = tools.find((t) => t.name === 'docs-search')! as any
            target.handler = vi.fn(async () => ({
                results: Array.from({ length: 5_000 }, (_, i) => ({ id: i, body: 'x'.repeat(200) })),
            }))
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({ ...target, build: () => target } as any)
            const state = makeToolExecutorState(tools as any, {
                useSingleExec,
                clientProfile: {
                    ...makeToolExecutorState([]).clientProfile,
                    capabilities: { supportsInstructions: false, toolResultTokenLimit: 10_000 },
                } as any,
            })

            const response = (await executor.handleToolCall(
                useSingleExec
                    ? { name: 'exec', arguments: { command: 'call docs-search {"query":"hi"}' } }
                    : { name: 'docs-search', arguments: { query: 'hi' } },
                state
            )) as any

            const returned = joinedText(response)
            expect(Buffer.byteLength(returned, 'utf8')).toBeLessThanOrEqual(40_000)
            const declaredRows = Number(/results\[(\d+)\]\{id,body\}:/.exec(returned)?.[1])
            expect(returned.split('\n').filter((line) => /^ {2}\d+,x+$/.test(line))).toHaveLength(declaredRows)
            const event = mockTrackToolCall.mock.calls.find((call) => call[0] === 'docs-search')!
            expect(event[4].output_tokens).toBe(estimateTokens(returned))
        })

        it.each([
            ['an exec inner call', true],
            ['a direct tool call', false],
        ])('returns %s whole when the client sets no limit', async (_, useSingleExec) => {
            const tools = catalog
                .getPreBuiltEntries()
                .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))
            const target = tools.find((t) => t.name === 'execute-sql')! as any
            const table = Array.from({ length: 6_000 }, (_, i) => `${i},${'x'.repeat(80)}`).join('\n')
            target.handler = vi.fn(async () => table)
            vi.spyOn(catalog, 'getToolByName').mockReturnValue({ ...target, build: () => target } as any)
            const args = { query: 'select 1' }

            const response = (await executor.handleToolCall(
                useSingleExec
                    ? { name: 'exec', arguments: { command: `call execute-sql ${JSON.stringify(args)}` } }
                    : { name: 'execute-sql', arguments: args },
                makeToolExecutorState(tools as any, { useSingleExec })
            )) as any

            expect(joinedText(response)).toContain(table)
        })

        it('attributes the canonical event to the inner tool via the standard $mcp_tool_name', async () => {
            // Full catalog tools (real names, so the instructions builder resolves them),
            // with the target handler stubbed to keep dispatch offline + deterministic.
            const tools = catalog
                .getPreBuiltEntries()
                .map((entry) => toolFromPreBuilt(catalog.getToolByName(entry.name)!, entry))
            const target = tools.find((t) => t.name === 'docs-search')! as any
            target.handler = vi.fn(async () => 'inner-ok')
            const state = makeToolExecutorState(tools as any, { useSingleExec: true })

            await executor.handleToolCall(
                { name: 'exec', arguments: { command: 'call docs-search {"query":"hi"}' } },
                state
            )

            // The canonical event is attributed to the real inner tool — the same standard
            // property the SDK emits for direct calls — never the `exec` dispatcher.
            const innerCall = mockTrackToolCall.mock.calls.find((call) => call[0] === 'docs-search')!
            expect(innerCall).toBeTruthy()
            expect(innerCall[2]).toBe(false)
            expect(mockTrackToolCall.mock.calls.some((call) => call[0] === 'exec')).toBe(false)

            // Regression: the inner dispatch must not ALSO emit its own `mcp_tool_call`
            // event — that would double-count the inner tool on the legacy event.
            const trackEvent = state.reqCtx.trackEvent as ReturnType<typeof vi.fn>
            expect(trackEvent.mock.calls.some((call) => call[0] === 'mcp_tool_call')).toBe(false)
        })
    })
})
