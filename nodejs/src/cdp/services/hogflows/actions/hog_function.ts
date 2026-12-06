import { DateTime, Duration } from 'luxon'
import { Counter, Histogram } from 'prom-client'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import {
    buildWorkflowStepDispatchKey,
    workflowStepDispatchKeyFromInvocation,
} from '~/cdp/utils/workflow-step-dispatch-key'
import { capWorkflowStepResult } from '~/cdp/utils/workflow-step-result'
import { instrumentFn } from '~/common/tracing/tracing-utils'

import {
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationHogFunctionContext,
    CyclotronJobInvocationResult,
    HogFlowInvocationContext,
    HogFunctionType,
    MessageOptOutRecord,
    MinimalLogEntry,
    isEmailQueue,
} from '../../../types'
import { HogExecutorExecuteAsyncOptions } from '../../hog-executor-async.service'
import { isLiquidRenderTimeout } from '../../hog-inputs.service'
import { getEmailQueuePriority } from '../../messaging/email-priority'
import { EmailSkipReason, EmailStatusService } from '../../messaging/email-status.service'
import { EmailValidationService } from '../../messaging/email-validation.service'
import { extractEmailsFromAddressList } from '../../messaging/email.service'
import {
    FrequencyCapCheck,
    FrequencyCapLine,
    RecipientPreferencesService,
} from '../../messaging/recipient-preferences.service'
import { CdpUsageReporterService } from '../../usage/cdp-usage-reporter.service'
import { trackHogFlowBillableInvocation } from '../billing-utils'
import { HogFlowFunctionsService } from '../hogflow-functions.service'
import { loadMissingPersonProperties, personPropertiesInTemplates } from '../hogflow-person-property-usage'
import { isClickTrackingEnabled, isSensitiveMessage } from '../hogflow-sensitivity'
import { actionIdForLogging, aiTaskLogToken, findContinueAction } from '../hogflow-utils'
import { observeMissingVariableReferences } from '../hogflow-variable-usage'
import { QueuedSend } from '../transactional-email'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

const restoreSavedEmailGuards = (
    hogFunction: HogFunctionType,
    savedState: CyclotronJobInvocationHogFunctionContext | undefined,
    send: QueuedSend | undefined
): void => {
    if (!savedState) {
        return
    }
    const preDeploySensitiveEscalation =
        savedState.sensitive === true &&
        savedState.clickTrackingEnabled === undefined &&
        hogFunction.metadata?.sensitive !== true &&
        send?.tracking.clicks === undefined
    if (
        savedState.sensitive ||
        savedState.trackingEnabled === false ||
        savedState.clickTrackingEnabled === false ||
        preDeploySensitiveEscalation
    ) {
        hogFunction.metadata = {
            ...hogFunction.metadata,
            ...(savedState.sensitive ? { sensitive: true } : {}),
            ...(savedState.trackingEnabled === false ? { tracking_enabled: false } : {}),
            ...(savedState.clickTrackingEnabled === false || preDeploySensitiveEscalation
                ? { click_tracking_enabled: false }
                : {}),
        }
    }
}

const OPT_OUT_OF_MESSAGES_TEMPLATE_ID = 'template-posthog-opt-out-of-messages'

/** The run's recorded opt-outs after a step that succeeded, adding the one an "Opt out of messages" step made. */
export function messageOptOutsAfterStep(
    optOuts: MessageOptOutRecord[] | undefined,
    templateId: string,
    inputs: Record<string, unknown> | undefined
): MessageOptOutRecord[] | undefined {
    if (
        templateId !== OPT_OUT_OF_MESSAGES_TEMPLATE_ID ||
        typeof inputs?.identifier !== 'string' ||
        typeof inputs.category_id !== 'string'
    ) {
        return optOuts
    }
    return [...(optOuts ?? []), { identifier: inputs.identifier.trim(), categoryId: inputs.category_id }]
}

type FunctionActionType = 'function' | 'function_email' | 'function_sms'
type HogFlowActionBillingType = 'fetch' | 'email' | 'push' | 'sms'

const WORKFLOW_USAGE_KEYS = {
    fetch: ['workflow_billable_invocations'],
    email: ['workflow_emails_sent'],
    push: ['workflow_push_sent', 'workflow_billable_invocations'],
    sms: ['workflow_sms_sent'],
} as const

type Action = Extract<HogFlowAction, { type: FunctionActionType }>

export type TestSenderMembership = 'member' | 'not_member' | 'unavailable'
export type TestSenderMembershipCheck = (teamId: number, recipients: string[]) => Promise<TestSenderMembership>
// The most addresses one email reaches through SES.
const MAX_TEST_SENDER_RECIPIENTS = 50

type AwaitingResume = NonNullable<NonNullable<HogFlowInvocationContext['currentAction']>['awaitingResume']>

// A template parks the step by returning `{ ..., 'await': { 'max_wait': '190m', 'label': 'task' } }`. When the
// job already finished, `'result': {...}` in the request hands over its answer as a wake would, without parking.
type AwaitRequest = { maxWait: Duration; label: string; settled: Record<string, unknown> | null }

const AWAIT_DURATION_REGEX = /^(\d*\.?\d+)([dhms])$/
const SECONDS_PER_UNIT: Record<string, number> = { d: 86400, h: 3600, m: 60, s: 1 }
const AWAIT_MAX_WAIT_CEILING = Duration.fromObject({ hours: 24 })

// A malformed request throws rather than returning null, so the step logs why it did not wait.
const parseAwaitRequest = (execResult: unknown): AwaitRequest | null => {
    const request = (execResult as { await?: unknown } | undefined)?.await
    if (request === undefined || request === null) {
        return null
    }
    if (typeof request !== 'object') {
        throw new Error(`await must be an object, got ${typeof request}`)
    }
    const {
        max_wait: maxWait,
        label,
        result: settled,
    } = request as { max_wait?: unknown; label?: unknown; result?: unknown }
    const match = typeof maxWait === 'string' ? AWAIT_DURATION_REGEX.exec(maxWait) : null
    if (!match) {
        throw new Error(`await.max_wait must be a duration like '190m' or '2h', got ${JSON.stringify(maxWait)}`)
    }
    const requested = Duration.fromObject({ seconds: parseFloat(match[1]) * SECONDS_PER_UNIT[match[2]] })
    return {
        maxWait: requested > AWAIT_MAX_WAIT_CEILING ? AWAIT_MAX_WAIT_CEILING : requested,
        label: typeof label === 'string' && label ? label : 'run',
        settled:
            settled && typeof settled === 'object' && !Array.isArray(settled)
                ? (settled as Record<string, unknown>)
                : null,
    }
}

const humanDuration = (duration: Duration): string => duration.rescale().toHuman()

// Read off the raw resume result, before the variable cap, so a long warning is not cut.
const readWarnings = (resumeResult: unknown): string[] => {
    const warnings = (resumeResult as { warnings?: unknown } | undefined)?.warnings
    return Array.isArray(warnings) ? warnings.filter((warning): warning is string => typeof warning === 'string') : []
}

// Unlabelled: how often a step degrades fleet-wide. Which flow and field goes to the warn log.
export const RENDER_TIMEOUT_RETRY_DELAYS_SECONDS = [10, 60, 300]

// Only 'failed' loses the message.
const counterHogflowRenderTimeout = new Counter({
    name: 'cdp_hogflow_render_timeout_total',
    help: 'Workflow steps whose inputs ran out of render time, by outcome.',
    labelNames: ['outcome'],
})
// Exported at 0 from startup, so a failure before the pod's first scrape still counts.
for (const outcome of ['retried', 'failed']) {
    counterHogflowRenderTimeout.inc({ outcome }, 0)
}

const counterAwaitedStepResumedWithWarnings = new Counter({
    name: 'cdp_hogflow_awaited_step_resumed_with_warnings',
    help: 'A parked step resumed and continued, but the product that ran the job reported a warning.',
})

// The product that ran the job reports what went wrong short of failing it, such as
// an agent whose output misses a field. The step continues; the author reads the log.
const logStepWarnings = (
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
    action: Action,
    stepResult: unknown
): void => {
    const warnings = readWarnings(stepResult)
    if (warnings.length > 0) {
        counterAwaitedStepResumedWithWarnings.inc()
    }
    for (const warning of warnings) {
        result.logs.push({
            level: 'warn',
            timestamp: DateTime.now(),
            message: `${actionIdForLogging(action)} ${warning}`,
        })
    }
}

const counterAwaitedStepStaleResume = new Counter({
    name: 'cdp_hogflow_awaited_step_stale_resume',
    help: 'A parked step received a wake keyed to an earlier visit of the same step and kept waiting.',
})

const counterAwaitedStepFinished = new Counter({
    name: 'cdp_hogflow_awaited_step_finished',
    help: 'A parked step stopped waiting, by how: the job completed, failed or was cancelled, or the wait timed out.',
    labelNames: ['outcome'],
})

const histogramAwaitedStepWaitSeconds = new Histogram({
    name: 'cdp_hogflow_awaited_step_wait_seconds',
    help: 'How long a parked step waited before it stopped, by outcome.',
    labelNames: ['outcome'],
    buckets: [30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 10800],
})

const observeAwaitedStepFinished = (outcome: string, awaiting: AwaitingResume): void => {
    counterAwaitedStepFinished.labels({ outcome }).inc()
    if (awaiting.parkedAt) {
        const waited = DateTime.now().diff(DateTime.fromISO(awaiting.parkedAt), 'seconds').seconds
        histogramAwaitedStepWaitSeconds.labels({ outcome }).observe(Math.max(0, waited))
    }
}

export class HogFunctionHandler implements ActionHandler {
    constructor(
        private hogFlowFunctionsService: HogFlowFunctionsService,
        private recipientPreferencesService: RecipientPreferencesService,
        private emailValidationService: EmailValidationService,
        private hogFlowActionBillingType: HogFlowActionBillingType,
        // Required, so that a caller which builds an email handler without it fails to compile. The
        // handlers for other channels pass null.
        private emailStatusService: EmailStatusService | null,
        private usageReporter?: Pick<CdpUsageReporterService, 'reportBillableInvocation'>,
        private options: { awaitedStepsEnabled?: boolean; testSenderMembership?: TestSenderMembershipCheck } = {}
    ) {}

    async execute({
        invocation,
        action,
        result,
        hogExecutorOptions,
        emailSentEarlierInDequeue,
    }: ActionHandlerOptions<Action>): Promise<ActionHandlerResult> {
        const awaitedStepsEnabled = this.options.awaitedStepsEnabled ?? false
        const awaiting = invocation.state.currentAction?.awaitingResume
        // Resume before anything else: the dispatch already ran and was billed.
        if (awaiting) {
            return this.resumeAwaitedStep(invocation, action, result, awaiting)
        }

        if (
            emailSentEarlierInDequeue &&
            isEmailQueue(invocation.queue) &&
            !invocation.state.currentAction?.hogFunctionState &&
            (action.type === 'function_email' ||
                (await this.hogFlowFunctionsService.templateSendsEmail(action.config.template_id)))
        ) {
            result.invocation.queuePriority = getEmailQueuePriority(action.config as HogFunctionType['metadata'])
            result.invocation.state.currentAction!.routingOnlyReschedule = true
            return { scheduledAt: DateTime.now() }
        }

        // Inputs are rendered once, on fresh entry into the action (continuations reuse the
        // rendered state in hogFunctionState) - so this also fires at most once per step per run
        if (
            !invocation.state.currentAction?.hogFunctionState &&
            !invocation.state.currentAction?.frequencyCapHoldDeadlineAt &&
            !invocation.state.currentAction?.renderTimeoutAttempts
        ) {
            observeMissingVariableReferences(invocation, action, result)
        }
        // A hold wake and a render retry render the inputs again, so they need the property too.
        if (!invocation.state.currentAction?.hogFunctionState) {
            await loadMissingPersonProperties(invocation, result, () =>
                personPropertiesInTemplates(action.config as { inputs?: unknown; mappings?: unknown })
            )
        }

        const wokeFromHold =
            !!invocation.state.currentAction?.frequencyCapHoldDeadlineAt &&
            !invocation.state.currentAction?.hogFunctionState
        let functionResult: Awaited<ReturnType<HogFunctionHandler['executeHogFunction']>>
        try {
            functionResult = await this.executeHogFunction(invocation, action, hogExecutorOptions)
        } catch (error) {
            if (isLiquidRenderTimeout(error) && !hogExecutorOptions?.isTest) {
                return retryOrFailRenderTimeout(invocation, action, result, error)
            }
            throw error
        }
        if (invocation.state.currentAction) {
            delete invocation.state.currentAction.renderTimeoutAttempts
        }

        if (functionResult.emailSendResult) {
            result.emailSendResult = functionResult.emailSendResult
        }
        if (functionResult.parked) {
            result.parked = true
        }

        // Add all logs
        functionResult.logs.forEach((log: MinimalLogEntry) => {
            result.logs.push({
                level: log.level,
                timestamp: log.timestamp,
                message: `${actionIdForLogging(action)} ${log.message}`,
            })
        })

        // Collect captured PostHog events and metrics from the function execution
        result.capturedPostHogEvents = [...result.capturedPostHogEvents, ...functionResult.capturedPostHogEvents]
        // Collect warehouse webhook payloads
        result.warehouseWebhookPayloads = [
            ...result.warehouseWebhookPayloads,
            ...functionResult.warehouseWebhookPayloads,
        ]
        result.metrics = [...result.metrics, ...functionResult.metrics]
        result.messageAssets = [...result.messageAssets, ...functionResult.messageAssets]

        if (functionResult.frequencyCapHold) {
            result.invocation.state.currentAction!.frequencyCapHoldDeadlineAt =
                functionResult.frequencyCapHold.deadlineAt
            result.invocation.state.currentAction!.frequencyCapHoldLine = functionResult.frequencyCapHold.line
            return { scheduledAt: functionResult.frequencyCapHold.until }
        }

        // Pairs with message_frequency_cap_held, so a run can tell how many people are still held.
        if (wokeFromHold) {
            result.metrics.push({
                team_id: invocation.teamId,
                app_source_id: invocation.parentRunId ?? invocation.hogFlow.id,
                instance_id: action.id,
                metric_kind: 'other',
                metric_name: 'message_frequency_cap_hold_ended',
                count: 1,
            })
        }

        if (!functionResult.finished) {
            const sensitive = isSensitiveMessage(functionResult.invocation)
            const masterTrackingOff = functionResult.invocation.hogFunction?.metadata?.tracking_enabled === false
            const emailClickTrackingState =
                action.type === 'function_email'
                    ? {
                          ...(sensitive && masterTrackingOff ? { trackingEnabled: false } : {}),
                          clickTrackingEnabled:
                              !(sensitive && masterTrackingOff) && isClickTrackingEnabled(functionResult.invocation),
                      }
                    : {}
            // Set the state of the function result on the substate of the flow for the next execution
            result.invocation.state.currentAction!.hogFunctionState = {
                ...functionResult.invocation.state,
                ...(sensitive ? { sensitive: true } : {}),
                ...emailClickTrackingState,
            }
            // Preserve queue routing and parameters from the function result
            result.invocation.queue = functionResult.invocation.queue
            result.invocation.queuePriority = functionResult.invocation.queuePriority
            result.invocation.queueParameters = functionResult.invocation.queueParameters
            result.invocation.queueMetadata = functionResult.invocation.queueMetadata
            // Routing-only reschedule signature: the queue changed AND no explicit
            // `queueScheduledAt` was set. That's the shape produced by `routeEmailToQueue`
            // and `routeToQueue` in hog-executor.service.ts when moving a job between the
            // hogflow and email queues — the next dequeue continues the same action on the
            // new queue. Tag the action state so the executor can suppress the redundant
            // "Resuming..." / "Workflow will pause until..." pair on the next dequeue.
            //
            // The queue-changed check is what keeps async pauses (fetches, SES throttle
            // retries) out of this branch: both keep `queueScheduledAt` set OR leave the
            // queue unchanged, so they don't satisfy both halves of the condition.
            const queueChanged = functionResult.invocation.queue !== invocation.queue
            if (queueChanged && !functionResult.invocation.queueScheduledAt) {
                result.invocation.state.currentAction!.routingOnlyReschedule = true
            }
            return {
                scheduledAt: functionResult.invocation.queueScheduledAt ?? DateTime.now(),
            }
        }

        if (!functionResult.error) {
            result.invocation.state.messageOptOuts = messageOptOutsAfterStep(
                result.invocation.state.messageOptOuts,
                action.config.template_id,
                functionResult.invocation.state.globals?.inputs
            )
        }

        // Add billable_invocation metric only if the function actually executed (not skipped)
        if (!functionResult.skipped) {
            if (this.isBillable(functionResult)) {
                trackHogFlowBillableInvocation(result, {
                    invocation: functionResult.invocation,
                    billingMetricType: this.hogFlowActionBillingType,
                })

                if (!hogExecutorOptions?.isTest || !hogExecutorOptions.functions) {
                    // actionStepCount holds across a retry of this step but changes on a loop revisit.
                    for (const usageKey of WORKFLOW_USAGE_KEYS[this.hogFlowActionBillingType]) {
                        this.usageReporter?.reportBillableInvocation({
                            teamId: invocation.teamId,
                            usageKey,
                            recordId: `flow:${invocation.id}:${invocation.state.actionStepCount}:${this.hogFlowActionBillingType}`,
                        })
                    }
                }
            }

            // Re-pin the attribution version to the one that actually sent. Live edits reach runs
            // already in flight, so a run that entered on v2 can send its email after v3 is
            // published — and the conversion belongs to the version whose message the person
            // received, which is also the version `email_sent` was counted under. Leaving the
            // run-start stamp here would split a rate across two versions.
            if (this.hogFlowActionBillingType === 'email') {
                result.invocation.state.flowVersion = functionResult.invocation.state.renderedWorkflowVersion
            } else if (this.hogFlowActionBillingType === 'push') {
                result.invocation.state.flowVersion = invocation.hogFlow.version
            }
        }

        let awaitRequest: AwaitRequest | null = null
        if (awaitedStepsEnabled && !functionResult.error) {
            try {
                awaitRequest = parseAwaitRequest(functionResult.execResult)
            } catch (error) {
                // The template asked to wait but the request is unusable. Continue instead of parking
                // on a guess, and say so in the run log.
                result.logs.push({
                    level: 'warn',
                    timestamp: DateTime.now(),
                    message: `${actionIdForLogging(action)} Ignored the template's wait request: ${(error as Error).message}`,
                })
            }
        }
        if (awaitRequest?.settled) {
            const { await: _await, ...dispatch } = functionResult.execResult as Record<string, unknown>
            // Read before sizing, which can drop the warnings themselves.
            logStepWarnings(result, action, awaitRequest.settled)
            // Sized like a woken step's answer, so it fits the variables the run already holds.
            return {
                nextAction: findContinueAction(invocation),
                result: capWorkflowStepResult(
                    { ...dispatch, status: 'completed' },
                    awaitRequest.settled,
                    result.invocation.state.variables ?? {},
                    action.output_variable
                ),
            }
        }
        if (awaitRequest) {
            return this.parkForAwaitedRun(
                invocation,
                action,
                result,
                awaitRequest,
                functionResult.execResult,
                workflowStepDispatchKeyFromInvocation(functionResult.invocation)
            )
        }

        // A failed step keeps its variable untouched: execResult may still hold an earlier fetch response.
        return {
            nextAction: findContinueAction(invocation),
            result: functionResult.error ? undefined : functionResult.execResult,
            error: functionResult.error,
        }
    }

    private isBillable(functionResult: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>): boolean {
        if (this.hogFlowActionBillingType === 'email') {
            return functionResult.emailSendResult?.status === 'accepted'
        }
        return functionResult.deliveredToRecipient !== false
    }

    private parkForAwaitedRun(
        invocation: CyclotronJobInvocationHogFlow,
        action: Action,
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        awaitRequest: AwaitRequest,
        execResult: unknown,
        dispatchKey: string | null
    ): ActionHandlerResult {
        const { await: _await, ...dispatch } = execResult as Record<string, unknown>
        const key =
            dispatchKey ??
            buildWorkflowStepDispatchKey(
                invocation.id,
                action.id,
                invocation.state.actionStepCount,
                invocation.state.rerunAttempts
            )
        const deadline = DateTime.now().plus(awaitRequest.maxWait)
        result.invocation.state.currentAction!.awaitingResume = {
            key,
            deadlineAt: deadline.toISO()!,
            dispatch,
            label: awaitRequest.label,
            parkedAt: DateTime.now().toISO()!,
        }
        // The stored variable only links the task when it holds the whole result, so link it here too.
        const taskToken = aiTaskLogToken(action, dispatch)
        result.logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `${actionIdForLogging(action)} Waiting for the ${awaitRequest.label} to finish (up to ${humanDuration(awaitRequest.maxWait)})${taskToken ? ` ${taskToken}` : ''}`,
        })
        // Stored now so a step that later fails still leaves the ids for `on_error: continue`.
        return { scheduledAt: deadline, result: dispatch }
    }

    private resumeAwaitedStep(
        invocation: CyclotronJobInvocationHogFlow,
        action: Action,
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        awaiting: AwaitingResume
    ): ActionHandlerResult {
        const currentAction = result.invocation.state.currentAction!
        const label = awaiting.label ?? 'run'
        const resume = currentAction.resumeResult
        if (resume?.key === awaiting.key) {
            delete currentAction.awaitingResume
            delete currentAction.resumeResult
            observeAwaitedStepFinished(resume.status, awaiting)
            const payload = capWorkflowStepResult(
                { ...awaiting.dispatch, status: resume.status },
                resume.result ?? {},
                result.invocation.state.variables ?? {},
                action.output_variable
            )
            if (resume.status !== 'completed') {
                const detail = typeof payload.error_message === 'string' ? `: ${payload.error_message}` : ''
                const outcome = resume.status === 'cancelled' ? 'was cancelled' : 'failed'
                return { error: new Error(`The ${label} ${outcome}${detail}`), result: payload }
            }
            result.logs.push({
                level: 'info',
                timestamp: DateTime.now(),
                message: `${actionIdForLogging(action)} The ${label} finished`,
            })
            logStepWarnings(result, action, resume.result)
            return {
                nextAction: findContinueAction(invocation),
                result: payload,
            }
        }
        if (resume) {
            delete currentAction.resumeResult
            counterAwaitedStepStaleResume.inc()
        }
        const deadline = DateTime.fromISO(awaiting.deadlineAt)
        if (DateTime.now() >= deadline) {
            observeAwaitedStepFinished('timed_out', awaiting)
            throw new Error(`Timed out waiting for the ${label} to finish`)
        }
        // Woken early with nothing (clock skew): park again.
        return { scheduledAt: deadline }
    }

    // These checks skip the send before the email service runs, so the email's status is recorded here.
    private recordSkippedEmail(
        invocation: CyclotronJobInvocationHogFunction,
        action: Action,
        reason: EmailSkipReason | 'sandbox_recipient_not_member',
        hogExecutorOptions?: HogExecutorExecuteAsyncOptions
    ): void {
        if (action.type === 'function_email') {
            this.emailStatusService?.queueSkippedSend(invocation, reason, hogExecutorOptions?.isTest ?? false)
        }
    }

    // A send accepted on the test sender only goes to members of the organization, even when its step moved to a
    // verified sender while the run waited. A failed lookup stops the send.
    private async refusedOutsideTestSenderMembers(
        invocation: CyclotronJobInvocationHogFunction,
        action: Action,
        hogExecutorOptions?: HogExecutorExecuteAsyncOptions
    ): Promise<(CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> & { skipped: true }) | null> {
        const email = invocation.state.globals.inputs?.email
        const to = email?.to?.email
        const recipients = [
            ...(typeof to === 'string' && to.trim() ? [to] : []),
            ...extractEmailsFromAddressList(email?.cc),
            ...extractEmailsFromAddressList(email?.bcc),
        ]
        const unique = [...new Set(recipients.map((recipient) => recipient.trim().toLowerCase()))]
        const check = this.options.testSenderMembership
        const membership: TestSenderMembership =
            unique.length && unique.length <= MAX_TEST_SENDER_RECIPIENTS && check
                ? await check(invocation.teamId, unique)
                : 'not_member'
        if (membership === 'member') {
            return null
        }
        if (membership === 'unavailable') {
            throw new Error(
                'Could not check that the recipient is a member of the organization, so the email was not sent'
            )
        }
        const message =
            'Skipping send: the PostHog test sender accepted this email, and a recipient is not a member of the organization.'
        this.recordSkippedEmail(invocation, action, 'sandbox_recipient_not_member', hogExecutorOptions)
        return {
            finished: true,
            skipped: true,
            emailSendResult: { status: 'skipped', reason: message },
            invocation,
            logs: [{ level: 'info', timestamp: DateTime.now(), message }],
            metrics: [],
            capturedPostHogEvents: [],
            warehouseWebhookPayloads: [],
            messageAssets: [],
            conversionWatchers: [],
        }
    }

    private async executeHogFunction(
        invocation: CyclotronJobInvocationHogFlow,
        action: Action,
        hogExecutorOptions?: HogExecutorExecuteAsyncOptions
    ): Promise<
        CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> & {
            skipped?: boolean
            frequencyCapHold?: FrequencyCapHold
        }
    > {
        const hogFunction = await instrumentFn(
            { key: 'hogFlow.action.hogFunction.buildHogFunction', sendException: false },
            () => this.hogFlowFunctionsService.buildHogFunction(invocation.hogFlow, action.config, action.name)
        )
        restoreSavedEmailGuards(hogFunction, invocation.state.currentAction?.hogFunctionState, invocation.state.send)
        const hogFunctionInvocation = await instrumentFn(
            { key: 'hogFlow.action.hogFunction.buildInvocation', sendException: false },
            () =>
                this.hogFlowFunctionsService.buildHogFunctionInvocation(invocation, hogFunction, {
                    event: invocation.state.event,
                    person: invocation.person,
                    groups: invocation.groups,
                    variables: invocation.state.variables,
                })
        )

        if (
            invocation.state.testSenderMembersOnly &&
            !hogExecutorOptions?.isTest &&
            (action.type === 'function_email' ||
                (await this.hogFlowFunctionsService.templateSendsEmail(action.config.template_id)))
        ) {
            const refused = await this.refusedOutsideTestSenderMembers(
                hogFunctionInvocation,
                action,
                hogExecutorOptions
            )
            if (refused) {
                return refused
            }
        }

        const skipReason = await instrumentFn(
            { key: 'hogFlow.action.hogFunction.recipientPreferences', sendException: false },
            () =>
                this.recipientPreferencesService.shouldSkipAction(
                    hogFunctionInvocation,
                    action,
                    invocation.state.messageOptOuts
                )
        )
        if (skipReason) {
            // Suppression and opt-out both short-circuit the send, but a customer reading the run
            // log needs to know which one — the operator response is different (fix the recipient
            // list vs. respect the unsubscribe). `email_suppressed` mirrors the metric name the
            // send-time choke point in email.service.ts emits, so both entry points aggregate.
            const message =
                skipReason === 'suppressed'
                    ? `Skipping send: recipient is on the suppression list.`
                    : `Recipient has opted out, skipping message delivery.`
            const metrics = [
                {
                    team_id: hogFunctionInvocation.teamId,
                    app_source_id: hogFunctionInvocation.parentRunId ?? hogFunctionInvocation.functionId,
                    instance_id: action.id,
                    metric_kind: 'email' as const,
                    metric_name:
                        skipReason === 'suppressed' ? ('email_suppressed' as const) : ('email_opted_out' as const),
                    count: 1,
                },
            ]
            this.recordSkippedEmail(
                hogFunctionInvocation,
                action,
                skipReason === 'suppressed' ? 'recipient_suppressed' : 'recipient_opted_out',
                hogExecutorOptions
            )
            return {
                finished: true,
                skipped: true,
                emailSendResult: action.type === 'function_email' ? { status: 'skipped', reason: message } : undefined,
                invocation: hogFunctionInvocation,
                logs: [{ level: 'info', timestamp: DateTime.now(), message }],
                metrics,
                capturedPostHogEvents: [],
                warehouseWebhookPayloads: [],
                messageAssets: [],
                conversionWatchers: [],
            }
        }

        // Predicted hard bounce (bad syntax / dead domain): skip before the send reaches
        // SES so it never counts against our bounce rate. Runs after the opt-out check so
        // an opted-out recipient never triggers a DNS lookup.
        const emailSkipReason = await instrumentFn(
            { key: 'hogFlow.action.hogFunction.emailValidation', sendException: false },
            () => this.emailValidationService.getSkipReason(hogFunctionInvocation, action)
        )
        if (emailSkipReason) {
            this.recordSkippedEmail(hogFunctionInvocation, action, 'recipient_unreachable', hogExecutorOptions)
            return {
                finished: true,
                skipped: true,
                emailSendResult: { status: 'skipped', reason: emailSkipReason },
                invocation: hogFunctionInvocation,
                logs: [{ level: 'info', timestamp: DateTime.now(), message: emailSkipReason }],
                metrics: [
                    {
                        team_id: hogFunctionInvocation.teamId,
                        app_source_id: hogFunctionInvocation.parentRunId ?? hogFunctionInvocation.functionId,
                        instance_id: action.id,
                        metric_kind: 'email',
                        metric_name: 'email_bounce_prevented',
                        count: 1,
                    },
                ],
                capturedPostHogEvents: [],
                warehouseWebhookPayloads: [],
                messageAssets: [],
                conversionWatchers: [],
            }
        }

        // This check runs last because it also records the send against the cap. If it ran before the
        // opt-out, suppression or bounce checks, a send that one of them skips would still use a slot.
        // A held send that wakes after its hold ended is skipped before the check, so it never claims a slot late.
        const holdExpired = frequencyCapHoldExpired(invocation)
        const frequencyCap =
            hogExecutorOptions?.isTest || holdExpired
                ? ({ capped: false } as const)
                : await this.recipientPreferencesService.checkFrequencyCap(hogFunctionInvocation, action, {
                      // A continuation on the email queue carries a pending send that a hold would drop, so it skips as before.
                      canHold: !invocation.state.currentAction?.hogFunctionState,
                      deadlineAt: invocation.state.currentAction?.frequencyCapHoldDeadlineAt,
                  })
        if (holdExpired || frequencyCap.capped) {
            const hold = frequencyCap.capped ? frequencyCapHold(invocation, frequencyCap) : null
            if (hold) {
                return {
                    finished: false,
                    invocation: hogFunctionInvocation,
                    frequencyCapHold: hold,
                    logs: [
                        {
                            level: 'info',
                            timestamp: DateTime.now(),
                            // Worded apart from the skip line, which the metrics drill-down finds by 'reached the frequency cap'.
                            message: `Holding send until ${hold.until.toUTC().toISO()}: the recipient is at the frequency cap.`,
                        },
                    ],
                    // Counted once per held send, not on every wake that finds the cap still full.
                    metrics: hold.firstHold
                        ? [
                              {
                                  team_id: hogFunctionInvocation.teamId,
                                  app_source_id: hogFunctionInvocation.parentRunId ?? hogFunctionInvocation.functionId,
                                  instance_id: action.id,
                                  metric_kind: 'other',
                                  metric_name: 'message_frequency_cap_held',
                                  count: 1,
                              },
                          ]
                        : [],
                    capturedPostHogEvents: [],
                    warehouseWebhookPayloads: [],
                    messageAssets: [],
                    conversionWatchers: [],
                }
            }
            this.recordSkippedEmail(hogFunctionInvocation, action, 'frequency_capped', hogExecutorOptions)
            return {
                finished: true,
                skipped: true,
                invocation: hogFunctionInvocation,
                logs: [
                    {
                        level: 'info',
                        timestamp: DateTime.now(),
                        message: invocation.state.currentAction?.frequencyCapHoldDeadlineAt
                            ? 'Skipping send: recipient reached the frequency cap, and no slot opened before the hold ended.'
                            : 'Skipping send: recipient reached the frequency cap.',
                    },
                ],
                metrics: [
                    {
                        team_id: hogFunctionInvocation.teamId,
                        app_source_id: hogFunctionInvocation.parentRunId ?? hogFunctionInvocation.functionId,
                        instance_id: action.id,
                        metric_kind: 'other',
                        metric_name: 'message_frequency_capped',
                        count: 1,
                    },
                ],
                capturedPostHogEvents: [],
                warehouseWebhookPayloads: [],
                messageAssets: [],
                conversionWatchers: [],
            }
        }

        return instrumentFn({ key: 'hogFlow.action.hogFunction.executeWithAsyncFunctions', sendException: false }, () =>
            this.hogFlowFunctionsService.executeWithAsyncFunctions(hogFunctionInvocation, hogExecutorOptions)
        )
    }
}

// Re-running is safe: nothing is sent or counted against a cap before the inputs render.
function retryOrFailRenderTimeout(
    invocation: CyclotronJobInvocationHogFlow,
    action: Action,
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
    error: unknown
): ActionHandlerResult {
    const currentAction = invocation.state.currentAction
    const failedAttempts = (currentAction?.renderTimeoutAttempts ?? 0) + 1
    const retryDelaySeconds = RENDER_TIMEOUT_RETRY_DELAYS_SECONDS[failedAttempts - 1]

    if (currentAction && retryDelaySeconds !== undefined) {
        currentAction.renderTimeoutAttempts = failedAttempts
        counterHogflowRenderTimeout.labels('retried').inc()
        result.logs.push({
            level: 'warn',
            timestamp: DateTime.now(),
            message: `${actionIdForLogging(action)} ${(error as Error).message}. Retrying in ${retryDelaySeconds}s`,
        })
        return { scheduledAt: DateTime.now().plus({ seconds: retryDelaySeconds }) }
    }

    counterHogflowRenderTimeout.labels('failed').inc()
    throw error
}

type FrequencyCapHold = { until: DateTime; deadlineAt: string; line: FrequencyCapLine; firstHold: boolean }

// Up to a minute past the slot, so a worker whose clock runs behind still finds the slot free when it wakes.
const FREQUENCY_CAP_HOLD_JITTER_MS = 60_000
function frequencyCapHoldExpired(invocation: CyclotronJobInvocationHogFlow): boolean {
    const currentAction = invocation.state.currentAction
    // A continuation on the email queue already claimed its slot before the deadline, so the email queue
    // delaying it past the deadline must not drop it.
    if (!currentAction?.frequencyCapHoldDeadlineAt || currentAction.hogFunctionState) {
        return false
    }
    return DateTime.now() >= DateTime.fromISO(currentAction.frequencyCapHoldDeadlineAt)
}

/** When the send is in the line of held sends, returns when to check the cap again. */
function frequencyCapHold(
    invocation: CyclotronJobInvocationHogFlow,
    cap: Extract<FrequencyCapCheck, { capped: true }>
): FrequencyCapHold | null {
    if (!cap.hold) {
        return null
    }
    // Wake after the slot frees but before the deadline, which the next wake enforces strictly.
    const jitterMs = Math.min(
        Math.floor(Math.random() * FREQUENCY_CAP_HOLD_JITTER_MS),
        Math.floor((cap.hold.deadlineAt - cap.nextSlotAt) / 2)
    )
    const until = DateTime.max(DateTime.now(), DateTime.fromMillis(cap.nextSlotAt + jitterMs))
    return {
        until,
        deadlineAt: DateTime.fromMillis(cap.hold.deadlineAt).toISO()!,
        line: cap.hold.line,
        firstHold: !invocation.state.currentAction?.frequencyCapHoldDeadlineAt,
    }
}
