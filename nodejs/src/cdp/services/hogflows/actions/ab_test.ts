import { HogFlowAction } from '~/cdp/schema/hogflow'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'

import { CyclotronJobInvocationHogFlow } from '../../../types'
import { findNextAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'

type Action = Extract<HogFlowAction, { type: 'ab_test' }>

export type ABTestArm = { key: string; weight: number }

export type ABTestRoute = {
    arms: ABTestArm[]
    status: string
    winner: string | null
    assignedArm: string | null
}

export interface ABTestStore {
    /** The test and this person's arm in it, or null when the team has no such test. */
    route(teamId: number, testId: string, personId: string): Promise<ABTestRoute | null>
    /** Claims an arm. The first claim wins; null means the test stopped taking claims meanwhile. */
    claim(
        teamId: number,
        testId: string,
        personId: string,
        arm: string,
        runId: string
    ): Promise<{ arm: string; claimed: boolean } | null>
}

export class PostgresABTestStore implements ABTestStore {
    constructor(private postgres: PostgresRouter) {}

    async route(teamId: number, testId: string, personId: string): Promise<ABTestRoute | null> {
        const { rows } = await this.postgres.query<ABTestRoute>(
            PostgresUse.COMMON_WRITE,
            `SELECT t.arms, t.status, t.winner, a.arm AS "assignedArm"
             FROM workflows_hogflowabtest t
             LEFT JOIN workflows_hogflowabtestassignment a ON a.test_id = t.id AND a.person_id = $3
             WHERE t.id = $2 AND t.team_id = $1`,
            [teamId, testId, personId],
            'abTestRoute'
        )
        return rows[0] ?? null
    }

    async claim(
        teamId: number,
        testId: string,
        personId: string,
        arm: string,
        runId: string
    ): Promise<{ arm: string; claimed: boolean } | null> {
        // FOR SHARE makes a claim wait for a promotion that holds the test row, and the WHERE skips
        // the insert once a winner is set. A conflict hands back the arm that committed first.
        const { rows } = await this.postgres.query<{ arm: string; claimed: boolean }>(
            PostgresUse.COMMON_WRITE,
            `WITH open_test AS (
                 SELECT id FROM workflows_hogflowabtest
                 WHERE id = $2 AND team_id = $1 AND winner IS NULL AND status <> 'stopped'
                 FOR SHARE
             )
             INSERT INTO workflows_hogflowabtestassignment (team_id, test_id, person_id, arm, run_id)
             SELECT $1, id, $3, $4, $5 FROM open_test
             ON CONFLICT (test_id, person_id) DO UPDATE SET person_id = EXCLUDED.person_id
             RETURNING arm, (xmax = 0) AS claimed`,
            [teamId, testId, personId, arm, runId],
            'abTestClaim'
        )
        return rows[0] ?? null
    }
}

export class ABTestHandler implements ActionHandler {
    constructor(private store: ABTestStore | null) {}

    async execute({
        invocation,
        action,
        result,
        hogExecutorOptions,
    }: ActionHandlerOptions<Action>): Promise<ActionHandlerResult> {
        const testId = action.config.test_id
        const personId = invocation.person?.id
        // A run with no person has nothing to keep an arm for, and an editor test run must not
        // put anyone in the test, so both take control without a claim.
        if (!testId || !personId || hogExecutorOptions?.isTest || !this.store) {
            return this.routeTo(invocation, action, 0, 'control')
        }

        const test = await this.store.route(invocation.teamId, testId, personId)
        if (!test) {
            return this.routeTo(invocation, action, 0, 'control')
        }
        const fixedArm = test.assignedArm ?? test.winner ?? (test.status === 'stopped' ? 'control' : null)
        if (fixedArm) {
            return this.routeTo(invocation, action, armIndex(test.arms, fixedArm), fixedArm)
        }

        const claim = await this.store.claim(invocation.teamId, testId, personId, drawArm(test.arms), invocation.id)
        if (!claim) {
            // The test concluded or stopped between the read and the claim: read its outcome again.
            const settled = await this.store.route(invocation.teamId, testId, personId)
            const arm = settled?.winner ?? 'control'
            return this.routeTo(invocation, action, armIndex(test.arms, arm), arm)
        }
        const distinctId = invocation.state.event?.distinct_id
        if (claim.claimed && distinctId) {
            result.capturedPostHogEvents.push({
                team_id: invocation.teamId,
                event: '$workflows_ab_test_assigned',
                distinct_id: distinctId,
                timestamp: new Date().toISOString(),
                properties: {
                    $workflow_ab_test_id: testId,
                    $workflow_ab_test_arm: claim.arm,
                    $workflow_id: invocation.hogFlow.id,
                    $workflow_run_id: invocation.id,
                    $workflow_action_id: action.id,
                },
            })
        }
        return this.routeTo(invocation, action, armIndex(test.arms, claim.arm), claim.arm)
    }

    private routeTo(
        invocation: CyclotronJobInvocationHogFlow,
        action: Action,
        index: number,
        arm: string
    ): ActionHandlerResult {
        return { nextAction: findNextAction(invocation.hogFlow, action.id, index), result: { ab_test_arm: arm } }
    }
}

function armIndex(arms: ABTestArm[], key: string): number {
    return Math.max(
        arms.findIndex((arm) => arm.key === key),
        0
    )
}

function drawArm(arms: ABTestArm[]): string {
    const total = arms.reduce((sum, arm) => sum + arm.weight, 0)
    let draw = Math.random() * total
    for (const arm of arms) {
        draw -= arm.weight
        if (draw < 0) {
            return arm.key
        }
    }
    return arms[arms.length - 1].key
}
