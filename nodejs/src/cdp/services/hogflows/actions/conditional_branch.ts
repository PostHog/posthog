import { createHash } from 'crypto'
import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CohortMembershipRepository } from '~/cdp/services/cohorts/cohort-membership-repository'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult, HogFunctionFilters } from '~/cdp/types'
import { filterFunctionInstrumented } from '~/cdp/utils/hog-function-filtering'

import { loadMissingPersonProperties, personPropertiesInBytecode } from '../hogflow-person-property-usage'
import { findContinueAction, findNextAction, isEvaluableCondition } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'
import { calculatedScheduledAt } from './delay'

export const counterHogflowWaitAdvancedAtMaxWait = new Counter({
    name: 'cdp_hogflow_wait_advanced_at_max_wait',
    help: 'wait_until_condition that only matched once max_wait_duration elapsed — a wake the streams missed.',
    labelNames: ['team_id', 'hog_flow_id'],
})

export const counterHogflowWaitPersonRefreshFailed = new Counter({
    name: 'cdp_hogflow_wait_person_refresh_failed',
    help: 'wait_until_condition evaluations whose person re-read failed, falling back to the dequeue read.',
})

export const counterHogflowRekeyWake = new Counter({
    name: 'cdp_hogflow_matcher_rekey_wake_total',
    help: 'wait_until_condition re-checks triggered by a merge re-key wake, by outcome.',
    labelNames: ['outcome'],
})

export const counterHogflowRecheckWake = new Counter({
    name: 'cdp_hogflow_matcher_recheck_wake_total',
    help: 'wait_until_condition re-checks triggered by a wake the matcher could not decide, by outcome.',
    labelNames: ['outcome'],
})

export const counterHogflowCohortLookupFailure = new Counter({
    name: 'cdp_hogflow_cohort_lookup_failure_total',
    help: 'Cohort membership lookups that failed in a conditional_branch, a wait or a cohort trigger exit check, by outcome.',
    labelNames: ['outcome'],
})

export const COHORT_LOOKUP_RETRY_DELAYS_SECONDS = [10, 60]

export class CohortMembershipLookupFailedError extends Error {
    constructor(cause: unknown) {
        super(`Cohort membership lookup failed: ${String(cause)}`, { cause })
        this.name = 'CohortMembershipLookupFailedError'
    }
}

export class ConditionalBranchHandler implements ActionHandler {
    constructor(private cohortMembershipRepository: CohortMembershipRepository) {}

    async execute({
        invocation,
        action,
        result,
    }: ActionHandlerOptions<
        Extract<HogFlowAction, { type: 'conditional_branch' | 'wait_until_condition' }>
    >): Promise<ActionHandlerResult> {
        const rekeyWoken = action.type === 'wait_until_condition' && invocation.state?.currentAction?.rekeyWake === true
        if (rekeyWoken && invocation.state.currentAction) {
            invocation.state.currentAction.rekeyWake = false
        }

        const anchorWoken =
            action.type === 'wait_until_condition' && invocation.state?.currentAction?.anchorWake === true
        if (anchorWoken && invocation.state.currentAction) {
            invocation.state.currentAction.anchorWake = false
        }

        const recheckWoken =
            action.type === 'wait_until_condition' && invocation.state?.currentAction?.recheckWake === true
        if (recheckWoken && invocation.state.currentAction) {
            invocation.state.currentAction.recheckWake = false
        }

        if (action.type === 'wait_until_condition' && invocation.state?.currentAction?.eventMatched === true) {
            invocation.state.currentAction.eventMatched = false
            invocation.state.currentAction.eventMatchedEvent = undefined
            invocation.state.currentAction.eventMatchedEventUuid = undefined
            return {
                nextAction: findNextAction(invocation.hogFlow, action.id, 0),
                result: { eventMatched: true },
            }
        }

        if (action.type === 'wait_until_condition') {
            const refreshed = await invocation.refreshPerson?.().catch(() => {
                counterHogflowWaitPersonRefreshFailed.inc()
                return undefined
            })
            if (refreshed?.person) {
                invocation.person = refreshed.person
                invocation.filterGlobals = refreshed.filterGlobals
                result.invocation.person = refreshed.person
                result.invocation.filterGlobals = refreshed.filterGlobals
            }
        }

        if (action.type === 'conditional_branch') {
            await loadMissingPersonProperties(invocation, result, () =>
                action.config.conditions.flatMap((condition) =>
                    personPropertiesInBytecode((condition.filters as HogFunctionFilters | null | undefined)?.bytecode)
                )
            )
        }

        const conditionalAction: Extract<HogFlowAction, { type: 'conditional_branch' }> =
            action.type === 'conditional_branch'
                ? action
                : {
                      ...action,
                      type: 'conditional_branch',
                      config: {
                          conditions: isEvaluableCondition(action.config.condition) ? [action.config.condition] : [],
                      },
                  }

        let conditionResult: Awaited<ReturnType<typeof checkConditions>>
        try {
            conditionResult = await checkConditions(
                invocation,
                conditionalAction,
                this.createMemberCohortIdsLoader(invocation),
                action.type === 'wait_until_condition' && action.config.max_wait_duration
                    ? { maxWaitDuration: action.config.max_wait_duration }
                    : undefined
            )
        } catch (error) {
            if (error instanceof CohortMembershipLookupFailedError) {
                return retryOrFailCohortLookup(invocation, result, error)
            }
            throw error
        }
        if (invocation.state.currentAction) {
            delete invocation.state.currentAction.cohortLookupAttempts
            delete invocation.state.currentAction.cohortLookupFailed
        }

        const isWait = action.type === 'wait_until_condition'

        if (conditionResult.scheduledAt) {
            if (action.type === 'wait_until_condition' && invocation.state.currentAction) {
                invocation.state.currentAction.parkedConditionHash = hashCondition(action.config.condition)
            }
            if (rekeyWoken) {
                counterHogflowRekeyWake.labels('reparked').inc()
            }
            if (recheckWoken) {
                counterHogflowRecheckWake.labels('reparked').inc()
            }
            return { scheduledAt: conditionResult.scheduledAt, result: toStepResult(conditionResult) }
        } else if (conditionResult.nextAction) {
            if (isWait && !rekeyWoken && !anchorWoken && !recheckWoken && matchedAtMaxWait(invocation, action)) {
                counterHogflowWaitAdvancedAtMaxWait
                    .labels({ team_id: invocation.hogFlow.team_id, hog_flow_id: invocation.hogFlow.id })
                    .inc()
            }
            if (rekeyWoken) {
                counterHogflowRekeyWake.labels('advanced').inc()
            }
            if (recheckWoken) {
                counterHogflowRecheckWake.labels('advanced').inc()
            }
            return { nextAction: conditionResult.nextAction, result: toStepResult(conditionResult) }
        }

        return { nextAction: findContinueAction(invocation), result: toStepResult(conditionResult) }
    }

    private createMemberCohortIdsLoader(invocation: CyclotronJobInvocationHogFlow): () => Promise<number[]> {
        let loaded: Promise<number[]> | undefined
        return () => {
            if (!loaded) {
                const personUuid = invocation.person?.id ?? invocation.state.personId
                loaded = personUuid
                    ? this.cohortMembershipRepository
                          .getMemberCohortIds(invocation.hogFlow.team_id, personUuid)
                          .catch((error) => {
                              throw new CohortMembershipLookupFailedError(error)
                          })
                    : Promise.resolve([])
            }
            return loaded
        }
    }
}

function retryOrFailCohortLookup(
    invocation: CyclotronJobInvocationHogFlow,
    result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>,
    error: CohortMembershipLookupFailedError
): ActionHandlerResult {
    const currentAction = invocation.state.currentAction
    const failedAttempts = (currentAction?.cohortLookupAttempts ?? 0) + 1
    const retryDelaySeconds = COHORT_LOOKUP_RETRY_DELAYS_SECONDS[failedAttempts - 1]

    if (currentAction && retryDelaySeconds !== undefined) {
        currentAction.cohortLookupAttempts = failedAttempts
        counterHogflowCohortLookupFailure.labels('retried').inc()
        result.logs.push({
            level: 'warn',
            timestamp: DateTime.now(),
            message: `Could not look up cohort membership (${String(error.cause)}). Retrying in ${retryDelaySeconds}s`,
        })
        return { scheduledAt: DateTime.now().plus({ seconds: retryDelaySeconds }) }
    }

    if (currentAction) {
        currentAction.cohortLookupFailed = true
    }
    counterHogflowCohortLookupFailure.labels('aborted').inc()
    throw error
}

const CALL_GLOBAL = 2

function conditionReferencesCohorts(condition: { filters?: unknown }): boolean {
    const bytecode = (condition.filters as HogFunctionFilters | null | undefined)?.bytecode
    if (!Array.isArray(bytecode)) {
        return false
    }
    return bytecode.some(
        (op, index) =>
            (op === 'inCohort' || op === 'notInCohort') &&
            bytecode[index - 1] === CALL_GLOBAL &&
            typeof bytecode[index + 1] === 'number'
    )
}

const DERIVED_FILTER_KEYS = new Set(['bytecode', 'bytecode_contract', 'bytecode_error', 'source'])

function hashCondition(condition: { filters?: object | null } | undefined): string {
    const authored = Object.entries(condition?.filters ?? {}).filter(([key]) => !DERIVED_FILTER_KEYS.has(key))
    return createHash('sha256').update(JSON.stringify(authored)).digest('hex').slice(0, 16)
}

function matchedAtMaxWait(
    invocation: CyclotronJobInvocationHogFlow,
    action: Extract<HogFlowAction, { type: 'conditional_branch' | 'wait_until_condition' }>
): boolean {
    const startedAtTimestamp = invocation.state.currentAction?.startedAtTimestamp
    if (action.type !== 'wait_until_condition' || !startedAtTimestamp || !action.config.max_wait_duration) {
        return false
    }
    const maxWait = action.config.max_wait_duration
    if (invocation.state.currentAction?.parkedMaxWaitDuration !== maxWait) {
        return false
    }
    const parkedConditionHash = invocation.state.currentAction.parkedConditionHash
    if (parkedConditionHash !== undefined && parkedConditionHash !== hashCondition(action.config.condition)) {
        return false
    }
    try {
        return calculatedScheduledAt(maxWait, startedAtTimestamp) === null
    } catch {
        return false
    }
}

function toStepResult(conditionResult: Awaited<ReturnType<typeof checkConditions>>): {
    conditionResult: { nextAction?: { id: string }; scheduledAt?: DateTime }
} {
    const { nextAction, scheduledAt } = conditionResult
    return {
        conditionResult: {
            nextAction: nextAction ? { id: nextAction.id } : undefined,
            scheduledAt,
        },
    }
}

export async function checkConditions(
    invocation: CyclotronJobInvocationHogFlow,
    action: Extract<HogFlowAction, { type: 'conditional_branch' }>,
    loadMemberCohortIds?: () => Promise<number[]>,
    repark?: { maxWaitDuration: string }
): Promise<{
    scheduledAt?: DateTime
    nextAction?: HogFlowAction
}> {
    for (const [index, condition] of action.config.conditions.entries()) {
        const cohortGlobals =
            loadMemberCohortIds && conditionReferencesCohorts(condition)
                ? { cohort_ids: await loadMemberCohortIds() }
                : {}

        const filterResults = await filterFunctionInstrumented({
            caller: 'hogflow_conditional_branch',
            fn: invocation.hogFlow,
            filters: condition.filters,
            filterGlobals: {
                ...invocation.filterGlobals,
                variables: invocation.state.variables,
                ...cohortGlobals,
            },
        })

        if (filterResults.match) {
            return {
                nextAction: findNextAction(invocation.hogFlow, action.id, index),
            }
        }
    }

    if (repark) {
        const scheduledAt = calculatedScheduledAt(
            repark.maxWaitDuration,
            invocation.state.currentAction?.startedAtTimestamp
        )

        if (scheduledAt) {
            if (invocation.state.currentAction) {
                invocation.state.currentAction.parkedMaxWaitDuration = repark.maxWaitDuration
            }
            return {
                scheduledAt,
            }
        }
    }
    return {}
}
