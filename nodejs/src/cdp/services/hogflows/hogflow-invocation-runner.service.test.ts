import { DateTime } from 'luxon'
import { randomUUID } from 'node:crypto'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'
import {
    HogFlowInvocationRunner,
    cancelInactiveHogFlowResult,
    frequencyCapHoldLines,
    unreadableStateResult,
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
import { createRedisFromConfig } from '~/common/utils/db/redis'
import { createTestTeamFixture } from '~/tests/helpers/sql'
import { Hub, Team } from '~/types'

jest.setTimeout(30_000)

describe('HogFlowInvocationRunner', () => {
    let hub: Hub
    let team: Team
    let redisClient: Awaited<ReturnType<typeof createRedisFromConfig>>
    let recipientPreferencesService: RecipientPreferencesService
    let runner: HogFlowInvocationRunner

    beforeAll(async () => {
        hub = await createHub()
        redisClient = await createRedisFromConfig({ url: hub.REDIS_URL, name: 'test-runner-frequency-cap' })
    })

    afterAll(async () => {
        await redisClient?.quit()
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
        const valkey: RedisV2 = {
            useClient: (_options, callback) => callback(redisClient as RedisClient),
            usePipeline: async (_options, callback) => {
                const pipeline = redisClient.pipeline()
                callback(pipeline as unknown as RedisClientPipeline)
                return await pipeline.exec()
            },
        }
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

    it('counts a pending trigger metric once across reschedules while preserving queueCreatedAt', async () => {
        const hogFlow = new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('active').build()
        const queueCreatedAt = DateTime.utc().minus({ hours: 2 })
        const invocation = createExampleHogFlowInvocation(hogFlow)
        invocation.queueCreatedAt = queueCreatedAt
        invocation.state.triggerMetricPending = true

        const firstResult = createInvocationResult<CyclotronJobInvocationHogFlow>(invocation, {}, { finished: false })
        await runner.finalizeResults(frequencyCapHoldLines([invocation]), [firstResult])

        expect(firstResult.metrics).toEqual([
            expect.objectContaining({
                team_id: team.id,
                app_source_id: invocation.functionId,
                metric_name: 'triggered',
                count: 1,
                timestamp: queueCreatedAt,
            }),
        ])

        const retryResult = createInvocationResult<CyclotronJobInvocationHogFlow>(
            firstResult.invocation,
            {},
            { finished: true }
        )
        await runner.finalizeResults(frequencyCapHoldLines([firstResult.invocation]), [retryResult])

        expect(retryResult.metrics).toEqual([])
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

    it('returns a sensitive terminal failure for unreadable sealed state', () => {
        const hogFlow = new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('active').build()
        const invocation = createExampleHogFlowInvocation(hogFlow)
        invocation.stateUnreadable = true

        const result = unreadableStateResult(invocation, hogFlow)

        expect(result).not.toBeNull()
        expect(result?.finished).toBe(true)
        expect(result?.error).toBe('The run state could not be decrypted')
        expect(result?.invocation.state.sensitive).toBe(true)
    })

    it('cancels invocations whose workflow is no longer active', () => {
        const archivedFlow = new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('archived').build()
        const invocation = createExampleHogFlowInvocation(archivedFlow)

        const result = cancelInactiveHogFlowResult(invocation, archivedFlow)

        expect(result).not.toBeNull()
        expect(result?.finished).toBe(true)
        expect(result?.canceled).toBe(true)
    })
})
