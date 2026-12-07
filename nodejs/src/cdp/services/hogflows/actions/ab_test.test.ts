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
        ['$workflows_ab_test_assigned', 'ab_test_a', [0, 1]],
        ['$workflows_ab_test_assigned', 'ab_test_b', [1, 0]],
        ['$workflows_ab_test_assigned', 'ab_test_c', [1, 0]],
        ['$pageview', 'ab_test_c', [1, 1]],
    ])(
        '%s from step %s starts a run that records %j assignments at steps a and b',
        async (triggerEvent, triggerStep, recorded) => {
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
            invocation = createExampleHogFlowInvocation(hogFlow, {}, { distinct_id: 'person-distinct-id' })
            invocation.state.event.event = triggerEvent
            invocation.state.event.properties = { $workflow_id: hogFlow.id, $workflow_action_id: triggerStep }
            const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant: 'test' }))

            const counts: number[] = []
            for (const step of ['ab_test_a', 'ab_test_b']) {
                action = hogFlow.actions.find((a) => a.id === step) as typeof action
                invocation.state.currentAction = { id: step, startedAtTimestamp: Date.now() }
                counts.push((await run(assignments)).events.length)
            }

            expect(counts).toEqual(recorded)
        }
    )

    it.each([
        ['a pilot member', false, 'test_step', 1],
        ['a held member', true, 'test_step', 0],
    ])('sends %s down its preset arm without the flags service', async (_name, held, step, recorded) => {
        invocation.parentRunId = 'batch-run-1'
        invocation.state.abTestPreset = { arm: 'test', flagKey: 'broadcast-ab', held }
        const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant: 'control' }))

        const { handled, events } = await run(assignments)

        expect(handled.nextAction?.id).toBe(step)
        expect(assignments.calls).toEqual([])
        expect(events).toHaveLength(recorded)
        expect(events.map((event) => event.properties)).toEqual(
            held
                ? []
                : [expect.objectContaining({ '$feature/broadcast-ab': 'test', $workflow_batch_run_id: 'batch-run-1' })]
        )
    })

    it('fails an A/B broadcast run that has no preset arm', async () => {
        action = { ...action, config: { mode: 'split', deadline_hours: 4 } }
        invocation.parentRunId = 'batch-run-1'
        const assignments = new FakeAssignments(() => ({ flagKey: 'workflow-ab', variant: 'control' }))

        await expect(run(assignments)).rejects.toThrow('no A/B test arm')
        expect(assignments.calls).toEqual([])
        // Without the flag, the executor would follow a continue edge and send to the person anyway.
        expect(invocation.state.currentAction?.abTestAssignmentFailed).toBe(true)
    })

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
