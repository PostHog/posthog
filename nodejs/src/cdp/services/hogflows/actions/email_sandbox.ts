import { DateTime } from 'luxon'

import { HogFlowAction } from '~/cdp/schema/hogflow'

import {
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationResult,
    SandboxEmailOutcome,
    isEmailQueue,
} from '../../../types'
import { EmailStatusService, isTransactionalEmailRun, messageCreatedAtOf } from '../../messaging/email-status.service'
import { actionIdForLogging, findContinueAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

export type SandboxEmailAction = Extract<HogFlowAction, { type: 'email_sandbox' }>
export type SandboxSenderAction = Extract<HogFlowAction, { type: 'email_sandbox' | 'function_email' }>

export function sendsOnSandboxSender(invocation: CyclotronJobInvocationHogFlow, action: HogFlowAction): boolean {
    return (
        action.type === 'email_sandbox' ||
        (action.type === 'function_email' && invocation.state.senderKind === 'email_sandbox')
    )
}

export type SandboxEmailStepResult = {
    status: 'accepted' | 'skipped' | 'failed' | 'pending'
    reason?: string
    message_id?: string
}

export type SandboxEmailSendDecision = SandboxEmailOutcome | { retryAt: DateTime }

export interface SandboxEmailStep {
    send(options: ActionHandlerOptions<SandboxSenderAction>): Promise<SandboxEmailSendDecision>
}

export interface SandboxEmailTestClient {
    send(options: ActionHandlerOptions<SandboxEmailAction>): Promise<SandboxEmailStepResult>
}

export const SANDBOX_QUEUE = 'emailsandbox'
const SENDING_DISABLED: SandboxEmailOutcome = { outcome: 'skipped', reason: 'sending_disabled' }
const WORKER_UNAVAILABLE: SandboxEmailOutcome = { outcome: 'failed', reason: 'sandbox_worker_unavailable' }

export class SandboxEmailActionHandler implements ActionHandler {
    constructor(
        private readonly config: { enabled: boolean },
        private readonly sendStep: SandboxEmailStep | null,
        private readonly testClient: SandboxEmailTestClient | null,
        private readonly emailStatus: Pick<EmailStatusService, 'queue'> | null
    ) {}

    async execute(options: ActionHandlerOptions<SandboxSenderAction>): Promise<ActionHandlerResult> {
        const { invocation, result, hogExecutorOptions } = options
        const onSandboxQueue = invocation.queue === SANDBOX_QUEUE
        const stored = invocation.state.currentAction?.sandboxEmail

        if (stored) {
            return onSandboxQueue ? this.handBack(result, stored) : this.finish(options, toStepResult(stored))
        }
        if (!this.config.enabled) {
            this.recordTransactionalStatus(options, SENDING_DISABLED)
            return onSandboxQueue
                ? this.handBack(result, SENDING_DISABLED)
                : this.finish(options, toStepResult(SENDING_DISABLED))
        }
        if (hogExecutorOptions?.isTest) {
            return this.runTest(options)
        }
        if (!onSandboxQueue) {
            return this.routeToSandboxQueue(invocation, result)
        }
        return this.sendOnSandboxQueue(options)
    }

    private async runTest(options: ActionHandlerOptions<SandboxSenderAction>): Promise<ActionHandlerResult> {
        const mocked = !!options.hogExecutorOptions?.functions
        const { action } = options
        if (!this.testClient || action.type !== 'email_sandbox') {
            return this.finish(options, mocked ? { status: 'accepted' } : toStepResult(WORKER_UNAVAILABLE))
        }
        const stepResult = await this.testClient.send({ ...options, action })
        if (mocked && stepResult.status === 'accepted') {
            this.log(options, 'Mocked the send from the PostHog test sender')
        }
        return this.finish(options, stepResult)
    }

    private routeToSandboxQueue(
        invocation: CyclotronJobInvocationHogFlow,
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
    ): ActionHandlerResult {
        result.invocation.queue = SANDBOX_QUEUE
        result.invocation.queueParameters = null
        result.invocation.queuePriority = priorityOutsideEmailQueue(invocation)
        result.invocation.queueMetadata = undefined
        result.invocation.state.currentAction!.routingOnlyReschedule = true
        return { scheduledAt: DateTime.now() }
    }

    private async sendOnSandboxQueue(options: ActionHandlerOptions<SandboxSenderAction>): Promise<ActionHandlerResult> {
        if (!this.sendStep) {
            this.recordTransactionalStatus(options, WORKER_UNAVAILABLE)
            return this.handBack(options.result, WORKER_UNAVAILABLE)
        }
        const decision = await this.sendStep.send(options)
        if ('retryAt' in decision) {
            return { scheduledAt: decision.retryAt }
        }
        this.recordTransactionalStatus(options, decision)
        if (decision.outcome === 'accepted') {
            options.result.invocation.state.flowVersion = options.invocation.hogFlow.version
        }
        return this.handBack(options.result, decision)
    }

    private handBack(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        outcome: SandboxEmailOutcome
    ): ActionHandlerResult {
        const currentAction = result.invocation.state.currentAction!
        currentAction.sandboxEmail = outcome
        currentAction.routingOnlyReschedule = true
        result.invocation.queue = 'hogflow'
        result.invocation.queueParameters = null
        return { scheduledAt: DateTime.now() }
    }

    private finish(
        options: ActionHandlerOptions<SandboxSenderAction>,
        stepResult: SandboxEmailStepResult
    ): ActionHandlerResult {
        if (stepResult.status === 'failed') {
            return { result: stepResult, error: new Error(failureMessage(stepResult.reason)) }
        }
        this.log(
            options,
            stepResult.status === 'accepted'
                ? 'The PostHog test sender accepted the email for delivery'
                : `The PostHog test sender didn't send the email (${stepResult.status}): ${stepResult.reason}`
        )
        return { result: stepResult, nextAction: findContinueAction(options.invocation) }
    }

    private recordTransactionalStatus(
        { invocation, hogExecutorOptions }: ActionHandlerOptions<SandboxSenderAction>,
        { outcome, reason }: SandboxEmailOutcome
    ): void {
        // A captured event can carry the transactional event name, but only the transactional API starts an API-triggered run.
        if (
            hogExecutorOptions?.isTest ||
            !isTransactionalEmailRun(invocation) ||
            invocation.hogFlow.trigger?.type !== 'api'
        ) {
            return
        }
        this.emailStatus?.queue({
            teamId: invocation.teamId,
            messageId: invocation.id,
            status: outcome === 'accepted' ? 'sent' : 'failed',
            // The PostHog test sender adds no open or click tracking, so every email it sends is untracked.
            reason: outcome === 'accepted' ? 'untracked' : statusReasonOf(reason),
            messageCreatedAt: messageCreatedAtOf(invocation.state.event),
        })
    }

    private log({ action, result }: ActionHandlerOptions<SandboxSenderAction>, message: string): void {
        result.logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `${actionIdForLogging(action)} ${message}`,
        })
    }
}

const FAILURE_MESSAGES: Record<string, string> = {
    send_rate_limited: 'Too many emails are being sent right now. Send the test again in a moment.',
}

function failureMessage(reason: string | undefined): string {
    return (reason && FAILURE_MESSAGES[reason]) ?? `The PostHog test sender didn't send the email: ${reason}`
}

// The send API refuses a non-member under this reason, and the email log explains it, so the worker uses it too.
function statusReasonOf(reason: string | undefined): string | undefined {
    return reason === 'not_member' || reason === 'ambiguous_member' ? 'sandbox_recipient_not_member' : reason
}

function toStepResult({ outcome, reason, messageId }: SandboxEmailOutcome): SandboxEmailStepResult {
    return { status: outcome, ...(reason ? { reason } : {}), ...(messageId ? { message_id: messageId } : {}) }
}

function priorityOutsideEmailQueue(invocation: CyclotronJobInvocationHogFlow): number {
    const originPriority = isEmailQueue(invocation.queue) ? invocation.queueMetadata?.originPriority : undefined
    return typeof originPriority === 'number' ? originPriority : invocation.queuePriority
}
