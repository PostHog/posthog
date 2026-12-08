import crypto from 'crypto'
import { Counter } from 'prom-client'

import {
    DEFAULT_TIMEOUT_MS,
    ExecOptions,
    ExecResult,
    HogVMException,
    HogVMStateException,
    VMState,
    exec,
} from '@posthog/hogvm'

import { instrumentFn } from '~/common/tracing/tracing-utils'
import { yieldEventLoopIfNeeded } from '~/common/utils/event-loop-yield'
import { logger } from '~/common/utils/logger'
import { createTrackedRE2 } from '~/common/utils/tracked-re2'

import { deadlineError, deadlineRemainingMs } from './deadline'
import { Semaphore } from './sempahore'

const semaphore = new Semaphore(1)

type HogExecOutcome = {
    execResult?: ExecResult
    error?: any
    durationMs: number
}

/** The code path that asked for the run. A label value, so keep the set small. */
export type HogExecSource =
    | 'hog_function'
    | 'filter'
    | 'hog_flow_filter'
    | 'hog_flow_delay'
    | 'masking'
    | 'inputs'
    | 'llm_evaluation'
    | 'logs_transformation'

export type HogExecContext = {
    source: HogExecSource
    teamId?: number
    /** The hog function, hog flow or other config the bytecode belongs to. */
    functionId?: string
}

type HogInputRejection =
    | 'bytecode_not_array'
    | 'bytecode_vm_state'
    | 'bytecode_bad_header'
    | 'invalid_vm_state'
    | HogVMStateException['reason']

// Stored config and test runs never produce any of these, so one is someone feeding the VM input it did not make.
const hogVMRejectedInput = new Counter({
    name: 'hog_vm_rejected_input_total',
    help: 'Hog VM input refused as malformed, such as non-array bytecode or a bad VM state. An invalid_upvalue_location refusal can come after the resumed program already ran some steps',
    labelNames: ['reason', 'source'],
})

/**
 * Input refused before the VM ran. The refusal is already counted and logged where it is created.
 * It keeps the default name, so the error a user sees reads the same as before it was counted.
 */
export class HogInputRejectedError extends Error {}

// The VM refuses a bad header as a contract error, so this one keeps that kind and name and is classified the same.
export class HogBytecodeHeaderRejectedError extends HogVMException {
    constructor() {
        super("Invalid HogQL bytecode, must start with '_H'", 'contract')
    }
}

function describeShape(value: unknown): { inputType: string; inputSize?: number } {
    if (Array.isArray(value)) {
        return { inputType: 'array', inputSize: value.length }
    }
    if (value === null) {
        return { inputType: 'null' }
    }
    if (typeof value === 'string') {
        return { inputType: 'string', inputSize: value.length }
    }
    if (typeof value === 'object') {
        return { inputType: 'object' }
    }
    return { inputType: typeof value }
}

const REJECTION_LOG_INTERVAL_MS = 60_000
const MAX_REJECTION_LOG_KEYS = 1000
// Oldest first: a key is deleted before it is set again, so expired entries sit at the front.
const rejectionLoggedAt = new Map<string, number>()

// One bad config is refused on every event it sees, so its warning is logged at most once a minute.
function shouldLogRejection(key: string): boolean {
    const now = Date.now()
    if ((rejectionLoggedAt.get(key) ?? 0) > now - REJECTION_LOG_INTERVAL_MS) {
        return false
    }
    for (const [loggedKey, loggedAt] of rejectionLoggedAt) {
        if (loggedAt > now - REJECTION_LOG_INTERVAL_MS) {
            break
        }
        rejectionLoggedAt.delete(loggedKey)
    }
    if (rejectionLoggedAt.size >= MAX_REJECTION_LOG_KEYS) {
        return false
    }
    rejectionLoggedAt.delete(key)
    rejectionLoggedAt.set(key, now)
    return true
}

function recordRejection(reason: HogInputRejection, input: unknown, context: HogExecContext): void {
    hogVMRejectedInput.inc({ reason, source: context.source })
    if (!shouldLogRejection(`${context.source}|${context.teamId ?? ''}|${context.functionId ?? ''}|${reason}`)) {
        return
    }
    // The input did not come from the VM or the compiler, so only its shape is logged.
    logger.warn('🦔', 'Hog VM refused input', {
        reason,
        source: context.source,
        teamId: context.teamId,
        functionId: context.functionId,
        ...describeShape(input),
    })
}

// A compiled dictionary input can have a key named stack, so one key alone is not a VM state.
export function looksLikeVMState(value: object): boolean {
    const state = value as Record<string, unknown>
    const hasProgram =
        Array.isArray(state.bytecode) ||
        (typeof state.bytecodes === 'object' && state.bytecodes !== null && !Array.isArray(state.bytecodes))
    return Array.isArray(state.stack) && Array.isArray(state.callStack) && hasProgram
}

// exec() also accepts a VMState and resumes from it, and a VMState is trusted VM internals. Bytecode
// comes from stored config, so anything that is not an array is refused here instead of being resumed.
// Missing bytecode is not counted: a filter that failed to compile has none.
export function refuseNonArrayBytecode(bytecode: unknown, context: HogExecContext): HogExecOutcome | undefined {
    if (Array.isArray(bytecode)) {
        if (bytecode[0] === '_H' || bytecode[0] === '_h') {
            return undefined
        }
        // The VM refuses this too, but some callers read its error as "no match" without logging it.
        recordRejection('bytecode_bad_header', bytecode, context)
        return { error: new HogBytecodeHeaderRejectedError(), durationMs: 0 }
    }
    if (bytecode !== null && bytecode !== undefined) {
        const vmState = typeof bytecode === 'object' && looksLikeVMState(bytecode)
        recordRejection(vmState ? 'bytecode_vm_state' : 'bytecode_not_array', bytecode, context)
    }
    return { error: new HogInputRejectedError('Invalid Hog bytecode: expected an array'), durationMs: 0 }
}

// exec() reads these before it checks anything else, so without this a malformed state throws a
// TypeError that nobody counts.
function isResumableState(value: unknown): value is VMState {
    if (typeof value !== 'object' || value === null || Array.isArray(value) || !('stack' in value)) {
        return false
    }
    const state = value as Partial<VMState>
    // Same pick as exec(): a truthy legacy `bytecode` wins over `bytecodes`.
    return Array.isArray(state.bytecode ? state.bytecode : state.bytecodes?.root?.bytecode)
}

export async function execHog(
    bytecode: unknown,
    options: ExecOptions | undefined,
    context: HogExecContext,
    signal?: AbortSignal
): Promise<HogExecOutcome> {
    const refused = refuseNonArrayBytecode(bytecode, context)
    if (refused) {
        return refused
    }
    return await runHog(bytecode as any[], options, context, signal)
}

// Only for a VMState that this service produced itself, such as an invocation that an async call suspended.
export async function resumeHog(
    vmState: VMState,
    options: ExecOptions | undefined,
    context: HogExecContext,
    signal?: AbortSignal
): Promise<HogExecOutcome> {
    if (!isResumableState(vmState)) {
        recordRejection('invalid_vm_state', vmState, context)
        return { error: new HogInputRejectedError('Invalid VM state'), durationMs: 0 }
    }
    const root = vmState.bytecode ? vmState.bytecode : vmState.bytecodes.root.bytecode
    if (root[0] !== '_H' && root[0] !== '_h') {
        recordRejection('bytecode_bad_header', vmState, context)
        return { error: new HogBytecodeHeaderRejectedError(), durationMs: 0 }
    }
    return await runHog(vmState, options, context, signal)
}

async function runHog(
    input: any[] | VMState,
    options: ExecOptions | undefined,
    context: HogExecContext,
    signal?: AbortSignal
): Promise<HogExecOutcome> {
    try {
        return await semaphore.run(async () => {
            return await instrumentFn(`hog-exec`, async () => {
                const result = await yieldEventLoopIfNeeded('hog-exec', () => {
                    const passedBefore = deadlineError(signal)
                    if (passedBefore !== undefined) {
                        return { error: passedBefore, durationMs: 0 }
                    }
                    return runHogImmediate(input, withinDeadline(options, signal), context)
                })
                const passed = deadlineError(signal)
                return passed !== undefined ? { error: passed, durationMs: result.durationMs } : result
            })
        }, signal)
    } catch (error) {
        if (signal?.aborted && error === signal.reason) {
            return { error, durationMs: 0 }
        }
        throw error
    }
}

function withinDeadline(options: ExecOptions | undefined, signal: AbortSignal | undefined): ExecOptions | undefined {
    const remainingMs = deadlineRemainingMs(signal)
    if (remainingMs === undefined) {
        return options
    }
    return { ...options, timeout: Math.min(options?.timeout ?? DEFAULT_TIMEOUT_MS, Math.ceil(remainingMs) + 1) }
}

export function execHogImmediate(
    bytecode: unknown,
    options: ExecOptions | undefined,
    context: HogExecContext
): HogExecOutcome {
    const refused = refuseNonArrayBytecode(bytecode, context)
    if (refused) {
        return refused
    }
    return runHogImmediate(bytecode as any[], options, context)
}

function runHogImmediate(
    input: any[] | VMState,
    options: ExecOptions | undefined,
    context: HogExecContext
): HogExecOutcome {
    const now = performance.now()
    let execResult: ExecResult | undefined
    let error: any

    try {
        execResult = exec(input, {
            timeout: DEFAULT_TIMEOUT_MS,
            maxAsyncSteps: 0,
            ...options,
            external: {
                regex: {
                    match: (regex, str) => createTrackedRE2(regex, undefined, 'hog-exec:regex.match').test(str),
                    extract: (regex, str) => {
                        const match = createTrackedRE2(regex, undefined, 'hog-exec:regex.extract').exec(str)
                        if (!match) {
                            return ''
                        }
                        return match.length > 1 ? (match[1] ?? '') : (match[0] ?? '')
                    },
                },
                crypto,
                ...options?.external,
            },
        })
    } catch (e) {
        error = e
    }
    // A refusal raised inside the VM's main loop comes back in the result instead of being thrown.
    const refusal = error ?? execResult?.error
    if (refusal instanceof HogVMStateException) {
        recordRejection(refusal.reason, input, context)
    }

    return {
        execResult,
        error,
        durationMs: performance.now() - now,
    }
}
