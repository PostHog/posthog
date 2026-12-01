import { DateTime } from 'luxon'
import { Counter, Histogram } from 'prom-client'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult } from '~/cdp/types'
import { logger } from '~/common/utils/logger'

import { actionIdForLogging } from './hogflow-utils'

const counterMissingVariableReference = new Counter({
    name: 'cdp_hogflow_missing_variable_reference',
    help: 'A workflow step referenced a variable that is not set for the run, so it renders empty',
})

const histogramVariableScanDuration = new Histogram({
    name: 'cdp_hogflow_variable_scan_duration_seconds',
    help: 'Time spent scanning a step config for workflow variable references',
    buckets: [0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5],
})

const DOT_REFERENCE_REGEX = /\bvariables\.([A-Za-z_$][A-Za-z0-9_$]*)/g
const BRACKET_REFERENCE_REGEX = /\bvariables\s*\[\s*['"]([^'"\]]+)['"]\s*\]/g
const VARIABLE_REFERENCE_REGEXES = [DOT_REFERENCE_REGEX, BRACKET_REFERENCE_REGEX]

const SKIPPED_KEYS = new Set(['bytecode', 'transpiled'])

export const collectTemplateReferences = (value: unknown, regexes: RegExp[], into: Set<string>): void => {
    if (typeof value === 'string') {
        for (const regex of regexes) {
            for (const match of value.matchAll(regex)) {
                into.add(match[1])
            }
        }
        return
    }
    if (Array.isArray(value)) {
        value.forEach((item) => collectTemplateReferences(item, regexes, into))
        return
    }
    if (value && typeof value === 'object') {
        Object.entries(value).forEach(([key, item]) => {
            if (!SKIPPED_KEYS.has(key)) {
                collectTemplateReferences(item, regexes, into)
            }
        })
    }
}

export function findMissingVariableReferences(
    config: { inputs?: unknown; mappings?: unknown },
    variables: Record<string, any> | undefined
): string[] {
    const referenced = new Set<string>()
    collectTemplateReferences(config.inputs, VARIABLE_REFERENCE_REGEXES, referenced)
    collectTemplateReferences(config.mappings, VARIABLE_REFERENCE_REGEXES, referenced)

    const available = variables ?? {}
    return [...referenced].filter((name) => !(name in available)).sort()
}

export function observeMissingVariableReferences(
    invocation: CyclotronJobInvocationHogFlow,
    action: HogFlowAction,
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
): void {
    const stopTimer = histogramVariableScanDuration.startTimer()
    const missing = findMissingVariableReferences(
        action.config as { inputs?: unknown; mappings?: unknown },
        invocation.state.variables
    )
    stopTimer()
    if (missing.length === 0) {
        return
    }

    result.logs.push({
        level: 'warn',
        timestamp: DateTime.now(),
        message: `${actionIdForLogging(action)} References variable(s) that are not set for this run: ${missing.join(', ')}. They will render empty.`,
    })
    logger.warn('[HogFlowVariableUsage] Step references variables the run does not have', {
        teamId: invocation.teamId,
        hogFlowId: invocation.hogFlow.id,
        actionId: action.id,
        missing,
    })
    counterMissingVariableReference.inc()
}
