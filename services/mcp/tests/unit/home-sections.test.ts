import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HomeEvent, HomeMetricFormat, HomeTile, HomeTileResult } from '@/ui-apps/apps/home-data'
import { eventPollDelay, mergeEvents, nextQuietPolls } from '@/ui-apps/components/home/activity/activity-feed'
import { formatMetricValue, metricDelta } from '@/ui-apps/components/home/briefing/briefing-format'
import {
    createTileLoader,
    TILE_TIMED_OUT,
    type TileAnswer,
    type TileJob,
    type TileLoad,
    tileFillOrder,
} from '@/ui-apps/components/home/dashboard/tile-loader'
import { pollRevision, REVISION_POLL_MS, type RevisionPoll } from '@/ui-apps/components/home/revision-poll'

function homeEvent(uuid: string, timestamp: string): HomeEvent {
    return {
        uuid,
        event: '$pageview',
        timestamp,
        distinct_id: 'visitor-1',
        url: 'https://example.com/pricing',
        browser: 'Chrome',
        os: 'macOS',
        city: 'Springfield',
        country_code: 'US',
    }
}

function secondsPast(seconds: number): string {
    return new Date(Date.UTC(2026, 11, 1, 12, 0, seconds)).toISOString()
}

const READY: HomeTileResult = {
    status: 'ready',
    query: { kind: 'TrendsQuery' },
    results: [],
    columns: null,
    last_refresh: '2026-12-01T11:00:00.000Z',
    stale: false,
    truncated: false,
}
const STALE: HomeTileResult = { ...READY, stale: true }
const MISSING: HomeTileResult = { status: 'missing' }

function insightTile(insightId: number, result: HomeTileResult): HomeTile {
    return {
        id: insightId * 10,
        kind: 'insight',
        insight_id: insightId,
        short_id: `insight-${insightId}`,
        name: `Chart ${insightId}`,
        description: null,
        url: `https://us.posthog.com/project/7/insights/insight-${insightId}`,
        text: null,
        layout: { x: 0, y: insightId, w: 6, h: 5 },
        result,
    }
}

describe('latest activity', () => {
    const heldEvents = [homeEvent('second', secondsPast(2)), homeEvent('first', secondsPast(1))]

    it.each([
        {
            name: 'puts a newer event on top and reports it as new',
            held: heldEvents,
            incoming: [homeEvent('third', secondsPast(3))],
            order: ['third', 'second', 'first'],
            added: ['third'],
        },
        {
            name: 'ignores an event it already holds',
            held: heldEvents,
            incoming: [homeEvent('second', secondsPast(2))],
            order: ['second', 'first'],
            added: [],
        },
        {
            name: 'keeps the newest 30 and does not report an event that fell off',
            held: Array.from({ length: 30 }, (_, index) => homeEvent(`held-${index}`, secondsPast(59 - index))),
            incoming: [homeEvent('late', secondsPast(0))],
            order: Array.from({ length: 30 }, (_, index) => `held-${index}`),
            added: [],
        },
    ])('$name', ({ held, incoming, order, added }) => {
        const merged = mergeEvents(held, incoming)

        expect(merged.events.map((event) => event.uuid)).toEqual(order)
        expect(merged.added).toEqual(added)
    })

    it('slows to every 30 s after five quiet polls and speeds back up when an event arrives', () => {
        let quietPolls = 0
        const delays = [0, 0, 0, 0, 0, 2, 0].map((added) => {
            quietPolls = nextQuietPolls(quietPolls, added)
            return eventPollDelay(quietPolls, false)
        })

        expect(delays).toEqual([10_000, 10_000, 10_000, 10_000, 30_000, 10_000, 10_000])
    })

    it('keeps polling every 10 s while it waits for a first event', () => {
        expect(eventPollDelay(12, true)).toBe(10_000)
    })
})

describe('data changes', () => {
    beforeEach(() => {
        vi.useFakeTimers()
    })

    afterEach(() => {
        vi.useRealTimers()
    })

    function answers(...revs: (number | null)[]): RevisionPoll['read'] {
        return async () => ({ part: 'revision', state: 'ready', rev: revs.shift() ?? null })
    }

    it('reloads when the revision changes, but not on the first answer or one the server could not read', async () => {
        const onChange = vi.fn()
        const stop = pollRevision({
            read: answers(4, null, 4, 5),
            seen: { current: null },
            onChange,
            onUnsupported: vi.fn(),
        })

        await vi.advanceTimersByTimeAsync(2 * REVISION_POLL_MS)
        expect(onChange).not.toHaveBeenCalled()
        await vi.advanceTimersByTimeAsync(REVISION_POLL_MS)
        expect(onChange).toHaveBeenCalledTimes(1)
        stop()
    })

    it('reloads after a write made while the poll was stopped, such as when the page was hidden', async () => {
        const seen = { current: null }
        const onChange = vi.fn()

        const stopFirst = pollRevision({ read: answers(4), seen, onChange, onUnsupported: vi.fn() })
        await vi.advanceTimersByTimeAsync(0)
        stopFirst()
        const stopSecond = pollRevision({ read: answers(5), seen, onChange, onUnsupported: vi.fn() })
        await vi.advanceTimersByTimeAsync(0)
        stopSecond()

        expect(onChange).toHaveBeenCalledTimes(1)
    })
})

describe('dashboard tiles', () => {
    it('fills missing tiles first, then stale ones, each in layout order', () => {
        const tiles = [
            insightTile(1, STALE),
            insightTile(2, MISSING),
            insightTile(3, READY),
            insightTile(4, { status: 'computing', query_id: 'query-4' }),
            insightTile(5, MISSING),
            { ...insightTile(6, MISSING), kind: 'text' as const, insight_id: null, text: 'Notes' },
            insightTile(7, STALE),
        ]

        expect(tileFillOrder(tiles)).toEqual([2, 5, 1, 7])
    })

    it('keeps at most three tile calls in flight', async () => {
        const calls: { job: TileJob; answer: (result: TileAnswer) => void }[] = []
        const loader = createTileLoader({
            tiles: [1, 2, 3, 4, 5].map((insightId) => insightTile(insightId, MISSING)),
            call: (job) => new Promise((resolve) => calls.push({ job, answer: resolve })),
            onChange: () => {},
        })

        loader.start()
        expect(calls.map(({ job }) => job.insightId)).toEqual([1, 2, 3])

        calls[0]!.answer(READY)
        await vi.waitFor(() => expect(calls.map(({ job }) => job.insightId)).toEqual([1, 2, 3, 4]))
        loader.dispose()
    })

    describe('a tile that keeps computing', () => {
        beforeEach(() => {
            vi.useFakeTimers()
            vi.setSystemTime(Date.parse('2026-12-01T12:00:00.000Z'))
        })

        afterEach(() => {
            vi.useRealTimers()
        })

        it('polls with its query id, backing off to every 10 s, and gives up after two minutes', async () => {
            const start = Date.now()
            const calls: { job: TileJob; at: number }[] = []
            let loads: ReadonlyMap<number, TileLoad> = new Map()
            const loader = createTileLoader({
                tiles: [insightTile(7, MISSING)],
                call: async (job) => {
                    calls.push({ job, at: Date.now() - start })
                    return { status: 'computing', query_id: 'query-7' }
                },
                onChange: (next) => {
                    loads = next
                },
            })

            loader.start()
            await vi.advanceTimersByTimeAsync(180_000)

            expect(calls.map(({ at }) => at)).toEqual([
                0, 3_000, 7_500, 14_250, 24_250, 34_250, 44_250, 54_250, 64_250, 74_250, 84_250, 94_250, 104_250,
                114_250, 120_000,
            ])
            expect(calls[0]!.job).toEqual({ insightId: 7, mode: 'fill', queryId: null, refreshedAfter: null })
            expect(calls.slice(1).map(({ job }) => job)).toEqual(
                Array(14).fill({ insightId: 7, mode: 'poll', queryId: 'query-7', refreshedAfter: null })
            )
            expect(loads.get(7)).toMatchObject({ status: 'error', error: TILE_TIMED_OUT })
            loader.dispose()
        })

        it('polls after a slow refresh for a result newer than the one the tile shows', async () => {
            const jobs: TileJob[] = []
            const loader = createTileLoader({
                tiles: [insightTile(7, READY)],
                call: async (job) => {
                    jobs.push(job)
                    return { status: 'computing', query_id: null }
                },
                onChange: () => {},
            })

            loader.start()
            loader.refresh(7)
            await vi.advanceTimersByTimeAsync(3_000)

            expect(jobs).toEqual([
                { insightId: 7, mode: 'force', queryId: null, refreshedAfter: null },
                { insightId: 7, mode: 'poll', queryId: null, refreshedAfter: '2026-12-01T11:00:00.000Z' },
            ])
            loader.dispose()
        })
    })
})

describe('key numbers', () => {
    it.each([
        {
            name: 'more visitors is good news',
            change: 0.18,
            higherIsBetter: true,
            tone: 'good',
            direction: 'up',
            text: '18%',
        },
        {
            name: 'fewer visitors is bad news',
            change: -0.18,
            higherIsBetter: true,
            tone: 'bad',
            direction: 'down',
            text: '18%',
        },
        {
            name: 'a lower bounce rate is good news',
            change: -0.042,
            higherIsBetter: false,
            tone: 'good',
            direction: 'down',
            text: '4.2%',
        },
        {
            name: 'a higher bounce rate is bad news',
            change: 0.07,
            higherIsBetter: false,
            tone: 'bad',
            direction: 'up',
            text: '7%',
        },
        {
            name: 'under half a percent is neutral',
            change: 0.004,
            higherIsBetter: true,
            tone: 'neutral',
            direction: 'up',
            text: '0.4%',
        },
        { name: 'no change is flat', change: 0, higherIsBetter: true, tone: 'neutral', direction: 'flat', text: '0%' },
    ])('$name', ({ change, higherIsBetter, tone, direction, text }) => {
        expect(metricDelta(change, higherIsBetter)).toEqual({ tone, direction, text })
    })

    it('shows no change chip without a previous period', () => {
        expect(metricDelta(null, true)).toBeNull()
    })

    it.each<{ value: number | null; format: HomeMetricFormat; text: string }>([
        { value: 1_234, format: 'number', text: '1,234' },
        { value: 4.56, format: 'number', text: '4.6' },
        { value: 12_345, format: 'number', text: '12.3K' },
        { value: 1_250_000, format: 'number', text: '1.3M' },
        { value: 0.412, format: 'percent', text: '41%' },
        { value: 0.042, format: 'percent', text: '4.2%' },
        { value: 130, format: 'duration', text: '2m 10s' },
        { value: null, format: 'number', text: '--' },
    ])('shows $value as $text when it is a $format', ({ value, format, text }) => {
        expect(formatMetricValue(value, format)).toBe(text)
    })
})
