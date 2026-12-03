import { afterEach, beforeAll, describe, expect, it, type MockInstance, vi } from 'vitest'
import { z } from 'zod'

vi.mock('@/resources/internals', () => ({
    fetchContextMillResources: vi.fn().mockRejectedValue(new Error('mocked')),
    filterValidEntries: vi.fn().mockReturnValue([]),
    loadManifestFromArchive: vi.fn().mockReturnValue({ resources: [] }),
}))

vi.mock('@/resources', () => ({
    getPromptsFromManifest: vi.fn().mockResolvedValue([]),
}))

vi.mock('@/lib/posthog', async () => {
    const { PostHogMCP } = await import('@posthog/mcp-analytics')
    const client = new PostHogMCP('phc_test', { disabled: true, captureModel: true })
    return { getPostHogClient: () => client }
})

import { GuidanceEngine } from '@/hono/guidance/engine'
import type { GuidanceRule } from '@/hono/guidance/rule-schema'
import { MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG } from '@/hono/guidance/rules'
import { MCP_GUIDANCE_REPLAY_VISION_FLAG, MCP_GUIDANCE_SQL_SCHEMA_FLAG } from '@/hono/guidance/rules/sql'
import { withSelfDrivingStatusNotes } from '@/hono/guidance/self-driving-status-note'
import { InstructionsBuilder } from '@/hono/instructions'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { ToolCatalog } from '@/hono/tool-catalog'
import { ToolExecutor } from '@/hono/tool-executor'
import { getPostHogClient } from '@/lib/posthog'
import { withCasingAliases } from '@/tools/casing-aliases'

import { areaFlag } from 'products/workflows/mcp/messagingPlacements'

import { makeToolExecutorState } from '../shared/test-utils'
import { makeGuidanceRedis } from './helpers/guidance-redis-stubs'
import { inboxStatusReads, stubSelfDrivingRequests } from './helpers/self-driving-api-stubs'

function makeTool(name: string, handler: (args: unknown) => unknown): any {
    return {
        name,
        title: name,
        description: `Synthetic ${name}`,
        scopes: [],
        annotations: { readOnlyHint: true },
        schema: z.object({ query: z.string().optional() }),
        handler: vi.fn(async (_context: unknown, args: unknown) => handler(args)),
    }
}

describe('ToolExecutor guidance notices', () => {
    let catalog: ToolCatalog

    const evalHarnessRun: Partial<ResolvedState> = {
        clientProfile: {
            ...makeToolExecutorState([]).clientProfile,
            consumer: 'eval',
        } as ResolvedState['clientProfile'],
        isTaskBound: true,
        sandboxTaskId: 'synthetic-task',
        apiKeyScopes: ['task:write', 'internal_run:read'],
    }

    beforeAll(async () => {
        catalog = new ToolCatalog()
        await catalog.warmup()
    })

    afterEach(() => {
        vi.restoreAllMocks()
    })

    type SqlResult = { isError?: boolean; content: { type: string; text?: string }[] }

    function setup(
        mode: string,
        sqlHandler: (args: unknown) => unknown,
        flag: string,
        callFlags = '',
        toolResultTokenLimit?: number
    ): {
        callSql: (query: string) => Promise<SqlResult>
        capture: MockInstance<ReturnType<typeof getPostHogClient>['captureToolCall']>
    } {
        const sql = makeTool('execute-sql', sqlHandler)
        const visionTools = [
            'vision-scanners-inline-scan',
            'vision-requests-create',
            'vision-requests-get',
            'vision-observations-search',
        ].map((name) => makeTool(name, () => ({})))
        const schema = makeTool('read-data-schema', () => ({}))
        const tools = [sql, ...visionTools, schema]
        vi.spyOn(catalog, 'getToolByName').mockImplementation((name) => {
            const tool = tools.find((t) => t.name === name)
            return tool
                ? { build: () => tool, meta: undefined, rawInputSchema: undefined, definition: undefined }
                : undefined
        })
        const executor = new ToolExecutor(
            catalog,
            new InstructionsBuilder(''),
            undefined,
            new GuidanceEngine(makeGuidanceRedis())
        )
        const state = makeToolExecutorState(tools, {
            useSingleExec: mode === 'exec',
            suppressAnalytics: false,
            aiConsentGiven: true,
            toolFeatureFlags: { [flag]: true },
            ...(toolResultTokenLimit
                ? {
                      clientProfile: {
                          ...makeToolExecutorState([]).clientProfile,
                          capabilities: { supportsInstructions: false, toolResultTokenLimit },
                      } as any,
                  }
                : {}),
        })
        const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
        const callSql = async (
            query: string
        ): Promise<{ isError?: boolean; content: { type: string; text?: string }[] }> => {
            const args =
                mode === 'exec' ? { command: `call ${callFlags}execute-sql ${JSON.stringify({ query })}` } : { query }
            const result = await executor.handleToolCall(
                { name: mode === 'exec' ? 'exec' : 'execute-sql', arguments: args },
                state
            )
            await new Promise((resolve) => setImmediate(resolve))
            return result as any
        }
        return { callSql, capture }
    }

    it.each(['direct', 'exec'])('prepends the replay notice to the second replay query in %s mode', async (mode) => {
        const { callSql, capture } = setup(mode, () => ({ results: [] }), MCP_GUIDANCE_REPLAY_VISION_FLAG)
        const first = await callSql('select 1 from session_replay_events')
        const second = await callSql('select 2 from session_replay_events')

        expect(first.content[0]?.text).not.toContain('Replay Vision')
        expect(second.content[0]?.text).toContain('Replay Vision')
        expect(second.content).toHaveLength(first.content.length + 1)
        expect(capture.mock.calls.map(([call]) => call.properties?.mcp_guidance_rule)).toEqual([
            undefined,
            'replay-sql-to-vision',
        ])
        expect(capture.mock.calls[1]?.[0].properties?.mcp_guidance_outcome).toBe('shown')
    })

    it.each(['direct', 'exec'])(
        'fits a capped result and its notice within the client limit in %s mode',
        async (mode) => {
            const table = Array.from({ length: 5_000 }, (_, i) => `${i},${'x'.repeat(80)}`).join('\n')
            const { callSql } = setup(mode, () => table, MCP_GUIDANCE_REPLAY_VISION_FLAG, '', 10_000)
            await callSql('select 1 from session_replay_events')
            const second = await callSql('select 2 from session_replay_events')

            const returned = second.content.map((part) => part.text ?? '').join('')
            expect(returned).toContain('Replay Vision')
            expect(Buffer.byteLength(returned, 'utf8')).toBeLessThanOrEqual(40_000)
            expect(returned.match(/\[Response shortened/g)).toHaveLength(1)
        }
    )

    it('keeps the JSON result as the first block when guidance fires on a --json call', async () => {
        const { callSql } = setup('exec', () => ({ results: [[1]] }), MCP_GUIDANCE_REPLAY_VISION_FLAG, '--json ')
        await callSql('select 1 from session_replay_events')
        const second = await callSql('select 2 from session_replay_events')

        expect(() => JSON.parse(second.content[0]?.text ?? '')).not.toThrow()
        expect(second.content[1]?.text).toContain('Replay Vision')
    })

    it('stamps flag_off on the event and leaves the result alone when the flag is off', async () => {
        const { callSql, capture } = setup('direct', () => ({ results: [] }), 'some-other-flag')
        const first = await callSql('select 1 from session_replay_events')
        const second = await callSql('select 2 from session_replay_events')

        expect(second.content).toEqual(first.content)
        expect(capture.mock.calls[1]?.[0].properties).toMatchObject({
            mcp_guidance_rule: 'replay-sql-to-vision',
            mcp_guidance_outcome: 'flag_off',
        })
    })

    describe('the cohorts-create messaging experiment', () => {
        type CohortCall = { result: SqlResult; properties: Record<string, unknown> | undefined }
        const cohort = {
            name: 'Churned',
            is_static: true,
            query: { kind: 'HogQLQuery', query: 'select person_id from events limit 10' },
        }

        async function callCohortsCreate(
            mode: string,
            engine: GuidanceEngine,
            flagValue: boolean | string | undefined,
            exposures: string[] = [],
            args: Record<string, unknown> = cohort,
            received: unknown[] = [],
            mcpSessionId = 'sess-1'
        ): Promise<CohortCall> {
            const tools = [
                withCasingAliases({
                    ...makeTool('cohorts-create', (input) => {
                        received.push(input)
                        return { id: 7, name: 'Churned' }
                    }),
                    schema: z.object({
                        name: z.string(),
                        is_static: z.boolean().optional(),
                        query: z.record(z.string(), z.unknown()).optional(),
                        filters: z.record(z.string(), z.unknown()).optional(),
                    }),
                }),
                makeTool('broadcasts-create', () => ({})),
            ]
            vi.spyOn(catalog, 'getToolByName').mockImplementation((name) => {
                const tool = tools.find((t) => t.name === name)
                return tool
                    ? { build: () => tool, meta: undefined, rawInputSchema: undefined, definition: undefined }
                    : undefined
            })
            let properties: CohortCall['properties']
            vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation((event) => {
                properties = event.properties
            })
            const executor = new ToolExecutor(catalog, new InstructionsBuilder(''), undefined, engine)
            const state = makeToolExecutorState(tools, {
                useSingleExec: mode === 'exec',
                suppressAnalytics: false,
                toolFeatureFlags: { 'xpm-mcp-placement': flagValue },
                reportFlagExposure: (flag) => exposures.push(flag),
            })
            state.requestContext = { ...state.requestContext, mcpSessionId }
            const result = (await executor.handleToolCall(
                mode === 'exec'
                    ? { name: 'exec', arguments: { command: `call cohorts-create ${JSON.stringify(args)}` } }
                    : { name: 'cohorts-create', arguments: args },
                state
            )) as SqlResult
            await new Promise((resolve) => setImmediate(resolve))
            return { result, properties }
        }

        it.each([
            ['direct', false],
            ['direct', undefined],
            ['exec', false],
            ['exec', undefined],
        ])('returns the result of a run without guidance rules in %s mode when the flag is %s', async (mode, value) => {
            const withoutRules = await callCohortsCreate(mode, new GuidanceEngine(makeGuidanceRedis(), []), value)
            const exposures: string[] = []
            const dark = await callCohortsCreate(mode, new GuidanceEngine(makeGuidanceRedis()), value, exposures)

            expect(dark.result).toEqual(withoutRules.result)
            expect(exposures).toEqual([])
            expect(dark.properties).toMatchObject({
                mcp_guidance_rule: 'cohorts-create-messaging',
                mcp_guidance_outcome: 'flag_off',
            })
            expect(dark.properties).not.toHaveProperty('mcp_guidance_attempt_id')
        })

        it.each(['direct', 'exec'])('adds the hint and stamps its attempt id in %s mode', async (mode) => {
            const { result, properties } = await callCohortsCreate(
                mode,
                new GuidanceEngine(makeGuidanceRedis()),
                'after_cohorts_create'
            )

            const attemptId = properties?.mcp_guidance_attempt_id
            expect(attemptId).toEqual(expect.any(String))
            expect(result.content.map((part) => part.text).join('\n')).toContain(`entry_attempt_id: "${attemptId}"`)
            expect(properties).toMatchObject({
                mcp_guidance_rule: 'cohorts-create-messaging',
                mcp_guidance_outcome: 'shown',
            })
        })

        it.each(['direct', 'exec'])(
            'returns the plain result and stamps already_shown to a user who saw the hint in an earlier session in %s mode',
            async (mode) => {
                const redis = makeGuidanceRedis()
                const engine = new GuidanceEngine(redis)
                await callCohortsCreate(mode, engine, 'after_cohorts_create', [], cohort, [], 'sess-1')
                redis.advance(60 * 60)
                const withoutRules = await callCohortsCreate(
                    mode,
                    new GuidanceEngine(makeGuidanceRedis(), []),
                    'after_cohorts_create'
                )
                const exposures: string[] = []
                const repeat = await callCohortsCreate(
                    mode,
                    engine,
                    'after_cohorts_create',
                    exposures,
                    cohort,
                    [],
                    'sess-2'
                )

                expect(repeat.result).toEqual(withoutRules.result)
                expect(repeat.properties).toMatchObject({
                    mcp_guidance_rule: 'cohorts-create-messaging',
                    mcp_guidance_outcome: 'already_shown',
                })
                expect(repeat.properties).not.toHaveProperty('mcp_guidance_attempt_id')
                expect(exposures).toEqual([areaFlag('mcp')])
            }
        )

        it('adds the hint in exec mode when the static flag arrives in camelCase', async () => {
            const exposures: string[] = []
            const received: unknown[] = []
            const { result, properties } = await callCohortsCreate(
                'exec',
                new GuidanceEngine(makeGuidanceRedis()),
                'after_cohorts_create',
                exposures,
                { name: 'Churned', isStatic: true, query: cohort.query },
                received
            )

            expect(received).toEqual([expect.objectContaining({ is_static: true })])
            expect(result.content.map((part) => part.text).join('\n')).toContain('broadcasts-create')
            expect(properties).toMatchObject({ mcp_guidance_outcome: 'shown' })
            expect(exposures).toEqual([areaFlag('mcp')])
        })
    })

    it.each(['direct', 'exec'])('prepends the schema notice to the third failed query in %s mode', async (mode) => {
        const { callSql, capture } = setup(
            mode,
            () => {
                throw new Error('Unknown column')
            },
            MCP_GUIDANCE_SQL_SCHEMA_FLAG
        )
        await callSql('select a from b')
        await callSql('select a from b')
        const third = await callSql('select a from b')

        expect(third.isError).toBe(true)
        expect(third.content[0]?.text).toContain('read-data-schema')
        expect(capture.mock.calls.map(([call]) => call.properties?.mcp_guidance_rule)).toEqual([
            undefined,
            undefined,
            'sql-failures-to-schema',
        ])
    })

    it.each(['direct', 'exec'])('passes an empty list result to guidance in %s mode', async (mode) => {
        const issuesList = makeTool('query-error-tracking-issues-list', () => ({ results: [] }))
        vi.spyOn(catalog, 'getToolByName').mockImplementation((name) =>
            name === issuesList.name
                ? { build: () => issuesList, meta: undefined, rawInputSchema: undefined, definition: undefined }
                : undefined
        )
        const emptyRule: GuidanceRule = {
            id: 'empty-result-rule',
            flag: 'mcp-guidance-empty-result',
            trigger: { tool: issuesList.name, resultEmpty: true, outcome: 'success', presets: ['user'] },
            threshold: 1,
            maxPerSession: 1,
            suppressIfCalled: [],
            requiresTool: [issuesList.name],
            text: 'The result is empty.',
        }
        const executor = new ToolExecutor(
            catalog,
            new InstructionsBuilder(''),
            undefined,
            new GuidanceEngine(makeGuidanceRedis(), [emptyRule])
        )
        const state = makeToolExecutorState([issuesList], {
            useSingleExec: mode === 'exec',
            suppressAnalytics: false,
            toolFeatureFlags: { [emptyRule.flag]: true },
        })

        const result = (await executor.handleToolCall(
            mode === 'exec'
                ? { name: 'exec', arguments: { command: `call ${issuesList.name} {}` } }
                : { name: issuesList.name, arguments: {} },
            state
        )) as SqlResult

        expect(result.content[0]?.text).toContain('The result is empty.')
    })

    it.each([
        ['query-error-tracking-issue', 'direct', false, false],
        ['query-error-tracking-issue', 'exec', false, false],
        ['query-error-tracking-issue', 'exec', true, false],
        ['query-error-tracking-issue', 'direct', false, true],
        ['query-error-tracking-issue', 'exec', true, true],
        ['query-error-tracking-issues-list', 'direct', false, false],
        ['query-error-tracking-issues-list', 'exec', false, false],
        ['query-error-tracking-issues-list', 'exec', true, false],
        ['query-error-tracking-issues-list', 'direct', false, true],
        ['query-error-tracking-issues-list', 'exec', true, true],
    ] as const)(
        'preserves %s results in %s with activation guidance (json=%s, readiness failure=%s)',
        async (toolName, mode, json, fails) => {
            const issueId = '019a0000-0000-7000-8000-000000000001'
            const isList = toolName === 'query-error-tracking-issues-list'
            const args = isList ? {} : { issueId }
            const result = isList ? [{ id: issueId }] : { id: issueId }
            const issue = {
                ...makeTool(toolName, () => result),
                schema: isList ? z.object({}) : z.object({ issueId: z.uuid() }),
            }
            const tools = [
                issue,
                ...[
                    'self-driving-status-get',
                    'inbox-reports-list',
                    'inbox-reports-retrieve',
                    'inbox-report-artefacts-list',
                ].map((name) => makeTool(name, () => ({}))),
            ]
            vi.spyOn(catalog, 'getToolByName').mockImplementation((name) => {
                const tool = tools.find((candidate) => candidate.name === name)
                return tool
                    ? { build: () => tool, meta: undefined, rawInputSchema: undefined, definition: undefined }
                    : undefined
            })
            const executor = new ToolExecutor(
                catalog,
                new InstructionsBuilder(''),
                undefined,
                new GuidanceEngine(makeGuidanceRedis())
            )
            const state = makeToolExecutorState(tools, {
                useSingleExec: mode === 'exec',
                suppressAnalytics: false,
                aiConsentGiven: true,
                toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: true },
            })
            if (fails) {
                vi.spyOn(console, 'warn').mockImplementation(() => {})
            }
            const readiness = stubSelfDrivingRequests(
                fails ? { status: () => Promise.reject(new Error('inbox status unavailable')) } : {}
            )
            state.context.api.request = readiness as typeof state.context.api.request
            state.context.api.getProjectBaseUrl = vi.fn().mockReturnValue('https://example.com/project/2')
            state.context.stateManager.getProjectId = vi.fn().mockResolvedValue('2')
            const capture = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
            const params = {
                name: mode === 'exec' ? 'exec' : issue.name,
                arguments:
                    mode === 'exec'
                        ? { command: `call ${json ? '--json ' : ''}${issue.name} ${JSON.stringify(args)}` }
                        : args,
            }
            const first = (await executor.handleToolCall(params, state)) as SqlResult
            const second = (await executor.handleToolCall(params, state)) as SqlResult
            await new Promise((resolve) => setImmediate(resolve))

            if (fails) {
                expect(first.isError).not.toBe(true)
                expect(first.content).toEqual(second.content)
                expect(
                    first.content.some((item) => item.text?.includes('Self-driving is not active in this project'))
                ).toBe(false)
                expect(capture.mock.calls[0]?.[0].properties?.mcp_guidance_rule).toBeUndefined()
                return
            }
            expect(first.content[json ? 1 : 0]?.text).toContain('Self-driving is not active in this project')
            expect(first.content).toHaveLength(second.content.length + 1)
            expect(first.content[json ? 0 : 1]).toEqual(second.content[0])
            if (json) {
                expect(JSON.parse(first.content[0]?.text ?? '')).toEqual(result)
            }
            expect(inboxStatusReads(readiness)).toBe(1)
            expect(capture.mock.calls[0]?.[0].properties).toMatchObject({
                mcp_guidance_rule: 'error-tracking-sd-activation',
                mcp_guidance_outcome: 'shown',
            })
            expect(capture.mock.calls[1]?.[0].properties?.mcp_guidance_rule).toBeUndefined()
        }
    )

    it.each([
        { status: 'not_started', mode: 'exec', flag: true, request: () => ({ setup_state: 'not_started' }) },
        { status: 'not_started', mode: 'tools', flag: true, request: () => ({ setup_state: 'not_started' }) },
        { status: 'active', mode: 'exec', flag: true, request: () => ({ setup_state: 'active' }) },
        { status: 'in_progress', mode: 'exec', flag: true, request: () => ({ setup_state: 'in_progress' }) },
        {
            status: 'unreadable',
            mode: 'exec',
            flag: true,
            request: () => Promise.reject(new Error('inbox status unavailable')),
        },
        { status: 'slow', mode: 'exec', flag: true, request: () => new Promise<never>(() => {}) },
        {
            status: 'not_started with an unreadable delivery cap',
            mode: 'exec',
            flag: true,
            request: () => ({ setup_state: 'not_started' }),
        },
        { status: 'not_started', mode: 'exec', flag: false, request: () => ({ setup_state: 'not_started' }) },
        {
            status: 'not_started',
            mode: 'exec',
            flag: true,
            nodeEnv: 'production',
            request: () => ({ setup_state: 'not_started' }),
        },
        {
            status: 'not_started',
            mode: 'exec',
            flag: true,
            nodeEnv: 'production',
            request: () => ({ setup_state: 'not_started' }),
            callerKind: 'an eval harness run',
            caller: evalHarnessRun,
            eligible: false,
        },
        ...(
            [
                ['impersonated', { isImpersonated: true }, false],
                ['suppressing analytics', { suppressAnalytics: true }, false],
                ['without AI consent', { aiConsentGiven: false }, false],
                ['task-bound', { isTaskBound: true }, false],
                ['a sandbox task', { sandboxTaskId: 'synthetic-task' }, false],
                ['an internal token', { apiKeyScopes: ['internal_run:read'] }, false],
                ['a first-party assistant', { oauthClientId: 'N6UgOECSl98ag1xajxPphGApQXYEVvJIwzCXotKu' }, false],
                [
                    'an eval consumer header without a sandbox task token',
                    { ...evalHarnessRun, sandboxTaskId: undefined },
                    false,
                ],
                ['an eval harness run', evalHarnessRun, true],
            ] satisfies [string, Partial<ResolvedState>, boolean][]
        ).map(([callerKind, caller, eligible]) => ({
            status: 'not_started',
            mode: 'exec',
            flag: true,
            request: () => ({ setup_state: 'not_started' }),
            callerKind,
            caller,
            eligible,
        })),
    ] as const)(
        'shows the Self-driving status note in $mode mode when the project is $status, the flag is $flag, NODE_ENV is $nodeEnv and the caller is $callerKind',
        async ({ status, mode, flag, request, ...row }) => {
            const nodeEnv = 'nodeEnv' in row ? row.nodeEnv : 'test'
            const eligible = 'eligible' in row ? row.eligible : true
            const expectNote = status === 'not_started' && flag && eligible
            const issueTools = ['query-error-tracking-issues-list', 'query-error-tracking-issue']
            const baseTools = [...issueTools, 'self-driving-status-get'].map((name) => makeTool(name, () => ({})))
            const state = makeToolExecutorState(baseTools, {
                useSingleExec: mode === 'exec',
                aiConsentGiven: true,
                toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: flag },
                ...('caller' in row ? row.caller : {}),
            })
            state.context.api.request = stubSelfDrivingRequests({ status: request }) as typeof state.context.api.request
            state.context.api.config = { baseUrl: 'https://example.com', apiToken: 'phx_test' } as any
            state.context.stateManager.getProjectId = vi.fn().mockResolvedValue('2')
            const executor = new ToolExecutor(catalog, new InstructionsBuilder(''))

            const redis = makeGuidanceRedis()
            if (status === 'not_started with an unreadable delivery cap') {
                const get = redis.get
                vi.spyOn(redis, 'get').mockImplementation((key) =>
                    key.includes(':cap:') ? Promise.reject(new Error('redis down')) : get(key)
                )
            }
            vi.stubEnv('NODE_ENV', nodeEnv)
            if (status === 'slow') {
                vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
            }
            try {
                const pending = withSelfDrivingStatusNotes(
                    redis,
                    state.context,
                    state.toolFeatureFlags,
                    baseTools,
                    state
                )
                if (status === 'slow') {
                    await vi.runAllTimersAsync()
                }
                state.allTools = await pending
            } finally {
                vi.useRealTimers()
                vi.unstubAllEnvs()
            }

            const descriptions = await Promise.all(
                issueTools.map(async (name) => {
                    if (mode === 'tools') {
                        const { tools } = await executor.handleToolsList(state)
                        return tools.find((tool) => tool.name === name)?.description
                    }
                    const result = (await executor.handleToolCall(
                        { name: 'exec', arguments: { command: `info --json ${name}` } },
                        state
                    )) as SqlResult
                    return JSON.parse(result.content[0]?.text ?? '{}').description
                })
            )
            expect(descriptions.map((text) => text?.includes('Call `self-driving-status-get` once'))).toEqual([
                expectNote,
                expectNote,
            ])
            expect(descriptions[0]).toContain(expectNote ? 'reports from agents on these issues' : 'Synthetic')
            expect(descriptions[1]).toContain(expectNote ? 'reports from agents on this issue' : 'Synthetic')
            expect(inboxStatusReads(state.context.api.request) > 0).toBe(
                flag && eligible && status !== 'not_started with an unreadable delivery cap'
            )
        }
    )
})
