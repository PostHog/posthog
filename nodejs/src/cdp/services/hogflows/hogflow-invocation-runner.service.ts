import { HogFlow } from '~/cdp/schema/hogflow'
import { logger } from '~/common/utils/logger'

import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationResult,
    HogFlowInvocationContext,
} from '../../types'
import { createCanceledInvocationResult, createInvocationResult } from '../../utils/invocation-utils'
import { filesOf } from '../messaging/in-flight-registry'
import { FrequencyCapLine, RecipientPreferencesService } from '../messaging/recipient-preferences.service'
import { HogFlowExecutorService } from './hogflow-executor.service'
import { applyPendingWake } from './pending-wake'

export function unreadableStateResult(
    invocation: CyclotronJobInvocation,
    hogFlow: HogFlow
): CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> | null {
    if (!invocation.stateUnreadable) {
        return null
    }
    logger.error('⚠️', 'Hog flow invocation has no readable state', { id: invocation.id })
    return createInvocationResult<CyclotronJobInvocationHogFlow>(
        // Marked sensitive so its snapshot, which lacks the sealed fields, is never re-run.
        {
            ...invocation,
            state: { ...invocation.state, sensitive: true },
            hogFlow,
        } as CyclotronJobInvocationHogFlow,
        {},
        { error: 'The run state could not be decrypted' }
    )
}

export function cancelInactiveHogFlowResult(
    invocation: CyclotronJobInvocation,
    hogFlow: HogFlow
): CyclotronJobInvocationResult | null {
    if (hogFlow.status === 'active') {
        return null
    }
    logger.info('⏭️', 'Cancelling hog flow invocation - workflow is no longer active', {
        id: invocation.functionId,
        status: hogFlow.status,
    })
    return createCanceledInvocationResult(invocation, 'Run canceled: the workflow is no longer active', hogFlow)
}

export type HeldFrequencyCapLines = Map<string, { teamId: number; line: FrequencyCapLine }>

// Read before the run executes, which replaces the current action state in place.
export function frequencyCapHoldLines(invocations: CyclotronJobInvocation[]): HeldFrequencyCapLines {
    const lines: HeldFrequencyCapLines = new Map()
    for (const item of invocations) {
        const line = (item.state as HogFlowInvocationContext | undefined)?.currentAction?.frequencyCapHoldLine
        if (line) {
            lines.set(item.id, { teamId: item.teamId, line })
        }
    }
    return lines
}

export function hasLeftFrequencyCapHold(
    heldLine: FrequencyCapLine,
    result: CyclotronJobInvocationResult | undefined
): boolean {
    const lineNow = (result?.invocation.state as HogFlowInvocationContext | undefined)?.currentAction
        ?.frequencyCapHoldLine
    return !result || result.finished || lineNow?.member !== heldLine.member || lineNow.key !== heldLine.key
}

// The transactional email API and the intake consumer queue runs that skip the trigger pipeline, so the worker counts
// them as triggered when it first runs them.
// The flag is cleared on the state that the job queue persists, so a throttled or rate-limited reschedule of the
// same job does not count it again. A canceled run counts too, because the API accepted it.
export function countPendingTrigger(result: CyclotronJobInvocationResult): void {
    const state = result.invocation.state as CyclotronJobInvocationHogFlow['state'] | null | undefined
    if (!state?.triggerMetricPending) {
        return
    }
    delete state.triggerMetricPending
    result.metrics.push({
        team_id: result.invocation.teamId,
        app_source_id: result.invocation.functionId,
        metric_kind: 'other',
        metric_name: 'triggered',
        count: 1,
        // A send can wait past the hour it was queued, and `conversion_by_start` files the run under that hour.
        timestamp: result.invocation.queueCreatedAt,
    })
}

export class HogFlowInvocationRunner {
    constructor(
        private readonly hogFlowExecutor: Pick<HogFlowExecutorService, 'execute'>,
        private readonly recipientPreferencesService: Pick<RecipientPreferencesService, 'releaseFrequencyCapHold'>
    ) {}

    async executeInvocation(
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> {
        const heldLines = frequencyCapHoldLines([invocation])
        let result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
        if (invocation.cancelRequestedAt) {
            result = createCanceledInvocationResult(
                invocation,
                'Run canceled',
                invocation.hogFlow
            ) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
        } else if (!invocation.state) {
            logger.error('⚠️', 'Hog flow invocation has no readable state', { id: invocation.id })
            result = createInvocationResult<CyclotronJobInvocationHogFlow>(
                invocation,
                {},
                { error: 'Hog flow invocation has no readable state' }
            )
        } else {
            const unreadableResult = unreadableStateResult(invocation, invocation.hogFlow)
            const inactiveResult = unreadableResult ? null : cancelInactiveHogFlowResult(invocation, invocation.hogFlow)
            if (unreadableResult) {
                result = unreadableResult
            } else if (inactiveResult) {
                result = inactiveResult as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
            } else if (filesOf(invocation) !== null) {
                throw new Error('Emails with attachments must run through the email worker admission path')
            } else {
                applyPendingWake(invocation.state, invocation.pendingWake)
                result = await this.hogFlowExecutor.execute(invocation)
            }
        }
        await this.finalizeResults(heldLines, [result])
        return result
    }

    async finalizeResults(heldLines: HeldFrequencyCapLines, results: CyclotronJobInvocationResult[]): Promise<void> {
        await this.releaseLeftFrequencyCapHolds(heldLines, results)
        results.forEach(countPendingTrigger)
    }

    async releaseLeftFrequencyCapHolds(
        heldLines: HeldFrequencyCapLines,
        results: CyclotronJobInvocationResult[]
    ): Promise<void> {
        const resultsById = new Map(results.map((result) => [result.invocation.id, result]))
        await Promise.all(
            [...heldLines].map(async ([id, { teamId, line }]) => {
                // A run dropped while loading has no result and leaves its step too.
                if (hasLeftFrequencyCapHold(line, resultsById.get(id))) {
                    await this.recipientPreferencesService.releaseFrequencyCapHold(teamId, line)
                }
            })
        )
    }
}
