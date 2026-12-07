import { DateTime } from 'luxon'

import { HogFlowAction } from '~/cdp/schema/hogflow'

import { ABTestAssignmentService } from '../ab-test-assignment.service'
import { findNextAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

// Seconds to wait before each retry. One more attempt than there are delays: the first try runs inline.
export const AB_TEST_ASSIGNMENT_RETRY_DELAYS_SECONDS = [10, 60]

const ASSIGNED_EVENT = '$workflows_ab_test_assigned'
// Workflows that trigger on each other's assignment events stop after this many hops, as postHogCapture does.
const MAX_CAPTURE_CHAIN = 10
const CONTROL_INDEX = 0
const TEST_INDEX = 1

export class ABTestHandler implements ActionHandler {
    constructor(private assignments: ABTestAssignmentService | null) {}

    async execute({
        invocation,
        action,
        result,
        hogExecutorOptions,
    }: ActionHandlerOptions<Extract<HogFlowAction, { type: 'ab_test' }>>): Promise<ActionHandlerResult> {
        const preset = invocation.state.abTestPreset
        // A broadcast step holds a `mode`, and its batch run ranks every member into an arm. A member without
        // one would otherwise be bucketed by the flags service, outside the planned split.
        if (!preset && invocation.parentRunId && 'mode' in action.config) {
            if (invocation.state.currentAction) {
                invocation.state.currentAction.abTestAssignmentFailed = true
            }
            throw new Error('This A/B test send has no A/B test arm for this person, so nothing was sent to them.')
        }
        const experimentId = 'experiment_id' in action.config ? action.config.experiment_id : null
        // An editor test run must not count as exposure, and the flags service can only bucket a person.
        if (
            !preset &&
            (!this.assignments || experimentId === null || hogExecutorOptions?.isTest || !invocation.person)
        ) {
            return { nextAction: findNextAction(invocation.hogFlow, action.id, CONTROL_INDEX) }
        }

        const distinctId = invocation.person?.distinct_id ?? invocation.state.event.distinct_id
        let assignment
        try {
            assignment = preset
                ? { flagKey: preset.flagKey, variant: preset.arm }
                : await this.assignments!.assign(invocation.teamId, experimentId!, distinctId)
        } catch (error) {
            const currentAction = invocation.state.currentAction
            const failedAttempts = (currentAction?.abTestAssignmentAttempts ?? 0) + 1
            const retryDelaySeconds = AB_TEST_ASSIGNMENT_RETRY_DELAYS_SECONDS[failedAttempts - 1]
            if (currentAction && retryDelaySeconds !== undefined) {
                currentAction.abTestAssignmentAttempts = failedAttempts
                result.logs.push({
                    level: 'warn',
                    timestamp: DateTime.now(),
                    message: `Could not get the A/B test variant (${String(error)}). Retrying in ${retryDelaySeconds}s`,
                })
                return { scheduledAt: DateTime.now().plus({ seconds: retryDelaySeconds }) }
            }
            if (currentAction) {
                currentAction.abTestAssignmentFailed = true
            }
            throw error
        }

        const event = invocation.state.event
        // A trigger that matches the assignment event would otherwise enroll the person again, forever.
        // A run started by this workflow's own assignment records one more at most, so chained steps cannot fan out.
        const ownAssignment =
            event.event === ASSIGNED_EVENT &&
            event.properties?.$workflow_id === invocation.hogFlow.id &&
            (event.properties?.$workflow_action_id === action.id || invocation.state.abTestAssignmentCaptured === true)
        const givenCount = event.properties?.$hog_function_execution_count
        // Anyone can capture this property, so a negative seed would otherwise outlast the cap.
        const captureChain =
            typeof givenCount === 'number' && Number.isFinite(givenCount) ? Math.max(0, Math.floor(givenCount)) : 0
        // Only the two wired arms are in the test: no variant means the flag is off for this person,
        // and a variant added in the flag editor runs control.
        if (
            (assignment.variant === 'control' || assignment.variant === 'test') &&
            !preset?.held &&
            !ownAssignment &&
            captureChain < MAX_CAPTURE_CHAIN
        ) {
            result.capturedPostHogEvents.push({
                team_id: invocation.teamId,
                event: ASSIGNED_EVENT,
                distinct_id: distinctId,
                timestamp: DateTime.now().toISO()!,
                properties: {
                    [`$feature/${assignment.flagKey}`]: assignment.variant,
                    $workflow_id: invocation.hogFlow.id,
                    $workflow_run_id: invocation.id,
                    $workflow_action_id: action.id,
                    $hog_function_execution_count: captureChain + 1,
                    // An A/B broadcast's experiment counts the exposures of its own send only.
                    ...(invocation.parentRunId ? { $workflow_batch_run_id: invocation.parentRunId } : {}),
                },
            })
            invocation.state.abTestAssignmentCaptured = true
        }
        const index = assignment.variant === 'test' ? TEST_INDEX : CONTROL_INDEX
        return {
            nextAction: findNextAction(invocation.hogFlow, action.id, index),
            result: { variant: assignment.variant },
        }
    }
}
