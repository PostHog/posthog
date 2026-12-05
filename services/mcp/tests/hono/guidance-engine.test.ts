import { existsSync, readdirSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiClient } from '@/api/client'
import type { RedisLike } from '@/hono/cache/RedisCache'
import { GuidanceEngine, guidanceAnalyticsProperties, triggerMatches, type GuidanceCall } from '@/hono/guidance/engine'
import { guidanceRuleSchema, type GuidanceRule } from '@/hono/guidance/rule-schema'
import { GUIDANCE_RULES, MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG } from '@/hono/guidance/rules'
import { withSelfDrivingStatusNotes } from '@/hono/guidance/self-driving-status-note'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { MCPClientProfile } from '@/lib/client-detection'
import { GENERATED_TOOLS } from '@/tools/generated/query-wrappers'
import { createCombinedQueryWrapper } from '@/tools/query-wrapper-factory'

import { areaFlag } from 'products/workflows/mcp/messagingPlacements'

import { makeToolExecutorState } from '../shared/test-utils'
import { makeGuidanceRedis } from './helpers/guidance-redis-stubs'
import { inboxStatusReads, stubSelfDrivingRequests } from './helpers/self-driving-api-stubs'

const rule: GuidanceRule = {
    id: 'test-rule',
    flag: 'mcp-guidance-test',
    trigger: {
        tool: 'execute-sql',
        argPath: 'query',
        argPattern: /session_replay_events/i,
        outcome: 'any',
        presets: ['user'],
    },
    threshold: 2,
    maxPerSession: 1,
    suppressIfCalled: ['vision-*'],
    requiresTool: ['vision-scanners-inline-scan', 'vision-requests-get'],
    text: 'Try Replay Vision.',
}

const replayQuery: GuidanceCall = {
    toolName: 'execute-sql',
    args: { query: 'select session_id from session_replay_events' },
    isError: false,
}
const otherQuery: GuidanceCall = { toolName: 'execute-sql', args: { query: 'select 1 from events' }, isError: false }
const visionCall: GuidanceCall = { toolName: 'vision-scanners-inline-scan', args: {}, isError: false }

function makeState(overrides: Partial<ResolvedState> = {}): ResolvedState {
    return makeToolExecutorState(
        [{ name: 'execute-sql' }, { name: 'vision-scanners-inline-scan' }, { name: 'vision-requests-get' }],
        {
            toolFeatureFlags: { [rule.flag]: true },
            suppressAnalytics: false,
            ...overrides,
        }
    )
}

async function run(
    engine: GuidanceEngine,
    state: ResolvedState,
    calls: GuidanceCall[]
): Promise<(string | undefined)[]> {
    const shown: (string | undefined)[] = []
    for (const call of calls) {
        const notice = await engine.evaluate(state, call)
        shown.push(notice && `${notice.ruleId}:${notice.outcome}`)
    }
    return shown
}

describe('GuidanceEngine', () => {
    it('shows the notice once the session reaches the threshold, and only once', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        await expect(run(engine, makeState(), [replayQuery, otherQuery, replayQuery, replayQuery])).resolves.toEqual([
            undefined,
            undefined,
            'test-rule:shown',
            undefined,
        ])
    })

    it('stamps a suppressed outcome once when the session already called a suggested tool', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        await expect(run(engine, makeState(), [visionCall, replayQuery, replayQuery, replayQuery])).resolves.toEqual([
            undefined,
            undefined,
            'test-rule:suppressed',
            undefined,
        ])
    })

    it.each([
        ['without org consent', false, 'no_consent'],
        ['when consent is unknown', undefined, 'no_consent'],
        ['with org consent', true, 'shown'],
    ])('stamps the consent outcome %s for a rule that needs it', async (_label, aiConsentGiven, outcome) => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [{ ...rule, requiresAiConsent: true }])
        const state = makeState({
            aiConsentGiven,
            ...(aiConsentGiven === true ? {} : { allTools: [{ name: 'execute-sql' }] as ResolvedState['allTools'] }),
        })
        await engine.evaluate(state, replayQuery)
        const notice = await engine.evaluate(state, replayQuery)
        expect(notice).toMatchObject({ ruleId: 'test-rule', outcome })
        expect(notice?.text === undefined).toBe(outcome !== 'shown')
    })

    it('stamps a flag_off outcome without text when the flag is off', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        const state = makeState({ toolFeatureFlags: {} })
        await engine.evaluate(state, replayQuery)
        await expect(engine.evaluate(state, replayQuery)).resolves.toEqual({
            ruleId: 'test-rule',
            outcome: 'flag_off',
        })
    })

    it.each([
        [
            'sessions',
            (first: ResolvedState): Partial<ResolvedState> => ({
                requestContext: { ...first.requestContext, mcpSessionId: 'sess-2' },
            }),
        ],
        ['callers echoing the same session handle', (): Partial<ResolvedState> => ({ distinctId: 'other-caller' })],
    ])('keeps %s apart', async (_label, overrides) => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        const first = makeState({ requestContext: { ...makeState().requestContext, mcpSessionId: 'sess-1' } })
        const second = makeState({ ...first, ...overrides(first) })
        await run(engine, first, [otherQuery, replayQuery])
        await expect(run(engine, second, [otherQuery, replayQuery, replayQuery])).resolves.toEqual([
            undefined,
            undefined,
            'test-rule:shown',
        ])
    })

    describe('a client on legacy sessions', () => {
        const firstMatchRule: GuidanceRule = { ...rule, threshold: 1 }
        const onSession = (id: string): ResolvedState =>
            makeState({ requestContext: { ...makeState().requestContext, mcpSessionId: id } })

        it('caps a client that opens a new session for every call under the caller', async () => {
            const engine = new GuidanceEngine(makeGuidanceRedis(), [firstMatchRule])
            const outcomes = []
            for (const id of ['sess-1', 'sess-2', 'sess-3']) {
                outcomes.push(...(await run(engine, onSession(id), [replayQuery])))
            }
            expect(outcomes).toEqual(['test-rule:shown', undefined, undefined])
        })

        it('shows one notice when the first calls on a new session run concurrently', async () => {
            const engine = new GuidanceEngine(makeGuidanceRedis(), [firstMatchRule])
            const notices = await Promise.all([
                engine.evaluate(onSession('sess-1'), replayQuery),
                engine.evaluate(onSession('sess-1'), replayQuery),
            ])
            expect(notices.filter((notice) => notice?.outcome === 'shown')).toHaveLength(1)
        })

        it('keeps the session cap for a session active longer than a day', async () => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis, [firstMatchRule])
            const outcomes = await run(engine, onSession('sess-1'), [replayQuery])
            for (let hour = 0; hour < 26; hour++) {
                redis.advance(60 * 60)
                outcomes.push(...(await run(engine, onSession('sess-1'), [replayQuery])))
            }
            expect(outcomes.filter(Boolean)).toEqual(['test-rule:shown'])
        })

        it('shows nothing when the session check fails', async () => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis, [firstMatchRule])
            vi.spyOn(redis, 'set').mockRejectedValueOnce(new Error('redis down'))
            await expect(engine.evaluate(onSession('sess-1'), replayQuery)).resolves.toBeUndefined()
        })
    })

    describe('a client that sends no handle', () => {
        const withHandle = (id: string, carriedContextHandle: boolean): ResolvedState =>
            makeState({
                carriedContextHandle,
                requestContext: { ...makeState().requestContext, mcpConversationId: id },
            })

        it('counts minted handles under the caller', async () => {
            const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
            await run(engine, withHandle('minted-1', false), [replayQuery])
            await expect(run(engine, withHandle('minted-2', false), [replayQuery])).resolves.toEqual([
                'test-rule:shown',
            ])
        })

        it.each([
            ['the match count', replayQuery, ['test-rule:shown', undefined]],
            ['suppression', visionCall, [undefined, 'test-rule:suppressed']],
        ])('keeps %s when the client later echoes the minted handle', async (_label, firstCall, expected) => {
            const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
            await run(engine, withHandle('minted-1', false), [firstCall])
            await expect(run(engine, withHandle('minted-1', true), [replayQuery, replayQuery])).resolves.toEqual(
                expected
            )
        })

        describe('with a notice that fires on the first match', () => {
            const firstMatchRule: GuidanceRule = { ...rule, threshold: 1 }

            it.each([
                ['after the caller counters expire', [31]],
                ['after the first day of a busy conversation', Array.from({ length: 80 }, () => 20)],
            ])('keeps the per-conversation cap %s', async (_label, gapsInMinutes) => {
                const redis = makeGuidanceRedis()
                const engine = new GuidanceEngine(redis, [firstMatchRule])
                const outcomes = await run(engine, withHandle('minted-1', false), [replayQuery])
                for (const minutes of gapsInMinutes) {
                    redis.advance(minutes * 60)
                    outcomes.push(...(await run(engine, withHandle('minted-1', true), [replayQuery])))
                }
                expect(outcomes.filter(Boolean)).toEqual(['test-rule:shown'])
            })

            it('gives a second conversation its own notice once it echoes its handle', async () => {
                const engine = new GuidanceEngine(makeGuidanceRedis(), [firstMatchRule])
                await run(engine, withHandle('minted-1', false), [replayQuery])
                await expect(run(engine, withHandle('minted-2', false), [replayQuery])).resolves.toEqual([undefined])
                await expect(run(engine, withHandle('minted-2', true), [replayQuery, replayQuery])).resolves.toEqual([
                    'test-rule:shown',
                    undefined,
                ])
            })

            it('does not repeat in the conversation that already got the notice from the caller counters', async () => {
                const engine = new GuidanceEngine(makeGuidanceRedis(), [firstMatchRule])
                await run(engine, withHandle('minted-1', false), [replayQuery])
                await run(engine, withHandle('minted-2', false), [replayQuery])
                await expect(run(engine, withHandle('minted-1', true), [replayQuery])).resolves.toEqual([undefined])
            })

            it('caps a client that never echoes under the caller', async () => {
                const engine = new GuidanceEngine(makeGuidanceRedis(), [firstMatchRule])
                await run(engine, withHandle('minted-1', false), [replayQuery])
                await expect(run(engine, withHandle('minted-2', false), [replayQuery])).resolves.toEqual([undefined])
            })
        })
    })

    it('reports a suppressed outcome on a later call when another rule wins the threshold call', async () => {
        const second: GuidanceRule = {
            ...rule,
            id: 'second-rule',
            flag: 'mcp-guidance-second',
            suppressIfCalled: ['read-data-schema'],
        }
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule, second])
        const state = makeState({ toolFeatureFlags: { [rule.flag]: true, [second.flag]: true } })
        const schemaCall: GuidanceCall = { toolName: 'read-data-schema', args: {}, isError: false }
        await expect(run(engine, state, [schemaCall, replayQuery, replayQuery, replayQuery])).resolves.toEqual([
            undefined,
            undefined,
            'test-rule:shown',
            'second-rule:suppressed',
        ])
    })

    it('reserves the allowance once when matching calls run concurrently', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        const state = makeState()
        await engine.evaluate(state, replayQuery)
        const shown = await Promise.all([engine.evaluate(state, replayQuery), engine.evaluate(state, replayQuery)])
        expect(shown.filter(Boolean)).toHaveLength(1)
    })

    it('lets a later rule keep its allowance when an earlier rule fires on the same call', async () => {
        const second: GuidanceRule = { ...rule, id: 'second-rule', flag: 'mcp-guidance-second' }
        const redis = makeGuidanceRedis()
        const engine = new GuidanceEngine(redis, [rule, second])
        const state = makeState({ toolFeatureFlags: { [rule.flag]: true, [second.flag]: true } })
        await run(engine, state, [replayQuery, replayQuery])
        expect([...redis.store.keys()].filter((key) => key.endsWith(':shown'))).toEqual([
            expect.stringContaining(':test-rule:shown'),
        ])
    })

    it.each([
        ['impersonated session', { isImpersonated: true }],
        ['analytics suppressed', { suppressAnalytics: true }],
        ['sandbox token', { apiKeyScopes: ['internal_run:read'] }],
        ['scout token', { apiKeyScopes: ['signal_scout_internal:write'] }],
        ['Claude artifact page', { clientProfile: new MCPClientProfile({ vendorClient: 'ClaudeArtifacts' }) }],
        ['suggested tool not in roster', { allTools: [{ name: 'execute-sql' }] as ResolvedState['allTools'] }],
        [
            'one named tool missing from roster',
            {
                allTools: [
                    { name: 'execute-sql' },
                    { name: 'vision-scanners-inline-scan' },
                ] as ResolvedState['allTools'],
            },
        ],
    ])('shows nothing for %s', async (_label, overrides) => {
        const engine = new GuidanceEngine(makeGuidanceRedis(), [rule])
        await expect(run(engine, makeState(overrides), [replayQuery, replayQuery])).resolves.toEqual([
            undefined,
            undefined,
        ])
    })

    it.each([
        [
            'the typed runners',
            [GENERATED_TOOLS['query-trends']!, GENERATED_TOOLS['query-funnel']!],
            'Before you report these numbers, run the same calculation with `query-trends`, or with `query-funnel` for conversion between steps, and report that result.',
        ],
        [
            'a combined query tool',
            [
                createCombinedQueryWrapper({
                    name: 'query-analytics',
                    combines: [GENERATED_TOOLS['query-trends']!, GENERATED_TOOLS['query-funnel']!],
                }),
            ],
            'Before you report these numbers, run the same calculation with `query-analytics` as a `TrendsQuery`, or as a `FunnelsQuery` for conversion between steps, and report that result.',
        ],
    ])('the sql-aggregate-to-typed-runner notice names %s', async (_label, queryTools, expected) => {
        const typedRunnerRule = GUIDANCE_RULES.find((r) => r.id === 'sql-aggregate-to-typed-runner')!
        const state = makeToolExecutorState(
            [{ name: 'execute-sql' }, { name: 'read-data-schema' }, ...queryTools.map((make) => make())],
            { toolFeatureFlags: { [typedRunnerRule.flag]: true }, suppressAnalytics: false }
        )
        const notice = await new GuidanceEngine(makeGuidanceRedis(), [typedRunnerRule]).evaluate(state, {
            toolName: 'execute-sql',
            args: { query: 'SELECT count() FROM events' },
            isError: false,
        })
        expect(notice?.text).toContain(expected)
    })

    it.each([
        ['shows the notice after', 'InsightActorsQuery', 'sql-aggregate-to-typed-runner:shown'],
        ['stays silent after', 'TrendsQuery', 'sql-aggregate-to-typed-runner:suppressed'],
    ])('the sql-aggregate-to-typed-runner rule %s a combined tool runs a %s', async (_label, kind, expected) => {
        const typedRunnerRule = GUIDANCE_RULES.find((r) => r.id === 'sql-aggregate-to-typed-runner')!
        const combined = createCombinedQueryWrapper({
            name: 'query-analytics',
            combines: [
                GENERATED_TOOLS['query-trends']!,
                GENERATED_TOOLS['query-funnel']!,
                GENERATED_TOOLS['query-trends-actors']!,
            ],
        })
        const state = makeToolExecutorState([{ name: 'execute-sql' }, { name: 'read-data-schema' }, combined()], {
            toolFeatureFlags: { [typedRunnerRule.flag]: true },
            suppressAnalytics: false,
        })
        const engine = new GuidanceEngine(makeGuidanceRedis(), [typedRunnerRule])
        await engine.evaluate(state, { toolName: 'query-analytics', args: { query: { kind } }, isError: false })
        const notice = await engine.evaluate(state, {
            toolName: 'execute-sql',
            args: { query: 'SELECT count() FROM events' },
            isError: false,
        })
        expect(notice && `${notice.ruleId}:${notice.outcome}`).toBe(expected)
    })

    it.each([
        ['stays silent after a call to', ['query-trends', 'query-funnel'], 'query-trends', 'suppressed'],
        ['stays out of a roster without', ['query-funnel'], 'query-funnel', undefined],
    ])('the sql-aggregate-to-typed-runner rule %s query-trends', async (_label, roster, called, expected) => {
        const typedRunnerRule = GUIDANCE_RULES.find((r) => r.id === 'sql-aggregate-to-typed-runner')!
        const state = makeToolExecutorState(
            [{ name: 'execute-sql' }, { name: 'read-data-schema' }, ...roster.map((name) => GENERATED_TOOLS[name]!())],
            { toolFeatureFlags: { [typedRunnerRule.flag]: true }, suppressAnalytics: false }
        )
        const engine = new GuidanceEngine(makeGuidanceRedis(), [typedRunnerRule])
        await engine.evaluate(state, { toolName: called, args: { series: [] }, isError: false })
        const notice = await engine.evaluate(state, {
            toolName: 'execute-sql',
            args: { query: 'SELECT count() FROM events' },
            isError: false,
        })
        expect(notice?.outcome).toBe(expected)
    })

    it('shows the notice to a scout when the rule lists the scout preset', async () => {
        const scoutRule: GuidanceRule = { ...rule, trigger: { ...rule.trigger, presets: ['user', 'scout'] } }
        const engine = new GuidanceEngine(makeGuidanceRedis(), [scoutRule])
        const state = makeState({ apiKeyScopes: ['signal_scout_internal:write', 'internal_run:read'] })
        await expect(run(engine, state, [replayQuery, replayQuery])).resolves.toEqual([undefined, 'test-rule:shown'])
    })

    it('matches only the configured outcome', async () => {
        const errorRule: GuidanceRule = { ...rule, trigger: { ...rule.trigger, outcome: 'error' }, threshold: 1 }
        const engine = new GuidanceEngine(makeGuidanceRedis(), [errorRule])
        await expect(run(engine, makeState(), [replayQuery, { ...replayQuery, isError: true }])).resolves.toEqual([
            undefined,
            'test-rule:shown',
        ])
    })

    it.each([
        ['an empty result', true, true],
        ['a populated result', false, false],
        ['a result of unknown size', undefined, false],
    ])('a resultEmpty rule handles %s', (_label, resultEmpty, expected) => {
        const emptyRule: GuidanceRule = {
            ...rule,
            trigger: { tool: 'execute-sql', resultEmpty: true, outcome: 'any', presets: ['user'] },
        }
        expect(triggerMatches(emptyRule, { ...otherQuery, resultEmpty })).toBe(expected)
    })

    describe('a rule with a condition', () => {
        const conditionalRule = (condition: GuidanceRule['condition']): GuidanceRule => ({
            ...rule,
            threshold: 1,
            condition,
        })

        it('does not spend the session cap on a call the condition rejects', async () => {
            const condition = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true)
            const engine = new GuidanceEngine(makeGuidanceRedis(), [conditionalRule(condition)])
            await expect(run(engine, makeState(), [replayQuery, replayQuery])).resolves.toEqual([
                undefined,
                'test-rule:shown',
            ])
        })

        it('skips the condition once the rule reaches its cap and keeps its counters alive', async () => {
            const condition = vi.fn().mockResolvedValue(true)
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis, [conditionalRule(condition)])
            await run(engine, makeState(), [replayQuery, replayQuery])
            expect(condition).toHaveBeenCalledTimes(1)
            expect(redis.evalCalls.at(-1)?.[6]).toBe('touch')
        })

        it('counts an admitted match when an earlier rule wins the call', async () => {
            const first: GuidanceRule = { ...conditionalRule(vi.fn().mockResolvedValue(true)), id: 'first-rule' }
            const second: GuidanceRule = {
                ...conditionalRule(vi.fn().mockResolvedValue(true)),
                id: 'second-rule',
                threshold: 2,
            }
            const engine = new GuidanceEngine(makeGuidanceRedis(), [first, second])
            await expect(run(engine, makeState(), [replayQuery, replayQuery])).resolves.toEqual([
                'first-rule:shown',
                'second-rule:shown',
            ])
        })

        it('reserves no notice when the gate finishes after the budget', async () => {
            vi.useFakeTimers()
            try {
                const redis = makeGuidanceRedis()
                const evaluateScript = redis.eval.bind(redis)
                const lateEval = vi.spyOn(redis, 'eval').mockImplementation(async (script, keys, ...args) => {
                    await new Promise((resolve) => setTimeout(resolve, 400))
                    return evaluateScript(script, keys, ...args)
                })
                const engine = new GuidanceEngine(redis, [conditionalRule(vi.fn().mockResolvedValue(true))])
                const pending = engine.evaluate(makeState(), replayQuery)
                await vi.advanceTimersByTimeAsync(1000)
                await expect(pending).resolves.toBeUndefined()
                expect(lateEval.mock.calls.map((call) => call[8])).not.toContain('match')
            } finally {
                vi.useRealTimers()
            }
        })

        it.each([
            ['touch', replayQuery],
            ['match', replayQuery],
            ['suppress', visionCall],
        ])('holds the tool result to the budget when Redis stalls on %s', async (stalled, call) => {
            vi.useFakeTimers()
            try {
                const redis = makeGuidanceRedis()
                vi.spyOn(redis, 'eval').mockImplementation((_script, _keys, ...args) =>
                    args[6] === 'touch' && stalled === 'match' ? Promise.resolve(0) : new Promise(() => {})
                )
                const admitted = (id: string): GuidanceRule => ({
                    ...conditionalRule(vi.fn().mockResolvedValue(true)),
                    id,
                })
                const engine = new GuidanceEngine(redis, [admitted('a'), admitted('b'), admitted('c')])
                const pending = engine.evaluate(makeState(), call)
                await vi.advanceTimersByTimeAsync(310)
                await expect(pending).resolves.toBeUndefined()
            } finally {
                vi.useRealTimers()
            }
        })

        it('starts the session suppression write even when the caller write stalls', async () => {
            vi.useFakeTimers()
            try {
                const redis = makeGuidanceRedis()
                const evaluateScript = redis.eval.bind(redis)
                const suppressScopes: unknown[] = []
                vi.spyOn(redis, 'eval').mockImplementation((script, keys, ...args) => {
                    if (args[6] !== 'suppress') {
                        return evaluateScript(script, keys, ...args)
                    }
                    suppressScopes.push(args[0])
                    return suppressScopes.length === 1 ? new Promise(() => {}) : evaluateScript(script, keys, ...args)
                })
                const engine = new GuidanceEngine(redis, [conditionalRule(vi.fn().mockResolvedValue(true))])
                const pending = engine.evaluate(makeState(), visionCall)
                await vi.advanceTimersByTimeAsync(310)
                await expect(pending).resolves.toBeUndefined()
                expect(new Set(suppressScopes).size).toBe(2)
            } finally {
                vi.useRealTimers()
            }
        })

        it('applies the condition to a caller with the flag off', async () => {
            const condition = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true)
            const engine = new GuidanceEngine(makeGuidanceRedis(), [conditionalRule(condition)])
            const state = makeState({ toolFeatureFlags: {} })
            await expect(run(engine, state, [replayQuery, replayQuery])).resolves.toEqual([
                undefined,
                'test-rule:flag_off',
            ])
        })

        it('records suppression without reading the condition', async () => {
            const condition = vi.fn().mockResolvedValue(true)
            const engine = new GuidanceEngine(makeGuidanceRedis(), [conditionalRule(condition)])
            await expect(run(engine, makeState(), [visionCall, replayQuery])).resolves.toEqual([
                undefined,
                'test-rule:suppressed',
            ])
            expect(condition).toHaveBeenCalledTimes(1)
        })
    })

    it('builds function text from the call, only when the notice is shown', async () => {
        const text = vi.fn((call: GuidanceCall) => `Used ${call.toolName}.`)
        const engine = new GuidanceEngine(makeGuidanceRedis(), [{ ...rule, threshold: 1, text }])
        await expect(engine.evaluate(makeState({ toolFeatureFlags: {} }), replayQuery)).resolves.toEqual({
            ruleId: 'test-rule',
            outcome: 'flag_off',
        })
        expect(text).not.toHaveBeenCalled()
        const shown = await new GuidanceEngine(makeGuidanceRedis(), [{ ...rule, threshold: 1, text }]).evaluate(
            makeState(),
            replayQuery
        )
        expect(shown?.text).toBe('Used execute-sql.')
    })

    describe('an experiment rule', () => {
        const experimentRule: GuidanceRule = {
            id: 'placement-experiment',
            flag: areaFlag('mcp'),
            trigger: { tool: 'execute-sql', outcome: 'success', presets: ['user'] },
            threshold: 1,
            maxPerSession: 1,
            suppressIfCalled: [],
            requiresTool: ['execute-sql'],
            experiment: {
                placement: 'mcp.after_cohorts_create',
                text: ({ copy, attemptId }) => `${copy.label} (${attemptId})`,
            },
        }
        let exposures: string[] = []
        const experimentState = (
            flagValue: boolean | string | undefined,
            overrides: Partial<ResolvedState> = {}
        ): ResolvedState =>
            makeState({
                toolFeatureFlags: { [areaFlag('mcp')]: flagValue },
                reportFlagExposure: (flag) => exposures.push(flag),
                ...overrides,
            })

        beforeEach(() => {
            exposures = []
        })

        it.each([
            ['the treated arm', 'after_cohorts_create', 'shown', true],
            ['control', 'control', 'flag_off', true],
            ['the holdout', 'holdout-42', 'holdout', true],
            ['a baseline arm not named control', 'baseline', 'flag_off', true],
            ['a flag that is off', false, 'flag_off', false],
            ['an unevaluated flag', undefined, 'flag_off', false],
        ])('stamps %s and reports the exposure only for a served variant', async (_label, value, outcome, exposed) => {
            const notice = await new GuidanceEngine(makeGuidanceRedis(), [experimentRule]).evaluate(
                experimentState(value),
                otherQuery
            )

            expect(notice).toMatchObject({ ruleId: 'placement-experiment', outcome })
            expect(notice?.text === undefined).toBe(outcome !== 'shown')
            expect(notice?.attemptId === undefined).toBe(outcome !== 'shown')
            expect(exposures).toEqual(exposed ? [areaFlag('mcp')] : [])
        })

        it('writes the payload copy and a fresh attempt id into the treated notice and its analytics', async () => {
            const state = experimentState('after_cohorts_create', {
                guidanceFlagPayloads: { [areaFlag('mcp')]: { label: 'Send these people an email' } },
            })
            const engine = new GuidanceEngine(makeGuidanceRedis(), [experimentRule])
            const notice = await engine.evaluate(state, otherQuery)
            const next = await engine.evaluate({ ...state, distinctId: 'another-caller' }, otherQuery)

            expect(notice?.attemptId).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
            expect(next).toMatchObject({ outcome: 'shown', attemptId: expect.any(String) })
            expect(next?.attemptId).not.toBe(notice?.attemptId)
            expect(notice?.text).toBe(`Send these people an email (${notice?.attemptId})`)
            expect(guidanceAnalyticsProperties(notice)).toEqual({
                mcp_guidance_rule: 'placement-experiment',
                mcp_guidance_outcome: 'shown',
                mcp_guidance_attempt_id: notice?.attemptId,
            })
        })

        it('stamps a treated notice with blank text as not shown and still reports the assignment', async () => {
            const notice = await new GuidanceEngine(makeGuidanceRedis(), [
                { ...experimentRule, experiment: { ...experimentRule.experiment, text: () => '  ' } },
            ]).evaluate(experimentState('after_cohorts_create'), otherQuery)

            expect(notice).toEqual({ ruleId: 'placement-experiment', outcome: 'flag_off' })
            expect(exposures).toEqual([areaFlag('mcp')])
        })

        it('withholds a consent-gated experiment without org consent and reports no exposure', async () => {
            const notice = await new GuidanceEngine(makeGuidanceRedis(), [
                { ...experimentRule, requiresAiConsent: true },
            ]).evaluate(experimentState('after_cohorts_create', { aiConsentGiven: false }), otherQuery)

            expect(notice).toEqual({ ruleId: 'placement-experiment', outcome: 'no_consent' })
            expect(exposures).toEqual([])
        })

        it('still shows the notice when reporting the exposure throws', async () => {
            const state = experimentState('after_cohorts_create', {
                reportFlagExposure: () => {
                    throw new Error('capture down')
                },
            })
            await expect(
                new GuidanceEngine(makeGuidanceRedis(), [experimentRule]).evaluate(state, otherQuery)
            ).resolves.toMatchObject({ outcome: 'shown', text: expect.stringContaining('Email the people') })
        })

        it('accepts the experiment rule the engine cases use', () => {
            expect(guidanceRuleSchema.safeParse(experimentRule).success).toBe(true)
        })

        it.each([
            ['without text or an experiment', { experiment: undefined }],
            ['with both text and an experiment', { text: 'Both.' }],
            ['with a flag that is not the placement area flag', { flag: 'mcp-guidance-test' }],
        ])('rejects a rule %s', (_label, overrides) => {
            expect(guidanceRuleSchema.safeParse({ ...experimentRule, ...overrides }).success).toBe(false)
        })
    })

    describe('the cohorts-create messaging experiment', () => {
        const messagingRule = GUIDANCE_RULES.find((r) => r.id === 'cohorts-create-messaging')!
        const staticQuery = { kind: 'HogQLQuery', query: 'select person_id from events limit 10' }
        const personFilters = {
            properties: {
                type: 'OR',
                values: [
                    { type: 'AND', values: [{ key: 'plan', type: 'person', operator: 'exact', value: ['free'] }] },
                ],
            },
        }
        const cohortsCreate: GuidanceCall = {
            toolName: 'cohorts-create',
            args: { name: 'Churned', is_static: true, query: staticQuery },
            isError: false,
        }
        let exposures: string[] = []
        const messagingState = (
            flagValue: boolean | string | undefined,
            overrides: Partial<ResolvedState> = {}
        ): ResolvedState =>
            makeToolExecutorState([{ name: 'cohorts-create' }, { name: 'broadcasts-create' }], {
                toolFeatureFlags: { 'xpm-mcp-placement': flagValue },
                suppressAnalytics: false,
                reportFlagExposure: (flag) => exposures.push(flag),
                ...overrides,
            })

        beforeEach(() => {
            exposures = []
        })

        it('offers the broadcast with a fresh attempt id in the treated arm', async () => {
            const notice = await new GuidanceEngine(makeGuidanceRedis(), [messagingRule]).evaluate(
                messagingState('after_cohorts_create'),
                cohortsCreate
            )

            expect(notice?.attemptId).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
            expect(notice?.text).toBe(
                'This static cohort can be the audience of a broadcast in broadcasts-create, ' +
                    'through a batch trigger on the cohort. ' +
                    `A broadcast for this cohort takes entry_attempt_id: "${notice?.attemptId}". ` +
                    'The user reviews and launches a broadcast in the broadcast editor.'
            )
            expect(guidanceAnalyticsProperties(notice)).toEqual({
                mcp_guidance_rule: 'cohorts-create-messaging',
                mcp_guidance_outcome: 'shown',
                mcp_guidance_attempt_id: notice?.attemptId,
            })
        })

        it('offers the broadcast once per user across sessions for 30 days', async () => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis, [messagingRule])
            const onSession = (
                distinctId: string,
                sessionId: string,
                region = 'https://us.example.com'
            ): ResolvedState => {
                const state = messagingState('after_cohorts_create', { distinctId })
                state.context.api = new ApiClient({
                    apiToken: 'synthetic-credential',
                    baseUrl: region,
                    publicBaseUrl: region,
                })
                return { ...state, requestContext: { ...state.requestContext, mcpSessionId: sessionId } }
            }

            const outcomes = await run(engine, onSession('user-1', 'sess-1'), [cohortsCreate])
            redis.advance(60 * 60)
            outcomes.push(...(await run(engine, onSession('user-1', 'sess-2'), [cohortsCreate])))
            outcomes.push(...(await run(engine, onSession('user-2', 'sess-3'), [cohortsCreate])))
            redis.advance(60 * 60)
            outcomes.push(
                ...(await run(engine, onSession('user-1', 'sess-eu', 'https://eu.example.com'), [cohortsCreate]))
            )
            redis.advance(30 * 24 * 60 * 60 - 3 * 60 * 60)
            outcomes.push(...(await run(engine, onSession('user-1', 'sess-4'), [cohortsCreate])))
            redis.advance(2 * 60 * 60)
            outcomes.push(...(await run(engine, onSession('user-1', 'sess-5'), [cohortsCreate])))

            expect(outcomes).toEqual([
                'cohorts-create-messaging:shown',
                'cohorts-create-messaging:already_shown',
                'cohorts-create-messaging:shown',
                'cohorts-create-messaging:shown',
                'cohorts-create-messaging:already_shown',
                'cohorts-create-messaging:shown',
            ])
        })

        it('shows no hint when the per-user write fails, and offers it in a later conversation', async () => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis, [messagingRule])
            const inConversation = (conversationId: string): ResolvedState => {
                const state = messagingState('after_cohorts_create', { carriedContextHandle: true })
                state.context.api = new ApiClient({
                    apiToken: 'synthetic-credential',
                    baseUrl: 'https://us.example.com',
                    publicBaseUrl: 'https://us.example.com',
                })
                return { ...state, requestContext: { ...state.requestContext, mcpConversationId: conversationId } }
            }
            vi.spyOn(redis, 'set').mockRejectedValueOnce(new Error('Redis is unavailable'))

            const failed = await engine.evaluate(inConversation('conv-1'), cohortsCreate)
            const later = await engine.evaluate(inConversation('conv-2'), cohortsCreate)

            expect(failed).toBeUndefined()
            expect(guidanceAnalyticsProperties(later)).toMatchObject({ mcp_guidance_outcome: 'shown' })
        })

        it.each([
            ['a roster without broadcasts-create', [{ name: 'cohorts-create' }], cohortsCreate],
            [
                'a failed cohorts-create',
                [{ name: 'cohorts-create' }, { name: 'broadcasts-create' }],
                { ...cohortsCreate, isError: true },
            ],
            [
                'a dynamic cohort on person properties',
                [{ name: 'cohorts-create' }, { name: 'broadcasts-create' }],
                { ...cohortsCreate, args: { name: 'Free plan', filters: personFilters } },
            ],
            [
                'a cohort whose canonical static flag is false',
                [{ name: 'cohorts-create' }, { name: 'broadcasts-create' }],
                {
                    ...cohortsCreate,
                    args: { name: 'Free plan', is_static: false, isStatic: true, filters: personFilters },
                },
            ],
            [
                'a call whose arguments did not parse',
                [{ name: 'cohorts-create' }, { name: 'broadcasts-create' }],
                { ...cohortsCreate, args: undefined },
            ],
        ])('stays silent and reports no exposure for %s', async (_label, tools, call) => {
            const state = messagingState('after_cohorts_create', { allTools: tools as ResolvedState['allTools'] })
            await expect(
                new GuidanceEngine(makeGuidanceRedis(), [messagingRule]).evaluate(state, call)
            ).resolves.toBeUndefined()
            expect(exposures).toEqual([])
        })
    })

    it('shows nothing and logs when Redis fails', async () => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
        const engine = new GuidanceEngine(makeGuidanceRedis(true), [{ ...rule, threshold: 1 }])
        await expect(engine.evaluate(makeState(), replayQuery)).resolves.toBeUndefined()
        expect(warn).toHaveBeenCalledWith('[Guidance] evaluation failed:', expect.any(String))
        warn.mockRestore()
    })

    it.each([
        ['replay-sql-to-vision', 'select 1 from session_replay_events', true],
        ['replay-sql-to-vision', 'select 1 from raw_session_replay_events', true],
        ['replay-sql-to-vision', 'select 1 from console_logs_log_entries', true],
        ['replay-sql-to-vision', 'select 1 from system.session_recordings', true],
        ['replay-sql-to-vision', 'select 1 from log_entries', false],
        ['replay-sql-to-vision', 'select 1 from batch_export_log_entries', false],
        ['replay-sql-to-vision', 'select 1 from sessions', false],
        ['replay-sql-to-vision', 'select 1 from events', false],
        [
            'sql-aggregate-to-typed-runner',
            "SELECT toDate(timestamp) AS day, count() FROM events WHERE event = 'signup' GROUP BY day",
            true,
        ],
        ['sql-aggregate-to-typed-runner', 'select properties.$browser, uniq(person_id)\nfrom events\ngroup by 1', true],
        ['sql-aggregate-to-typed-runner', "SELECT countIf(event = 'a') FROM events", true],
        ['sql-aggregate-to-typed-runner', 'SELECT event, timestamp FROM events LIMIT 10', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM events e JOIN persons p ON e.person_id = p.id', false],
        ['sql-aggregate-to-typed-runner', 'WITH x AS (SELECT 1) SELECT count() FROM events', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() OVER (PARTITION BY event) FROM events', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM (SELECT person_id FROM events)', false],
        [
            'sql-aggregate-to-typed-runner',
            'SELECT count() FROM events WHERE person_id IN (SELECT id FROM persons)',
            false,
        ],
        [
            'sql-aggregate-to-typed-runner',
            'SELECT event, count(), max(timestamp) AS last_seen FROM events GROUP BY event',
            true,
        ],
        [
            'sql-aggregate-to-typed-runner',
            'SELECT event, uniq(person_id) FROM events GROUP BY event ORDER BY uniq(person_id) DESC',
            true,
        ],
        ['sql-aggregate-to-typed-runner', "SELECT max(timestamp), count() FROM events WHERE event = 'a'", false],
        ['sql-aggregate-to-typed-runner', 'SELECT person_id, count() FROM events GROUP BY person_id', false],
        ['sql-aggregate-to-typed-runner', 'SELECT uniq(person_id), groupArray(event) FROM events', false],
        ['sql-aggregate-to-typed-runner', "SELECT count(), avg(dateDiff('hour', timestamp, now())) FROM events", false],
        [
            'sql-aggregate-to-typed-runner',
            'SELECT event, count() FROM events GROUP BY event HAVING count() > 10',
            false,
        ],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM events e, persons p WHERE e.person_id = p.id', false],
        ['sql-aggregate-to-typed-runner', 'SELECT person_id, count() FROM events GROUP BY 1', false],
        [
            'sql-aggregate-to-typed-runner',
            'SELECT properties.$session_id AS sid, count() FROM events GROUP BY sid',
            false,
        ],
        ['sql-aggregate-to-typed-runner', 'SELECT count(), max(e.timestamp) FROM events e', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM system.insights', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM posthog.ai_events', false],
        ['sql-aggregate-to-typed-runner', 'SELECT count() FROM events_archive', false],
    ])('the %s rule matches %j: %s', (ruleId, query, expected) => {
        const rule = GUIDANCE_RULES.find((r) => r.id === ruleId)!
        const call: GuidanceCall = { toolName: 'execute-sql', args: { query }, isError: false }
        expect(triggerMatches(rule, call)).toBe(expected)
    })

    it.each([
        ['a direct warehouse connection', { query: 'SELECT count() FROM events', connectionId: 'conn-1' }],
        ['a query longer than the cap', { query: `SELECT count() FROM events /* ${'x'.repeat(5000)} */` }],
    ])('the sql-aggregate-to-typed-runner rule skips %s', (_label, args) => {
        const rule = GUIDANCE_RULES.find((r) => r.id === 'sql-aggregate-to-typed-runner')!
        expect(triggerMatches(rule, { toolName: 'execute-sql', args, isError: false })).toBe(false)
    })

    it('registers the rules of every core and product rule file', async () => {
        const coreFolder = new URL('../../src/hono/guidance/rules/', import.meta.url)
        const productsFolder = new URL('../../../../products/', import.meta.url)
        const files = [
            ...readdirSync(coreFolder)
                .filter((file) => file !== 'index.ts')
                .map((file) => new URL(file, coreFolder)),
            ...readdirSync(productsFolder).flatMap((product) => {
                const folder = new URL(`${product}/mcp/guidance/`, productsFolder)
                return existsSync(folder)
                    ? readdirSync(folder)
                          .filter((file) => !file.endsWith('.test.ts'))
                          .map((file) => new URL(file, folder))
                    : []
            }),
        ]
        const registered = new Set(GUIDANCE_RULES.map((r) => r.id))
        for (const file of files) {
            const rules: GuidanceRule[] = (await import(file.href)).default
            expect(
                rules.filter((r) => !registered.has(r.id)).map((r) => r.id),
                `${file.pathname} is not registered: run pnpm --filter=@posthog/mcp run generate-tools`
            ).toEqual([])
        }
        expect(files.filter((file) => file.pathname.includes('/products/')).length).toBeGreaterThan(0)
    })

    it('ships every rule with a distinct id', () => {
        expect(new Set(GUIDANCE_RULES.map((r) => r.id)).size).toBe(GUIDANCE_RULES.length)
    })
})

describe('Self-driving activation guidance', () => {
    const issueCall: GuidanceCall = {
        toolName: 'query-error-tracking-issue',
        args: { issueId: '019a0000-0000-7000-8000-000000000001' },
        isError: false,
    }

    const listCall: GuidanceCall = { toolName: 'query-error-tracking-issues-list', args: {}, isError: false }

    const evalHarnessRun: Partial<ResolvedState> = {
        clientProfile: new MCPClientProfile({ consumer: 'eval' }),
        isTaskBound: true,
        sandboxTaskId: 'synthetic-task',
        apiKeyScopes: ['task:write', 'internal_run:read'],
    }

    const DAY_SECONDS = 24 * 60 * 60
    const WEEK_SECONDS = 7 * DAY_SECONDS
    const noteTools = ['query-error-tracking-issue', 'self-driving-status-get'].map((name) => ({
        name,
        description: `Synthetic ${name}`,
    })) as unknown as Parameters<typeof withSelfDrivingStatusNotes>[3]

    async function hasStatusNote(redis: RedisLike, state: ResolvedState): Promise<boolean> {
        const tools = await withSelfDrivingStatusNotes(redis, state.context, state.toolFeatureFlags, noteTools, state)
        return tools[0]?.description !== noteTools[0]?.description
    }

    function activationState(overrides: Partial<ResolvedState> = {}): ResolvedState {
        const state = makeToolExecutorState(
            [
                'self-driving-status-get',
                'inbox-reports-list',
                'inbox-reports-retrieve',
                'inbox-report-artefacts-list',
            ].map((name) => ({ name })),
            {
                suppressAnalytics: false,
                aiConsentGiven: true,
                carriedContextHandle: true,
                carriedContextSessionKey: 'sess-1',
                toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: true },
                ...overrides,
            }
        )
        state.context.api = new ApiClient({
            apiToken: 'synthetic-credential',
            baseUrl: 'https://api.example.com',
            publicBaseUrl: 'https://example.com',
        })
        state.context.api.request = stubSelfDrivingRequests() as ApiClient['request']
        state.context.stateManager.getProjectId = vi.fn().mockResolvedValue('2')
        return state
    }

    afterEach(() => {
        vi.restoreAllMocks()
        vi.useRealTimers()
    })

    it.each([
        [issueCall, true],
        [issueCall, false],
        [listCall, true],
        [listCall, false],
    ] as const)('records exposure for %j with experiment flag %s', async (call, enabled) => {
        const state = activationState({
            toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: enabled },
        })
        const notice = await new GuidanceEngine(makeGuidanceRedis()).evaluate(state, call)

        expect(notice).toMatchObject({
            ruleId: 'error-tracking-sd-activation',
            outcome: enabled ? 'shown' : 'flag_off',
        })
        expect(notice?.text).toEqual(
            enabled ? expect.stringContaining('https://example.com/project/2/inbox/activate') : undefined
        )
        if (enabled) {
            expect(notice?.text).toContain('`self-driving-status-get` returns its setup state')
            expect(notice?.text).toContain('Agents regularly triage errors in this project via the MCP.')
            expect(notice?.text).toContain("Answer the user's current question first")
            expect(notice?.text).toContain('PostHog Self-driving can investigate new errors in the background')
            expect(notice?.text).not.toContain('poll')
            expect(notice?.text).not.toContain('inbox-reports-list')
            // The start-without-GitHub page comes from self-driving-status-get, not from the notice.
            expect(notice?.text).not.toContain('/inbox/activate/without-github')
            expect(notice?.text).not.toContain('api.example.com')
            expect(notice?.text).not.toContain('self-driving-activate')
        }
        expect(state.context.api.request).toHaveBeenCalledWith({
            method: 'GET',
            path: '/api/projects/2/signals/inbox_status/',
            signal: expect.any(AbortSignal),
        })
        expect(state.context.api.request).not.toHaveBeenCalledWith(
            expect.objectContaining({ path: '/api/projects/2/signals/onboarding/' })
        )
    })

    it.each(['production', 'staging', undefined])(
        'offers the notice to a customer but not to an eval consumer in %s',
        async (environment) => {
            vi.stubEnv('NODE_ENV', environment)
            try {
                const customer = activationState()
                expect(await new GuidanceEngine(makeGuidanceRedis()).evaluate(customer, issueCall)).toMatchObject({
                    ruleId: 'error-tracking-sd-activation',
                    outcome: 'shown',
                })
                const evalRun = activationState(evalHarnessRun)
                expect(await new GuidanceEngine(makeGuidanceRedis()).evaluate(evalRun, issueCall)).toBeUndefined()
                expect(evalRun.context.api.request).not.toHaveBeenCalled()
            } finally {
                vi.unstubAllEnvs()
            }
        }
    )

    it.each([
        [true, 'error-tracking-sd-activation:shown'],
        [false, 'empty-hint:shown'],
    ])(
        'lets an empty-result hint fire when the activation flag is %s only if activation sends no text',
        async (enabled, expected) => {
            const emptyHint: GuidanceRule = {
                id: 'empty-hint',
                flag: 'mcp-guidance-empty-hint',
                trigger: { tool: listCall.toolName, resultEmpty: true, outcome: 'success', presets: ['user'] },
                threshold: 1,
                maxPerSession: 1,
                suppressIfCalled: [],
                requiresTool: [listCall.toolName],
                text: 'Loosen the filters.',
            }
            const state = activationState({
                allTools: [
                    'self-driving-status-get',
                    'inbox-reports-list',
                    'inbox-reports-retrieve',
                    'inbox-report-artefacts-list',
                    listCall.toolName,
                ].map((name) => ({ name })) as ResolvedState['allTools'],
                toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: enabled, [emptyHint.flag]: true },
            })
            const engine = new GuidanceEngine(makeGuidanceRedis(), [emptyHint])
            await expect(run(engine, state, [{ ...listCall, resultEmpty: true }])).resolves.toEqual([expected])
        }
    )

    it.each([
        ['impersonation', { isImpersonated: true }],
        ['analytics suppression', { suppressAnalytics: true }],
        ['a task-bound request', { isTaskBound: true }],
        ['a sandbox task', { sandboxTaskId: 'synthetic-task' }],
        ['an internal token', { apiKeyScopes: ['internal_run:read'] }],
        ['a scout token', { apiKeyScopes: ['signal_scout_internal:write'] }],
        ['missing consent', { aiConsentGiven: false }],
        ['unknown consent', { aiConsentGiven: undefined }],
        ['an unavailable experiment flag', { toolFeatureFlags: {} }],
        ['unavailable reports tools', { allTools: [] }],
        ['a first-party assistant', { oauthClientId: 'N6UgOECSl98ag1xajxPphGApQXYEVvJIwzCXotKu' }],
        ['a first-party app that declares no consumer', { oauthClientId: 'HCWoE0aRFMYxIxFNTTwkOORn5LBjOt2GVDzwSw5W' }],
        ['an eval run without consent', { ...evalHarnessRun, aiConsentGiven: false }],
        ['an eval run without the experiment flag', { ...evalHarnessRun, toolFeatureFlags: {} }],
        ['an eval run without reports tools', { ...evalHarnessRun, allTools: [] }],
        ['an eval consumer header without a sandbox task token', { ...evalHarnessRun, sandboxTaskId: undefined }],
    ] satisfies [string, Partial<ResolvedState>][])('does not fetch readiness for %s', async (_label, overrides) => {
        const state = activationState(overrides)
        expect(await new GuidanceEngine(makeGuidanceRedis()).evaluate(state, issueCall)).toBeUndefined()
        expect(state.context.api.request).not.toHaveBeenCalled()
    })

    it('offers the notice to an eval harness run despite its sandbox task token', async () => {
        const state = activationState(evalHarnessRun)
        expect(await new GuidanceEngine(makeGuidanceRedis()).evaluate(state, listCall)).toMatchObject({
            ruleId: 'error-tracking-sd-activation',
            outcome: 'shown',
        })
    })

    it.each([
        { ...issueCall, isError: true },
        { ...listCall, isError: true },
        { ...issueCall, toolName: 'query-error-tracking-issue-events' },
        { ...issueCall, args: {} },
    ])('does not fetch readiness outside a successful issue list or detail: %j', async (call) => {
        const state = activationState()
        expect(await new GuidanceEngine(makeGuidanceRedis()).evaluate(state, call)).toBeUndefined()
        expect(state.context.api.request).not.toHaveBeenCalled()
    })

    it.each(['active', 'in_progress'])(
        'briefly caches existing setup without consuming the session allowance: %s',
        async (setupState) => {
            vi.useFakeTimers({ toFake: ['Date'] })
            const state = activationState()
            state.context.api.request = stubSelfDrivingRequests({
                status: vi
                    .fn()
                    .mockReturnValueOnce({ setup_state: setupState })
                    .mockReturnValue({ setup_state: 'not_started' }),
            }) as ApiClient['request']
            const engine = new GuidanceEngine(makeGuidanceRedis())
            expect(await engine.evaluate(state, issueCall)).toBeUndefined()
            expect(await engine.evaluate(state, issueCall)).toBeUndefined()
            vi.advanceTimersByTime(29_999)
            expect(await engine.evaluate(state, issueCall)).toBeUndefined()
            expect(inboxStatusReads(state.context.api.request)).toBe(1)
            vi.advanceTimersByTime(1)
            expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
            expect(inboxStatusReads(state.context.api.request)).toBe(2)
        }
    )

    it.each([
        [
            'project',
            (state: ResolvedState) => vi.mocked(state.context.stateManager.getProjectId).mockResolvedValue('3'),
        ],
        ['caller', (state: ResolvedState) => (state.distinctId = 'another-user')],
        ['credential', (state: ResolvedState) => (state.context.api.config.apiToken = 'another-synthetic-credential')],
        ['permissions', (state: ResolvedState) => (state.apiKeyScopes = ['task:read'])],
        ['region', (state: ResolvedState) => (state.context.api.config.baseUrl = 'https://other.example.com')],
    ] satisfies [string, (state: ResolvedState) => unknown][])(
        'does not share negative readiness across a different %s',
        async (_label, change) => {
            const engine = new GuidanceEngine(makeGuidanceRedis())
            const blocked = activationState()
            blocked.context.api.request = stubSelfDrivingRequests({
                status: () => ({ setup_state: 'in_progress' }),
            }) as ApiClient['request']
            expect(await engine.evaluate(blocked, issueCall)).toBeUndefined()

            const eligible = activationState()
            change(eligible)
            expect(await engine.evaluate(eligible, issueCall)).toMatchObject({ outcome: 'shown' })
        }
    )

    it.each([{ status: undefined }, { status: {} }, { status: { setup_state: null } }])(
        'does not cache malformed readiness: %j',
        async ({ status }) => {
            const state = activationState()
            state.context.api.request = stubSelfDrivingRequests({
                status: vi.fn().mockReturnValueOnce(status).mockReturnValue({ setup_state: 'not_started' }),
            }) as ApiClient['request']
            const engine = new GuidanceEngine(makeGuidanceRedis())
            expect(await engine.evaluate(state, issueCall)).toBeUndefined()
            expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
        }
    )

    it.each([
        ['fails', () => Promise.reject(new Error('inbox status unavailable'))],
        [
            'times out',
            ({ signal }: { signal?: AbortSignal }) =>
                new Promise((_resolve, reject) => signal?.addEventListener('abort', () => reject(signal.reason))),
        ],
    ] as const)('skips the status note lookup for 30 seconds after it %s', async (_label, failure) => {
        vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
        const redis = makeGuidanceRedis()
        const state = activationState()
        const request = stubSelfDrivingRequests()
        request.mockImplementationOnce(failure)
        state.context.api.request = request as ApiClient['request']
        const first = hasStatusNote(redis, state)
        await vi.runAllTimersAsync()
        expect(await first).toBe(false)
        redis.advance(29)
        expect(await hasStatusNote(redis, state)).toBe(false)
        expect(inboxStatusReads(request)).toBe(1)
        redis.advance(1)
        expect(await hasStatusNote(redis, state)).toBe(true)
    })

    it('offers once across list/detail tools and projects, reserving concurrent eligible calls atomically', async () => {
        const state = activationState()
        const engine = new GuidanceEngine(makeGuidanceRedis())
        const notices = await Promise.all([engine.evaluate(state, listCall), engine.evaluate(state, issueCall)])
        expect(notices.filter(Boolean)).toHaveLength(1)
        const otherProject = activationState()
        vi.mocked(otherProject.context.stateManager.getProjectId).mockResolvedValue('3')
        expect(await engine.evaluate(otherProject, listCall)).toBeUndefined()
        expect(otherProject.context.api.request).not.toHaveBeenCalled()
    })

    it.each([
        ['another user on the same project', (state: ResolvedState) => (state.distinctId = 'another-user')],
        [
            'a new session of the same user on another project',
            (state: ResolvedState) => {
                state.carriedContextSessionKey = 'sess-2'
                vi.mocked(state.context.stateManager.getProjectId).mockResolvedValue('3')
            },
        ],
    ] satisfies [string, (state: ResolvedState) => unknown][])(
        'keeps the session and delivery caps apart for %s',
        async (_label, change) => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis)
            await engine.evaluate(activationState(), issueCall)
            const other = activationState()
            change(other)
            expect(await hasStatusNote(redis, other)).toBe(true)
            expect(await engine.evaluate(other, issueCall)).toMatchObject({ outcome: 'shown' })
        }
    )

    it.each([true, false])(
        'delivers to one user and project at most once a week and three times in 180 days with experiment flag %s',
        async (enabled) => {
            const redis = makeGuidanceRedis()
            const engine = new GuidanceEngine(redis)
            const onSession = (id: string): ResolvedState =>
                activationState({
                    carriedContextSessionKey: id,
                    toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: enabled },
                })
            const delivered = { outcome: enabled ? 'shown' : 'flag_off' }

            expect(await hasStatusNote(redis, onSession('sess-0'))).toBe(enabled)
            const concurrent = await Promise.all([
                engine.evaluate(onSession('sess-1'), issueCall),
                engine.evaluate(onSession('sess-2'), listCall),
            ])
            expect(concurrent.filter(Boolean)).toEqual([expect.objectContaining(delivered)])
            redis.advance(WEEK_SECONDS - 1)
            expect(await hasStatusNote(redis, onSession('sess-3'))).toBe(false)
            expect(await engine.evaluate(onSession('sess-3'), issueCall)).toBeUndefined()
            redis.advance(1)
            expect(await hasStatusNote(redis, onSession('sess-4'))).toBe(enabled)
            expect(await engine.evaluate(onSession('sess-4'), issueCall)).toMatchObject(delivered)
            redis.advance(WEEK_SECONDS)
            expect(await engine.evaluate(onSession('sess-5'), issueCall)).toMatchObject(delivered)
            redis.advance(180 * DAY_SECONDS - 1)
            expect(await hasStatusNote(redis, onSession('sess-6'))).toBe(false)
            expect(await engine.evaluate(onSession('sess-6'), issueCall)).toBeUndefined()
            redis.advance(1)
            expect(await engine.evaluate(onSession('sess-7'), issueCall)).toMatchObject(delivered)
        }
    )

    it('keeps earlier deliveries counted when a later delivery misses the budget', async () => {
        vi.useFakeTimers()
        const redis = makeGuidanceRedis()
        const engine = new GuidanceEngine(redis)
        const onSession = (id: string): ResolvedState => activationState({ carriedContextSessionKey: id })
        expect(await engine.evaluate(onSession('sess-1'), issueCall)).toMatchObject({ outcome: 'shown' })
        redis.advance(WEEK_SECONDS)

        let release!: () => void
        const stalled = new Promise<void>((resolve) => {
            release = resolve
        })
        const set = redis.set
        const stalledSet = vi.spyOn(redis, 'set').mockImplementation(async (key, ...args) => {
            const result = await set(key, ...args)
            if (key.endsWith(':count')) {
                await stalled
            }
            return result
        })
        const pending = engine.evaluate(onSession('sess-2'), issueCall)
        await vi.advanceTimersByTimeAsync(300)
        expect(await pending).toBeUndefined()
        release()
        await vi.advanceTimersByTimeAsync(0)
        stalledSet.mockRestore()

        expect(await engine.evaluate(onSession('sess-3'), issueCall)).toMatchObject({ outcome: 'shown' })
        redis.advance(WEEK_SECONDS)
        expect(await engine.evaluate(onSession('sess-4'), issueCall)).toMatchObject({ outcome: 'shown' })
        redis.advance(WEEK_SECONDS)
        expect(await engine.evaluate(onSession('sess-5'), issueCall)).toBeUndefined()
    })

    it('offers once to a client that opens a new session for every call, and not again in that session', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis())
        const onSession = (id: string): ResolvedState => {
            const state = activationState({ carriedContextSessionKey: id })
            state.requestContext = { ...state.requestContext, mcpSessionId: id }
            return state
        }
        expect(await engine.evaluate(onSession('sess-1'), issueCall)).toMatchObject({ outcome: 'shown' })
        expect(await engine.evaluate(onSession('sess-2'), issueCall)).toBeUndefined()
        expect(await engine.evaluate(onSession('sess-1'), issueCall)).toBeUndefined()
    })

    it('caps handleless calls and retains suppression when a minted handle is later echoed', async () => {
        const engine = new GuidanceEngine(makeGuidanceRedis())
        const state = activationState({ carriedContextHandle: false, carriedContextSessionKey: undefined })
        state.requestContext = {
            ...state.requestContext,
            mcpSessionId: undefined,
            sessionId: 'wrapper-only',
            mcpConversationId: 'minted-1',
        }
        expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
        state.requestContext.mcpConversationId = 'minted-2'
        expect(await engine.evaluate(state, issueCall)).toBeUndefined()
        expect(inboxStatusReads(state.context.api.request)).toBe(1)
        state.carriedContextHandle = true
        state.carriedContextSessionKey = 'minted-1'
        expect(await engine.evaluate(state, issueCall)).toBeUndefined()
        state.carriedContextSessionKey = 'minted-2'
        // The delivery cap holds project 2 for this user for a week, so the second conversation reads another project.
        vi.mocked(state.context.stateManager.getProjectId).mockResolvedValue('3')
        expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
        expect(await engine.evaluate(state, issueCall)).toBeUndefined()
        expect(inboxStatusReads(state.context.api.request)).toBe(2)
    })

    it('refreshes the handleless caller cap until thirty minutes of inactivity', async () => {
        const redis = makeGuidanceRedis()
        const engine = new GuidanceEngine(redis)
        const state = activationState({ carriedContextHandle: false, carriedContextSessionKey: undefined })
        expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
        redis.advance(1799)
        expect(await engine.evaluate(state, listCall)).toBeUndefined()
        redis.advance(1799)
        expect(await engine.evaluate(state, issueCall)).toBeUndefined()
        redis.advance(1801)
        // The delivery cap holds project 2 for this user for a week, so the later call reads another project.
        vi.mocked(state.context.stateManager.getProjectId).mockResolvedValue('3')
        expect(await engine.evaluate(state, listCall)).toMatchObject({ outcome: 'shown' })
    })

    it.each(['status', 'redis'] as const)('silently leaves the tool result alone after %s fails', async (failure) => {
        vi.spyOn(console, 'warn').mockImplementation(() => {})
        const state = activationState()
        if (failure === 'status') {
            state.context.api.request = stubSelfDrivingRequests({
                status: vi
                    .fn()
                    .mockRejectedValueOnce(new Error('status unavailable'))
                    .mockReturnValue({ setup_state: 'not_started' }),
            }) as ApiClient['request']
        }
        const engine = new GuidanceEngine(makeGuidanceRedis(failure === 'redis'))
        expect(await engine.evaluate(state, issueCall)).toBeUndefined()
        if (failure !== 'redis') {
            expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: 'shown' })
        }
    })

    it.each([
        ['redis', true],
        ['project', true],
        ['readiness', true],
        ['reservation', true],
        ['mirror', true],
        ['delivery count', true],
        ['redis', false],
        ['project', false],
        ['readiness', false],
        ['reservation', false],
        ['mirror', false],
        ['delivery count', false],
    ] as const)('bounds a slow %s lookup with flag %s without consuming the allowance', async (phase, enabled) => {
        vi.useFakeTimers()
        const state = activationState({
            toolFeatureFlags: { [MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG]: enabled },
        })
        const redis = makeGuidanceRedis()
        let release!: () => void
        const stalled = new Promise<void>((resolve) => {
            release = resolve
        })
        if (phase === 'redis') {
            vi.spyOn(redis, 'get').mockImplementationOnce(async () => {
                await stalled
                return null
            })
        } else if (phase === 'project') {
            vi.mocked(state.context.stateManager.getProjectId).mockImplementationOnce(async () => {
                await stalled
                return '2'
            })
        } else if (phase === 'readiness') {
            state.context.api.request = stubSelfDrivingRequests({
                status: async () => {
                    await stalled
                    return { setup_state: 'not_started' }
                },
            }) as ApiClient['request']
        } else {
            if (phase === 'mirror') {
                state.carriedContextHandle = false
                state.carriedContextSessionKey = undefined
                state.requestContext.mcpConversationId = 'minted-deadline'
            }
            const set = redis.set
            let writes = 0
            vi.spyOn(redis, 'set').mockImplementation(async (key, ...args) => {
                const result = await set(key, ...args)
                if (phase === 'delivery count' ? key.endsWith(':count') : ++writes === 2) {
                    await stalled
                }
                return result
            })
        }
        const engine = new GuidanceEngine(redis)
        const pending = engine.evaluate(state, issueCall)
        await vi.advanceTimersByTimeAsync(300)
        expect(await pending).toBeUndefined()
        release()
        await vi.advanceTimersByTimeAsync(0)
        expect([...redis.store.keys()].filter((key) => !key.includes(':session-seen:'))).toEqual([])
        expect(await engine.evaluate(state, issueCall)).toMatchObject({ outcome: enabled ? 'shown' : 'flag_off' })
    })
})
