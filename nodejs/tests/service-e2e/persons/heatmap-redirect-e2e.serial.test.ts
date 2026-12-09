// Pins the analytics lane's heatmap redirect from config to Kafka: the topic setting turns the
// step on, the output registration resolves it, and the stored event loses only `$heatmap_data`.
// The step's unit tests and the heatmaps pipeline's parity test cover the message itself.
import { defaultConfig } from '~/common/config/config'
import { KAFKA_HEATMAPS_INGESTION } from '~/common/config/kafka-topics'
import { parseJSON } from '~/common/utils/json-parse'
import { AnalyticsTestIngester } from '~/tests/helpers/analytics-test-ingester'
import { Clickhouse } from '~/tests/helpers/clickhouse'
import { waitForExpect } from '~/tests/helpers/expectations'
import {
    EventBuilder,
    createKafkaMessages,
    createTestWithTeamIngester,
    ensureIngestionE2EInfraReady,
    fetchEvents,
    waitForKafkaMessages,
} from '~/tests/helpers/ingestion-e2e'
import { KafkaTopicTail, tailKafkaTopic } from '~/tests/helpers/kafka'
import { PersonhogTestStack, startPersonhogTestStack } from '~/tests/helpers/personhog-stack'

jest.mock('~/common/utils/logger')

jest.setTimeout(300_000)

describe('Heatmap redirect E2E', () => {
    let startedStack: Promise<PersonhogTestStack> | undefined
    const personhogStack = (): Promise<PersonhogTestStack> =>
        (startedStack ??= startPersonhogTestStack({
            personsDatabaseUrl: defaultConfig.PERSONS_DATABASE_URL,
            kafkaHosts: defaultConfig.KAFKA_HOSTS,
        }))
    const testWithTeamIngester = createTestWithTeamIngester({}, async (infra) => {
        const stack = await personhogStack()
        stack.assertRunning()
        return new AnalyticsTestIngester({ ...infra.config, ...stack.config })
    })

    let clickhouse: Clickhouse
    let tail: KafkaTopicTail | undefined

    beforeAll(async () => {
        clickhouse = Clickhouse.create()
        await ensureIngestionE2EInfraReady()
    })

    afterAll(async () => {
        try {
            await tail?.close()
            clickhouse.close()
        } finally {
            await (await startedStack)?.stop()
        }
    })

    testWithTeamIngester(
        'a $pageview that capture did not split sends its heatmap data to the heatmaps pipeline',
        { pluginServerConfig: { INGESTION_OUTPUT_HEATMAPS_INGESTION_TOPIC: KAFKA_HEATMAPS_INGESTION } },
        async ({ ingester, team, kafkaProducer, token }) => {
            tail = await tailKafkaTopic(KAFKA_HEATMAPS_INGESTION)
            const heatmapData = { 'https://example.com/b': [{ x: 10, y: 20, target_fixed: false, type: 'click' }] }
            const event = new EventBuilder(team)
                .withEvent('$pageview')
                .withProperties({
                    $current_url: 'https://example.com/b',
                    $prev_pageview_pathname: '/a',
                    $prev_pageview_max_scroll: 1200,
                    $viewport_height: 800,
                    $viewport_width: 1280,
                    $heatmap_data: heatmapData,
                })
                .build()

            await ingester.handleKafkaBatch(createKafkaMessages([event], token))
            await waitForKafkaMessages(kafkaProducer)

            const redirects = await waitForExpect(async () => {
                const rows = (await tail!.read())
                    .map((message) => parseJSON(message.value!.toString()))
                    .filter((value) => value.token === token)
                expect(rows).toHaveLength(1)
                return rows
            }, 30_000)
            expect(redirects[0].event).toBe('$$heatmap')
            expect(parseJSON(redirects[0].data).properties).toMatchObject({
                $heatmap_data: heatmapData,
                $prev_pageview_pathname: '/a',
            })

            const events = await waitForExpect(async () => {
                const rows = await fetchEvents(clickhouse, team.id)
                expect(rows).toHaveLength(1)
                return rows
            }, 30_000)
            expect(events[0].event).toBe('$pageview')
            expect(events[0].properties.$heatmap_data).toBeUndefined()
            expect(events[0].properties.$prev_pageview_pathname).toBe('/a')
        }
    )
})
