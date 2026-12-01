import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createExampleHogFlowInvocation, insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'
import { defaultConfig } from '~/common/config/config'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { UUIDT } from '~/common/utils/utils'
import { createTestTeamFixture, insertRow } from '~/tests/helpers/sql'

import { CyclotronJobInvocationHogFlow } from '../../../types'
import { ABTestHandler, PostgresABTestStore } from './ab_test'

describe('ABTestHandler', () => {
    let postgres: PostgresRouter
    let handler: ABTestHandler
    let hogFlow: HogFlow
    let testId: string

    const run = async (personId: string | null, options: { isTest?: boolean } = {}) => {
        const invocation: CyclotronJobInvocationHogFlow = createExampleHogFlowInvocation(
            hogFlow,
            {},
            personId ? { id: personId } : undefined
        )
        if (!personId) {
            invocation.person = undefined
        }
        const result = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation)
        const action = hogFlow.actions.find((a) => a.type === 'ab_test') as Extract<HogFlowAction, { type: 'ab_test' }>
        const outcome = await handler.execute({ invocation, action, result, hogExecutorOptions: options })
        return { next: outcome.nextAction?.id, events: result.capturedPostHogEvents }
    }

    const assignments = async () =>
        (
            await postgres.query<{ person_id: string; arm: string }>(
                PostgresUse.COMMON_WRITE,
                'SELECT person_id, arm FROM workflows_hogflowabtestassignment WHERE test_id = $1',
                [testId],
                'abTestAssignments'
            )
        ).rows

    beforeAll(() => {
        postgres = new PostgresRouter(defaultConfig)
    })

    afterAll(async () => {
        await postgres.end()
    })

    beforeEach(async () => {
        handler = new ABTestHandler(new PostgresABTestStore(postgres))
        const { team } = await createTestTeamFixture(postgres)
        testId = new UUIDT().toString()
        hogFlow = await insertHogFlow(
            postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                        ab: { type: 'ab_test', config: { test_id: testId } },
                        control_path: { type: 'exit', config: {} },
                        shorter_path: { type: 'exit', config: {} },
                    },
                    edges: [
                        { from: 'trigger', to: 'ab', type: 'continue' },
                        { from: 'ab', to: 'control_path', type: 'branch', index: 0 },
                        { from: 'ab', to: 'shorter_path', type: 'branch', index: 1 },
                    ],
                })
                .build()
        )
        await insertRow(postgres, 'workflows_hogflowabtest', {
            id: testId,
            team_id: team.id,
            hog_flow_id: hogFlow.id,
            action_id: 'ab',
            status: 'running',
            arms: [
                { key: 'control', weight: 50 },
                { key: 'shorter', weight: 50 },
            ],
            metric: 'link_clicks',
            min_days: 7,
            min_per_arm: 100,
            alpha: 0.05,
            created_at: new Date().toISOString(),
        })
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it('keeps a person in one arm when they enter again, with one claim and one assignment event', async () => {
        const personId = new UUIDT().toString()
        jest.spyOn(Math, 'random').mockReturnValueOnce(0.9).mockReturnValueOnce(0.1)

        const first = await run(personId)
        const second = await run(personId)

        expect([first.next, second.next]).toEqual(['shorter_path', 'shorter_path'])
        expect(await assignments()).toEqual([{ person_id: personId, arm: 'shorter' }])
        expect(first.events).toMatchObject([
            {
                event: '$workflows_ab_test_assigned',
                properties: {
                    $workflow_ab_test_id: testId,
                    $workflow_ab_test_arm: 'shorter',
                    $workflow_action_id: 'ab',
                },
            },
        ])
        expect(second.events).toEqual([])
    })

    it('sends a new person to the winner without a claim, and keeps an earlier assignee in their arm', async () => {
        const assignee = new UUIDT().toString()
        jest.spyOn(Math, 'random').mockReturnValue(0.1)
        await run(assignee)
        await postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE workflows_hogflowabtest SET winner = 'shorter', status = 'concluded' WHERE id = $1`,
            [testId],
            'abTestPromote'
        )

        const newcomer = await run(new UUIDT().toString())
        const returning = await run(assignee)

        expect([newcomer.next, returning.next]).toEqual(['shorter_path', 'control_path'])
        expect(await assignments()).toEqual([{ person_id: assignee, arm: 'control' }])
        expect(newcomer.events).toEqual([])
    })

    it('keeps the arm another run of the person claimed when a winner lands between the read and the claim', async () => {
        const arms = [
            { key: 'control', weight: 50 },
            { key: 'shorter', weight: 50 },
        ]
        handler = new ABTestHandler({
            route: jest
                .fn()
                .mockResolvedValueOnce({ arms, status: 'running', winner: null, assignedArm: null })
                .mockResolvedValueOnce({ arms, status: 'concluded', winner: 'shorter', assignedArm: 'control' }),
            claim: jest.fn().mockResolvedValue(null),
        })

        expect((await run(new UUIDT().toString())).next).toEqual('control_path')
    })

    it('retries a failed assignment twice on a backoff, then fails the step', async () => {
        handler = new ABTestHandler({
            route: jest.fn().mockRejectedValue(new Error('connection terminated')),
            claim: jest.fn(),
        })
        const invocation = createExampleHogFlowInvocation(
            hogFlow,
            { currentAction: { id: 'ab', startedAtTimestamp: Date.now() } },
            { id: new UUIDT().toString() }
        )
        const action = hogFlow.actions.find((a) => a.type === 'ab_test') as Extract<HogFlowAction, { type: 'ab_test' }>
        const attempt = () =>
            handler.execute({
                invocation,
                action,
                result: createInvocationResult<CyclotronJobInvocationHogFlow>(invocation),
            })

        expect((await attempt()).scheduledAt).toBeDefined()
        expect((await attempt()).scheduledAt).toBeDefined()
        await expect(attempt()).rejects.toThrow('connection terminated')
    })

    it.each([
        ['a run with no person', null, false],
        ['an editor test run', 'person', true],
    ])('routes %s to control without a claim', async (_name, person, isTest) => {
        jest.spyOn(Math, 'random').mockReturnValue(0.9)

        const outcome = await run(person ? new UUIDT().toString() : null, { isTest })

        expect(outcome).toEqual({ next: 'control_path', events: [] })
        expect(await assignments()).toEqual([])
    })
})
