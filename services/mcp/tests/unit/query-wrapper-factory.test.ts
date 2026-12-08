import { describe, expect, it, vi } from 'vitest'
import { z } from 'zod'

import { buildToolResultPayload } from '@/lib/build-tool-result'
import { MCP_TOOL_OUTPUT_CHAR_BUDGET } from '@/lib/constants'
import { PostHogValidationError } from '@/lib/errors'
import { withCasingAliases } from '@/tools/casing-aliases'
import { reshapesInputBeyondAliases } from '@/tools/cast-helpers'
import { GENERATED_TOOLS as QUERY_WRAPPER_TOOLS } from '@/tools/generated/query-wrappers'
import { GENERATED_TOOLS as SESSION_REPLAY_TOOLS } from '@/tools/generated/session_replay'
import { GENERATED_TOOLS as WEB_ANALYTICS_TOOLS } from '@/tools/generated/web_analytics'
import { createCombinedQueryWrapper, createQueryWrapper } from '@/tools/query-wrapper-factory'
import type { Context, ToolBase, ZodObjectAny } from '@/tools/types'
import { POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, POSTHOG_META_KEY } from '@/tools/types'

describe('createQueryWrapper _meta', () => {
    const schema = z.object({ kind: z.string() })

    it.each(['optimized', 'json'] as const)('sets outputFormat %s in _meta when provided', (value) => {
        const factory = createQueryWrapper({ name: 'test', schema, kind: 'TestQuery', outputFormat: value })

        const tool = factory()
        expect(tool._meta![POSTHOG_META_KEY]!.outputFormat).toBe(value)
    })

    it('omits outputFormat from _meta when not provided', () => {
        const factory = createQueryWrapper({ name: 'test', schema, kind: 'TestQuery' })

        const tool = factory()
        expect(tool._meta?.[POSTHOG_META_KEY]?.outputFormat).toBeUndefined()
    })

    it('sets both uiResourceUri and outputFormat in _meta', () => {
        const factory = createQueryWrapper({
            name: 'test',
            schema,
            kind: 'TestQuery',
            uiResourceUri: 'ui://posthog/test.html',
            outputFormat: 'json',
        })

        const tool = factory()
        expect(tool._meta).toEqual({
            ui: { resourceUri: 'ui://posthog/test.html' },
            [POSTHOG_META_KEY]: { outputFormat: 'json' },
        })
    })
})

describe('createQueryWrapper recordings sort normalization', () => {
    // The server serves the casing-alias wrapper, so the cases run through it.
    const schema = withCasingAliases(SESSION_REPLAY_TOOLS['query-session-recordings-list']!()).schema

    it.each([
        [
            { order: 'start_time', order_direction: 'desc' },
            { order: 'start_time', order_direction: 'DESC' },
        ],
        [{ order: 'Duration' }, { order: 'duration' }],
        [{ orderDirection: 'asc' }, { order_direction: 'ASC' }],
        [{ order: '-start_time' }, { order: 'start_time', order_direction: 'DESC' }],
        [{ order: 'activity_score asc' }, { order: 'activity_score', order_direction: 'ASC' }],
        [
            { order: '-duration', order_direction: 'ASC' },
            { order: 'duration', order_direction: 'ASC' },
        ],
    ])('accepts %j', (input, expected) => {
        const result = schema.safeParse(input)
        expect(result.success).toBe(true)
        expect(result.data).toMatchObject(expected)
    })

    it('still rejects an unknown sort column', () => {
        expect(schema.safeParse({ order: 'relevance' }).success).toBe(false)
    })

    it('still reports ignored input keys', () => {
        expect(reshapesInputBeyondAliases(schema)).toBe(false)
    })
})

describe('createQueryWrapper _posthogUrl', () => {
    const schema = z.object({
        series: z.array(z.object({ kind: z.string(), event: z.string() })),
    })

    function createMockContext(
        projectId = '1',
        baseUrl = 'http://localhost:8010',
        query: Record<string, unknown> = {}
    ): Context {
        const actorsResponse = {
            query,
            results: { columns: [], results: [] },
            hasMore: false,
            offset: 0,
        }
        return {
            api: {
                query: vi.fn().mockReturnValue({
                    runQuery: vi.fn().mockResolvedValue({ results: [] }),
                    trendsActors: vi.fn().mockResolvedValue(actorsResponse),
                    lifecycleActors: vi.fn().mockResolvedValue(actorsResponse),
                }),
                getProjectBaseUrl: vi.fn().mockReturnValue(`${baseUrl}/project/${projectId}`),
            },
            stateManager: {
                getProjectId: vi.fn().mockResolvedValue(projectId),
            },
        } as unknown as Context
    }

    it.each(['TrendsQuery', 'FunnelsQuery', 'RetentionQuery', 'StickinessQuery', 'PathsQuery', 'LifecycleQuery'])(
        'wraps %s in InsightVizNode in the URL',
        async (kind) => {
            const context = createMockContext()
            const factory = createQueryWrapper({ name: 'test', schema, kind })
            const tool = factory()

            const result = (await tool.handler(context, {
                series: [{ kind: 'EventsNode', event: '$pageview' }],
            })) as any

            const hash = result._posthogUrl.split('#q=')[1]
            expect(hash).toBeTruthy()
            const parsed = JSON.parse(decodeURIComponent(hash))
            expect(parsed.kind).toBe('InsightVizNode')
            expect(parsed.source.kind).toBe(kind)
        }
    )

    function createActorsDispatchContext(): {
        context: Context
        trendsActors: ReturnType<typeof vi.fn>
        lifecycleActors: ReturnType<typeof vi.fn>
        pathsActors: ReturnType<typeof vi.fn>
        retentionActors: ReturnType<typeof vi.fn>
        stickinessActors: ReturnType<typeof vi.fn>
        funnelActors: ReturnType<typeof vi.fn>
    } {
        const actorsResponse = {
            query: { kind: 'ActorsQuery', source: { kind: 'InsightActorsQuery' } },
            results: { columns: [], results: [] },
            hasMore: false,
            offset: 0,
        }
        const trendsActors = vi.fn().mockResolvedValue(actorsResponse)
        const lifecycleActors = vi.fn().mockResolvedValue(actorsResponse)
        const pathsActors = vi.fn().mockResolvedValue(actorsResponse)
        const retentionActors = vi.fn().mockResolvedValue(actorsResponse)
        const stickinessActors = vi.fn().mockResolvedValue(actorsResponse)
        const funnelActors = vi.fn().mockResolvedValue(actorsResponse)
        const context = {
            api: {
                query: vi.fn().mockReturnValue({
                    trendsActors,
                    lifecycleActors,
                    pathsActors,
                    retentionActors,
                    stickinessActors,
                    funnelActors,
                }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
        return { context, trendsActors, lifecycleActors, pathsActors, retentionActors, stickinessActors, funnelActors }
    }

    const actorsSchema = z.object({
        day: z.string().optional(),
        source: z.looseObject({ kind: z.string() }),
    })

    const ACTOR_HANDLERS = [
        'trendsActors',
        'lifecycleActors',
        'pathsActors',
        'retentionActors',
        'stickinessActors',
        'funnelActors',
    ] as const

    it.each([
        ['TrendsQuery', 'trendsActors'],
        ['LifecycleQuery', 'lifecycleActors'],
        ['PathsQuery', 'pathsActors'],
        ['RetentionQuery', 'retentionActors'],
        ['StickinessQuery', 'stickinessActors'],
        ['FunnelsQuery', 'funnelActors'],
    ] as const)('dispatches %s source to %s and no other handler', async (sourceKind, expectedHandler) => {
        const ctx = createActorsDispatchContext()
        const tool = createQueryWrapper({ name: 'test', schema: actorsSchema, kind: 'InsightActorsQuery' })()

        const result = (await tool.handler(ctx.context, { source: { kind: sourceKind } })) as any

        for (const handler of ACTOR_HANDLERS) {
            expect(ctx[handler]).toHaveBeenCalledTimes(handler === expectedHandler ? 1 : 0)
        }
        expect(result._posthogUrl).toContain('DataTableNode')
    })

    it('uses hash param not query param', async () => {
        const context = createMockContext()
        const factory = createQueryWrapper({ name: 'test', schema, kind: 'TrendsQuery' })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
        })) as any

        expect(result._posthogUrl).toContain('/insights/new#q=')
        expect(result._posthogUrl).not.toContain('/insights/new?q=')
    })

    it('preserves inner query fields in InsightVizNode source', async () => {
        const context = createMockContext()
        const factory = createQueryWrapper({ name: 'test', schema, kind: 'FunnelsQuery' })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
        })) as any

        const hash = result._posthogUrl.split('#q=')[1]
        const parsed = JSON.parse(decodeURIComponent(hash))
        expect(parsed.kind).toBe('InsightVizNode')
        expect(parsed.source.kind).toBe('FunnelsQuery')
        expect(parsed.source.series).toEqual([{ kind: 'EventsNode', event: '$pageview' }])
    })

    it('uses urlPrefix directly without InsightVizNode wrapping', async () => {
        const context = createMockContext()
        const factory = createQueryWrapper({
            name: 'test',
            schema,
            kind: 'ErrorTrackingQuery',
            urlPrefix: '/error_tracking',
        })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
        })) as any

        expect(result._posthogUrl).toBe('http://localhost:8010/project/1/error_tracking')
        expect(result._posthogUrl).not.toContain('InsightVizNode')
    })

    const traceSchema = z.object({ traceId: z.string().optional() })

    it.each([
        ['fills a placeholder from the query body', { traceId: 'abc-123' }, '/ai-observability/traces/abc-123'],
        ['encodes a placeholder value', { traceId: 'a/b c' }, '/ai-observability/traces/a%252Fb%2520c'],
        [
            'encodes an opaque placeholder value',
            { traceId: 'trace](id /?#' },
            '/ai-observability/traces/trace%255D%2528id%2520%252F%253F%2523',
        ],
        ['drops the segment when the placeholder is unset', {}, '/ai-observability/traces'],
    ])('%s', async (_name, params, expectedPath) => {
        const context = createMockContext()
        const tool = createQueryWrapper({
            name: 'test',
            schema: traceSchema,
            kind: 'TraceQuery',
            urlPrefix: '/ai-observability/traces/{traceId}',
        })()

        const result = (await tool.handler(context, params)) as any

        expect(result._posthogUrl).toBe(`http://localhost:8010/project/1${expectedPath}`)
    })
})

describe('createQueryWrapper output_format handling', () => {
    const schemaWithOutputFormat = z.object({
        series: z.array(z.object({ kind: z.string(), event: z.string() })),
        output_format: z.enum(['optimized', 'json']).default('optimized').optional(),
    })

    function createMockContext(runQueryMock: ReturnType<typeof vi.fn>): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({
                    runQuery: runQueryMock,
                    trendsActors: vi.fn(),
                    lifecycleActors: vi.fn(),
                }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    it('strips output_format from the query body sent to the backend', async () => {
        const runQuery = vi.fn().mockResolvedValue({ results: [], formatted_results: null })
        const context = createMockContext(runQuery)
        const factory = createQueryWrapper({
            name: 'test',
            schema: schemaWithOutputFormat,
            kind: 'TrendsQuery',
            outputFormat: 'optimized',
        })
        const tool = factory()

        await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
            output_format: 'json',
        })

        const queryArg = runQuery.mock.calls[0]![0].query
        expect(queryArg.kind).toBe('TrendsQuery')
        expect(queryArg.output_format).toBeUndefined()
    })

    it('surfaces formatted_results by default when config outputFormat is optimized', async () => {
        const runQuery = vi.fn().mockResolvedValue({ results: [], formatted_results: 'formatted-text' })
        const context = createMockContext(runQuery)
        const factory = createQueryWrapper({
            name: 'test',
            schema: schemaWithOutputFormat,
            kind: 'TrendsQuery',
            outputFormat: 'optimized',
        })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
        })) as any

        expect(result[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]).toBe('formatted-text')
    })

    it('passes warehouse_suggestions through to the agent', async () => {
        const note = {
            id: 'suggestion-1',
            kind: 'materialize',
            view_name: 'orders',
            message: 'Materializing `orders` would save people about 40 minutes of waiting a month (estimated).',
            url: 'http://localhost:8010/project/1/models/view-1?lookup=saved_query',
            can_act: true,
        }
        const runQuery = vi.fn().mockResolvedValue({ results: [], warehouse_suggestions: [note] })
        const tool = createQueryWrapper({
            name: 'test',
            schema: schemaWithOutputFormat,
            kind: 'TrendsQuery',
            outputFormat: 'json',
        })()

        const result = (await tool.handler(createMockContext(runQuery), {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
        })) as any

        expect(result.warehouse_suggestions).toEqual([note])
    })

    it('skips formatted_results when caller requests output_format: json', async () => {
        const runQuery = vi.fn().mockResolvedValue({ results: [], formatted_results: 'formatted-text' })
        const context = createMockContext(runQuery)
        const factory = createQueryWrapper({
            name: 'test',
            schema: schemaWithOutputFormat,
            kind: 'TrendsQuery',
            outputFormat: 'optimized',
        })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
            output_format: 'json',
        })) as any

        expect(result[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]).toBeUndefined()
    })

    it('surfaces formatted_results when caller overrides config json with optimized', async () => {
        const runQuery = vi.fn().mockResolvedValue({ results: [], formatted_results: 'formatted-text' })
        const context = createMockContext(runQuery)
        const factory = createQueryWrapper({
            name: 'test',
            schema: schemaWithOutputFormat,
            kind: 'TrendsQuery',
            outputFormat: 'json',
        })
        const tool = factory()

        const result = (await tool.handler(context, {
            series: [{ kind: 'EventsNode', event: '$pageview' }],
            output_format: 'optimized',
        })) as any

        expect(result[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]).toBe('formatted-text')
    })
})

describe('createQueryWrapper filterTestAccounts project default', () => {
    // Mirrors the generated wrapper schemas: most default `filterTestAccounts`
    // to false (which the factory must strip so omission can follow the project
    // setting), AssistantTracesQuery to true (an intentional stricter default
    // the factory must keep).
    function makeSchema(schemaDefault: boolean): z.ZodObject<z.ZodRawShape> {
        return z.object({
            series: z.array(z.object({ kind: z.string(), event: z.string() })),
            filterTestAccounts: z.coerce
                .boolean()
                .describe('Exclude internal and test users by applying the respective filters')
                .default(schemaDefault)
                .optional(),
        })
    }
    const series = [{ kind: 'EventsNode', event: '$pageview' }]

    function createMockContext(
        runQuery: ReturnType<typeof vi.fn>,
        testAccountFiltersDefaultChecked: boolean | undefined
    ): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: {
                getProjectId: vi.fn().mockResolvedValue('1'),
                getCachedOrFetchProject: vi
                    .fn()
                    .mockResolvedValue({ test_account_filters_default_checked: testAccountFiltersDefaultChecked }),
            },
        } as unknown as Context
    }

    it.each([
        ['omitted follows a checked project default', false, {}, true, true],
        ['omitted stays unset when the project default is unchecked', false, {}, false, undefined],
        ['explicit false wins over a checked project default', false, { filterTestAccounts: false }, true, false],
        ['explicit true wins over an unchecked project default', false, { filterTestAccounts: true }, false, true],
        ['an intentional true schema default survives an unchecked project default', true, {}, false, true],
        [
            'explicit false wins over an intentional true schema default',
            true,
            { filterTestAccounts: false },
            true,
            false,
        ],
    ] as const)('%s', async (_name, schemaDefault, inputExtra, projectDefault, expected) => {
        const runQuery = vi.fn().mockResolvedValue({ results: [] })
        const context = createMockContext(runQuery, projectDefault)
        const tool = createQueryWrapper({ name: 'test', schema: makeSchema(schemaDefault), kind: 'TrendsQuery' })()

        // Validate through the tool's advertised schema first, exactly like the
        // executor does — this is where a hard default would clobber omission.
        await tool.handler(context, tool.schema.parse({ series, ...inputExtra }))

        expect(runQuery.mock.calls[0]![0].query.filterTestAccounts).toBe(expected)
    })

    it.each(['false', 'true'])('rejects the string %j rather than coercing it to a boolean', (stringValue) => {
        const tool = createQueryWrapper({ name: 'test', schema: makeSchema(false), kind: 'TrendsQuery' })()

        // The generated schemas use z.coerce.boolean(), which would turn "false"
        // into true; the stripped replacement must be a strict boolean so a
        // malformed value is rejected instead of silently flipping filtering.
        expect(tool.schema.safeParse({ series, filterTestAccounts: stringValue }).success).toBe(false)
    })

    it('does not inject the field into schemas that lack it', async () => {
        const runQuery = vi.fn().mockResolvedValue({ results: [] })
        const context = createMockContext(runQuery, true)
        const schemaWithoutFilter = z.object({
            series: z.array(z.object({ kind: z.string(), event: z.string() })),
        })
        const tool = createQueryWrapper({ name: 'test', schema: schemaWithoutFilter, kind: 'WebOverviewQuery' })()

        await tool.handler(context, tool.schema.parse({ series }))

        expect(runQuery.mock.calls[0]![0].query).not.toHaveProperty('filterTestAccounts')
    })
})

describe('createQueryWrapper complete-period comparison', () => {
    const schema = z.object({
        dateRange: z.object({ date_from: z.string(), date_to: z.string().nullable().optional() }).optional(),
        compareFilter: z.object({ compare: z.boolean().optional() }).optional(),
    })

    function createMockContext(runQuery: ReturnType<typeof vi.fn>): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    it.each([
        [
            'clips an open-ended compare to complete days',
            'WebOverviewQuery',
            { dateRange: { date_from: '-7d' }, compareFilter: { compare: true } },
            { date_from: '-7d', excludeIncompletePeriods: true },
        ],
        [
            'clips the default range when compare is on without a dateRange',
            'WebStatsTableQuery',
            { compareFilter: { compare: true } },
            { excludeIncompletePeriods: true },
        ],
        [
            'leaves an explicit date_to alone',
            'WebOverviewQuery',
            { dateRange: { date_from: '-7d', date_to: '2025-01-28' }, compareFilter: { compare: true } },
            { date_from: '-7d', date_to: '2025-01-28' },
        ],
        [
            'does nothing without a comparison',
            'WebOverviewQuery',
            { dateRange: { date_from: '-7d' } },
            { date_from: '-7d' },
        ],
        [
            'keeps a rolling hour window whole',
            'WebOverviewQuery',
            { dateRange: { date_from: '-48h' }, compareFilter: { compare: true } },
            { date_from: '-48h' },
        ],
        [
            'does nothing for other query kinds',
            'TrendsQuery',
            { dateRange: { date_from: '-7d' }, compareFilter: { compare: true } },
            { date_from: '-7d' },
        ],
    ])('%s', async (_name, kind, input, expectedDateRange) => {
        const runQuery = vi.fn().mockResolvedValue({ results: [] })
        const tool = createQueryWrapper({ name: 'test', schema, kind })()

        await tool.handler(createMockContext(runQuery), tool.schema.parse(input))

        expect(runQuery.mock.calls[0]![0].query.dateRange).toEqual(expectedDateRange)
    })
})

describe('createQueryWrapper trace redaction and compaction', () => {
    const schema = z.object({ kind: z.string() })

    function contextWithResults(results: unknown, warnings?: string[]): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery: vi.fn().mockResolvedValue({ results, warnings }) }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    const oversizedTrace = {
        id: 'trace-1',
        events: [{ properties: { $ai_input: 'x'.repeat(20_000) } }],
    }

    const fullDetailParams = { kind: 'TraceQuery', detail: 'full' } as { kind: string }

    it('compacts oversized string values for TraceQuery results', async () => {
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'TraceQuery' })()

        const result = (await tool.handler(contextWithResults([oversizedTrace]), { kind: 'TraceQuery' })) as any

        expect(result.results[0].events[0].properties.$ai_input).toContain('truncated')
    })

    it('leaves non-trace query results untouched', async () => {
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'HogQLQuery' })()

        const result = (await tool.handler(contextWithResults([oversizedTrace]), { kind: 'HogQLQuery' })) as any

        expect(result.results[0].events[0].properties.$ai_input).toBe('x'.repeat(20_000))
    })

    it.each(['optimized', 'json'] as const)(
        'bounds the entire %s response without changing the executed query',
        async (outputFormat) => {
            const tool = createQueryWrapper({
                name: 'query-llm-trace',
                schema: schema.extend({ properties: z.array(z.record(z.string(), z.unknown())) }),
                kind: 'TraceQuery',
                urlPrefix: '/ai-observability/traces',
                outputFormat,
            })()
            const params = {
                kind: 'TraceQuery',
                properties: [
                    { key: '$ai_input', type: 'event', operator: 'not_icontains', value: 'filter'.repeat(15_000) },
                ],
            }
            const context = contextWithResults([oversizedTrace], ['warning'.repeat(15_000)])

            const result = await tool.handler(context, params)
            const payload = buildToolResultPayload({
                handlerResult: result,
                toolMeta: tool._meta,
                toolName: tool.name,
                params,
            })

            expect(JSON.stringify(payload.content).length).toBeLessThanOrEqual(MCP_TOOL_OUTPUT_CHAR_BUDGET)
            expect(result).toMatchObject({ _posthogUrl: 'http://localhost:8010/project/1/ai-observability/traces' })
            expect(context.api.query({ projectId: '1' }).runQuery).toHaveBeenCalledWith({
                query: { ...params, eventsLimit: 1_000 },
            })
        }
    )

    it.each(['TraceQuery', 'TracesQuery'])('%s preserves the AI payload unless summary is requested', async (kind) => {
        const tool = createQueryWrapper({ name: 'test', schema, kind })()
        const trace = {
            id: 'trace-1',
            inputState: 'input'.repeat(1_000),
            events: [{ properties: { $ai_input: 'x'.repeat(5_000), $ai_model: 'gpt-4' } }],
        }

        const byDefault = (await tool.handler(contextWithResults([trace]), tool.schema.parse({ kind }))) as any
        const full = (await tool.handler(
            contextWithResults([trace]),
            tool.schema.parse({ kind, detail: 'full' })
        )) as any
        const summary = (await tool.handler(
            contextWithResults([trace]),
            tool.schema.parse({ kind, detail: 'summary' })
        )) as any

        expect(byDefault.results).toEqual([trace])
        expect(full.results).toEqual(byDefault.results)
        expect(summary.results[0]._detail.mode).toBe('summary')
        expect(summary.results[0].inputState).toBeUndefined()
        expect(summary.results[0].events[0].properties.$ai_model).toBe('gpt-4')
        expect(summary.results[0].events[0].properties.$ai_input).toBeUndefined()
    })

    it.each([
        ['TraceQuery', 'full'],
        ['TraceQuery', 'summary'],
        ['TracesQuery', 'full'],
        ['TracesQuery', 'summary'],
    ] as const)('%s at %s detail returns no property outside the allowlist', async (kind, detail) => {
        const secret = 'sk-test-INVENTEDCREDENTIAL0000'
        const trace = {
            id: 'trace-1',
            person: { uuid: 'p1', distinct_id: 'd1', properties: { email: 'invented@example.com' } },
            events: [{ properties: { $ai_model: 'gpt-4', authorization_header: secret } }],
        }
        const context = contextWithResults([trace])
        const tool = createQueryWrapper({ name: 'test', schema, kind, outputFormat: 'optimized' })()

        const result = (await tool.handler(context, tool.schema.parse({ kind, detail }))) as any

        const serialized = JSON.stringify(result)
        expect(serialized).not.toContain(secret)
        expect(serialized).not.toContain('invented@example.com')
        expect(result.results[0].events[0]._redactedKeys).toEqual(['authorization_header'])
    })

    it('never surfaces the formatted string, which the backend renders before redaction', async () => {
        const secret = 'sk-test-INVENTEDCREDENTIAL0000'
        const context = {
            api: {
                query: vi.fn().mockReturnValue({
                    runQuery: vi.fn().mockResolvedValue({
                        results: [{ id: 'trace-1', events: [] }],
                        formatted_results: `api_key: ${secret}`,
                    }),
                }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'TraceQuery', outputFormat: 'optimized' })()

        const result = (await tool.handler(context, fullDetailParams)) as any

        expect(result[POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]).toBeUndefined()
    })

    it.each([
        ['TraceQuery', { kind: 'TraceQuery', eventsLimit: 1_000 }],
        ['TracesQuery', { kind: 'TracesQuery' }],
    ])('%s strips detail and caps only single-trace events', async (kind, expectedQuery) => {
        const runQuery = vi.fn().mockResolvedValue({ results: [] })
        const context = {
            api: {
                query: vi.fn().mockReturnValue({ runQuery }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context

        const tool = createQueryWrapper({ name: 'test', schema, kind })()
        await tool.handler(context, { kind, detail: 'full' } as { kind: string })

        expect(runQuery).toHaveBeenCalledWith({ query: expectedQuery })
    })

    it('reports the events cap only when the backend left events out', async () => {
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'TraceQuery' })()
        const run = async (hasMore: boolean): Promise<any> => {
            const context = {
                api: {
                    query: vi.fn().mockReturnValue({
                        runQuery: vi.fn().mockResolvedValue({ results: [{ id: 'trace-1', events: [] }], hasMore }),
                    }),
                    getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
                },
                stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
            } as unknown as Context
            return tool.handler(context, fullDetailParams)
        }

        expect(await run(true)).toMatchObject({
            _eventsLimit: { limit: 1_000, note: expect.stringContaining('properties.$ai_trace_id') },
        })
        expect(await run(false)).not.toHaveProperty('_eventsLimit')
    })

    describe('when the backend rejects the query', () => {
        const runAgainst = (detail: string): { runQuery: ReturnType<typeof vi.fn>; result: Promise<unknown> } => {
            const runQuery = vi
                .fn()
                .mockRejectedValueOnce(
                    new PostHogValidationError({
                        detail: `JSON parse error - ${detail}`,
                        attr: undefined,
                        code: 'parse_error',
                        extra: undefined,
                        url: '/api/environments/1/query/',
                        method: 'POST',
                    })
                )
                .mockResolvedValue({ results: [] })
            const context = {
                api: {
                    query: vi.fn().mockReturnValue({ runQuery }),
                    getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
                },
                stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
            } as unknown as Context
            const tool = createQueryWrapper({ name: 'test', schema, kind: 'TraceQuery' })()
            return { runQuery, result: tool.handler(context, fullDetailParams) }
        }

        it('retries once without the cap when an older backend rejects eventsLimit', async () => {
            const { runQuery, result } = runAgainst('query.TraceQuery.eventsLimit\n  Extra inputs are not permitted')

            await result
            expect(runQuery).toHaveBeenCalledTimes(2)
            expect(runQuery).toHaveBeenLastCalledWith({ query: { kind: 'TraceQuery' } })
        })

        it('rethrows a validation error about another field', async () => {
            const { runQuery, result } = runAgainst('query.TraceQuery.traceId\n  Field required')

            await expect(result).rejects.toBeInstanceOf(PostHogValidationError)
            expect(runQuery).toHaveBeenCalledTimes(1)
        })
    })
})

describe('createQueryWrapper actors dispatch', () => {
    function createMockContext(): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({
                    runQuery: vi.fn(),
                    trendsActors: vi.fn(),
                    lifecycleActors: vi.fn(),
                    pathsActors: vi.fn(),
                }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    it('throws when actors source kind is not supported', async () => {
        const context = createMockContext()
        const actorsSchema = z.object({
            source: z.looseObject({ kind: z.string() }),
        })
        const factory = createQueryWrapper({ name: 'test', schema: actorsSchema, kind: 'InsightActorsQuery' })
        const tool = factory()

        await expect(tool.handler(context, { source: { kind: 'FunnelCorrelationQuery' } })).rejects.toThrow(
            'Unsupported source kind for actors query: FunnelCorrelationQuery'
        )
    })
})

describe('createQueryWrapper warnings', () => {
    const schema = z.object({ kind: z.string() })

    function contextWithRunQuery(data: Record<string, unknown>): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery: vi.fn().mockResolvedValue(data) }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    it('forwards warnings so an access-filtered result is not mistaken for the full set', async () => {
        const warnings = [
            {
                type: 'access_control',
                resources: ['dashboard'],
                message: "Results may exclude dashboards you don't have access to",
            },
        ]
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'HogQLQuery' })()

        const result = (await tool.handler(contextWithRunQuery({ results: [], warnings }), {
            kind: 'HogQLQuery',
        })) as any

        expect(result.warnings).toEqual(warnings)
    })

    it('omits the key when there are no warnings', async () => {
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'HogQLQuery' })()

        const result = (await tool.handler(contextWithRunQuery({ results: [] }), { kind: 'HogQLQuery' })) as any

        expect(result).not.toHaveProperty('warnings')
        expect(result).not.toHaveProperty('disclaimer')
    })

    it('forwards the disclaimer the backend attaches to the results', async () => {
        const disclaimer = 'These are suggestions. Review each one before you act on it.'
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'MarketingAnalyticsRecommendationsQuery' })()

        const result = (await tool.handler(contextWithRunQuery({ results: [], disclaimer }), {
            kind: 'MarketingAnalyticsRecommendationsQuery',
        })) as any

        expect(result.disclaimer).toBe(disclaimer)
    })
})

describe('createQueryWrapper cursor pagination', () => {
    const schema = z.object({ kind: z.string(), after: z.string().optional() })

    it('forwards has_next and next_cursor, and sends after on the next request', async () => {
        const runQuery = vi
            .fn()
            .mockResolvedValueOnce({ results: [{ id: 'a' }], has_next: true, next_cursor: 'cursor-1' })
            .mockResolvedValueOnce({ results: [{ id: 'b' }], has_next: false, next_cursor: null })
        const context = {
            api: {
                query: vi.fn().mockReturnValue({ runQuery }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'RecordingsQuery' })()

        const first = (await tool.handler(context, { kind: 'RecordingsQuery' })) as any
        expect(first).toMatchObject({ has_next: true, next_cursor: 'cursor-1' })

        const second = (await tool.handler(context, { kind: 'RecordingsQuery', after: first.next_cursor })) as any
        expect(runQuery.mock.calls[1]?.[0].query.after).toBe('cursor-1')
        expect(second).toMatchObject({ results: [{ id: 'b' }], has_next: false, next_cursor: null })
    })

    it('omits the keys for queries that do not paginate by cursor', async () => {
        const context = {
            api: {
                query: vi.fn().mockReturnValue({ runQuery: vi.fn().mockResolvedValue({ results: [] }) }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'HogQLQuery' })()

        const result = (await tool.handler(context, { kind: 'HogQLQuery' })) as any

        expect(result).not.toHaveProperty('has_next')
        expect(result).not.toHaveProperty('next_cursor')
    })
})

describe('createQueryWrapper columns', () => {
    const schema = z.object({ breakdownBy: z.string() })

    function contextWithRunQuery(data: Record<string, unknown>): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery: vi.fn().mockResolvedValue(data) }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: { getProjectId: vi.fn().mockResolvedValue('1') },
        } as unknown as Context
    }

    it('forwards the column names that label each positional web stats row', async () => {
        const columns = [
            'context.columns.breakdown_value',
            'context.columns.visitors',
            'context.columns.views',
            'context.columns.avg_time_on_page',
            'context.columns.bounce_rate',
            'context.columns.ui_fill_fraction',
            'context.columns.cross_sell',
        ]
        const results = [['/pricing', [120, null], [300, null], [42.5, null], [0.35, null], 0.6, '']]
        const tool = createQueryWrapper({ name: 'query-web-stats', schema, kind: 'WebStatsTableQuery' })()

        const result = (await tool.handler(contextWithRunQuery({ columns, results }), { breakdownBy: 'Page' })) as any

        expect(result.columns).toEqual(columns)
        expect(result.results).toEqual(results)
    })

    it('omits the key when the backend returns no columns', async () => {
        const tool = createQueryWrapper({ name: 'test', schema, kind: 'TrendsQuery' })()

        const result = (await tool.handler(contextWithRunQuery({ results: [] }), { breakdownBy: 'Page' })) as any

        expect(result).not.toHaveProperty('columns')
    })
})

describe('createCombinedQueryWrapper', () => {
    const trends = QUERY_WRAPPER_TOOLS['query-trends']!
    const webOverview = WEB_ANALYTICS_TOOLS['query-web-overview']!
    const tool = createCombinedQueryWrapper({ name: 'query-analytics', combines: [trends, webOverview] })()
    const trendsQuery = { kind: 'TrendsQuery', series: [{ kind: 'EventsNode', event: '$pageview' }] }
    const webOverviewQuery = { kind: 'WebOverviewQuery' }

    function createMockContext(runQuery: ReturnType<typeof vi.fn>): Context {
        return {
            api: {
                query: vi.fn().mockReturnValue({ runQuery }),
                getProjectBaseUrl: vi.fn().mockReturnValue('http://localhost:8010/project/1'),
            },
            stateManager: {
                getProjectId: vi.fn().mockResolvedValue('1'),
                getCachedOrFetchProject: vi.fn().mockResolvedValue({}),
            },
        } as unknown as Context
    }

    async function payload(
        target: ToolBase<ZodObjectAny>,
        params: Record<string, unknown>
    ): Promise<ReturnType<typeof buildToolResultPayload>> {
        const runQuery = vi
            .fn()
            .mockResolvedValue({ results: [{ day: '2026-12-01', count: 3 }], formatted_results: 'formatted-text' })
        const validated = target.schema.parse(params)
        return buildToolResultPayload({
            handlerResult: await target.handler(createMockContext(runQuery), validated),
            toolMeta: target._meta,
            toolName: target.name,
            params: validated,
        })
    }

    it.each([
        ['TrendsQuery', trends(), trendsQuery],
        ['WebOverviewQuery', webOverview(), webOverviewQuery],
    ])('answers %s the way the tool that owns the kind does', async (_kind, direct, query) => {
        const combinedPayload = await payload(tool, { query })

        expect(combinedPayload.content).toEqual((await payload(direct, query)).content)
    })

    it('passes a top-level output_format to the kind it runs', async () => {
        const combinedPayload = await payload(tool, { query: trendsQuery, output_format: 'json' })

        expect(combinedPayload.content).toEqual(
            (await payload(trends(), { ...trendsQuery, output_format: 'json' })).content
        )
    })

    it('accepts query params in either casing, like the tool that owns the kind', async () => {
        const result = (await tool.handler(createMockContext(vi.fn().mockResolvedValue({ results: [] })), {
            query: { ...trendsQuery, date_range: { date_from: '-7d' } },
        })) as { _posthogUrl: string }

        const insight = JSON.parse(decodeURIComponent(result._posthogUrl.split('#q=')[1]!))
        expect(insight.source.dateRange).toEqual({ date_from: '-7d' })
    })
})
