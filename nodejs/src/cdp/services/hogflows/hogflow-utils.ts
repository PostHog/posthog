import { DateTime } from 'luxon'
import { Counter, Summary } from 'prom-client'

import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult, HogFunctionFilterGlobals } from '~/cdp/types'
import { execHog } from '~/cdp/utils/hog-exec'
import { filterFunctionInstrumented } from '~/cdp/utils/hog-function-filtering'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

export class WorkflowChangedError extends Error {}

export const canSendEmail = (action: HogFlowAction | undefined): boolean =>
    action?.type === 'function_email' || action?.type === 'function'

export const findActionById = (hogFlow: HogFlow, id: string): HogFlowAction => {
    const action = hogFlow.actions.find((action) => action.id === id)
    if (!action) {
        throw new WorkflowChangedError(`Action ${id} not found`)
    }

    return action
}

export const findActionByType = <T extends HogFlowAction['type']>(
    hogFlow: HogFlow,
    type: T
): Extract<HogFlowAction, { type: T }> | undefined => {
    const action = hogFlow.actions.find((action) => action.type === type)
    if (!action) {
        return undefined
    }

    return action as Extract<HogFlowAction, { type: T }>
}

export const findNextAction = (hogFlow: HogFlow, currentActionId: string, edgeIndex?: number): HogFlowAction => {
    const edges = hogFlow.edges.filter((edge) => edge.from === currentActionId)

    let nextActionId: string | undefined

    if (edgeIndex === undefined) {
        nextActionId = edges.find((edge) => edge.type === 'continue')?.to
    } else {
        nextActionId = edges.find((edge) => edge.type === 'branch' && edge.index === edgeIndex)?.to
    }

    if (!nextActionId) {
        throw new WorkflowChangedError(`No next action found for action ${currentActionId}`)
    }

    return findActionById(hogFlow, nextActionId)
}

export function ensureCurrentAction(invocation: CyclotronJobInvocationHogFlow): HogFlowAction {
    if (!invocation.state.currentAction) {
        const triggerAction = invocation.hogFlow.actions.find((action) => action.type === 'trigger')
        if (!triggerAction) {
            throw new Error('No trigger action found')
        }

        invocation.state.currentAction = {
            id: triggerAction.id,
            startedAtTimestamp: DateTime.now().toMillis(),
        }

        const nextAction = findContinueAction(invocation)
        if (!nextAction) {
            throw new Error('No next action found')
        }

        invocation.state.currentAction = {
            id: nextAction.id,
            startedAtTimestamp: DateTime.now().toMillis(),
        }

        return nextAction
    }

    return findActionById(invocation.hogFlow, invocation.state.currentAction.id)
}

export function findContinueAction(invocation: CyclotronJobInvocationHogFlow): HogFlowAction {
    const currentActionId = invocation.state.currentAction?.id
    if (!currentActionId) {
        throw new Error('Cannot find continue action without a current action')
    }

    return findNextAction(invocation.hogFlow, currentActionId)
}

export async function shouldSkipAction(
    invocation: CyclotronJobInvocationHogFlow,
    action: HogFlowAction
): Promise<boolean> {
    if (!action.filters) {
        return false
    }

    const filterResults = await filterFunctionInstrumented({
        fn: invocation.hogFlow,
        filters: action.filters,
        filterGlobals: invocation.filterGlobals,
        caller: 'hogflow_skip_action',
    })

    return !filterResults.match
}

export function aiTaskLogToken(action: HogFlowAction, value: unknown): string | null {
    const isCreateAiTaskAction =
        action.type === 'function' && action.config.template_id === 'template-posthog-create-task'
    if (!isCreateAiTaskAction || !value || typeof value !== 'object') {
        return null
    }
    const { id, run_id: runId } = value as Record<string, unknown>
    if (typeof id !== 'string' || id === '') {
        return null
    }
    return `[Task:${id}|${typeof runId === 'string' ? runId : ''}]`
}

export const actionIdForLogging = (action: Pick<HogFlowAction, 'id'>): string => {
    return `[Action:${action.id}]`
}

export function isEvaluableCondition(condition?: {
    filters?: {
        properties?: unknown[]
        events?: unknown[]
        actions?: unknown[]
        filter_test_accounts?: boolean
    }
}): boolean {
    const filters = condition?.filters
    if (!filters) {
        return false
    }
    return (
        (filters.properties?.length ?? 0) > 0 ||
        (filters.events?.length ?? 0) > 0 ||
        (filters.actions?.length ?? 0) > 0 ||
        Boolean(filters.filter_test_accounts)
    )
}

const counterHogflowFilterBytecodeError = new Counter({
    name: 'cdp_hogflow_matcher_bytecode_error',
    help: 'A wait_until_condition or conversion-goal filter threw during evaluation. Filter is treated as non-matching, so the workflow falls through to its timeout branch.',
})

export type HogFlowBytecodeContext = { hogFlowId: string; actionId?: string }

export function hasEventOrActionTarget(eventConfig: {
    filters?: { events?: unknown[]; actions?: unknown[] }
}): boolean {
    return Boolean(eventConfig.filters?.events?.length || eventConfig.filters?.actions?.length)
}

export async function runFilterBytecode(
    bytecode: unknown,
    filterGlobals: HogFunctionFilterGlobals,
    context: HogFlowBytecodeContext
): Promise<boolean> {
    if (!Array.isArray(bytecode) || bytecode.length === 0) {
        return false
    }
    try {
        const result = await execHog(bytecode, { globals: filterGlobals })
        return result.execResult?.result === true
    } catch (err) {
        logger.error('🔴', 'Bytecode evaluation error', { ...context, err })
        captureException(err, { extra: { ...context } })
        counterHogflowFilterBytecodeError.inc()
        return false
    }
}

export async function matchesWaitUntilCondition(
    action: Extract<HogFlowAction, { type: 'wait_until_condition' }>,
    filterGlobals: HogFunctionFilterGlobals,
    context: HogFlowBytecodeContext
): Promise<boolean> {
    for (const eventConfig of action.config.events ?? []) {
        if (!hasEventOrActionTarget(eventConfig)) {
            continue
        }
        if (await runFilterBytecode(eventConfig.filters?.bytecode, filterGlobals, context)) {
            return true
        }
    }
    if (!isEvaluableCondition(action.config.condition)) {
        return false
    }
    return runFilterBytecode(action.config.condition?.filters?.bytecode, filterGlobals, context)
}

const DELAY_ACTION_TYPES: HogFlowAction['type'][] = ['delay', 'wait_until_condition', 'wait_until_time_window']

export function hasDelayActions(actions: HogFlowAction[]): boolean {
    return actions.some((action) => DELAY_ACTION_TYPES.includes(action.type))
}

export function hasPushActions(actions: HogFlowAction[]): boolean {
    return actions.some((action) => action.type === 'function_push')
}

const workflowE2eLagMsSummary = new Summary({
    name: 'workflow_e2e_lag_ms',
    help: 'Time difference in ms between event capture time and workflow finishing time',
    percentiles: [0.5, 0.9, 0.95, 0.99],
})

export function trackE2eLag(result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>): void {
    if (!result.finished) {
        return
    }

    const capturedAt = result.invocation.state.event?.captured_at
    const hasDelay = hasDelayActions(result.invocation.hogFlow.actions)

    if (capturedAt && !hasDelay) {
        const e2eLagMs = Date.now() - new Date(capturedAt).getTime()
        workflowE2eLagMsSummary.observe(e2eLagMs)
    }
}
