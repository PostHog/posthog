import { LRUCache } from 'lru-cache'
import { Counter, Histogram } from 'prom-client'
import { types } from 'util'

import { DEFAULT_TIMEOUT_MS } from '@posthog/hogvm'

import { defaultConfig } from '~/common/config/config'
import { logger } from '~/common/utils/logger'

import {
    HogvmNodeModule,
    RustFilterResult,
    isUnsupportedByRustVm,
    programKey,
    requireHogvmNodeModule,
    rustErrorAsHogVMException,
} from '../hog-transformations/rust-vm'
import { HogFunctionFilterGlobals } from '../types'
import { currentRuntimeContractHash } from './filter-runtime'
import { FilterDivergence, TRACE_TIMEOUT_MS, findDivergence, traceOnNode, untraced } from './filter-rust-divergence'
import { HogErrorClass, classifyHogError } from './hog-error-classification'
import type { FilterCaller } from './hog-function-filtering'

export type FilterShadowCaller = FilterCaller | 'hogflow_bytecode_filter'

type FilterCallSite =
    | 'function_filter'
    | 'workflow_trigger'
    | 'workflow_conversion'
    | 'workflow_step'
    | 'transformation_filter'

const CALL_SITES: Record<FilterShadowCaller, FilterCallSite> = {
    build_hog_function_invocations: 'function_filter',
    execute_hog_function: 'function_filter',
    build_hogflow_invocations: 'workflow_trigger',
    hogflow_trigger_action: 'workflow_trigger',
    hogflow_conversion: 'workflow_conversion',
    hogflow_conditional_branch: 'workflow_step',
    hogflow_exit_condition: 'workflow_step',
    hogflow_skip_action: 'workflow_step',
    hogflow_bytecode_filter: 'workflow_step',
    transformation: 'transformation_filter',
}

export type FilterShadowOutcome =
    | 'agree'
    | 'mismatch'
    | 'rust_error'
    | 'rust_unsupported'
    | 'excluded'
    | 'rust_unavailable'

export type FilterShadowBudget = 'deadline' | 'memory' | 'event'

/** Why a filter was not compared. Rust does not run it, so it costs nothing. */
export type FilterShadowExclusion =
    | 'node_error'
    | 'nondeterministic'
    | 'batch_cap'
    | 'too_deep'
    | 'too_large'
    | 'chain_not_text'
    | 'unconvertible'
    | 'event_budget'

export type NodeFilterOutcome = { match: boolean } | { error: unknown }

export interface FilterShadowEntry {
    bytecode: unknown[]
    bytecodeContract?: string
    node: NodeFilterOutcome
    nodeDurationMs: number
    source: { id: string; teamId?: number }
}

const shadowOutcomes = new Counter({
    name: 'cdp_hog_filter_rust_shadow_total',
    help: 'Filter evaluations the Rust HogVM ran beside the Node VM, by whether the two agreed',
    labelNames: ['call_site', 'outcome', 'error_class'],
})

const shadowBudgetsExceeded = new Counter({
    name: 'cdp_hog_filter_rust_shadow_budget_exceeded_total',
    help: 'Filters the Rust HogVM stopped at its deadline or its memory limit',
    labelNames: ['call_site', 'budget'],
})

const shadowDivergences = new Counter({
    name: 'cdp_hog_filter_rust_shadow_divergence_total',
    help: 'Filters whose results differ between the VMs, by the STL function or opcode where their traces part, or why no trace was taken. Counted with the mismatch log, once per function and outcome an hour.',
    labelNames: ['call_site', 'at'],
})

const DURATION_BUCKETS_MS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50, 100]

const shadowBatchDuration = new Histogram({
    name: 'cdp_hog_filter_rust_shadow_batch_duration_ms',
    help: "Time the shadow spends on one flush of an event's sampled filters: preparation, the napi crossing and the Rust run",
    labelNames: ['call_site'],
    buckets: DURATION_BUCKETS_MS,
})

const shadowFilterDuration = new Histogram({
    name: 'cdp_hog_filter_rust_shadow_filter_duration_ms',
    help: 'Cost per sampled filter on each VM, as each VM measures its own run',
    labelNames: ['call_site', 'vm'],
    buckets: DURATION_BUCKETS_MS,
})

const shadowFiltersPerEvent = new Histogram({
    name: 'cdp_hog_filter_rust_shadow_filters_per_event',
    help: 'Filters that one Rust call evaluates for one sampled event',
    labelNames: ['call_site'],
    buckets: [1, 2, 5, 10, 20, 50, 100, 200, 500],
})

const MAX_REGISTERED_FILTER_PROGRAMS = 5000

// napi converts the globals recursively, and a few thousand levels overflow the native stack, which aborts the process.
const MAX_GLOBALS_DEPTH = 128
// The binding cannot stop converting the globals at the event budget, so their size is capped well below it.
const MAX_GLOBALS_VALUES = 10_000
const MAX_GLOBALS_TEXT_BYTES = 4 * 1024 * 1024
// Converting the globals reads the elements_chain_* getters, which run four regex passes over the chain.
const MAX_ELEMENTS_CHAIN_LENGTH = 64 * 1024
const ELEMENT_TAG_NAMES = 7
const LONGEST_ELEMENT_TAG_NAME = 'textarea'.length
const ELEMENTS_CHAIN_FIELDS = new Set([
    'elements_chain_href',
    'elements_chain_texts',
    'elements_chain_ids',
    'elements_chain_elements',
])

type GlobalsExclusion = 'too_deep' | 'too_large' | 'chain_not_text' | 'unconvertible'

// The two VMs draw their own random numbers and read the clock at different times.
const NONDETERMINISTIC_FUNCTIONS = ['randomFloat', 'generateUUIDv4', 'now', 'today']

type FilterBindings = Required<Pick<HogvmNodeModule, 'registerProgram' | 'releaseProgram' | 'executeFilters'>> &
    Pick<HogvmNodeModule, 'traceFilter'>

const handles = new LRUCache<string, number>({
    max: MAX_REGISTERED_FILTER_PROGRAMS,
    dispose: (handle) => requireHogvmNodeModule()?.releaseProgram?.(handle),
})

// One log line per function and outcome an hour, so one popular filter cannot flood the logs.
const loggedDisagreements = new LRUCache<string, true>({ max: 10_000, ttl: 60 * 60 * 1000 })

// Both pipelines build filter globals from one shared event object, so keying by it gives an event one sample and one budget.
const eventOfGlobals = new WeakMap<HogFunctionFilterGlobals, object>()
const sampledEvents = new WeakMap<object, boolean>()
const rustSpentByEvent = new WeakMap<object, number>()

export function linkFilterGlobalsToEvent(filterGlobals: HogFunctionFilterGlobals, event: unknown): void {
    // A test invocation can carry a primitive event, which cannot key a WeakMap. Its globals stand in for it.
    if (typeof event === 'object' && event !== null) {
        eventOfGlobals.set(filterGlobals, event)
    }
}

function eventOf(filterGlobals: HogFunctionFilterGlobals): object {
    return eventOfGlobals.get(filterGlobals) ?? filterGlobals
}

const EVENT_BUDGET_ERROR_PREFIX = 'Event budget'
const EVENT_BUDGET_SPENT_SUFFIX = 'ms spent'

// A traced replay blocks the event loop, so one event gets one, however many flushes and pipelines it takes.
const tracedEvents = new WeakSet<object>()

export class FilterRustShadow {
    private entries: FilterShadowEntry[] = []
    private readonly callSite: FilterCallSite

    private constructor(
        private readonly filterGlobals: HogFunctionFilterGlobals | undefined,
        caller: FilterShadowCaller
    ) {
        this.callSite = CALL_SITES[caller]
    }

    static forEvent(filterGlobals: HogFunctionFilterGlobals, caller: FilterShadowCaller): FilterRustShadow {
        const sampleRate = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE
        let sampled = sampledEvents.get(eventOf(filterGlobals))
        if (sampled === undefined) {
            sampled = sampleRate > 0 && Math.random() < sampleRate
            sampledEvents.set(eventOf(filterGlobals), sampled)
        }
        return new FilterRustShadow(sampled ? filterGlobals : undefined, caller)
    }

    record(entry: FilterShadowEntry): void {
        if (!this.filterGlobals || !Array.isArray(entry.bytecode)) {
            return
        }
        if ('error' in entry.node) {
            this.exclude('node_error')
        } else if (referencesAny(entry.bytecode, NONDETERMINISTIC_FUNCTIONS)) {
            this.exclude('nondeterministic')
        } else {
            this.entries.push(entry)
        }
    }

    flush(): void {
        const entries = this.entries
        this.entries = []
        if (!this.filterGlobals || entries.length === 0) {
            return
        }
        try {
            this.compare(this.filterGlobals, entries)
        } catch (error) {
            logger.warn('🦀', 'Rust HogVM filter shadow failed', { callSite: this.callSite, error: String(error) })
        }
    }

    private compare(filterGlobals: HogFunctionFilterGlobals, entries: FilterShadowEntry[]): void {
        const bindings = filterBindings()
        if (!bindings) {
            shadowOutcomes.inc(
                { call_site: this.callSite, outcome: 'rust_unavailable', error_class: 'none' },
                entries.length
            )
            return
        }

        const start = performance.now()
        const allowanceMs = eventBudgetMs() - rustSpentMs(filterGlobals)
        if (allowanceMs <= 0) {
            this.exclude('event_budget', entries.length)
            return
        }

        // A batch larger than the handle cache would evict handles that the same call still uses.
        const compared = entries.slice(0, MAX_REGISTERED_FILTER_PROGRAMS)
        this.exclude('batch_cap', entries.length - compared.length)
        const handleList: number[] = []
        let results: RustFilterResult[] | undefined
        try {
            const unconvertible = unconvertibleGlobals(filterGlobals)
            if (unconvertible) {
                this.exclude(unconvertible, compared.length)
                return
            }

            for (const entry of compared) {
                if (performance.now() - start >= allowanceMs) {
                    break
                }
                handleList.push(handleFor(bindings, entry.bytecode))
            }
            const budgetMs = allowanceMs - (performance.now() - start)
            if (handleList.length < compared.length || budgetMs <= 0) {
                this.exclude('event_budget', compared.length)
                return
            }
            const returned: unknown = bindings.executeFilters(handleList, filterGlobals, {
                timeoutMs: DEFAULT_TIMEOUT_MS,
                budgetMs,
            })
            // napi hands back the binding's own errors as a returned Error. Only an exception from a getter is thrown.
            if (!Array.isArray(returned)) {
                this.countPlatformError(compared, returned)
                return
            }
            results = returned
        } catch (error) {
            this.countPlatformError(compared, error)
            return
        } finally {
            const elapsedMs = performance.now() - start
            chargeRust(filterGlobals, elapsedMs)
            shadowBatchDuration.observe({ call_site: this.callSite }, elapsedMs)
        }

        const ran = results.filter((result) => !result.error?.endsWith(EVENT_BUDGET_SPENT_SUFFIX))
        shadowFiltersPerEvent.observe({ call_site: this.callSite }, ran.length)
        compared.forEach((entry, index) => {
            const rust = results![index]
            if (rust.error?.startsWith(EVENT_BUDGET_ERROR_PREFIX)) {
                this.exclude('event_budget')
                if (!rust.error.endsWith(EVENT_BUDGET_SPENT_SUFFIX)) {
                    shadowFilterDuration.observe({ call_site: this.callSite, vm: 'rust' }, rust.durationUs / 1000)
                    shadowBudgetsExceeded.inc({ call_site: this.callSite, budget: 'event' })
                }
                return
            }
            shadowFilterDuration.observe({ call_site: this.callSite, vm: 'rust' }, rust.durationUs / 1000)
            shadowFilterDuration.observe({ call_site: this.callSite, vm: 'node' }, entry.nodeDurationMs)
            this.count(entry, rust, compareFilterOutcomes(entry, rust), () =>
                this.diverge(bindings, entry, handleList[index], rust, filterGlobals)
            )
        })
    }

    private countPlatformError(compared: FilterShadowEntry[], error: unknown): void {
        const failed: RustFilterResult = { matched: false, error: String(error), durationUs: 0 }
        compared.forEach((entry) =>
            this.count(entry, failed, { outcome: 'rust_error', errorClass: 'platform' }, () =>
                untraced('trace_unavailable')
            )
        )
    }

    private exclude(reason: FilterShadowExclusion, count = 1): void {
        if (count > 0) {
            shadowOutcomes.inc({ call_site: this.callSite, outcome: 'excluded', error_class: reason }, count)
        }
    }

    private count(
        entry: FilterShadowEntry,
        rust: RustFilterResult,
        comparison: FilterShadowComparison,
        diverge: () => FilterDivergence
    ): void {
        const { outcome, errorClass, budget } = comparison
        shadowOutcomes.inc({ call_site: this.callSite, outcome, error_class: errorClass })
        if (budget) {
            shadowBudgetsExceeded.inc({ call_site: this.callSite, budget })
        }
        if (outcome === 'agree') {
            return
        }
        const logKey = `${entry.source.id}:${outcome}`
        if (loggedDisagreements.has(logKey)) {
            return
        }
        loggedDisagreements.set(logKey, true)
        const divergence = diverge()
        shadowDivergences.inc({ call_site: this.callSite, at: divergence.at })
        // Both answers, never the globals: they carry the event and the person.
        logger.warn('🦀', 'Rust HogVM filter result differs from the Node VM', {
            callSite: this.callSite,
            outcome,
            errorClass,
            teamId: entry.source.teamId,
            functionId: entry.source.id,
            node: 'match' in entry.node ? { match: entry.node.match } : undefined,
            rust: rust.error ? { error: loggableRustError(rust.error) } : { resultType: rust.resultType },
            bytecodeHash: programKey(entry.bytecode),
            divergence,
        })
    }

    /** Traced only under the log limit and once per event: a traced run costs far more than the sampled one. */
    private diverge(
        bindings: FilterBindings,
        entry: FilterShadowEntry,
        handle: number,
        rust: RustFilterResult,
        filterGlobals: HogFunctionFilterGlobals
    ): FilterDivergence {
        if (!bindings.traceFilter) {
            return untraced('trace_unavailable')
        }
        if (rust.error?.startsWith('invalid program')) {
            return untraced('program_load')
        }
        if (tracedEvents.has(eventOf(filterGlobals))) {
            return untraced('trace_skipped')
        }
        const remainingMs = eventBudgetMs() - rustSpentMs(filterGlobals)
        if (remainingMs <= 0) {
            return untraced('event_budget')
        }
        tracedEvents.add(eventOf(filterGlobals))
        // Both traces run on the event loop, so each gets half of what is left of the event budget.
        const timeoutMs = Math.min(TRACE_TIMEOUT_MS, remainingMs / 2)
        const start = performance.now()
        try {
            const rustTrace = bindings.traceFilter(handle, filterGlobals, { timeoutMs })
            if (rustTrace.steps.length === 0) {
                return untraced(rustTrace.stop === 'timeout' ? 'trace_incomplete' : 'program_load')
            }
            const nodeTimeoutMs = Math.min(timeoutMs, remainingMs - (performance.now() - start))
            if (nodeTimeoutMs <= 0) {
                return untraced('event_budget')
            }
            return findDivergence(traceOnNode(entry.bytecode, filterGlobals, nodeTimeoutMs), rustTrace)
        } catch {
            return untraced('trace_failed')
        } finally {
            chargeRust(filterGlobals, performance.now() - start)
        }
    }
}

// Rust error texts can quote an event value, such as `Invalid number <value>`, so a log keeps the prefix only.
const LOGGABLE_RUST_ERROR_PREFIXES = [
    'Execution timed out',
    'Memory limit of',
    'Out of resource',
    'Stack overflow',
    'Stack underflow',
    'Stack index out of bounds',
    'invalid program',
    'Invalid bytecode',
    'Expected operation',
    'Invalid operation',
    'Unexpected end of program',
    'unknown program handle',
    'unsupported_ext_fn',
    'marshal_error',
    'Unknown Global',
    'Unknown property',
    'Unknown function',
    'Unknown symbol',
    'Not implemented',
    'Not enough arguments',
    'Native call failed',
    'Uncaught exception',
    'Invalid regex',
    'Invalid number',
    'Invalid index',
    'Array index',
    'Division by zero',
    'Integer overflow',
    'Cycle detected',
]

export function loggableRustError(error: string): string {
    // These two name types only.
    if (/^(Invalid value of type \w+, expected \w+|Cannot coerce types \w+ and \w+)$/.test(error)) {
        return error
    }
    return LOGGABLE_RUST_ERROR_PREFIXES.find((prefix) => error.startsWith(prefix)) ?? 'other'
}

function filterBindings(): FilterBindings | null {
    const module_ = requireHogvmNodeModule()
    const { registerProgram, releaseProgram, executeFilters, traceFilter } = module_ ?? {}
    if (!registerProgram || !releaseProgram || !executeFilters) {
        return null
    }
    return { registerProgram, releaseProgram, executeFilters, traceFilter }
}

function handleFor(bindings: FilterBindings, bytecode: unknown[]): number {
    const key = programKey(bytecode)
    let handle = handles.get(key)
    if (handle === undefined) {
        handle = bindings.registerProgram(bytecode)
        handles.set(key, handle)
    }
    return handle
}

function rustSpentMs(filterGlobals: HogFunctionFilterGlobals): number {
    return rustSpentByEvent.get(eventOf(filterGlobals)) ?? 0
}

function chargeRust(filterGlobals: HogFunctionFilterGlobals, ms: number): void {
    rustSpentByEvent.set(eventOf(filterGlobals), rustSpentMs(filterGlobals) + ms)
}

// The binding refuses a budget that is not a finite duration, so Infinity becomes the program timeout and NaN nothing.
function eventBudgetMs(): number {
    const budgetMs = Math.min(defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS, DEFAULT_TIMEOUT_MS)
    return budgetMs >= 0 ? budgetMs : 0
}

const GET_GLOBAL_OPCODE = 1
const CALL_GLOBAL_OPCODE = 2
const STRING_OPCODE = 32

/** A direct call, or a bare global such as `[randomFloat]` that a lambda calls later. Not a string literal. */
function referencesAny(bytecode: unknown[], functionNames: string[]): boolean {
    return bytecode.some(
        (token, index) =>
            typeof token === 'string' &&
            functionNames.includes(token) &&
            (bytecode[index - 1] === CALL_GLOBAL_OPCODE ||
                (bytecode[index - 1] === STRING_OPCODE && bytecode[index + 1] === GET_GLOBAL_OPCODE))
    )
}

// Walks the globals as napi converts them, running none of their code: enumerable keys, inherited too, and arrays by length.
// napi refuses undefined array elements, holes, non-finite numbers, symbols and functions, and panics on a BigInt.
function unconvertibleGlobals(globals: HogFunctionFilterGlobals): GlobalsExclusion | undefined {
    const chain: unknown = Object.getOwnPropertyDescriptor(globals, 'elements_chain')?.value
    if (chain && typeof chain !== 'string') {
        return 'chain_not_text'
    }
    let values = 1
    let textBytes = 0
    const overTextCap = (text: string): boolean => {
        textBytes += text.length > MAX_GLOBALS_TEXT_BYTES ? text.length : Buffer.byteLength(text, 'utf8')
        return textBytes > MAX_GLOBALS_TEXT_BYTES
    }
    const hasChainFields = typeof chain === 'string' && chain.length > 0
    if (hasChainFields) {
        if (chain.length > MAX_ELEMENTS_CHAIN_LENGTH) {
            return 'too_large'
        }
        // The getters return disjoint quoted substrings of the chain, at most one per 8 characters, and distinct tag names.
        values += Math.ceil(chain.length / 8) + ELEMENT_TAG_NAMES
        textBytes += ELEMENT_TAG_NAMES * LONGEST_ELEMENT_TAG_NAME
        overTextCap(chain)
    }
    const pending: [unknown, number][] = [[globals, 0]]
    while (pending.length > 0) {
        const [current, depth] = pending.pop()!
        if (typeof current === 'string') {
            if (overTextCap(current)) {
                return 'too_large'
            }
            continue
        }
        if (current === null || typeof current === 'boolean') {
            continue
        }
        if (typeof current === 'number') {
            if (!Number.isFinite(current)) {
                return 'unconvertible'
            }
            continue
        }
        if (typeof current !== 'object' || types.isProxy(current)) {
            return 'unconvertible'
        }
        if (depth >= MAX_GLOBALS_DEPTH) {
            return 'too_deep'
        }
        if (Array.isArray(current)) {
            values += current.length
            if (values > MAX_GLOBALS_VALUES) {
                return 'too_large'
            }
            for (let index = 0; index < current.length; index++) {
                const element = Object.getOwnPropertyDescriptor(current, index)
                if (element === undefined || !('value' in element) || element.value === undefined) {
                    return 'unconvertible'
                }
                pending.push([element.value, depth + 1])
            }
            continue
        }
        for (const key in current) {
            const property = Object.getOwnPropertyDescriptor(current, key)
            const isChainField = current === globals && hasChainFields && ELEMENTS_CHAIN_FIELDS.has(key)
            if (property === undefined || (!('value' in property) && !isChainField)) {
                return 'unconvertible'
            }
            values += 1
            if (values > MAX_GLOBALS_VALUES || overTextCap(key)) {
                return 'too_large'
            }
            if ('value' in property && property.value !== undefined) {
                pending.push([property.value, depth + 1])
            }
        }
    }
    return undefined
}

export function isFilterMatch(result: unknown): boolean {
    return typeof result === 'boolean' && result
}

interface FilterShadowComparison {
    outcome: FilterShadowOutcome
    errorClass: HogErrorClass | 'none'
    budget?: FilterShadowBudget
}

function compareFilterOutcomes(entry: FilterShadowEntry, rust: RustFilterResult): FilterShadowComparison {
    const nodeMatch = 'match' in entry.node && entry.node.match
    const rustError = rust.error ?? undefined
    if (rustError === undefined) {
        return { outcome: rust.matched === nodeMatch ? 'agree' : 'mismatch', errorClass: 'none' }
    }
    const errorClass = classifyHogError(rustErrorAsHogVMException(rustError), {
        bytecodeContract: entry.bytecodeContract,
        runtimeContract: currentRuntimeContractHash(),
    })
    // `invalid program` is bytecode that the Rust VM refuses to load, such as the legacy `_h` header.
    if (isUnsupportedByRustVm(rustError) || rustError.startsWith('invalid program')) {
        return { outcome: 'rust_unsupported', errorClass }
    }
    return { outcome: 'rust_error', errorClass, budget: budgetOf(rustError) }
}

function budgetOf(rustError: string): FilterShadowBudget | undefined {
    if (rustError.startsWith('Execution timed out')) {
        return 'deadline'
    }
    if (rustError.startsWith('Memory limit of') || rustError === 'Out of resource: Heap Memory') {
        return 'memory'
    }
    return undefined
}
