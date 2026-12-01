import { DateTime } from 'luxon'
import { Histogram } from 'prom-client'

import { ExecResult, convertHogToJS } from '@posthog/hogvm'

import { instrumented } from '~/common/tracing/tracing-utils'
import { logger } from '~/common/utils/logger'

import type {
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    HogFunctionInvocationGlobals,
    HogFunctionInvocationGlobalsWithInputs,
    HogFunctionType,
} from '../types'
import {
    createAddLogFunction,
    getConfiguredSensitiveValues,
    getSensitiveValues,
    redactSensitiveValues,
    sanitizeLogMessage,
} from '../utils'
import { execHog } from '../utils/hog-exec'
import { convertToHogFunctionFilterGlobal, filterFunctionInstrumented } from '../utils/hog-function-filtering'
import { hasIntegrationRef } from '../utils/integration-input-refs'
import { createInvocationResult } from '../utils/invocation-utils'
import { findRebuildMapping } from '../utils/rebuildable-inputs'
import { HogInputsService } from './hog-inputs.service'
import type { PreferencesTokenSource } from './messaging/recipient-tokens.service'

export interface HogExecutorConfig {
    executionTimeoutMs: number
}

export const MAX_ASYNC_STEPS = 5
export const MAX_HOG_LOGS = 25

const hogExecutionDuration = new Histogram({
    name: 'cdp_hog_function_execution_duration_ms',
    help: 'Processing time and success status of internal functions',
    buckets: [0, 10, 20, 50, 100, 200, 300, 500, 1000],
})

const hogFunctionStateMemory = new Histogram({
    name: 'cdp_hog_function_execution_state_memory_kb',
    help: 'The amount of memory in kb used by a hog function',
    buckets: [0, 50, 100, 250, 500, 1000, 2000, 3000, 5000, Infinity],
})

function formatNumber(val: number) {
    return Number(val.toPrecision(2)).toString()
}

export type HogExecutorAsyncFunctionHandler = (
    call: { name: string; args: any[]; globals: HogFunctionInvocationGlobalsWithInputs },
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>
) => Promise<void>

export type HogExecutorPreviousResult = Pick<
    Partial<CyclotronJobInvocationResult>,
    | 'finished'
    | 'capturedPostHogEvents'
    | 'warehouseWebhookPayloads'
    | 'logs'
    | 'metrics'
    | 'error'
    | 'execResult'
    | 'emailSendResult'
>

export type HogExecutorExecuteOptions = {
    functions?: Record<string, (args: unknown[]) => unknown>
    asyncFunctionsNames?: string[]
    onAsyncFunction?: HogExecutorAsyncFunctionHandler
}

export class HogExecutorService {
    constructor(
        private config: HogExecutorConfig,
        private hogInputsService: HogInputsService
    ) {}

    async buildInputsWithGlobals(
        hogFunction: HogFunctionType,
        globals: HogFunctionInvocationGlobals,
        additionalInputs?: Record<string, any>,
        preferencesTokenSource?: PreferencesTokenSource,
        signal?: AbortSignal
    ): Promise<HogFunctionInvocationGlobalsWithInputs> {
        return this.hogInputsService.buildInputsWithGlobals(
            hogFunction,
            globals,
            additionalInputs,
            preferencesTokenSource,
            signal
        )
    }

    private async resolveMappingInputs(
        hogFunction: HogFunctionType,
        globals: HogFunctionInvocationGlobals
    ): Promise<HogFunctionType['inputs'] | undefined> {
        const mappings = hogFunction.mappings
        if (!mappings || mappings.length === 0) {
            return undefined
        }

        const filterGlobals = convertToHogFunctionFilterGlobal(globals)
        let merged: HogFunctionType['inputs'] | undefined

        for (const mapping of mappings) {
            if (!mapping.inputs) {
                continue
            }
            const { match } = await filterFunctionInstrumented({
                caller: 'execute_hog_function',
                fn: hogFunction,
                filters: mapping.filters,
                filterGlobals,
            })
            if (match) {
                merged = { ...(merged ?? {}), ...mapping.inputs }
            }
        }

        return merged
    }

    private async rebuildOmittedInputs(
        invocation: CyclotronJobInvocationHogFunction
    ): Promise<HogFunctionInvocationGlobalsWithInputs> {
        const mapping = findRebuildMapping(invocation.hogFunction, invocation.state.inputsSource ?? {})
        return this.hogInputsService.buildInputsWithGlobals(
            invocation.hogFunction,
            invocation.state.globals,
            mapping ? (mapping.inputs ?? {}) : undefined
        )
    }

    @instrumented({ key: 'hog-executor.execute', sendException: false })
    async execute(
        invocation: CyclotronJobInvocationHogFunction,
        options: HogExecutorExecuteOptions = {},
        previousResult: HogExecutorPreviousResult = {}
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        const loggingContext = {
            invocationId: invocation.id,
            hogFunctionId: invocation.hogFunction.id,
            hogFunctionName: invocation.hogFunction.name,
            hogFunctionUrl: invocation.state.globals.source?.url,
        }

        logger.debug('🦔', `[HogExecutor] Executing function`, loggingContext)

        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(invocation, {}, previousResult)
        const addLog = createAddLogFunction(result.logs)

        let sensitiveValues: string[] = getConfiguredSensitiveValues(invocation.hogFunction)

        try {
            let globals: HogFunctionInvocationGlobalsWithInputs
            let execRes: ExecResult | undefined = undefined

            try {
                if (invocation.state.inputsOmitted && !invocation.state.globals.inputs) {
                    globals = await this.rebuildOmittedInputs(invocation)
                    result.invocation.state.globals = globals
                } else if (invocation.state.globals.inputs) {
                    const inputs = hasIntegrationRef(invocation.state.globals.inputs)
                        ? await this.hogInputsService.resolveIntegrationRefs(
                              invocation.hogFunction,
                              invocation.state.globals.inputs
                          )
                        : invocation.state.globals.inputs
                    globals =
                        inputs === invocation.state.globals.inputs
                            ? invocation.state.globals
                            : { ...invocation.state.globals, inputs }
                } else {
                    const additionalInputs = await this.resolveMappingInputs(
                        invocation.hogFunction,
                        invocation.state.globals
                    )
                    globals = await this.hogInputsService.buildInputsWithGlobals(
                        invocation.hogFunction,
                        invocation.state.globals,
                        additionalInputs
                    )
                }
            } catch (e) {
                addLog('error', sanitizeLogMessage([`Error building inputs: ${e}`], sensitiveValues))

                throw e
            }

            sensitiveValues = [...sensitiveValues, ...this.getSensitiveValues(invocation.hogFunction, globals.inputs)]
            const invocationInput = invocation.state.vmState ?? invocation.hogFunction.bytecode
            const eventId = invocation?.state.globals?.event?.uuid || 'Unknown event'

            try {
                let hogLogs = 0

                const asyncFunctions = (options.asyncFunctionsNames ?? []).reduce(
                    (acc, fn) => {
                        acc[fn] = async () => Promise.resolve()
                        return acc
                    },
                    {} as Record<string, (args: any[]) => Promise<void>>
                )

                const execHogOutcome = await execHog(invocationInput, {
                    globals,
                    timeout: this.config.executionTimeoutMs,
                    maxAsyncSteps: MAX_ASYNC_STEPS,
                    asyncFunctions: asyncFunctions,
                    functions: {
                        print: (...args) => {
                            hogLogs++
                            if (hogLogs === MAX_HOG_LOGS) {
                                addLog(
                                    'warn',
                                    `Function exceeded maximum log entries. No more logs will be collected. Event: ${eventId}`
                                )
                            }

                            if (hogLogs >= MAX_HOG_LOGS) {
                                return
                            }

                            result.logs.push({
                                level: 'info',
                                timestamp: DateTime.now(),
                                message: sanitizeLogMessage(args, sensitiveValues),
                            })
                        },
                        postHogCapture: (event) => {
                            const distinctId = event.distinct_id || globals.event?.distinct_id || globals.person?.id
                            const eventName = event.event
                            const eventProperties = event.properties || {}

                            if (typeof event.event !== 'string') {
                                throw new Error("[HogFunction] - postHogCapture call missing 'event' property")
                            }

                            if (!distinctId) {
                                throw new Error("[HogFunction] - postHogCapture call missing 'distinct_id' property")
                            }

                            if (result.capturedPostHogEvents.length > 0) {
                                throw new Error(
                                    'postHogCapture was called more than once. Only one call is allowed per function'
                                )
                            }

                            if (globals.event) {
                                const givenCount = globals.event.properties?.$hog_function_execution_count
                                const executionCount = typeof givenCount === 'number' ? givenCount : 0

                                if (executionCount > 9) {
                                    addLog(
                                        'warn',
                                        `postHogCapture was called from an event that already executed this function 10 times previously. To prevent unbounded infinite loops, the event was not captured.`
                                    )
                                    return
                                }

                                eventProperties.$hog_function_execution_count = executionCount + 1
                            }

                            result.capturedPostHogEvents.push({
                                team_id: invocation.teamId,
                                timestamp: DateTime.utc().toISO(),
                                distinct_id: distinctId,
                                event: eventName,
                                properties: {
                                    ...eventProperties,
                                },
                            })
                        },
                        ...options.functions,
                    },
                })

                hogExecutionDuration.observe(execHogOutcome.durationMs)

                result.invocation.state.timings.push({
                    kind: 'hog',
                    duration_ms: execHogOutcome.durationMs,
                })

                if (!execHogOutcome.execResult || execHogOutcome.error || execHogOutcome.execResult.error) {
                    throw execHogOutcome.error ?? execHogOutcome.execResult?.error ?? new Error('Unknown error')
                }

                execRes = execHogOutcome.execResult

                if (execRes.finished && Boolean(execRes.result)) {
                    result.execResult = convertHogToJS(execRes.result)
                }
            } catch (e) {
                addLog(
                    'error',
                    sanitizeLogMessage([`Error executing function on event ${eventId}: ${e}`], sensitiveValues)
                )
                throw e
            }

            result.finished = execRes.finished
            result.invocation.state.vmState = execRes.state

            if (!execRes.finished) {
                const args = (execRes.asyncFunctionArgs ?? []).map((arg) => convertHogToJS(arg))
                if (!execRes.state) {
                    throw new Error('State should be provided for async function')
                }

                if (execRes.asyncFunctionName) {
                    if (!options.onAsyncFunction) {
                        throw new Error(
                            `Function suspended on async function '${execRes.asyncFunctionName}' but this executor cannot run async functions`
                        )
                    }
                    await options.onAsyncFunction({ name: execRes.asyncFunctionName, args, globals }, result)
                } else {
                    addLog('warn', `Function was not finished but also had no async function to execute.`)
                }
            } else {
                const totalDuration = result.invocation.state.timings.reduce(
                    (acc, timing) => acc + timing.duration_ms,
                    0
                )
                const messages = [`Function completed in ${formatNumber(totalDuration)}ms.`]
                if (execRes.state) {
                    messages.push(`Sync: ${formatNumber(execRes.state.syncDuration)}ms.`)
                    messages.push(`Mem: ${formatNumber(execRes.state.maxMemUsed / 1024)}kb.`)
                    messages.push(`Ops: ${execRes.state.ops}.`)
                    messages.push(`Event: '${globals.event.url}'`)

                    hogFunctionStateMemory.observe(execRes.state.maxMemUsed / 1024)

                    if (execRes.state.maxMemUsed > 1024 * 1024) {
                        logger.warn('🦔', `[HogExecutor] Function used more than 1MB of memory`, {
                            hogFunctionId: invocation.hogFunction.id,
                            hogFunctionName: invocation.hogFunction.name,
                            teamId: invocation.teamId,
                            eventId: invocation.state.globals.event.url,
                            memoryUsedKb: execRes.state.maxMemUsed / 1024,
                        })
                    }
                }
                addLog('debug', messages.join(' '))
            }
        } catch (err) {
            result.error = redactSensitiveValues(err.message, sensitiveValues)
            result.finished = true
        }

        return result
    }

    getSensitiveValues(hogFunction: HogFunctionType, inputs: Record<string, any>): string[] {
        return getSensitiveValues(hogFunction, inputs)
    }
}
