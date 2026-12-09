import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { logger } from '~/common/utils/logger'

import { createHogExecutionGlobals } from '../_tests/fixtures'
import { RustFilterResult, RustFilterTrace } from '../hog-transformations/rust-vm'
import { HogFunctionFilterGlobals, HogFunctionType } from '../types'
import { currentRuntimeContractHash } from './filter-runtime'
import { FilterRustShadow } from './filter-rust-shadow'
import { convertToHogFunctionFilterGlobal, filterFunctionInstrumented } from './hog-function-filtering'

let rustResult: Omit<RustFilterResult, 'durationUs'> = { matched: true }
let rustCostMs = 0
let rustReturned: unknown = undefined
let registerCostMs = 0
let traceCostMs = 0
let clockMs = 0
// Undefined stands for an addon built before the trace binding.
let rustTrace: RustFilterTrace | Error | undefined

jest.mock('../hog-transformations/rust-vm', () => {
    const actual = jest.requireActual('../hog-transformations/rust-vm')
    let nextHandle = 0
    const addon = {
        registerProgram: () => {
            clockMs += registerCostMs
            return nextHandle++
        },
        releaseProgram: () => undefined,
        executeFilters: (handles: number[], globals: unknown, options?: { budgetMs?: number }) => {
            const readEveryPropertyLikeTheConversion = JSON.stringify
            readEveryPropertyLikeTheConversion(globals)
            clockMs += rustCostMs
            if (rustReturned !== undefined) {
                return rustReturned
            }
            const overBudget = options?.budgetMs !== undefined && options.budgetMs < rustCostMs
            return handles.map((_handle, index) =>
                overBudget
                    ? {
                          matched: false,
                          error: `Event budget of ${options?.budgetMs} ms ${index === 0 ? 'exceeded' : 'spent'}`,
                          durationUs: 1,
                      }
                    : { durationUs: 1, ...rustResult }
            )
        },
        get traceFilter() {
            const trace = rustTrace
            if (trace === undefined) {
                return undefined
            }
            return () => {
                clockMs += traceCostMs
                if (trace instanceof Error) {
                    throw trace
                }
                return trace
            }
        },
    }
    return { ...actual, requireHogvmNodeModule: () => addon }
})

const RETURNS_TRUE = ['_H', 1, 29, 38]
const SAME_PATH_TRACE: RustFilterTrace = {
    stop: 'finished',
    steps: [
        { chunk: 'root', ip: 2, op: '29/TRUE', operands: [], produced: 'Boolean' },
        { chunk: 'root', ip: 3, op: '38/RETURN', operands: [] },
    ],
}

describe('the Rust filter shadow', () => {
    let sampleRate: number
    let eventBudgetMs: number
    let caseNumber = 0
    let eventNumber = 0
    beforeEach(() => {
        sampleRate = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE
        eventBudgetMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = 1
        rustTrace = SAME_PATH_TRACE
    })
    afterEach(() => {
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = sampleRate
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = eventBudgetMs
        rustCostMs = 0
        rustReturned = undefined
        registerCostMs = 0
        traceCostMs = 0
        jest.restoreAllMocks()
    })

    const event = (properties: Record<string, unknown> = {}) =>
        createHogExecutionGlobals({
            event: {
                uuid: `event-${eventNumber++}`,
                event: '$pageview',
                elements_chain: '',
                distinct_id: 'distinct_id',
                url: 'http://localhost:8000/events/1',
                properties,
                timestamp: '2025-01-01T00:00:00.000Z',
            },
        })
    const globals = (properties: Record<string, unknown> = {}): HogFunctionFilterGlobals =>
        convertToHogFunctionFilterGlobal(event(properties))
    const withProperties = (properties: unknown): HogFunctionFilterGlobals => ({
        ...globals(),
        properties: properties as Record<string, unknown>,
    })
    const withElementsChain = (elementsChain: unknown, properties: Record<string, unknown> = {}) => {
        const invocationGlobals = event(properties)
        return convertToHogFunctionFilterGlobal({
            ...invocationGlobals,
            event: { ...invocationGlobals.event, elements_chain: elementsChain as string },
        })
    }

    const counts = async (name: string, labelOf: (labels: Record<string, unknown>) => string) => {
        const result: Record<string, number> = {}
        for (const { labels, value } of (await register.getSingleMetric(name)?.get())?.values ?? []) {
            result[labelOf(labels)] = (result[labelOf(labels)] ?? 0) + value
        }
        return result
    }
    const histogram = async (name: string, part: 'sum' | 'count') =>
        ((await register.getSingleMetric(name)?.get())?.values ?? [])
            .filter((sample) => 'metricName' in sample && sample.metricName === `${name}_${part}`)
            .reduce((total, { value }) => total + value, 0)
    const snapshot = async () => ({
        outcomes: await counts('cdp_hog_filter_rust_shadow_total', (l) => `${l.outcome}/${l.error_class}`),
        budgets: await counts('cdp_hog_filter_rust_shadow_budget_exceeded_total', (l) => String(l.budget)),
        rustRuns: await histogram('cdp_hog_filter_rust_shadow_filters_per_event', 'count'),
        shadowMs: await histogram('cdp_hog_filter_rust_shadow_batch_duration_ms', 'sum'),
        divergences: await counts('cdp_hog_filter_rust_shadow_divergence_total', (l) => String(l.at)),
    })
    const since = (before: Record<string, number>, after: Record<string, number>) =>
        Object.fromEntries(
            Object.entries(after)
                .map(([key, value]) => [key, value - (before[key] ?? 0)])
                .filter(([, delta]) => delta !== 0)
        )

    const shadow = async (
        rust: Omit<RustFilterResult, 'durationUs'>,
        options: {
            bytecode?: unknown[]
            bytecodeContract?: string
            filterGlobals?: HogFunctionFilterGlobals
            filtersInFlush?: number
        } = {}
    ) => {
        rustResult = rust
        const warnings: unknown[][] = []
        jest.spyOn(logger, 'warn').mockImplementation((...args) => void warnings.push(args))
        const before = await snapshot()
        const filterGlobals = options.filterGlobals ?? globals()
        const rustShadow = FilterRustShadow.forEvent(filterGlobals, 'build_hog_function_invocations')
        for (let i = 0; i < (options.filtersInFlush ?? 1); i++) {
            await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: {
                    id: `shadow-case-${caseNumber++}`,
                    team_id: 1,
                    name: 'Test',
                    type: 'destination',
                } as HogFunctionType,
                filters: {
                    bytecode: options.bytecode ?? RETURNS_TRUE,
                    bytecode_contract: options.bytecodeContract,
                    filter_test_accounts: true,
                },
                filterGlobals,
                rustShadow,
            })
        }
        rustShadow.flush()
        const after = await snapshot()
        const logged = warnings.find(([, message]) => message === 'Rust HogVM filter result differs from the Node VM')
        return {
            outcomes: since(before.outcomes, after.outcomes),
            budgets: since(before.budgets, after.budgets),
            rustRuns: after.rustRuns - before.rustRuns,
            divergences: since(before.divergences, after.divergences),
            logged: logged?.[2],
            warning: logged,
        }
    }

    it.each<[string, Omit<RustFilterResult, 'durationUs'>, string]>([
        ['both match', { matched: true, resultType: 'Boolean' }, 'agree/none'],
        ['the results differ', { matched: false, resultType: 'Boolean' }, 'mismatch/none'],
        ['Rust errors where Node answered', { matched: false, error: 'Division by zero' }, 'rust_error/data'],
        ['Rust lacks a function', { matched: false, error: 'Unknown function foo' }, 'rust_unsupported/legacy'],
        [
            'Rust refuses the legacy header',
            { matched: false, error: 'invalid program: Invalid bytecode: Invalid bytecode marker: String("_h")' },
            'rust_unsupported/legacy',
        ],
        [
            'Rust skips a filter once the event budget is spent',
            { matched: false, error: 'Event budget of 50 ms spent' },
            'excluded/event_budget',
        ],
    ])('counts %s', async (_case, rust, expected) => {
        const { outcomes, budgets } = await shadow(rust)

        expect(outcomes).toEqual({ [expected]: 1 })
        expect(budgets).toEqual({})
    })

    it.each([
        ['Execution timed out after 5 seconds. Performed 100 ops.', 'deadline'],
        ['Memory limit of 67108864 bytes exceeded. Tried to allocate 67108900 bytes.', 'memory'],
        ['Out of resource: Heap Memory', 'memory'],
    ])('counts "%s" as a %s budget hit', async (error, budget) => {
        const { outcomes, budgets } = await shadow({ matched: false, error })

        expect(outcomes).toEqual({ 'rust_error/limit': 1 })
        expect(budgets).toEqual({ [budget]: 1 })
    })

    it('counts the filter that Rust stopped at the event budget as a budget hit', async () => {
        const { outcomes, budgets, logged } = await shadow({ matched: false, error: 'Event budget of 50 ms exceeded' })

        expect([outcomes, budgets, logged]).toEqual([{ 'excluded/event_budget': 1 }, { event: 1 }, undefined])
    })

    it('classifies a Rust contract error against the bytecode stamp like the Node VM does', async () => {
        const classOf = async (bytecodeContract?: string) =>
            Object.keys((await shadow({ matched: false, error: 'Unknown Global foo' }, { bytecodeContract })).outcomes)

        expect([await classOf(undefined), await classOf('older'), await classOf(currentRuntimeContractHash())]).toEqual(
            [['rust_unsupported/legacy'], ['rust_unsupported/drift'], ['rust_unsupported/bug']]
        )
    })

    it.each([
        ['Invalid number someone@example.com', { error: 'Invalid number' }],
        ['Uncaught exception: Error: token abc123 rejected', { error: 'Uncaught exception' }],
        ['Native call failed: unknown timezone Europe/Secret', { error: 'Native call failed' }],
        ['Invalid value of type Null, expected String', { error: 'Invalid value of type Null, expected String' }],
        ['Invalid value of type Null, expected String and more', { error: 'other' }],
        ['a message nobody planned for', { error: 'other' }],
    ])('logs the Rust error %j as %j and nothing more', async (error, loggedRust) => {
        const { logged, warning } = await shadow({ matched: false, error })

        expect(logged).toMatchObject({ rust: loggedRust, node: { match: true } })
        expect(JSON.stringify(warning)).not.toMatch(/someone@example\.com|abc123|Europe\/Secret|and more|nobody/)
    })

    it.each<[string, { bytecode?: unknown[]; filterGlobals?: HogFunctionFilterGlobals }, string]>([
        ['a filter that errors on Node', { bytecode: ['_H', 1, 2, 'notAFunction', 0, 38] }, 'node_error'],
        [
            'a filter that draws a random number',
            { bytecode: ['_H', 1, 2, 'randomFloat', 0, 35, 29, 38] },
            'nondeterministic',
        ],
        [
            'a filter that holds a random function as a value',
            { bytecode: ['_H', 1, 32, 'randomFloat', 1, 1, 38] },
            'nondeterministic',
        ],
        [
            'globals nested past the depth the binding can convert',
            {
                filterGlobals: globals(
                    Array.from({ length: 200 }).reduce<Record<string, unknown>>((inner) => ({ inner }), {})
                ),
            },
            'too_deep',
        ],
        [
            'globals with more values than the binding converts within the budget',
            { filterGlobals: globals({ many: Array.from({ length: 10_001 }, (_, i) => i) }) },
            'too_large',
        ],
        [
            'globals with more text than the binding converts within the budget',
            { filterGlobals: globals({ big: 'x'.repeat(4 * 1024 * 1024 + 1) }) },
            'too_large',
        ],
        [
            'globals whose text is over the cap only in UTF-8 bytes',
            { filterGlobals: globals({ big: '€'.repeat(Math.ceil((4 * 1024 * 1024) / 3) + 1) }) },
            'too_large',
        ],
        [
            'an elements chain that takes longer to parse than the budget allows',
            { filterGlobals: withElementsChain('a'.repeat(64 * 1024 + 1)) },
            'too_large',
        ],
        [
            'an elements chain that is not text, which the parser would coerce',
            { filterGlobals: withElementsChain(['a'.repeat(64 * 1024 + 1)]) },
            'chain_not_text',
        ],
        [
            'an elements chain whose parsed fields would take the globals over the value cap',
            {
                filterGlobals: withElementsChain('a'.repeat(8_000), {
                    many: Array.from({ length: 9_500 }, (_, i) => i),
                }),
            },
            'too_large',
        ],
        [
            'an elements chain whose parsed fields would take the globals over the text cap',
            {
                filterGlobals: withElementsChain('a'.repeat(40 * 1024), {
                    big: 'x'.repeat(4 * 1024 * 1024 - 48 * 1024),
                }),
            },
            'too_large',
        ],
        [
            'an array whose length is over the value cap, before reading its elements',
            { filterGlobals: withProperties({ sparse: new Array(10_001) }) },
            'too_large',
        ],
        ['a BigInt, which the binding cannot convert', { filterGlobals: withProperties({ id: 1n }) }, 'unconvertible'],
        ['a number that is not finite', { filterGlobals: withProperties({ ratio: NaN }) }, 'unconvertible'],
        ['an array with a hole', { filterGlobals: withProperties({ list: new Array(2) }) }, 'unconvertible'],
        [
            'an inherited property, which the binding reads like an own one',
            { filterGlobals: withProperties(Object.create({ inherited: 'value' })) },
            'unconvertible',
        ],
        [
            'a getter that is not one of the elements chain fields',
            {
                filterGlobals: withProperties({
                    get computed() {
                        return 'value'
                    },
                }),
            },
            'unconvertible',
        ],
        ['a proxy', { filterGlobals: withProperties(new Proxy({}, {})) }, 'unconvertible'],
    ])('leaves out %s without running Rust', async (_case, options, reason) => {
        const { outcomes } = await shadow({ matched: true }, options)

        expect(outcomes).toEqual({ [`excluded/${reason}`]: 1 })
    })

    it('compares a filter that only holds a nondeterministic function name as text', async () => {
        const { outcomes } = await shadow(
            { matched: false },
            { bytecode: ['_H', 1, 32, 'now', 32, 'event', 1, 1, 11, 38] }
        )

        expect(outcomes).toEqual({ 'agree/none': 1 })
    })

    it('samples an event once, however many filters read its globals', async () => {
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = 0.5
        jest.spyOn(Math, 'random').mockReturnValueOnce(0.1).mockReturnValueOnce(0.9)
        const sharedEvent = event()

        const first = await shadow({ matched: true }, { filterGlobals: convertToHogFunctionFilterGlobal(sharedEvent) })
        const second = await shadow({ matched: true }, { filterGlobals: convertToHogFunctionFilterGlobal(sharedEvent) })

        expect([first.outcomes, second.outcomes]).toEqual([{ 'agree/none': 1 }, { 'agree/none': 1 }])
    })

    it('samples a test event that is not an object by its own globals', async () => {
        const filterGlobals = convertToHogFunctionFilterGlobal({ ...event(), event: 'not an event' as any })

        const { outcomes } = await shadow({ matched: true }, { filterGlobals })

        expect(outcomes).toEqual({ 'agree/none': 1 })
    })

    it.each([
        ['as a platform error', {}, 'rust_error/platform'],
        [
            'by their size, without reading them',
            { many: Array.from({ length: 10_001 }, (_, i) => i) },
            'excluded/too_large',
        ],
    ])('counts the filters of an event whose globals fail to read %s', async (_case, properties, outcome) => {
        const filterGlobals = withElementsChain('a', properties)
        Object.defineProperty(filterGlobals, 'elements_chain_href', {
            enumerable: true,
            get: () => {
                throw new Error('malformed chain')
            },
        })

        const { outcomes } = await shadow({ matched: true }, { filterGlobals })

        expect(outcomes).toEqual({ [outcome]: 1 })
    })

    it('counts an error the binding returns instead of throwing as a platform error', async () => {
        rustReturned = new Error('unconvertible')

        const { outcomes } = await shadow({ matched: true })

        expect(outcomes).toEqual({ 'rust_error/platform': 1 })
    })

    it('stops running Rust for an event once its filters spent the event budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        rustCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS * 0.6
        const sharedEvent = event()
        const inAnotherPipeline = () => convertToHogFunctionFilterGlobal(sharedEvent)

        const withinBudget = await shadow({ matched: true }, { filterGlobals: inAnotherPipeline() })
        const pastBudget = await shadow({ matched: true }, { filterGlobals: inAnotherPipeline() })
        const spent = await shadow({ matched: true }, { filterGlobals: inAnotherPipeline() })

        expect([withinBudget, pastBudget, spent].map(({ outcomes, rustRuns }) => [outcomes, rustRuns])).toEqual([
            [{ 'agree/none': 1 }, 1],
            [{ 'excluded/event_budget': 1 }, 1],
            [{ 'excluded/event_budget': 1 }, 0],
        ])
    })

    it('stops preparing a cold batch once preparing it spent the event budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        registerCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS
        const filterGlobals = globals()
        const rustShadow = FilterRustShadow.forEvent(filterGlobals, 'build_hog_function_invocations')
        const before = await snapshot()

        for (const name of ['first-cold-filter', 'second-cold-filter']) {
            await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: { id: name, team_id: 1, name, type: 'destination' } as HogFunctionType,
                filters: { bytecode: [...RETURNS_TRUE, name], filter_test_accounts: true },
                filterGlobals,
                rustShadow,
            })
        }
        rustShadow.flush()
        const after = await snapshot()

        expect([
            since(before.outcomes, after.outcomes),
            after.shadowMs - before.shadowMs,
            after.rustRuns - before.rustRuns,
        ]).toEqual([{ 'excluded/event_budget': 2 }, registerCostMs, 0])
    })

    it.each([
        [Infinity, 5001, { 'excluded/event_budget': 1 }],
        [NaN, 1, { 'excluded/event_budget': 1 }],
    ])('turns an event budget of %s into a finite one', async (configured, cost, expected) => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = configured
        rustCostMs = cost

        const { outcomes } = await shadow({ matched: true })

        expect(outcomes).toEqual(expected)
    })

    it.each<
        [string, RustFilterTrace | Error | undefined, Omit<RustFilterResult, 'durationUs'>, Record<string, number>]
    >([
        ['the paths are the same', SAME_PATH_TRACE, { matched: false }, { same_path: 1 }],
        ['the addon has no trace binding', undefined, { matched: false }, { trace_unavailable: 1 }],
        ['the trace throws', new Error('rust panic'), { matched: false }, { trace_failed: 1 }],
        [
            'the Rust trace ran out of time before its first step',
            { stop: 'timeout', steps: [] },
            { matched: false },
            { trace_incomplete: 1 },
        ],
        [
            'Rust cannot load the program',
            SAME_PATH_TRACE,
            { matched: false, error: 'invalid program: Invalid bytecode' },
            { program_load: 1 },
        ],
    ])('counts a divergence where %s', async (_case, trace, rust, expected) => {
        rustTrace = trace

        const { divergences, logged } = await shadow(rust)

        expect(divergences).toEqual(expected)
        expect(logged).toMatchObject({ divergence: { at: Object.keys(expected)[0] } })
    })

    it('leaves a disagreement untraced once the event spent its budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        rustCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS

        const { outcomes, divergences } = await shadow({ matched: false })

        expect([outcomes, divergences]).toEqual([{ 'mismatch/none': 1 }, { event_budget: 1 }])
    })

    it('skips the Node replay when the Rust replay spent what was left of the event budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        traceCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS

        const { divergences } = await shadow({ matched: false })

        expect(divergences).toEqual({ event_budget: 1 })
    })

    it('traces one disagreeing filter per event, across flushes and pipelines, and counts the rest as skipped', async () => {
        const sharedEvent = event()

        const first = await shadow(
            { matched: false },
            { filtersInFlush: 2, filterGlobals: convertToHogFunctionFilterGlobal(sharedEvent) }
        )
        const second = await shadow(
            { matched: false },
            { filterGlobals: convertToHogFunctionFilterGlobal(sharedEvent) }
        )

        expect([first.divergences, second.divergences]).toEqual([
            { same_path: 1, trace_skipped: 1 },
            { trace_skipped: 1 },
        ])
    })
})
