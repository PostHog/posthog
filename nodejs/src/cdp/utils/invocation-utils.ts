import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { UUIDT } from '~/common/utils/utils'

import type { HogFlow } from '../schema/hogflow'
import type { HogInputsService } from '../services/hog-inputs.service'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    HogFunctionFilterGlobals,
    HogFunctionInvocationGlobals,
    HogFunctionInvocationGlobalsWithInputs,
    InvocationBuildFailure,
    LogEntry,
    MinimalAppMetric,
} from '../types'
import { HogFunctionMappingType, HogFunctionType } from '../types'
import {
    getConfiguredSensitiveValues,
    isLegacyPluginHogFunction,
    isNativeHogFunction,
    isSegmentPluginHogFunction,
    logEntry,
    sanitizeLogMessage,
} from '../utils'
import { currentRuntimeContractHash } from './filter-runtime'
import { bytecodeContractOf, classifyHogError } from './hog-error-classification'
import { convertToHogFunctionFilterGlobal, filterFunctionInstrumented } from './hog-function-filtering'
import { rebuildableInputsSource } from './rebuildable-inputs'

const hogFunctionInputsErrors = new Counter({
    name: 'cdp_hog_function_inputs_error',
    help: 'Building the inputs for an invocation threw, so no invocation was created',
    labelNames: ['type', 'class'],
})

export function createInvocation(
    globals: HogFunctionInvocationGlobalsWithInputs,
    hogFunction: HogFunctionType
): CyclotronJobInvocationHogFunction {
    return {
        id: new UUIDT().toString(),
        state: {
            globals,
            timings: [],
            attempts: 0,
        },
        teamId: hogFunction.team_id,
        functionId: hogFunction.id,
        hogFunction,
        queue: 'hog',
        queuePriority: 0,
    }
}

const canRebuildInputs = (hogFunction: HogFunctionType): boolean =>
    !isNativeHogFunction(hogFunction) &&
    !isLegacyPluginHogFunction(hogFunction) &&
    !isSegmentPluginHogFunction(hogFunction)

export async function buildHogFunctionInvocations(
    hogInputsService: HogInputsService,
    hogFunctions: HogFunctionType[],
    triggerGlobals: HogFunctionInvocationGlobals,
    { markInputsRebuildable = false }: { markInputsRebuildable?: boolean } = {}
): Promise<{
    invocations: CyclotronJobInvocationHogFunction[]
    metrics: MinimalAppMetric[]
    logs: LogEntry[]
    buildFailures: InvocationBuildFailure[]
}> {
    const metrics: MinimalAppMetric[] = []
    const logs: LogEntry[] = []
    const invocations: CyclotronJobInvocationHogFunction[] = []
    const buildFailures: InvocationBuildFailure[] = []

    const filterGlobals = convertToHogFunctionFilterGlobal(triggerGlobals)

    const _filterHogFunction = async (
        hogFunction: HogFunctionType,
        filters: HogFunctionType['filters'],
        filterGlobals: HogFunctionFilterGlobals
    ): Promise<boolean> => {
        const filterResults = await filterFunctionInstrumented({
            caller: 'build_hog_function_invocations',
            fn: hogFunction,
            filters,
            filterGlobals,
        })

        metrics.push(...filterResults.metrics)
        logs.push(...filterResults.logs)

        if (filterResults.error !== undefined) {
            buildFailures.push({
                sourceId: hogFunction.id,
                sourceKind: 'hog_function',
                step: 'filter',
                error: String(filterResults.error),
                errorClass: filterResults.errorClass,
            })
        }

        return filterResults.match
    }

    const _buildInvocation = async (
        hogFunction: HogFunctionType,
        mapping?: HogFunctionMappingType
    ): Promise<CyclotronJobInvocationHogFunction | null> => {
        try {
            const globalsWithSource = {
                ...triggerGlobals,
                source: {
                    id: hogFunction.id,
                    name: hogFunction.name ?? `Hog function: ${hogFunction.id}`,
                    url: `${triggerGlobals.project.url}/functions/${hogFunction.id}/configuration/`,
                },
            }

            const globalsWithInputs = await hogInputsService.buildInputsWithGlobals(
                hogFunction,
                globalsWithSource,
                mapping ? (mapping.inputs ?? {}) : undefined
            )

            const invocation = createInvocation(globalsWithInputs, hogFunction)
            if (markInputsRebuildable && canRebuildInputs(hogFunction)) {
                invocation.state.inputsSource = rebuildableInputsSource(hogFunction, mapping)
            }
            return invocation
        } catch (error) {
            if (error?.isRetriable === true) {
                throw error
            }
            const errorClass = classifyHogError(error, {
                bytecodeContract: bytecodeContractOf(error),
                runtimeContract: currentRuntimeContractHash(),
            })

            buildFailures.push({
                sourceId: hogFunction.id,
                sourceKind: 'hog_function',
                step: 'inputs',
                error: sanitizeLogMessage([error.message], getConfiguredSensitiveValues(hogFunction)),
                errorClass,
            })

            logs.push({
                team_id: hogFunction.team_id,
                log_source: 'hog_function',
                log_source_id: hogFunction.id,
                instance_id: new UUIDT().toString(),
                ...logEntry(
                    'error',
                    sanitizeLogMessage(
                        [`Error building inputs for event ${triggerGlobals.event.uuid}: ${error.message}`],
                        getConfiguredSensitiveValues(hogFunction)
                    )
                ),
            })

            hogFunctionInputsErrors.inc({ type: hogFunction.type, class: errorClass })

            metrics.push({
                team_id: hogFunction.team_id,
                app_source_id: hogFunction.id,
                metric_kind: 'failure',
                metric_name: 'inputs_failed',
                count: 1,
            })

            return null
        }
    }

    await Promise.all(
        hogFunctions.map(async (hogFunction) => {
            if (!(await _filterHogFunction(hogFunction, hogFunction.filters, filterGlobals))) {
                return
            }

            if (!hogFunction.mappings) {
                const invocation = await _buildInvocation(hogFunction)
                if (!invocation) {
                    return
                }

                invocations.push(invocation)
                return
            }

            await Promise.all(
                hogFunction.mappings.map(async (mapping) => {
                    if (!(await _filterHogFunction(hogFunction, mapping.filters, filterGlobals))) {
                        return
                    }

                    const invocation = await _buildInvocation(hogFunction, mapping)
                    if (!invocation) {
                        return
                    }

                    invocations.push(invocation)
                })
            )
        })
    )

    return {
        invocations,
        metrics,
        logs,
        buildFailures,
    }
}

export function cloneInvocation<T extends CyclotronJobInvocation>(
    invocation: T,
    params: Pick<
        Partial<CyclotronJobInvocation>,
        'queue' | 'queuePriority' | 'queueMetadata' | 'queueScheduledAt' | 'queueParameters'
    > = {}
): T {
    return {
        ...invocation,
        queue: params.queue ?? invocation.queue,
        queueSource: invocation.queueSource,
        queueMetadata:
            params.queueMetadata ?? (invocation.queue === params.queue ? invocation.queueMetadata : undefined),

        queueScheduledAt: params.queueScheduledAt ?? undefined,
        queuePriority: params.queuePriority ?? 0,
        queueParameters: params.queueParameters ?? undefined,
    }
}

export function createInputsFailureResult(
    hogFunction: HogFunctionType,
    globals: HogFunctionInvocationGlobals,
    error: Error,
    invocationId?: string
): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> {
    const invocation = createInvocation({ ...globals, inputs: {} }, hogFunction)
    if (invocationId) {
        invocation.id = invocationId
    }
    return createInvocationResult<CyclotronJobInvocationHogFunction>(
        invocation,
        {},
        {
            error: error.message,
            logs: [{ level: 'error', timestamp: DateTime.now(), message: `Error building inputs: ${error.message}` }],
        }
    )
}

export function createInvocationResult<T extends CyclotronJobInvocation>(
    invocation: CyclotronJobInvocation,
    invocationParams: Pick<
        Partial<CyclotronJobInvocation>,
        'queue' | 'queuePriority' | 'queueMetadata' | 'queueScheduledAt' | 'queueParameters'
    > = {},
    resultParams: Pick<
        Partial<CyclotronJobInvocationResult>,
        | 'finished'
        | 'capturedPostHogEvents'
        | 'warehouseWebhookPayloads'
        | 'messageAssets'
        | 'conversionWatchers'
        | 'logs'
        | 'metrics'
        | 'error'
        | 'execResult'
        | 'emailSendResult'
    > = {}
): CyclotronJobInvocationResult<T> {
    return {
        finished: true,
        capturedPostHogEvents: [],
        warehouseWebhookPayloads: [],
        messageAssets: [],
        conversionWatchers: [],
        logs: [],
        metrics: [],
        ...resultParams,
        invocation: cloneInvocation(invocation, invocationParams) as T,
    }
}

export function createCanceledInvocationResult(
    item: CyclotronJobInvocation,
    message: string,
    hogFlow?: HogFlow
): CyclotronJobInvocationResult {
    const resolvedFlow = hogFlow ?? ({ id: item.functionId } as HogFlow)
    const invocation = { ...item, hogFlow: resolvedFlow }
    const result = createInvocationResult(invocation, {}, { finished: true })
    result.canceled = true
    result.logs.push({ level: 'info', timestamp: DateTime.now(), message })
    result.metrics.push({
        team_id: item.teamId,
        app_source_id: item.parentRunId ?? item.functionId,
        instance_id: (item.state as CyclotronJobInvocationHogFlow['state'] | null)?.currentAction?.id,
        metric_kind: 'other',
        metric_name: 'canceled',
        count: 1,
    })
    return result
}
