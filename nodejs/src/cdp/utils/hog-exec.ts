import crypto from 'crypto'

import { DEFAULT_TIMEOUT_MS, ExecOptions, ExecResult, VMState, exec } from '@posthog/hogvm'

import { instrumentFn } from '~/common/tracing/tracing-utils'
import { yieldEventLoopIfNeeded } from '~/common/utils/event-loop-yield'
import { createTrackedRE2 } from '~/common/utils/tracked-re2'

import { deadlineError, deadlineRemainingMs } from './deadline'
import { SignedBytecode, verifyBytecode } from './hog-bytecode-signature'
import { Semaphore } from './sempahore'

const semaphore = new Semaphore(1)

type HogExecOutcome = {
    execResult?: ExecResult
    error?: any
    durationMs: number
}

/**
 * Bytecode to run. It comes with the signature Django stored beside it, and runs only once `verifyBytecode`
 * accepts it.
 */
export type HogProgram =
    | SignedBytecode
    // Bytecode outside hog functions and workflows, which Django does not sign yet.
    | { unsigned: 'ai_evaluation'; bytecode: unknown }

// exec() also accepts a VMState and resumes from it, and a VMState is trusted VM internals. Bytecode
// comes from stored config, so anything that is not an array is refused here instead of being resumed.
function checkedBytecode(program: HogProgram): { bytecode: any[] } | { refused: HogExecOutcome } {
    if (!Array.isArray(program.bytecode)) {
        return { refused: invalidBytecodeOutcome() }
    }
    const error = 'unsigned' in program ? undefined : verifyBytecode(program)
    return error ? { refused: { error, durationMs: 0 } } : { bytecode: program.bytecode }
}

export async function execHog(
    program: HogProgram,
    options?: ExecOptions,
    signal?: AbortSignal
): Promise<HogExecOutcome> {
    const checked = checkedBytecode(program)
    if ('refused' in checked) {
        return checked.refused
    }
    return await runHog(checked.bytecode, options, signal)
}

// Only for a VMState that this service produced itself, such as an invocation that an async call suspended.
export async function resumeHog(
    vmState: VMState,
    options?: ExecOptions,
    signal?: AbortSignal
): Promise<HogExecOutcome> {
    return await runHog(vmState, options, signal)
}

function invalidBytecodeOutcome(): HogExecOutcome {
    return { error: new Error('Invalid Hog bytecode: expected an array'), durationMs: 0 }
}

async function runHog(input: any[] | VMState, options?: ExecOptions, signal?: AbortSignal): Promise<HogExecOutcome> {
    try {
        return await semaphore.run(async () => {
            return await instrumentFn(`hog-exec`, async () => {
                const result = await yieldEventLoopIfNeeded('hog-exec', () => {
                    const passedBefore = deadlineError(signal)
                    if (passedBefore !== undefined) {
                        return { error: passedBefore, durationMs: 0 }
                    }
                    return runHogImmediate(input, withinDeadline(options, signal))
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

export function execHogImmediate(program: HogProgram, options?: ExecOptions): HogExecOutcome {
    const checked = checkedBytecode(program)
    if ('refused' in checked) {
        return checked.refused
    }
    return runHogImmediate(checked.bytecode, options)
}

function runHogImmediate(input: any[] | VMState, options?: ExecOptions): HogExecOutcome {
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

    return {
        execResult,
        error,
        durationMs: performance.now() - now,
    }
}
