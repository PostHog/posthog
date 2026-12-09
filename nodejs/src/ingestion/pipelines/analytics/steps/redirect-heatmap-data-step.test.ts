import { HEATMAPS_INGESTION_OUTPUT } from '~/common/outputs'
import { parseJSON } from '~/common/utils/json-parse'
import { PipelineResultType } from '~/ingestion/framework/results'
import { createTestEventHeaders } from '~/tests/helpers/event-headers'
import { createTestPipelineEvent } from '~/tests/helpers/pipeline-event'
import { createRecordingIngestionOutputs } from '~/tests/helpers/recording-ingestion-outputs'
import { EventHeaders, PipelineEvent } from '~/types'

import { createRedirectHeatmapDataStep } from './redirect-heatmap-data-step'

const TOKEN = 'phc_heatmap_token'
const TIMESTAMP = '2026-03-19T14:29:58.123Z'
const NOW = '2026-03-19T14:30:00.000Z'

const HEATMAP_DATA = { 'https://example.com/b': [{ x: 10, y: 20, target_fixed: false, type: 'click' }] }
const SCROLL_DEPTH = {
    $prev_pageview_pathname: '/a',
    $prev_pageview_max_scroll: 1200,
    $current_url: 'https://example.com/b',
}
const PAGE = {
    $viewport_height: 800,
    $viewport_width: 1280,
    $session_id: 'session-1',
    $browser: 'Chrome',
}

describe('createRedirectHeatmapDataStep', () => {
    const run = async (event: Partial<PipelineEvent>, headers: Partial<EventHeaders> = {}) => {
        const recording = createRecordingIngestionOutputs([HEATMAPS_INGESTION_OUTPUT])
        const step = createRedirectHeatmapDataStep(recording.outputs)
        const input = {
            headers: createTestEventHeaders({
                token: TOKEN,
                distinct_id: 'user-1',
                timestamp: String(Date.parse(TIMESTAMP)),
                now: new Date(NOW),
                ...headers,
            }),
            event: {
                event: createTestPipelineEvent({
                    distinct_id: 'user-1',
                    ip: '203.0.113.7',
                    now: NOW,
                    timestamp: TIMESTAMP,
                    ...event,
                }),
            },
        }
        const result = await step(input)
        if (result.type !== PipelineResultType.OK) {
            throw new Error(`expected an OK result, got ${result.type}`)
        }
        await Promise.all(result.sideEffects)
        return { input, output: result.value, messages: recording.messages(HEATMAPS_INGESTION_OUTPUT) }
    }

    it('sends a capture v1 event’s heatmap data to the heatmaps pipeline as capture does for legacy events', async () => {
        const { output, messages } = await run({
            properties: { ...PAGE, ...SCROLL_DEPTH, $heatmap_data: HEATMAP_DATA },
            sent_at: '2026-03-19T14:29:59.000Z',
            offset: 5,
        })

        expect(messages).toHaveLength(1)
        const [message] = messages
        const value = parseJSON(message.value!.toString())
        expect(value).toEqual({
            uuid: expect.any(String),
            distinct_id: 'user-1',
            ip: '203.0.113.7',
            data: expect.any(String),
            now: NOW,
            sent_at: '2026-03-19T14:29:59.000Z',
            token: TOKEN,
            event: '$$heatmap',
            timestamp: TIMESTAMP,
        })
        expect(parseJSON(value.data)).toEqual({
            event: '$$heatmap',
            distinct_id: 'user-1',
            properties: {
                ...SCROLL_DEPTH,
                $heatmap_data: HEATMAP_DATA,
                $viewport_height: 800,
                $viewport_width: 1280,
                $session_id: 'session-1',
            },
            timestamp: TIMESTAMP,
            offset: 5,
        })
        // The UUIDv7 time field carries the event timestamp, as capture seeds it.
        expect(parseInt(value.uuid.replace(/-/g, '').slice(0, 12), 16)).toBe(Date.parse(TIMESTAMP))
        expect(message.key).toBe(`${TOKEN}:user-1`)
        expect(message.headers).toEqual({
            token: TOKEN,
            distinct_id: 'user-1',
            event: '$$heatmap',
            uuid: value.uuid,
            timestamp: String(Date.parse(TIMESTAMP)),
            now: NOW,
        })

        // The event keeps the scroll depth that web analytics reads, and loses only the payload.
        expect(output.event.event.properties).toEqual({ ...PAGE, ...SCROLL_DEPTH })
    })

    it('redirects scroll depth alone, with nothing to remove from the event', async () => {
        const { output, messages } = await run({ properties: { ...PAGE, ...SCROLL_DEPTH } })

        expect(messages).toHaveLength(1)
        expect(parseJSON(parseJSON(messages[0].value!.toString()).data).properties).toEqual({
            ...SCROLL_DEPTH,
            $viewport_height: 800,
            $viewport_width: 1280,
            $session_id: 'session-1',
        })
        expect(output.event.event.properties).toEqual({ ...PAGE, ...SCROLL_DEPTH })
    })

    it('partitions a cookieless redirect by IP, as capture does', async () => {
        const { messages } = await run({
            distinct_id: '$posthog_cookieless',
            properties: { ...PAGE, $heatmap_data: HEATMAP_DATA, $cookieless_mode: true, $raw_user_agent: 'Mozilla' },
        })

        expect(messages).toHaveLength(1)
        const value = parseJSON(messages[0].value!.toString())
        expect(messages[0].key).toBe(`${TOKEN}:203.0.113.7`)
        expect(value.is_cookieless_mode).toBe(true)
        expect(parseJSON(value.data).properties).toMatchObject({ $cookieless_mode: true, $raw_user_agent: 'Mozilla' })
    })

    it.each<[string, Partial<PipelineEvent>, Partial<EventHeaders>]>([
        [
            'a legacy event capture already split',
            { properties: { ...PAGE, ...SCROLL_DEPTH, $heatmap_data: HEATMAP_DATA } },
            { skip_heatmap_processing: true },
        ],
        ['an event without heatmap data', { properties: { ...PAGE, $current_url: 'https://example.com/b' } }, {}],
        ['a previous pathname without a current URL', { properties: { ...PAGE, $prev_pageview_pathname: '/a' } }, {}],
        [
            'an event without a distinct id',
            { distinct_id: '', properties: { ...PAGE, $heatmap_data: HEATMAP_DATA } },
            {},
        ],
        ['a $$heatmap event', { event: '$$heatmap', properties: { ...PAGE, $heatmap_data: HEATMAP_DATA } }, {}],
    ])('leaves %s unchanged and redirects nothing', async (_, event, headers) => {
        const { input, output, messages } = await run(event, headers)

        expect(messages).toHaveLength(0)
        expect(output).toEqual(input)
    })
})
