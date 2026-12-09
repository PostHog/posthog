import { BYTECODE_STL, STL, Telemetry } from '@posthog/hogvm'

import { RustFilterTrace } from '../hog-transformations/rust-vm'
import { HogFunctionFilterGlobals } from '../types'
import { execHogImmediate } from './hog-exec'

// Short because the Node VM's trace has no length cap, so the deadline also bounds its memory.
export const TRACE_TIMEOUT_MS = 50

const DESCRIBE_CHUNK = 16 * 1024

// Matched by name because the `Operation` const enum cannot be imported under isolatedModules.
const PASS_THROUGH_OPS = new Set(['JUMP', 'JUMP_IF_FALSE', 'JUMP_IF_STACK_NOT_NULL', 'RETURN'])

export interface NodeTraceStep {
    chunk: string
    ip: number
    op: string
    callee?: string
}

export interface NodeTrace {
    steps: NodeTraceStep[]
    stop: 'finished' | 'timeout' | 'error'
    resultType?: string
}

export interface FilterDivergence {
    at: string
    commonSteps: number
    chunk?: string
    ip?: number
    op?: string
    node: { next?: string; resultType?: string }
    rust: { operands?: string[]; produced?: string | null; next?: string }
}

export function untraced(at: string, commonSteps = 0, resultType?: string): FilterDivergence {
    return { at, commonSteps, node: { resultType }, rust: {} }
}

export function traceOnNode(
    bytecode: unknown[],
    globals: HogFunctionFilterGlobals,
    timeoutMs = TRACE_TIMEOUT_MS
): NodeTrace {
    const startedAt = performance.now()
    const { execResult, error } = execHogImmediate(bytecode, { globals, telemetry: true, timeout: timeoutMs })
    const telemetry: Telemetry[] = execResult?.state?.telemetry ?? []
    // The first entry is a START marker, and later entries name their chunk only when it changes.
    let chunk = 'root'
    const steps = telemetry.slice(1).map(([, changedChunk, ip, op, debug]) => {
        chunk = changedChunk || chunk
        return { chunk, ip, op, callee: opNameOf(op) === 'CALL_GLOBAL' ? debug : undefined }
    })
    // The VM reads its clock every 32 ops and on calls, so a slow last call can finish past the timeout unchecked.
    const inTime = (): boolean => performance.now() - startedAt <= timeoutMs
    if (execResult?.finished === true) {
        const resultType = describeValue(execResult.result, inTime)
        return resultType !== undefined && inTime()
            ? { steps, stop: 'finished', resultType }
            : { steps, stop: 'timeout' }
    }
    const failure = String(execResult?.error ?? error)
    return { steps, stop: failure.includes('Execution timed out') ? 'timeout' : 'error' }
}

export function findDivergence(node: NodeTrace, rust: RustFilterTrace): FilterDivergence {
    let common = 0
    while (
        common < node.steps.length &&
        common < rust.steps.length &&
        sameStep(node.steps[common], rust.steps[common])
    ) {
        common++
    }
    if (rust.steps.length === 0) {
        return untraced(rust.stop === 'timeout' ? 'trace_incomplete' : 'program_load', common, node.resultType)
    }
    if (node.steps.length === 0) {
        return untraced('node_trace_failed', common, node.resultType)
    }
    const rustRanOut = common === rust.steps.length
    if (rustRanOut && (rust.stop === 'timeout' || rust.stop === 'trace_limit')) {
        return untraced('trace_incomplete', common, node.resultType)
    }
    if (common === node.steps.length && node.stop !== 'finished') {
        return untraced(node.stop === 'timeout' ? 'trace_timeout' : 'node_trace_failed', common)
    }

    // A Rust error is its last step, even a RETURN both VMs ran. Otherwise a jump or a return acts on the value before it.
    const rustFailedHere = rustRanOut && rust.stop === 'error'
    const samePath = rustRanOut && common === node.steps.length
    let index = rustFailedHere ? common - 1 : Math.min(common, rust.steps.length) - 1
    while (!rustFailedHere && index > 0 && PASS_THROUGH_OPS.has(opNameOf(node.steps[index].op))) {
        index--
    }
    index = Math.max(index, 0)
    const step = rust.steps[index]
    const nodeStep = node.steps[index]
    return {
        at: samePath && !rustFailedHere ? 'same_path' : labelOf(nodeStep),
        commonSteps: common,
        chunk: step.chunk,
        ip: step.ip,
        op: nodeStep.op,
        node: { next: node.steps[common]?.op, resultType: node.resultType },
        rust: { operands: step.operands, produced: step.produced, next: rust.steps[common]?.op },
    }
}

/** A value's type, and its length when it has one, in the shape the Rust trace uses. Never the value. */
// Counts code points as Rust's chars().count() does, and stops at the deadline because a string can be megabytes long.
function describeValue(value: unknown, inTime: () => boolean): string | undefined {
    if (!inTime()) {
        return undefined
    }
    if (value === null || value === undefined) {
        return 'Null'
    }
    if (typeof value === 'string') {
        let codePoints = 0
        for (let i = 0; i < value.length; i++) {
            if (i % DESCRIBE_CHUNK === 0 && i > 0 && !inTime()) {
                return undefined
            }
            const unit = value.charCodeAt(i)
            if (unit >= 0xd800 && unit <= 0xdbff) {
                const next = value.charCodeAt(i + 1)
                if (next >= 0xdc00 && next <= 0xdfff) {
                    i++
                }
            }
            codePoints++
        }
        return `String(${codePoints})`
    }
    if (Array.isArray(value)) {
        return `Array(${value.length})`
    }
    if (value instanceof Map) {
        return `Object(${value.size})`
    }
    if (typeof value === 'object') {
        return `Object(${Object.keys(value).length})`
    }
    if (typeof value === 'boolean') {
        return 'Boolean'
    }
    if (typeof value === 'number') {
        return 'Number'
    }
    return typeof value
}

// The two VMs name some opcodes differently, such as MULT and MULTIPLY, so steps match on the number.
function sameStep(node: NodeTraceStep, rust: { chunk: string; ip: number; op: string }): boolean {
    return node.ip === rust.ip && opNumberOf(node.op) === opNumberOf(rust.op) && node.chunk === rust.chunk
}

function opNumberOf(op: string): string {
    return op.split('/')[0]
}

function opNameOf(op: string): string {
    return op.split('/')[1] ?? 'unknown_op'
}

function labelOf(step: NodeTraceStep): string {
    if (opNameOf(step.op) !== 'CALL_GLOBAL') {
        return opNameOf(step.op)
    }
    // A function name comes from the bytecode, so only a known one becomes a label.
    const callee = step.callee
    return callee !== undefined && (Object.hasOwn(STL, callee) || Object.hasOwn(BYTECODE_STL, callee))
        ? callee
        : 'unknown_function'
}
