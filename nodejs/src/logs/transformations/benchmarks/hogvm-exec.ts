import { ExecResult, convertHogToJS } from '@posthog/hogvm'

import { setHogBytecodeSignatureConfig } from '~/cdp/utils/hog-bytecode-signature'
import { execHogImmediate } from '~/cdp/utils/hog-exec'

import type { BenchGlobals } from './fixtures'

// The benchmarks time the VM, so they run without signature checks.
const BENCH_TEAM_ID = 1
setHogBytecodeSignatureConfig({ mode: 'off', keys: [] })

// Thin wrapper over the production exec primitive so the benchmark measures the same
// VM + RE2 + crypto stack the per-record executor uses, including result conversion.
export function execBenchProgram(
    bytecode: unknown,
    globals: BenchGlobals,
    timeoutMs: number
): { execResult?: ExecResult; error?: unknown; durationMs: number } {
    const program = { scope: BENCH_TEAM_ID, bytecode, signature: undefined, source: 'log_transformation' } as const
    const { execResult, error, durationMs } = execHogImmediate(program, {
        globals,
        timeout: timeoutMs,
        maxAsyncSteps: 0,
        functions: {
            print: () => {},
        },
    })

    if (execResult?.finished) {
        execResult.result = convertHogToJS(execResult.result)
    }

    return { execResult, error, durationMs }
}
