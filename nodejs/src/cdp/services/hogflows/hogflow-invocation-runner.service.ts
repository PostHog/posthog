import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult, HogFlowInvocationContext } from '../../types'
import { InvocationResultsService } from '../invocation-results.service'
import { EmailSendFence } from '../messaging/email.service'
import { FrequencyCapLine, RecipientPreferencesService } from '../messaging/recipient-preferences.service'
import { CdpUsageReporterService } from '../usage/cdp-usage-reporter.service'
import { HogFlowExecutorService } from './hogflow-executor.service'

export interface ExecuteHogFlowInvocationOptions {
    emailSendFence?: EmailSendFence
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
        private readonly recipientPreferencesService: Pick<RecipientPreferencesService, 'releaseFrequencyCapHold'>,
        private readonly invocationResultsService: Pick<InvocationResultsService, 'queueInvocationResultsAndFlush'>,
        private readonly usageReporter: Pick<CdpUsageReporterService, 'shutdown'>
    ) {}

    async executeInBatch(
        invocation: CyclotronJobInvocationHogFlow,
        options?: ExecuteHogFlowInvocationOptions
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> {
        return await this.hogFlowExecutor.execute(
            invocation,
            options?.emailSendFence ? { hogExecutorOptions: { emailSendFence: options.emailSendFence } } : undefined
        )
    }

    async executeInvocation(
        invocation: CyclotronJobInvocationHogFlow,
        options?: ExecuteHogFlowInvocationOptions
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> {
        const heldLine = invocation.state?.currentAction?.frequencyCapHoldLine
        const result = await this.executeInBatch(invocation, options)
        if (heldLine && hasLeftFrequencyCapHold(heldLine, result)) {
            await this.recipientPreferencesService.releaseFrequencyCapHold(invocation.teamId, heldLine)
        }
        countPendingTrigger(result)
        return result
    }

    async queueInvocationResultsAndFlush(results: CyclotronJobInvocationResult[]): Promise<void> {
        await this.invocationResultsService.queueInvocationResultsAndFlush(results)
    }

    async drainUsage(): Promise<void> {
        await this.usageReporter.shutdown()
    }
}
