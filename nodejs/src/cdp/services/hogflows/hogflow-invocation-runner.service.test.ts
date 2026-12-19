import { randomUUID } from 'node:crypto'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'
import {
    HogFlowInvocationRunner,
    frequencyCapHoldLines,
} from '~/cdp/services/hogflows/hogflow-invocation-runner.service'
import { RecipientsManagerService } from '~/cdp/services/managers/recipients-manager.service'
import { TeamWorkflowsConfigService } from '~/cdp/services/managers/team-workflows-config.service'
import {
    EmailSuppressionService,
    emailSuppressionConfigFromEnv,
} from '~/cdp/services/messaging/email-suppression.service'
import { RecipientPreferencesService } from '~/cdp/services/messaging/recipient-preferences.service'
import { CyclotronJobInvocationHogFlow } from '~/cdp/types'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'
import { RedisClient, RedisClientPipeline, RedisV2 } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { createTestTeamFixture } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

jest.setTimeout(30_000)

describe('HogFlowInvocationRunner', () => {
    let hub: Hub
    let team: Team
    let valkey: RedisV2
    let recipientPreferencesService: RecipientPreferencesService
    let runner: HogFlowInvocationRunner

    beforeAll(async () => {
        hub = await createHub()
        valkey = {
            useClient: async (_options, callback) => {
                const client = await hub.redisPool.acquire()
                try {
                    return await callback(client as unknown as RedisClient)
                } finally {
                    await hub.redisPool.release(client)
                }
            },
            usePipeline: async (_options, callback) => {
                const client = await hub.redisPool.acquire()
                try {
                    const pipeline = client.pipeline()
                    callback(pipeline as unknown as RedisClientPipeline)
                    return await pipeline.exec()
                } finally {
                    await hub.redisPool.release(client)
                }
            },
        }
    })

    afterAll(async () => {
        await closeHub(hub)
    })

    beforeEach(async () => {
        team = (await createTestTeamFixture(hub.postgres)).team
        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `INSERT INTO workflows_teamworkflowsconfig
                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                 email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier,
                 marketing_frequency_cap_max_messages, marketing_frequency_cap_window_days,
                 marketing_frequency_cap_hold_hours)
             VALUES ($1, false, 'off', '', '', 0, 1, 1, 48)`,
            [team.id],
            'test-seed-runner-workflows-config'
        )
        recipientPreferencesService = new RecipientPreferencesService(
            new RecipientsManagerService(hub.postgres),
            new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()),
            {
                teamWorkflowsConfig: new TeamWorkflowsConfigService(hub.postgres, hub.pubSub),
                valkey,
                persons: { getCyclotronPerson: () => Promise.resolve(null) },
            }
        )
        runner = new HogFlowInvocationRunner(recipientPreferencesService)
    })

    it('releases a frequency cap hold when a run leaves its held step so a later send is not blocked', async () => {
        const hogFlow = new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('active').build()
        const personId = randomUUID()
        let nowMs = Date.now()
        const nowSpy = jest.spyOn(Date, 'now').mockImplementation(() => nowMs)

        try {
            const first = await recipientPreferencesService.checkMarketingFrequencyCap({
                teamId: team.id,
                resolvePersonId: () => Promise.resolve(personId),
                dispatchKey: `${randomUUID()}:email`,
                holdOptions: { canHold: true },
            })
            expect(first).toEqual({ capped: false })

            nowMs += 1_000
            const held = await recipientPreferencesService.checkMarketingFrequencyCap({
                teamId: team.id,
                resolvePersonId: () => Promise.resolve(personId),
                dispatchKey: `${randomUUID()}:email`,
                holdOptions: { canHold: true },
            })
            expect(held.capped).toBe(true)
            if (!held.capped || !held.hold) {
                throw new Error('Expected marketing send to acquire a frequency cap hold')
            }

            const invocation = createExampleHogFlowInvocation(hogFlow)
            invocation.state.currentAction = {
                id: 'email',
                startedAtTimestamp: nowMs,
                frequencyCapHoldLine: held.hold.line,
            }
            const heldLines = frequencyCapHoldLines([invocation])
            const finishedResult = createInvocationResult<CyclotronJobInvocationHogFlow>(
                invocation,
                {},
                { finished: true }
            )

            await runner.finalizeResults(heldLines, [finishedResult])

            nowMs += 25 * 60 * 60 * 1000
            const afterWindow = await recipientPreferencesService.checkMarketingFrequencyCap({
                teamId: team.id,
                resolvePersonId: () => Promise.resolve(personId),
                dispatchKey: `${randomUUID()}:email`,
                holdOptions: { canHold: true },
            })
            expect(afterWindow).toEqual({ capped: false })
        } finally {
            nowSpy.mockRestore()
        }
    })
})
