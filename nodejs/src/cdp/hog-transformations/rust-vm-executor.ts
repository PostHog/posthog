import { LRUCache } from 'lru-cache'
import { DateTime } from 'luxon'
import { Counter, Histogram } from 'prom-client'

import { MmdbSource } from '~/common/utils/geoip'
import { logger } from '~/common/utils/logger'

import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '../types'
import { createAddLogFunction, sanitizeLogMessage } from '../utils'
import { createInvocationResult } from '../utils/invocation-utils'
import {
    HogvmNodeModule,
    MARSHAL_ERROR_PREFIX,
    RUST_MAX_STEPS,
    RustExecResult,
    isUnsupportedByRustVm,
    loadHogvmNodeModule,
    programKey,
} from './rust-vm'
import { RustVmBatchScheduler } from './rust-vm-batch-scheduler'

export const rustVmExecution = new Counter({
    name: 'hogvm_rust_execution_total',
    help: 'Outcomes of transformation executions where the Rust HogVM is the primary executor',
    labelNames: ['outcome'],
})

export const rustVmExecutionDuration = new Histogram({
    name: 'hogvm_rust_execution_duration_ms',
    help: 'Per-invocation hog execution duration on the Rust HogVM as the primary executor',
    buckets: [0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50, 100],
})

export const rustVmProgramRegistrations = new Counter({
    name: 'hogvm_rust_program_registrations_total',
    help: 'Programs registered with the Rust HogVM after a miss in the handle cache',
})

export const MAX_REGISTERED_PROGRAMS = 500

type RegistryBindings = Required<
    Pick<HogvmNodeModule, 'registerProgram' | 'releaseProgram' | 'executeRegisteredSync' | 'executeRegisteredBatch'>
>

export class RustVmExecutor {
    private scheduler: RustVmBatchScheduler

    private handles: LRUCache<string, number>

    constructor(private options: { mmdb: MmdbSource }) {
        this.scheduler = new RustVmBatchScheduler(async (bytecode, events) => {
            const module_ = this.getModule()
            if (!module_) {
                throw new Error('Rust HogVM native module unavailable')
            }
            const registry = this.registryOf(module_)
            if (!registry) {
                return module_.executeBatch(bytecode, events, { parallel: true, maxSteps: RUST_MAX_STEPS })
            }
            const handle = this.handleFor(registry, bytecode)
            return registry.executeRegisteredBatch(handle, events, { parallel: true, maxSteps: RUST_MAX_STEPS })
        })
        this.handles = new LRUCache({
            max: MAX_REGISTERED_PROGRAMS,
            dispose: (handle) => this.getModule()?.releaseProgram?.(handle),
        })
    }

    private getModule(): HogvmNodeModule | null {
        return loadHogvmNodeModule({ mmdb: this.options.mmdb })
    }

    private registryOf(module_: HogvmNodeModule): RegistryBindings | null {
        const { registerProgram, releaseProgram, executeRegisteredSync, executeRegisteredBatch } = module_
        if (!registerProgram || !releaseProgram || !executeRegisteredSync || !executeRegisteredBatch) {
            return null
        }
        return { registerProgram, releaseProgram, executeRegisteredSync, executeRegisteredBatch }
    }

    private handleFor(registry: RegistryBindings, bytecode: unknown[]): number {
        const key = programKey(bytecode)
        const cached = this.handles.get(key)
        if (cached !== undefined) {
            return cached
        }

        rustVmProgramRegistrations.inc()
        const handle = registry.registerProgram(bytecode)
        this.handles.set(key, handle)
        return handle
    }

    private fallback(
        outcome: 'fallback_unsupported' | 'fallback_exception',
        invocation: CyclotronJobInvocationHogFunction,
        sensitiveValues: string[],
        error: unknown
    ): null {
        rustVmExecution.inc({ outcome })
        logger.warn('🦀', 'Rust HogVM invocation fell back to the node vm', {
            outcome,
            functionId: invocation.functionId,
            teamId: invocation.teamId,
            error: error !== undefined ? sanitizeLogMessage([String(error)], sensitiveValues) : undefined,
        })
        return null
    }

    public execute(
        invocation: CyclotronJobInvocationHogFunction,
        sensitiveValues: string[]
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> | null {
        const module_ = this.getModule()
        if (!module_) {
            rustVmExecution.inc({ outcome: 'fallback_unavailable' })
            return null
        }

        let rust
        try {
            const registry = this.registryOf(module_)
            rust = registry
                ? registry.executeRegisteredSync(
                      this.handleFor(registry, invocation.hogFunction.bytecode),
                      invocation.state.globals,
                      { maxSteps: RUST_MAX_STEPS }
                  )
                : module_.executeSync(invocation.hogFunction.bytecode, invocation.state.globals, {
                      maxSteps: RUST_MAX_STEPS,
                  })
        } catch (error) {
            return this.fallback('fallback_exception', invocation, sensitiveValues, error)
        }

        return this.toInvocationResult(rust, invocation, sensitiveValues)
    }

    public async executeBatched(
        invocation: CyclotronJobInvocationHogFunction,
        sensitiveValues: string[]
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> | null> {
        const module_ = this.getModule()
        if (!module_) {
            rustVmExecution.inc({ outcome: 'fallback_unavailable' })
            return null
        }

        let rust: RustExecResult
        try {
            rust = await this.scheduler.execute(invocation.hogFunction.bytecode, invocation.state.globals)
        } catch (error) {
            return this.fallback('fallback_exception', invocation, sensitiveValues, error)
        }

        if (rust.error?.startsWith(MARSHAL_ERROR_PREFIX)) {
            return this.fallback('fallback_exception', invocation, sensitiveValues, rust.error)
        }

        return this.toInvocationResult(rust, invocation, sensitiveValues)
    }

    private toInvocationResult(
        rust: RustExecResult,
        invocation: CyclotronJobInvocationHogFunction,
        sensitiveValues: string[]
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> | null {
        if (rust.error && isUnsupportedByRustVm(rust.error)) {
            return this.fallback('fallback_unsupported', invocation, sensitiveValues, rust.error)
        }

        const durationMs = rust.durationUs / 1000
        rustVmExecutionDuration.observe(durationMs)

        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(invocation)
        const addLog = createAddLogFunction(result.logs)
        result.invocation.state.timings.push({ kind: 'hog', duration_ms: durationMs })

        const eventId = invocation.state.globals.event?.uuid || 'Unknown event'

        for (const message of rust.logs ?? []) {
            result.logs.push({
                level: 'info',
                timestamp: DateTime.now(),
                message: sanitizeLogMessage([message], sensitiveValues),
            })
        }
        if (rust.logsTruncated) {
            addLog('warn', `Function exceeded maximum log entries. No more logs will be collected. Event: ${eventId}`)
        }

        if (rust.error) {
            rustVmExecution.inc({ outcome: 'error' })
            addLog('error', `Error executing function on event ${eventId}: ${rust.error}`)
            result.error = rust.error
            return result
        }

        rustVmExecution.inc({ outcome: 'executed' })
        if (rust.result) {
            result.execResult = rust.result
        }
        addLog('debug', `Function completed in ${Number(durationMs.toFixed(2))}ms.`)
        return result
    }
}
