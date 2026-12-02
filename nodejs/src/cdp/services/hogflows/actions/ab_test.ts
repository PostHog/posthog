import { DateTime } from 'luxon'

import { HogFlowAction } from '~/cdp/schema/hogflow'

import { ABTestAssignmentService } from '../ab-test-assignment.service'
import { findNextAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

// Seconds to wait before each retry. One more attempt than there are delays: the first try runs inline.
export const AB_TEST_ASSIGNMENT_RETRY_DELAYS_SECONDS = [10, 60]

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
        const experimentId = 'experiment_id' in action.config ? action.config.experiment_id : null
        // An editor test run must not count as exposure, and the flags service can only bucket a person.
        if (!this.assignments || experimentId === null || hogExecutorOptions?.isTest || !invocation.person) {
            return { nextAction: findNextAction(invocation.hogFlow, action.id, CONTROL_INDEX) }
        }

        const distinctId = invocation.person.distinct_id ?? invocation.state.event.distinct_id
        let assignment
        try {
            assignment = await this.assignments.assign(invocation.teamId, experimentId, distinctId)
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

        // No variant means the flag is off for this person, so they are not in the test.
        if (assignment.variant) {
            result.capturedPostHogEvents.push({
                team_id: invocation.teamId,
                event: '$workflows_ab_test_assigned',
                distinct_id: distinctId,
                timestamp: DateTime.now().toISO()!,
                properties: {
                    [`$feature/${assignment.flagKey}`]: assignment.variant,
                    $workflow_id: invocation.hogFlow.id,
                    $workflow_run_id: invocation.id,
                    $workflow_action_id: action.id,
                },
            })
        }
        const index = assignment.variant === 'test' ? TEST_INDEX : CONTROL_INDEX
        return {
            nextAction: findNextAction(invocation.hogFlow, action.id, index),
            result: { variant: assignment.variant },
        }
    }
}
