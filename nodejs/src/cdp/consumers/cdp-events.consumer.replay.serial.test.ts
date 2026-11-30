import { createMockJobQueue } from '../../../tests/helpers/mocks/job-queue.mock'
import '../../../tests/helpers/mocks/producer.mock'

import { randomUUID } from 'crypto'
import { Message } from 'node-rdkafka'
import { Pool } from 'pg'

import { closeHub, createHub } from '~/common/utils/db/hub'
import { ProviderEdge, startProviderEdge } from '~/tests/scenarios/provider-edge'
import { ruleOf } from '~/tests/scenarios/provider-edge/faults'

import { createCdpConsumerDeps } from '../../../tests/helpers/cdp'
import { createTestTeamFixture, updateOrganizationAvailableFeatures } from '../../../tests/helpers/sql'
import { Hub, Team } from '../../types'
import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import { HOG_FILTERS_EXAMPLES } from '../_tests/examples'
import { createIncomingEvent, createKafkaMessage } from '../_tests/fixtures'
import { insertHogFlow } from '../_tests/fixtures-hogflows'
import { HogFlow } from '../schema/hogflow'
import { CyclotronV2Janitor } from '../services/cyclotron-v2'
import { CyclotronJobQueuePostgresV2 } from '../services/job-queue/job-queue-postgres-v2'
import { CdpEventsConsumer } from './cdp-events.consumer'

jest.setTimeout(30000)

describe('CdpEventsConsumer when Kafka redelivers a batch it already enqueued', () => {
    let hub: Hub
    let team: Team
    let hogFlow: HogFlow
    let edge: ProviderEdge
    let cyclotron: Pool
    let hogflowQueue: CyclotronJobQueuePostgresV2
    let consumer: CdpEventsConsumer
    let upstreamUrl: string

    const DISTINCT_IDS = ['replay-person-1', 'replay-person-2']

    const batchOf = (): Message[] =>
        DISTINCT_IDS.map((distinctId, offset) =>
            createKafkaMessage(createIncomingEvent(team.id, { distinct_id: distinctId, uuid: uuidOf(distinctId) }), {
                offset,
            })
        )

    const uuidByDistinctId = new Map<string, string>()
    const uuidOf = (distinctId: string): string => uuidByDistinctId.get(distinctId)!

    const consume = async (messages: Message[]): Promise<void> => {
        const { backgroundTask } = await consumer.processBatch(await consumer._parseKafkaBatch(messages))
        await backgroundTask
    }

    const jobsPerEvent = async (): Promise<Record<string, number>> => {
        const { rows } = await cyclotron.query<{ distinct_id: string; jobs: number }>(
            `SELECT distinct_id, count(*)::int AS jobs FROM cyclotron_jobs
             WHERE team_id = $1 AND function_id = $2 GROUP BY distinct_id`,
            [team.id, hogFlow.id]
        )
        return Object.fromEntries(DISTINCT_IDS.map((id) => [id, rows.find((row) => row.distinct_id === id)?.jobs ?? 0]))
    }

    const oneJobPerEvent = Object.fromEntries(DISTINCT_IDS.map((id) => [id, 1]))

    beforeEach(async () => {
        hub = await createHub()
        upstreamUrl = hub.CYCLOTRON_NODE_DATABASE_URL!
        cyclotron = new Pool({ connectionString: upstreamUrl })

        const fixture = await createTestTeamFixture(hub.postgres)
        team = fixture.team
        await updateOrganizationAvailableFeatures(hub.postgres, fixture.organizationId, [
            { key: 'data_pipelines', name: 'Data Pipelines' },
        ])
        jest.spyOn(hub.quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(false)
        DISTINCT_IDS.forEach((distinctId) => uuidByDistinctId.set(distinctId, randomUUID()))

        hogFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withSimpleWorkflow({
                    trigger: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                })
                .build()
        )

        edge = await startProviderEdge({ port: 0 })
        hub.CYCLOTRON_NODE_DATABASE_URL = await edge.pgProxyOf(upstreamUrl)
        hub.CDP_CYCLOTRON_INSERT_MAX_BATCH_SIZE = 1
        hub.CDP_CYCLOTRON_INSERT_PARALLEL_BATCHES = false

        hogflowQueue = new CyclotronJobQueuePostgresV2(hub.CONSUMER_BATCH_SIZE, hub)
        await hogflowQueue.startAsProducer()
        consumer = new CdpEventsConsumer(hub, createCdpConsumerDeps(hub), {
            hogQueue: createMockJobQueue(),
            hogflowQueue,
        })
    })

    afterEach(async () => {
        await hogflowQueue.stopProducer()
        await edge.close()
        await cyclotron.query('DELETE FROM cyclotron_jobs WHERE team_id = $1', [team.id])
        await cyclotron.query('DELETE FROM cyclotron_idempotency_keys WHERE team_id = $1', [team.id])
        await cyclotron.end()
        await closeHub(hub)
    })

    it('starts the workflow once per event when the replayed batch had committed', async () => {
        await consume(batchOf())
        await consume(batchOf())

        expect(await jobsPerEvent()).toEqual(oneJobPerEvent)
    })

    test.each([
        [
            'only the first chunk of the batch committed before the next was refused',
            ruleOf({ name: 'pg.enqueue_refused', dose: { share: 0.5 } }),
        ],
        [
            'the reply to the first committed chunk was lost',
            ruleOf({ name: 'pg.commit_reply_lost', dose: { count: 1 } }),
        ],
    ])('starts the workflow once per event when %s', async (_, fault) => {
        const faultId = edge.addFault(fault)
        await expect(consume(batchOf())).rejects.toThrow()
        edge.removeFault(faultId)
        const committedBeforeReplay = await jobsPerEvent()

        await consume(batchOf())

        expect(committedBeforeReplay).toEqual({ [DISTINCT_IDS[0]]: 1, [DISTINCT_IDS[1]]: 0 })
        expect(await jobsPerEvent()).toEqual(oneJobPerEvent)
    })

    it('does not start the workflow again after the janitor deleted the finished run', async () => {
        await consume(batchOf())
        await cyclotron.query(
            `UPDATE cyclotron_jobs SET status = 'completed', last_transition = NOW() - interval '1 minute'
             WHERE team_id = $1 AND function_id = $2`,
            [team.id, hogFlow.id]
        )
        const janitor = new CyclotronV2Janitor({ pool: { dbUrl: upstreamUrl }, cleanupGraceMs: 0 })
        try {
            await janitor.runOnce()
        } finally {
            await janitor.stop()
        }
        const leftAfterCleanup = await jobsPerEvent()

        await consume(batchOf())

        expect(leftAfterCleanup).toEqual({ [DISTINCT_IDS[0]]: 0, [DISTINCT_IDS[1]]: 0 })
        expect(await jobsPerEvent()).toEqual({ [DISTINCT_IDS[0]]: 0, [DISTINCT_IDS[1]]: 0 })
    })
})
