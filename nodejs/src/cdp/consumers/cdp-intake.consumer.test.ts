import { KafkaConsumer as RdKafkaConsumer } from 'node-rdkafka'

import { defaultConfig } from '~/common/config/config'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'

import { Hub } from '../../types'
import { CdpIntakeConsumer } from './cdp-intake.consumer'

// Records the config librdkafka receives, and still builds the real client so librdkafka validates it.
jest.mock('node-rdkafka', () => {
    const actual = jest.requireActual('node-rdkafka')
    return {
        ...actual,
        KafkaConsumer: jest.fn((globalConfig, topicConfig) => new actual.KafkaConsumer(globalConfig, topicConfig)),
    }
})

describe('CdpIntakeConsumer', () => {
    let hub: Hub
    let consumer: CdpIntakeConsumer | undefined
    const originalRack = defaultConfig.KAFKA_CLIENT_RACK
    const originalUseV2 = defaultConfig.CONSUMER_USE_V2

    beforeAll(async () => {
        hub = await createHub({ CDP_INTAKE_DLQ_DRAIN: true })
    })

    afterAll(async () => {
        await closeHub(hub)
    })

    beforeEach(() => {
        jest.mocked(RdKafkaConsumer).mockClear()
        defaultConfig.KAFKA_CLIENT_RACK = 'use1-az1'
    })

    afterEach(async () => {
        await consumer?.stop()
        consumer = undefined
        defaultConfig.KAFKA_CLIENT_RACK = originalRack
        defaultConfig.CONSUMER_USE_V2 = originalUseV2
    })

    const rackByGroup = (): Record<string, unknown> =>
        Object.fromEntries(
            jest.mocked(RdKafkaConsumer).mock.calls.map(([config]) => [config['group.id'], config['client.rack']])
        )

    it.each([
        { useV2: false, preferLeader: false, liveRack: 'use1-az1' },
        { useV2: false, preferLeader: true, liveRack: '' },
        { useV2: true, preferLeader: false, liveRack: 'use1-az1' },
        { useV2: true, preferLeader: true, liveRack: '' },
    ])(
        "with CDP_INTAKE_PREFER_LEADER_READS=$preferLeader and CONSUMER_USE_V2=$useV2, the live consumer sends client.rack '$liveRack' and the drain keeps the pod rack",
        ({ useV2, preferLeader, liveRack }) => {
            defaultConfig.CONSUMER_USE_V2 = useV2
            hub.CDP_INTAKE_PREFER_LEADER_READS = preferLeader

            consumer = new CdpIntakeConsumer(hub, createCdpConsumerDeps(hub), 'transactional-email')

            expect(rackByGroup()).toEqual({
                'cdp-intake-transactional-email-consumer': liveRack,
                'cdp-intake-transactional-email-consumer-dlq-drain': 'use1-az1',
            })
        }
    )
})
