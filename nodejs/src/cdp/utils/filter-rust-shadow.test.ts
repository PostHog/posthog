import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { logger } from '~/common/utils/logger'

import { createHogExecutionGlobals } from '../_tests/fixtures'
import { RustFilterResult } from '../hog-transformations/rust-vm'
import { HogFunctionFilterGlobals, HogFunctionType } from '../types'
import { currentRuntimeContractHash } from './filter-runtime'
import { convertToHogFunctionFilterGlobal, filterFunctionInstrumented } from './hog-function-filtering'

let rustResult: Omit<RustFilterResult, 'durationUs'> = { matched: true }
let rustCostMs = 0
let registerCostMs = 0
let clockMs = 0

jest.mock('../hog-transformations/rust-vm', () => {
    const actual = jest.requireActual('../hog-transformations/rust-vm')
    let nextHandle = 0
    const addon = {
        registerProgram: () => {
            clockMs += registerCostMs
            return nextHandle++
        },
        releaseProgram: () => undefined,
        executeFilters: (handles: number[], _globals: unknown, options?: { budgetMs?: number }) => {
            clockMs += rustCostMs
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
    }
    return { ...actual, requireHogvmNodeModule: () => addon }
})

const RETURNS_TRUE = ['_H', 1, 29, 38]

describe('the Rust filter shadow', () => {
    let sampleRate: number
    let eventBudgetMs: number
    let caseNumber = 0
    let eventNumber = 0
    beforeEach(() => {
        sampleRate = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE
        eventBudgetMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = 1
    })
    afterEach(() => {
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = sampleRate
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = eventBudgetMs
        rustCostMs = 0
        registerCostMs = 0
        jest.restoreAllMocks()
    })

    const globals = (properties: Record<string, unknown> = {}): HogFunctionFilterGlobals =>
        convertToHogFunctionFilterGlobal(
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
        )

    const counts = async (name: string, labelOf: (labels: Record<string, unknown>) => string) => {
        const result: Record<string, number> = {}
        for (const { labels, value } of (await register.getSingleMetric(name)?.get())?.values ?? []) {
            result[labelOf(labels)] = (result[labelOf(labels)] ?? 0) + value
        }
        return result
    }
    const snapshot = async () => ({
        outcomes: await counts('cdp_hog_filter_rust_shadow_total', (l) => `${l.outcome}/${l.error_class}`),
        budgets: await counts('cdp_hog_filter_rust_shadow_budget_exceeded_total', (l) => String(l.budget)),
    })
    const since = (before: Record<string, number>, after: Record<string, number>) =>
        Object.fromEntries(
            Object.entries(after)
                .map(([key, value]) => [key, value - (before[key] ?? 0)])
                .filter(([, delta]) => delta !== 0)
        )

    const shadow = async (
        rust: Omit<RustFilterResult, 'durationUs'>,
        options: { bytecode?: unknown[]; bytecodeContract?: string; filterGlobals?: HogFunctionFilterGlobals } = {}
    ) => {
        rustResult = rust
        const warnings: unknown[][] = []
        jest.spyOn(logger, 'warn').mockImplementation((...args) => void warnings.push(args))
        const before = await snapshot()
        await filterFunctionInstrumented({
            caller: 'build_hog_function_invocations',
            fn: { id: `shadow-case-${caseNumber++}`, team_id: 1, name: 'Test', type: 'destination' } as HogFunctionType,
            filters: {
                bytecode: options.bytecode ?? RETURNS_TRUE,
                bytecode_contract: options.bytecodeContract,
                filter_test_accounts: true,
            },
            filterGlobals: options.filterGlobals ?? globals(),
        })
        const after = await snapshot()
        const logged = warnings.find(([, message]) => message === 'Rust HogVM filter result differs from the Node VM')
        return {
            outcomes: since(before.outcomes, after.outcomes),
            budgets: since(before.budgets, after.budgets),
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
        const filterGlobals = globals()

        const first = await shadow({ matched: true }, { filterGlobals })
        const second = await shadow({ matched: true }, { filterGlobals })

        expect([first.outcomes, second.outcomes]).toEqual([{ 'agree/none': 1 }, { 'agree/none': 1 }])
    })

    it('stops running Rust for an event once its filters spent the event budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        rustCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS * 0.6
        const filterGlobals = globals()

        const withinBudget = await shadow({ matched: true }, { filterGlobals })
        const sameEventInAnotherPipeline = () => ({ ...filterGlobals })
        const pastBudget = await shadow({ matched: true }, { filterGlobals: sameEventInAnotherPipeline() })
        const clockBeforeSpentEvent = clockMs
        const spent = await shadow({ matched: true }, { filterGlobals: sameEventInAnotherPipeline() })

        expect([withinBudget.outcomes, pastBudget.outcomes, spent.outcomes]).toEqual([
            { 'agree/none': 1 },
            { 'excluded/event_budget': 1 },
            { 'excluded/event_budget': 1 },
        ])
        expect(clockMs).toBe(clockBeforeSpentEvent)
    })

    it('leaves Rust out when preparing the call spent the event budget', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        registerCostMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS
        rustCostMs = 1
        const clockBefore = clockMs

        const { outcomes } = await shadow({ matched: true }, { bytecode: ['_H', 1, 29, 38, 'unregistered'] })

        expect(outcomes).toEqual({ 'excluded/event_budget': 1 })
        expect(clockMs - clockBefore).toBe(registerCostMs)
    })

    it('keeps an event budget that cannot become a deadline at the program timeout', async () => {
        jest.spyOn(performance, 'now').mockImplementation(() => clockMs)
        defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = Infinity
        rustCostMs = 5001

        const { outcomes } = await shadow({ matched: true })

        expect(outcomes).toEqual({ 'excluded/event_budget': 1 })
    })
})
