import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'
import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow } from '~/cdp/types'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'

import { ABTestAssignment, ABTestAssignmentService } from '../ab-test-assignment.service'
import { findActionByType } from '../hogflow-utils'
import { ABTestHandler } from './ab_test'

class FakeAssignments {
    calls: string[] = []
    constructor(private answer: () => ABTestAssignment) {}
    assign(_teamId: number, _experimentId: number, distinctId: string): Promise<ABTestAssignment> {
        this.calls.push(distinctId)
        return Promise.resolve(this.answer())
    }
}

describe('ABTestHandler', () => {
    let action: Extract<HogFlowAction, { type: 'ab_test' }>
    let invocation: CyclotronJobInvocationHogFlow

    beforeEach(() => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withWorkflow({
                actions: {
                    ab_test: { type: 'ab_test', config: { experiment_id: 7 } },
                    control_step: { type: 'delay', config: { delay_duration: '2h' } },
                    test_step: { type: 'delay', config: { delay_duration: '2h' } },
                },
                edges: [
                    { from: 'ab_test', to: 'control_step', type: 'branch', index: 0 },
                    { from: 'ab_test', to: 'test_step', type: 'branch', index: 1 },
                ],
            })
            .build()
        action = findActionByType(hogFlow, 'ab_test')!
        invocation = createExampleHogFlowInvocation(hogFlow, {}, { distinct_id: 'person-distinct-id' })
        invocation.state.currentAction = { id: action.id, startedAtTimestamp: Date.now() }
    })

    const run = async (assignments: FakeAssignments, isTest = false) => {
        const result = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation)
        const handled = await new ABTestHandler(assignments as unknown as ABTestAssignmentService).execute({
            invocation,
            action,
            result,
            hogExecutorOptions: { isTest },
        })
        return { handled, events: result.capturedPostHogEvents }
    }

    it.each([
        ['test', 'test_step', undefined, 1],
        ['control', 'control_step', 9, 10],
        ['test', 'test_step', -1e9, 1],
    ])(
        'sends a person with the %s variant down %s and records the assignment, with a trigger hop count of %s',
        async (variant, step, givenCount, recordedCount) => {
            invocation.state.event.properties = { $hog_function_execution_count: givenCount }
            const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant }))

            const { handled, events } = await run(assignments)

            expect(handled.nextAction?.id).toBe(step)
            expect(events).toEqual([
                expect.objectContaining({
                    event: '$workflows_ab_test_assigned',
                    distinct_id: 'person-distinct-id',
                    properties: {
                        '$feature/workflow-ab': variant,
                        $workflow_id: invocation.hogFlow.id,
                        $workflow_run_id: invocation.id,
                        $workflow_action_id: 'ab_test',
                        $hog_function_execution_count: recordedCount,
                    },
                }),
            ])
        }
    )

    it.each([
        ['an editor test run', true, true],
        ['a run with no person', false, false],
    ])('takes control with no call and no event for %s', async (_name, isTest, hasPerson) => {
        if (!hasPerson) {
            invocation.person = undefined
        }
        const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant: 'test' }))

        const { handled, events } = await run(assignments, isTest)

        expect(handled.nextAction?.id).toBe('control_step')
        expect(assignments.calls).toEqual([])
        expect(events).toEqual([])
    })

    it.each([
        ['a variant added in the flag editor', 'third', null, 'control_step'],
        [
            'the tenth hop of workflows triggering on each other',
            'test',
            { $workflow_id: 'other-workflow', $hog_function_execution_count: 10 },
            'test_step',
        ],
    ])('records no assignment for %s', async (_name, variant, triggerProperties, step) => {
        if (triggerProperties) {
            invocation.state.event.event = '$workflows_ab_test_assigned'
            invocation.state.event.properties = triggerProperties
        }
        const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant }))

        const { handled, events } = await run(assignments)

        expect(handled.nextAction?.id).toBe(step)
        expect(events).toEqual([])
    })

    it.each([
        ['records', 'ab_test_a', 1],
        ['records no', 'ab_test_b', 0],
    ])(
        '%s assignment at step ab_test_b for a run that the assignment event of %s triggered',
        async (_verb, triggerStep, recorded) => {
            const hogFlow = new FixtureHogFlowBuilder()
                .withWorkflow({
                    actions: {
                        ab_test_a: { type: 'ab_test', config: { experiment_id: 7 } },
                        ab_test_b: { type: 'ab_test', config: { experiment_id: 8 } },
                        end: { type: 'delay', config: { delay_duration: '2h' } },
                    },
                    edges: [
                        { from: 'ab_test_a', to: 'ab_test_b', type: 'branch', index: 0 },
                        { from: 'ab_test_a', to: 'ab_test_b', type: 'branch', index: 1 },
                        { from: 'ab_test_b', to: 'end', type: 'branch', index: 0 },
                        { from: 'ab_test_b', to: 'end', type: 'branch', index: 1 },
                    ],
                })
                .build()
            action = hogFlow.actions.find((a) => a.id === 'ab_test_b') as typeof action
            invocation = createExampleHogFlowInvocation(hogFlow, {}, { distinct_id: 'person-distinct-id' })
            invocation.state.currentAction = { id: action.id, startedAtTimestamp: Date.now() }
            invocation.state.event.event = '$workflows_ab_test_assigned'
            invocation.state.event.properties = { $workflow_id: hogFlow.id, $workflow_action_id: triggerStep }

            const { events } = await run(new FakeAssignments(() => ({ flagKey: 'workflow-ab-b', variant: 'test' })))

            expect(events).toHaveLength(recorded)
        }
    )

    it('retries a failed call after 10s and 60s, then fails the step', async () => {
        const assignments = new FakeAssignments(() => {
            throw new Error('flags service down')
        })
        const delays: number[] = []
        for (let attempt = 0; attempt < 2; attempt++) {
            const { handled } = await run(assignments)
            delays.push(Math.round(handled.scheduledAt!.diffNow('seconds').seconds))
        }

        await expect(run(assignments)).rejects.toThrow('flags service down')
        expect(delays).toEqual([10, 60])
        expect(invocation.state.currentAction?.abTestAssignmentFailed).toBe(true)
    })
})
