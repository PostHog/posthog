import { get } from 'lodash'
import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { HogFlow, HogFlowAction, isRowScopedTrigger } from '~/cdp/schema/hogflow'
import { logger } from '~/common/utils/logger'
import { UUIDT } from '~/common/utils/utils'

import {
    ConversionWatcherRow,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationResult,
    HogFunctionCapturedEvent,
    HogFunctionFilterGlobals,
    HogFunctionInvocationGlobals,
    InvocationBuildFailure,
    LogEntry,
    LogEntryLevel,
    MessageAssetRow,
    MinimalAppMetric,
    MinimalLogEntry,
    WarehouseWebhookPayload,
    isEmailQueue,
} from '../../types'
import { convertToHogFunctionFilterGlobal, filterFunctionInstrumented } from '../../utils/hog-function-filtering'
import { createInvocationResult } from '../../utils/invocation-utils'
import {
    COHORT_MEMBERSHIP_CHANGED_EVENT,
    COHORT_MEMBERSHIP_VERSION_PROPERTY,
    CohortMembershipRepository,
    StoredCohortMembership,
} from '../cohorts/cohort-membership-repository'
import { HogExecutorExecuteAsyncOptions } from '../hog-executor-async.service'
import { EmailStatusService } from '../messaging/email-status.service'
import { EmailValidationService } from '../messaging/email-validation.service'
import { RecipientPreferencesService } from '../messaging/recipient-preferences.service'
import { CdpUsageReporterService } from '../usage/cdp-usage-reporter.service'
import { ActionHandler } from './actions/action.interface'
import { ConditionalBranchHandler, counterHogflowCohortLookupFailure } from './actions/conditional_branch'
import { DelayHandler } from './actions/delay'
import {
    SANDBOX_QUEUE,
    SandboxEmailActionHandler,
    SandboxEmailStep,
    SandboxEmailTestClient,
    sendsOnSandboxSender,
} from './actions/email_sandbox'
import { ExitHandler } from './actions/exit.handler'
import { HogFunctionHandler } from './actions/hog_function'
import { RandomCohortBranchHandler } from './actions/random_cohort_branch'
import { SlackAppLookup, TriggerHandler } from './actions/trigger.handler'
import { WaitUntilTimeWindowHandler } from './actions/wait_until_time_window'
import { buildConversionWatcher, runStartedAt } from './conversion-watcher'
import { HogFlowDuplicateObserverService } from './hogflow-duplicate-observer.service'
import { HogFlowFunctionsService } from './hogflow-functions.service'
import { hasSensitiveMessageStep } from './hogflow-sensitivity'
import {
    WorkflowChangedError,
    actionIdForLogging,
    aiTaskLogToken,
    canSendEmail,
    ensureCurrentAction,
    findContinueAction,
    shouldSkipAction,
    trackE2eLag,
} from './hogflow-utils'

export const MAX_ACTION_STEPS_HARD_LIMIT = 1000

const counterRedirectApplied = new Counter({
    name: 'cdp_hogflow_redirect_applied',
    help: 'A run parked on a deleted step was redirected to its surviving successor',
})
const counterRedirectTargetMissing = new Counter({
    name: 'cdp_hogflow_redirect_target_missing',
    help: 'A redirect map entry pointed at an action missing from the live graph',
})

const TRIGGER_MISMATCH_EXITS: ReadonlySet<string> = new Set([
    'exit_on_trigger_not_matched',
    'exit_on_trigger_not_matched_or_conversion',
])

const PER_SEND_METADATA_KEYS = [
    'teamCapped',
    'teamCappedAt',
    'suppressionLookupAttempts',
    'attachmentLoadRetries',
    'ownershipCheckRetries',
    'teamBudgetClaimed',
    'workflowRateClaimed',
] as const

const SEND_WITH_FILES_METADATA_KEYS = ['attachmentDueAt', 'attachmentDeferrals'] as const

function withoutMetadata(
    metadata: CyclotronJobInvocationHogFlow['queueMetadata'],
    keys: readonly string[]
): CyclotronJobInvocationHogFlow['queueMetadata'] {
    if (!metadata || !keys.some((key) => key in metadata)) {
        return metadata
    }
    return Object.fromEntries(Object.entries(metadata).filter(([key]) => !keys.includes(key)))
}

function dropErrorContinuedPast(result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>): void {
    if (!result.finished) {
        result.error = undefined
    }
}

export function createHogFlowInvocation(
    globals: HogFunctionInvocationGlobals,
    hogFlow: HogFlow,
    filterGlobals: HogFunctionFilterGlobals
): CyclotronJobInvocationHogFlow {
    const defaultVariables =
        hogFlow.variables?.reduce(
            (acc, variable) => {
                acc[variable.key] = variable.default || null
                return acc
            },
            {} as Record<string, any>
        ) || {}

    const mergedVariables = {
        ...defaultVariables,
        ...(globals.variables || {}),
    }

    return {
        id: new UUIDT().toString(),
        state: {
            event: globals.event,
            actionStepCount: 0,
            customerTaskIdempotencyVersion: 1,
            variables: mergedVariables,
            flowVersion: hogFlow.version,
            ...(hasSensitiveMessageStep(hogFlow) ? { sensitive: true } : {}),
        },
        teamId: hogFlow.team_id,
        functionId: hogFlow.id,
        hogFlow,
        person: globals.person,
        groups: globals.groups,
        filterGlobals,
        queue: 'hogflow',
        queuePriority: 1,
    }
}

export class HogFlowExecutorService {
    private readonly actionHandlers: Record<HogFlowAction['type'], ActionHandler>
    private readonly duplicateObserver: HogFlowDuplicateObserverService | null
    private readonly hogFlowFunctionsService: HogFlowFunctionsService
    private readonly cohortMembershipRepository: CohortMembershipRepository

    constructor(
        hogFlowFunctionsService: HogFlowFunctionsService,
        recipientPreferencesService: RecipientPreferencesService,
        emailValidationService: EmailValidationService,
        cohortMembershipRepository: CohortMembershipRepository,
        integrationManager: SlackAppLookup,
        emailStatusService: EmailStatusService | null,
        duplicateObserver?: HogFlowDuplicateObserverService,
        usageReporter?: CdpUsageReporterService,
        options: {
            awaitedStepsEnabled?: boolean
            sandboxEmail?: {
                enabled: boolean
                send?: SandboxEmailStep | null
                testClient?: SandboxEmailTestClient | null
            }
        } = {}
    ) {
        this.hogFlowFunctionsService = hogFlowFunctionsService
        this.cohortMembershipRepository = cohortMembershipRepository
        this.duplicateObserver = duplicateObserver ?? null
        const hogFunctionHandler = new HogFunctionHandler(
            hogFlowFunctionsService,
            recipientPreferencesService,
            emailValidationService,
            'fetch',
            null,
            usageReporter,
            options
        )
        const hogFunctionEmailHandler = new HogFunctionHandler(
            hogFlowFunctionsService,
            recipientPreferencesService,
            emailValidationService,
            'email',
            emailStatusService,
            usageReporter
        )
        const hogFunctionSmsHandler = new HogFunctionHandler(
            hogFlowFunctionsService,
            recipientPreferencesService,
            emailValidationService,
            'sms',
            null,
            usageReporter,
            options
        )
        const hogFunctionPushHandler = new HogFunctionHandler(
            hogFlowFunctionsService,
            recipientPreferencesService,
            emailValidationService,
            'push',
            null,
            usageReporter
        )

        this.actionHandlers = {
            trigger: new TriggerHandler(integrationManager),
            conditional_branch: new ConditionalBranchHandler(cohortMembershipRepository),
            wait_until_condition: new ConditionalBranchHandler(cohortMembershipRepository),
            delay: new DelayHandler(),
            wait_until_time_window: new WaitUntilTimeWindowHandler(),
            random_cohort_branch: new RandomCohortBranchHandler(),
            function: hogFunctionHandler,
            function_sms: hogFunctionSmsHandler,
            function_push: hogFunctionPushHandler,
            function_email: hogFunctionEmailHandler,
            email_sandbox: new SandboxEmailActionHandler(
                { enabled: options.sandboxEmail?.enabled ?? false },
                options.sandboxEmail?.send ?? null,
                options.sandboxEmail?.testClient ?? null,
                emailStatusService
            ),
            exit: new ExitHandler(),
        }
    }

    async getSensitiveValues(hogFlow: HogFlow): Promise<string[]> {
        return this.hogFlowFunctionsService.getSensitiveValues(hogFlow)
    }

    async buildHogFlowInvocations(
        hogFlows: HogFlow[],
        triggerGlobals: HogFunctionInvocationGlobals
    ): Promise<{
        invocations: CyclotronJobInvocationHogFlow[]
        metrics: MinimalAppMetric[]
        logs: LogEntry[]
        buildFailures: InvocationBuildFailure[]
    }> {
        const metrics: MinimalAppMetric[] = []
        const logs: LogEntry[] = []
        const invocations: CyclotronJobInvocationHogFlow[] = []
        const buildFailures: InvocationBuildFailure[] = []

        const filterGlobals = convertToHogFunctionFilterGlobal(triggerGlobals)

        for (const hogFlow of hogFlows) {
            const trigger = hogFlow.trigger

            if (trigger.type === 'cohort') {
                const invocation = createHogFlowInvocation(triggerGlobals, hogFlow, filterGlobals)
                invocation.state.personId = triggerGlobals.person?.id
                invocations.push(invocation)
                continue
            }

            if (trigger.type !== 'event' && !isRowScopedTrigger(trigger)) {
                continue
            }

            const filterResults = await filterFunctionInstrumented({
                fn: hogFlow,
                filters: trigger.filters,
                filterGlobals,
                caller: 'build_hogflow_invocations',
            })

            metrics.push(
                ...filterResults.metrics.map((metric) => ({
                    ...metric,
                    app_source_version: { id: hogFlow.id, version: hogFlow.version },
                }))
            )
            logs.push(...filterResults.logs)

            if (filterResults.error !== undefined) {
                buildFailures.push({
                    sourceId: hogFlow.id,
                    sourceKind: 'hog_flow',
                    step: 'filter',
                    error: String(filterResults.error),
                })
            }

            if (!filterResults.match) {
                continue
            }

            const invocation = createHogFlowInvocation(triggerGlobals, hogFlow, filterGlobals)
            invocations.push(invocation)
        }

        return {
            invocations,
            metrics,
            logs,
            buildFailures,
        }
    }

    private async observeDuplicateInvocation(
        invocation: CyclotronJobInvocationHogFlow,
        currentAction: HogFlowAction
    ): Promise<void> {
        await this.duplicateObserver?.observe(invocation, currentAction)
    }

    async execute(
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> {
        let result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> | null = null
        const metrics: MinimalAppMetric[] = []
        const logs: MinimalLogEntry[] = []
        const capturedPostHogEvents: HogFunctionCapturedEvent[] = []
        const warehouseWebhookPayloads: WarehouseWebhookPayload[] = []
        const messageAssets: MessageAssetRow[] = []
        const conversionWatchers: ConversionWatcherRow[] = []

        if (hasSensitiveMessageStep(invocation.hogFlow)) {
            invocation.state.sensitive = true
        }

        const watcher = buildConversionWatcher(invocation)
        const enrollmentConversion = watcher ? await this.conversionAtEnrollment(invocation) : null

        const earlyExitResult = await this.shouldExitEarly(invocation)
        if (earlyExitResult) {
            this.recordEnrollment(
                enrollmentConversion,
                watcher,
                earlyExitResult.metrics,
                earlyExitResult.capturedPostHogEvents,
                earlyExitResult.conversionWatchers
            )
            return earlyExitResult
        }
        this.recordEnrollment(enrollmentConversion, watcher, metrics, capturedPostHogEvents, conversionWatchers)

        if (!invocation.state.currentAction?.routingOnlyReschedule) {
            logs.push(this.logExecutionTriggerInfo(invocation))
        }

        const runsOneActionOnly = invocation.queue === SANDBOX_QUEUE

        while (!result || !result.finished) {
            const nextInvocation: CyclotronJobInvocationHogFlow = result?.invocation ?? invocation

            result = await this.executeCurrentAction(nextInvocation)

            if (result.finished) {
                if (result.error) {
                    this.log(result, 'error', this.logExecutionErrorInfo(result, result.error))
                } else {
                    this.log(result, 'info', `Workflow completed`)
                }

                trackE2eLag(result)
            }

            logs.push(...result.logs)
            metrics.push(...result.metrics)
            capturedPostHogEvents.push(...result.capturedPostHogEvents)
            warehouseWebhookPayloads.push(...result.warehouseWebhookPayloads)
            messageAssets.push(...result.messageAssets)
            conversionWatchers.push(...result.conversionWatchers)

            if (runsOneActionOnly) {
                dropErrorContinuedPast(result)
                break
            }
            if (this.shouldEndHogFlowExecution(result, logs)) {
                break
            }
        }

        result.logs = logs
        result.metrics = metrics
        result.capturedPostHogEvents = capturedPostHogEvents
        result.warehouseWebhookPayloads = warehouseWebhookPayloads
        result.messageAssets = messageAssets
        result.conversionWatchers = conversionWatchers

        return result
    }

    private async conversionAtEnrollment(
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<{ metrics: MinimalAppMetric[]; event: HogFunctionCapturedEvent | null } | null> {
        const { hogFlow } = invocation
        if (!invocation.person || !hogFlow.conversion?.filters?.length || !hogFlow.conversion.bytecode?.length) {
            return null
        }
        const filterResult = await filterFunctionInstrumented({
            fn: hogFlow,
            filters: { bytecode: hogFlow.conversion.bytecode, properties: hogFlow.conversion.filters },
            filterGlobals: invocation.filterGlobals,
            caller: 'hogflow_conversion',
        })
        if (!filterResult.match) {
            return null
        }
        const distinctId = invocation.state.event?.distinct_id
        const metric: MinimalAppMetric = {
            team_id: hogFlow.team_id,
            app_source_id: invocation.parentRunId ?? hogFlow.id,
            instance_id: hogFlow.id,
            metric_kind: 'other',
            metric_name: 'conversion',
            count: 1,
        }
        return {
            metrics: [metric, { ...metric, metric_name: 'conversion_by_start', timestamp: runStartedAt(invocation) }],
            event: distinctId
                ? {
                      team_id: hogFlow.team_id,
                      event: '$workflows_conversion',
                      distinct_id: distinctId,
                      timestamp: new Date().toISOString(),
                      properties: {
                          $workflow_id: hogFlow.id,
                          $workflow_run_id: invocation.id,
                          $workflow_version: invocation.state.flowVersion ?? hogFlow.version,
                          $workflow_conversion_type: 'property',
                      },
                  }
                : null,
        }
    }

    private recordEnrollment(
        enrollmentConversion: { metrics: MinimalAppMetric[]; event: HogFunctionCapturedEvent | null } | null,
        watcher: ConversionWatcherRow | null,
        metrics: MinimalAppMetric[],
        capturedPostHogEvents: HogFunctionCapturedEvent[],
        conversionWatchers: ConversionWatcherRow[]
    ): void {
        if (enrollmentConversion) {
            metrics.push(...enrollmentConversion.metrics)
            if (enrollmentConversion.event) {
                capturedPostHogEvents.push(enrollmentConversion.event)
            }
            return
        }
        if (watcher) {
            conversionWatchers.push(watcher)
        }
    }

    private shouldEndHogFlowExecution(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        logs: MinimalLogEntry[]
    ): boolean {
        const finishedWithoutError = result.finished && !result.error
        const delayScheduled = Boolean(result.invocation.queueScheduledAt)

        let shouldAbortAfterError = false
        if (result.error) {
            const lastExecutedActionId = result.invocation.state.currentAction?.id
            const lastExecutedAction = result.invocation.hogFlow.actions.find((a) => a.id === lastExecutedActionId)

            if (lastExecutedAction?.on_error === 'abort') {
                shouldAbortAfterError = true
                logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: `Workflow is aborting due to ${actionIdForLogging(lastExecutedAction)} error handling setting being set to abort on error`,
                })
            } else if (result.invocation.state.currentAction?.delayUntilUnresolved) {
                shouldAbortAfterError = true
                logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: `Workflow is aborting because ${
                        lastExecutedAction ? actionIdForLogging(lastExecutedAction) : lastExecutedActionId
                    } could not work out the date to wait for`,
                })
            } else if (result.invocation.state.currentAction?.cohortLookupFailed) {
                shouldAbortAfterError = true
                logs.push({
                    level: 'info',
                    timestamp: DateTime.now(),
                    message: `Workflow is aborting because ${
                        lastExecutedAction ? actionIdForLogging(lastExecutedAction) : lastExecutedActionId
                    } could not look up cohort membership`,
                })
            }
        }

        return finishedWithoutError || delayScheduled || shouldAbortAfterError
    }

    private async matchesCohortTrigger(
        invocation: CyclotronJobInvocationHogFlow,
        trigger: { cohort_id: number; transition: 'entered' | 'left' }
    ): Promise<boolean | undefined> {
        const personUuid = invocation.person?.id ?? invocation.state.personId
        if (!personUuid) {
            return undefined
        }
        const enrolledBy = invocation.state.event?.properties
        const enrolledByThisTrigger =
            invocation.state.event?.event === COHORT_MEMBERSHIP_CHANGED_EVENT &&
            enrolledBy?.cohort_id === trigger.cohort_id &&
            enrolledBy?.status === trigger.transition
        const triggerVersion = enrolledByThisTrigger ? enrolledBy?.[COHORT_MEMBERSHIP_VERSION_PROPERTY] : undefined
        let membership: StoredCohortMembership | null
        try {
            membership = await this.cohortMembershipRepository.getCohortMembership(
                invocation.hogFlow.team_id,
                personUuid,
                trigger.cohort_id,
                typeof triggerVersion === 'string' ? triggerVersion : undefined
            )
        } catch (error) {
            counterHogflowCohortLookupFailure.labels({ outcome: 'exit_check_skipped' }).inc()
            logger.warn('HogFlowExecutorService: cohort membership lookup failed during the exit check', {
                hogFlowId: invocation.hogFlow.id,
                error: String(error),
            })
            return undefined
        }

        const inCohort = membership?.inCohort ?? null
        const rowMatches = trigger.transition === 'entered' ? inCohort === true : inCohort === false
        const caughtUp =
            !enrolledByThisTrigger ||
            invocation.state.cohortTriggerConfirmed === true ||
            (membership?.caughtUp ?? rowMatches)
        if (!caughtUp) {
            return undefined
        }
        invocation.state.cohortTriggerConfirmed = true
        return trigger.transition === 'entered' ? inCohort === true : inCohort !== true
    }

    private async shouldExitEarly(
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> | null> {
        let earlyExitResult: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> | null = null

        const { hogFlow, person } = invocation
        let shouldExit = false
        let exitReason = ''

        let triggerMatch: boolean | undefined = undefined
        let conversionMatch: boolean | undefined = undefined

        if (hogFlow.trigger.type === 'event' && hogFlow.trigger.filters && person) {
            const filterResult = await filterFunctionInstrumented({
                fn: hogFlow,
                filters: hogFlow.trigger.filters,
                filterGlobals: invocation.filterGlobals,
                caller: 'hogflow_exit_condition',
            })
            triggerMatch = filterResult.match
        }
        if (hogFlow.trigger.type === 'cohort' && TRIGGER_MISMATCH_EXITS.has(hogFlow.exit_condition)) {
            triggerMatch = await this.matchesCohortTrigger(invocation, hogFlow.trigger)
        }
        if (hogFlow.conversion?.filters?.length && person) {
            if (hogFlow.conversion.bytecode?.length) {
                const filterResult = await filterFunctionInstrumented({
                    caller: 'hogflow_exit_condition',
                    fn: hogFlow,
                    filters: {
                        bytecode: hogFlow.conversion.bytecode || [],
                        properties: hogFlow.conversion.filters || [],
                    },
                    filterGlobals: invocation.filterGlobals,
                })
                conversionMatch = filterResult.match
            } else {
                logger.error(
                    'HogFlowExecutorService: Conversion filters are set but no bytecode is provided. This means we cannot evaluate the conversion filters to determine if we should exit the flow.',
                    { hogFlowId: hogFlow.id }
                )
            }
        }
        if (invocation.state.conversionMatched) {
            conversionMatch = true
            invocation.state.conversionMatched = false
        }

        switch (hogFlow.exit_condition) {
            case 'exit_on_trigger_not_matched':
                if (triggerMatch === false) {
                    shouldExit = true
                    exitReason = `[Person:${invocation.person?.id ?? 'unknown'}|${invocation.person?.name ?? 'unknown'}] no longer matches trigger filters`
                }
                break
            case 'exit_on_conversion':
                if (conversionMatch === true) {
                    shouldExit = true
                    exitReason = `[Person:${invocation.person?.id ?? 'unknown'}|${invocation.person?.name ?? 'unknown'}] matches conversion filters`
                }
                break
            case 'exit_on_trigger_not_matched_or_conversion':
                if (triggerMatch === false || conversionMatch === true) {
                    shouldExit = true
                    exitReason =
                        triggerMatch === false
                            ? `[Person:${invocation.person?.id ?? 'unknown'}|${invocation.person?.name ?? 'unknown'}] no longer matches trigger filters`
                            : `[Person:${invocation.person?.id ?? 'unknown'}|${invocation.person?.name ?? 'unknown'}] matches conversion filters`
                }
                break
            case 'exit_only_at_end':
                break
        }

        if (shouldExit && hogFlow.trigger.type === 'cohort' && triggerMatch === false) {
            const movement = hogFlow.trigger.transition === 'entered' ? 'left' : 'rejoined'
            exitReason = `[Person:${invocation.person?.id ?? 'unknown'}|${invocation.person?.name ?? 'unknown'}] ${movement} cohort ${hogFlow.trigger.cohort_id}`
        }

        if (shouldExit) {
            earlyExitResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation)
            earlyExitResult.finished = true
            earlyExitResult.logs.push({
                level: 'info',
                timestamp: DateTime.now(),
                message: `Workflow exited early due to exit condition: ${hogFlow.exit_condition} (${exitReason})`,
            })
            earlyExitResult.metrics.push({
                team_id: hogFlow.team_id,
                app_source_id: invocation.parentRunId ?? hogFlow.id,
                instance_id: invocation.state?.currentAction?.id || 'exit_condition',
                metric_kind: 'other',
                metric_name: 'early_exit',
                count: 1,
            })
        }

        return earlyExitResult
    }

    public async executeCurrentAction(
        invocation: CyclotronJobInvocationHogFlow,
        options?: {
            hogExecutorOptions?: HogExecutorExecuteAsyncOptions
        }
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>> {
        const result = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {
            queuePriority: invocation.queuePriority,
            queueMetadata: isEmailQueue(invocation.queue)
                ? withoutMetadata(invocation.queueMetadata, PER_SEND_METADATA_KEYS)
                : undefined,
        })
        result.finished = false

        try {
            const currentAction = ensureCurrentAction(invocation)

            if (await shouldSkipAction(invocation, currentAction)) {
                this.logAction(result, currentAction, 'info', `Skipped due to filter conditions`)
                this.goToNextAction(result, currentAction, findContinueAction(invocation), 'filtered')

                return result
            }

            await this.observeDuplicateInvocation(invocation, currentAction)

            if (invocation.state.currentAction?.routingOnlyReschedule) {
                invocation.state.currentAction.routingOnlyReschedule = false
            } else {
                result.logs.push({
                    level: 'debug',
                    message: `Executing action ${actionIdForLogging(currentAction)}`,
                    timestamp: DateTime.now(),
                })
            }
            logger.debug('🦔', `[HogFlowActionRunner] Running action ${currentAction.type}`, {
                hogFlowId: invocation.hogFlow.id,
                invocationId: invocation.id,
                actionId: currentAction.id,
                actionType: currentAction.type,
            })

            const handler =
                this.actionHandlers[
                    sendsOnSandboxSender(invocation, currentAction) ? 'email_sandbox' : currentAction.type
                ]
            if (!handler) {
                throw new Error(`Action type '${currentAction.type}' not supported`)
            }

            try {
                const handlerResult = await handler.execute({
                    invocation,
                    action: currentAction,
                    result,
                    hogExecutorOptions: options?.hogExecutorOptions,
                })

                if (handlerResult.result) {
                    this.trackActionResult(result, currentAction, handlerResult.result)
                    result.execResult = handlerResult.result
                }

                if (handlerResult.error) {
                    throw handlerResult.error instanceof Error ? handlerResult.error : new Error(handlerResult.error)
                }

                if (handlerResult.finished) {
                    result.finished = true
                    result.skipped = handlerResult.skipped
                    this.trackActionMetric(result, currentAction, handlerResult.skipped ? 'filtered' : 'succeeded')
                }

                if (handlerResult.scheduledAt) {
                    this.scheduleInvocation(result, handlerResult.scheduledAt)
                }

                if (handlerResult.nextAction) {
                    this.goToNextAction(result, currentAction, handlerResult.nextAction, 'succeeded')
                }
            } catch (err) {
                if (!this.isLiveEditWorkflowChange(err, invocation)) {
                    this.logAction(result, currentAction, 'error', `Errored: ${String(err)}`)
                    this.trackActionMetric(result, currentAction, 'failed')
                }

                throw err
            }
        } catch (err) {
            if (this.isLiveEditWorkflowChange(err, invocation)) {
                if (this.maybeRedirectDeletedAction(result, invocation)) {
                    return result
                }
                result.finished = true
                this.log(
                    result,
                    'info',
                    `Workflow exited: the workflow was edited and this run's current step no longer exists (${err.message})`
                )
                result.metrics.push({
                    team_id: invocation.hogFlow.team_id,
                    app_source_id: invocation.parentRunId ?? invocation.hogFlow.id,
                    instance_id: invocation.state.currentAction?.id,
                    metric_kind: 'other',
                    metric_name: 'exited_workflow_changed',
                    count: 1,
                })

                return result
            }

            result.error = err.message
            result.finished = true

            this.maybeContinueToNextActionOnError(result)

            logger.error(
                '🦔',
                `[HogFlowExecutor] Error executing hog flow ${invocation.hogFlow.id} - ${invocation.hogFlow.name}. Event: '${invocation.state.event?.url}'`,
                err
            )
        }

        return result
    }

    private maybeRedirectDeletedAction(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        invocation: CyclotronJobInvocationHogFlow
    ): boolean {
        const deletedActionId = invocation.state.currentAction?.id
        const redirectId = deletedActionId ? invocation.hogFlow.action_redirects?.[deletedActionId] : undefined
        if (!deletedActionId || !redirectId) {
            return false
        }

        const target = invocation.hogFlow.actions.find((action) => action.id === redirectId)
        if (!target) {
            counterRedirectTargetMissing.inc()
            logger.warn('[HogFlowExecutor] Redirect target missing from live graph', {
                hogFlowId: invocation.hogFlow.id,
                deletedActionId,
                redirectId,
            })
            return false
        }

        result.finished = false
        result.invocation.state.actionStepCount++
        result.invocation.state.currentAction = {
            id: target.id,
            startedAtTimestamp: DateTime.now().toMillis(),
        }
        this.log(
            result,
            'info',
            `Workflow was edited and this run's current step was removed - continuing at ${actionIdForLogging(target)}`
        )
        result.metrics.push({
            team_id: invocation.hogFlow.team_id,
            app_source_id: invocation.parentRunId ?? invocation.hogFlow.id,
            instance_id: deletedActionId,
            metric_kind: 'other',
            metric_name: 'redirected_workflow_changed',
            count: 1,
        })
        counterRedirectApplied.inc()

        return true
    }

    private isLiveEditWorkflowChange(err: unknown, invocation: CyclotronJobInvocationHogFlow): boolean {
        if (!(err instanceof WorkflowChangedError)) {
            return false
        }
        const stepStartedAt = invocation.state.currentAction?.startedAtTimestamp
        const updatedAt = invocation.hogFlow.updated_at ? new Date(invocation.hogFlow.updated_at).getTime() : null
        return Boolean(stepStartedAt && updatedAt && updatedAt > stepStartedAt)
    }

    private goToNextAction(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        currentAction: HogFlowAction,
        nextAction: HogFlowAction,
        reason: 'filtered' | 'failed' | 'succeeded'
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> {
        result.finished = false

        result.invocation.state.actionStepCount++
        if (canSendEmail(currentAction)) {
            result.invocation.queueMetadata = withoutMetadata(
                result.invocation.queueMetadata,
                SEND_WITH_FILES_METADATA_KEYS
            )
        }
        result.invocation.state.currentAction = {
            id: nextAction.id,
            startedAtTimestamp: DateTime.now().toMillis(),
        }

        result.logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: `Workflow moved to action ${actionIdForLogging(nextAction)}`,
        })

        this.trackActionMetric(result, currentAction, reason)

        return result
    }

    private maybeContinueToNextActionOnError(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
    ): void {
        try {
            const { invocation } = result
            if (
                invocation.state.currentAction?.delayUntilUnresolved ||
                invocation.state.currentAction?.cohortLookupFailed
            ) {
                return
            }
            const currentAction = ensureCurrentAction(invocation)
            if (currentAction?.on_error !== 'abort') {
                const nextAction = findContinueAction(invocation)
                if (nextAction) {
                    this.logAction(
                        result,
                        currentAction,
                        'info',
                        `Continuing to next action ${actionIdForLogging(nextAction)} despite error due to error handling setting being set to continue on error`
                    )

                    this.goToNextAction(result, currentAction, nextAction, 'succeeded')
                }
            }
        } catch (err) {
            logger.error('Error trying to continue to next action on error', { error: err })
        }
    }

    private scheduleInvocation(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        scheduledAt: DateTime
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> {
        result.invocation.queueScheduledAt = scheduledAt
        result.finished = false
        if (!result.invocation.state.currentAction?.routingOnlyReschedule) {
            result.logs.push({
                level: 'info',
                timestamp: DateTime.now(),
                message: `Workflow will pause until ${scheduledAt.toUTC().toISO()}`,
            })
        }

        return result
    }

    private logAction(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        action: HogFlowAction,
        level: LogEntryLevel,
        message: string
    ): void {
        this.log(result, level, `${actionIdForLogging(action)} ${message}`)
    }

    private log(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        level: LogEntryLevel,
        message: string
    ): void {
        result.logs.push({
            level,
            timestamp: DateTime.now(),
            message,
        })
    }

    private trackActionMetric(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        action: HogFlowAction,
        metricName: 'failed' | 'succeeded' | 'filtered'
    ): void {
        result.metrics.push({
            team_id: result.invocation.hogFlow.team_id,
            app_source_id: result.invocation.parentRunId ?? result.invocation.hogFlow.id,
            instance_id: action.id,
            metric_kind: metricName === 'failed' ? 'failure' : metricName === 'succeeded' ? 'success' : 'other',
            metric_name: metricName,
            count: 1,
        })
    }

    private trackActionResult(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        action: HogFlowAction,
        actionResult: unknown
    ): void {
        const outputVars = Array.isArray(action.output_variable)
            ? action.output_variable
            : action.output_variable
              ? [action.output_variable]
              : []

        if (outputVars.length === 0) {
            return
        }

        if (!actionResult) {
            this.log(
                result,
                'warn',
                `An output variable was specified for [Action:${action.id}], but no output was returned.`
            )
            return
        }

        if (!result.invocation.state.variables) {
            result.invocation.state.variables = {}
        }

        const allStoredKeys: string[] = []

        for (const outputVar of outputVars) {
            if (!outputVar.key) {
                continue
            }

            const resolvedResult = outputVar.result_path ? get(actionResult, outputVar.result_path) : actionResult

            if (
                outputVar.spread &&
                typeof resolvedResult === 'object' &&
                resolvedResult !== null &&
                !Array.isArray(resolvedResult)
            ) {
                const prefix = outputVar.key
                for (const [prop, value] of Object.entries(resolvedResult)) {
                    const spreadKey = `${prefix}_${prop}`
                    result.invocation.state.variables[spreadKey] = value
                    allStoredKeys.push(spreadKey)
                }
            } else {
                result.invocation.state.variables[outputVar.key] = resolvedResult
                allStoredKeys.push(outputVar.key)
            }
        }

        const resultSize = Buffer.byteLength(JSON.stringify(result.invocation.state.variables), 'utf8')
        if (resultSize > 5120) {
            const keyNames = allStoredKeys.join(', ')
            this.log(
                result,
                'error',
                `Total variable size after updating '${keyNames}' exceeds 5KB limit. Use result_path to store only the fields you need.`
            )
            for (const key of allStoredKeys) {
                delete result.invocation.state.variables[key]
            }
            throw new Error(
                `Total variable size after updating '${keyNames}' exceeds 5KB limit. Use result_path to store only the fields you need.`
            )
        }

        const storedSummary = result.invocation.state.sensitive
            ? allStoredKeys.join(', ')
            : allStoredKeys
                  .map(
                      (key) =>
                          `${key} = ${this.describeStoredVariable(action, result.invocation.state.variables![key])}`
                  )
                  .join(', ')
        this.log(result, 'debug', `Stored action result in variable(s): ${storedSummary}`)
    }

    private describeStoredVariable(action: HogFlowAction, value: unknown): string {
        return aiTaskLogToken(action, value) ?? JSON.stringify(value)
    }

    private logExecutionTriggerInfo(invocation: CyclotronJobInvocationHogFlow): MinimalLogEntry {
        const hasCurrentAction = Boolean(invocation.state.currentAction)
        const currentAction = hasCurrentAction ? `[Action:${invocation.state.currentAction!.id}]` : 'trigger'

        const hasAssociatedPerson = Boolean(invocation.person)
        const hasAssociatedEvent = Boolean(invocation.state.event)
        const isWebhookTriggered = ['webhook', 'manual', 'schedule'].includes(invocation.hogFlow.trigger.type)
        const isBatchWorkflow = invocation.hogFlow.trigger.type === 'batch'

        let triggeredForActor = ''
        if (!hasCurrentAction) {
            triggeredForActor = isWebhookTriggered
                ? ` at request of [Actor:${invocation.state.event?.distinct_id ?? 'unknown'}]`
                : ''
            triggeredForActor += hasAssociatedPerson
                ? ` for [Person:${invocation.person?.id}|${invocation.person?.name ?? 'unknown'}]`
                : ''
        }

        let triggeredByEvent = hasAssociatedEvent
            ? ` on [Event:${invocation.state.event?.uuid}|${invocation.state.event?.event?.replaceAll('|', '')}|${invocation.state.event?.timestamp}]`
            : ''

        const wakeEvent = invocation.state.currentAction?.eventMatchedEvent
        const wakeEventUuid = invocation.state.currentAction?.eventMatchedEventUuid
        const wakeEventTimestamp = invocation.state.currentAction?.eventMatchedEventTimestamp
        if (hasCurrentAction && invocation.state.currentAction?.eventMatched && wakeEvent) {
            triggeredByEvent +=
                wakeEventUuid && wakeEventTimestamp
                    ? ` (woken by [Event:${wakeEventUuid}|${wakeEvent.replaceAll('|', '')}|${wakeEventTimestamp}])`
                    : ` (woken by event: ${wakeEvent.replaceAll('|', '')})`
        }
        if (hasCurrentAction && invocation.state.currentAction?.resumeResult) {
            triggeredByEvent += ' (woken by the run finishing)'
        }

        return {
            level: 'info',
            message: `${hasCurrentAction ? 'Resuming' : 'Starting'} ${isBatchWorkflow ? 'batch ' : ''}workflow execution at ${currentAction}${triggeredForActor}${triggeredByEvent}`,
            timestamp: DateTime.now(),
        }
    }

    private logExecutionErrorInfo(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
        error: unknown
    ): string {
        const invocation = result.invocation
        const currentActionId = invocation.state.currentAction?.id
        const currentAction = currentActionId ? invocation.hogFlow.actions.find((a) => a.id === currentActionId) : null

        const hasAssociatedEvent = Boolean(invocation.state.event)
        const triggeredByEvent = hasAssociatedEvent
            ? `. This workflow was triggered by [Event:${invocation.state.event?.uuid}|${invocation.state.event?.event?.replaceAll('|', '')}|${invocation.state.event?.timestamp}]`
            : ''

        const message = error instanceof Error ? error.message : String(error)
        return `Workflow encountered an error: ${message} at ${currentAction ? actionIdForLogging(currentAction) : 'unknown action'}${triggeredByEvent}`
    }
}
