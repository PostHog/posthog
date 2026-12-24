import type { DataFrame } from '../../../query/queryTypes'
import {
    MAX_REMEMBERED_COLORS,
    runningTotals,
    stableSeriesColors,
    timeSeriesFromFrames,
    yAxisFor,
} from './timeSeriesFrames'

const frame = (
    name: string,
    times: string[],
    values: number[],
    extra: { refId?: string; unit?: string } = {}
): DataFrame => ({
    name,
    ...(extra.refId ? { refId: extra.refId } : {}),
    fields: [
        { name: 'time', type: 'time', values: times },
        { name: 'value', type: 'number', values, ...(extra.unit ? { unit: extra.unit } : {}) },
    ],
})
const PALETTE = ['red', 'green', 'blue', 'orange', 'purple']

describe('timeSeriesFromFrames', () => {
    it('lines up frames on their timestamps in time order and leaves a gap where a frame has no value', () => {
        const { labels, series } = timeSeriesFromFrames([
            frame('a', ['2026-11-02', '2026-11-03'], [2, 3]),
            frame('b', ['2026-11-01', '2026-11-02'], [10, 20]),
        ])

        expect(labels).toEqual(['2026-11-01', '2026-11-02', '2026-11-03'])
        expect(series.map((one) => one.data)).toEqual([
            [NaN, 2, 3],
            [10, 20, NaN],
        ])
    })

    it('labels epoch-millisecond times as ISO strings, which the chart reads as dates', () => {
        const { labels, series } = timeSeriesFromFrames([frame('a', ['1793491200000'], [5])])

        expect(labels).toEqual(['2026-11-01T00:00:00.000Z'])
        expect(series[0].data).toEqual([5])
    })

    it('joins a date-only time and a full timestamp that name the same instant', () => {
        const { labels, series } = timeSeriesFromFrames([
            frame('daily', ['2026-11-01', '2026-11-02'], [1, 2], { refId: 'A' }),
            frame('trend', ['2026-11-01T00:00:00.000Z', '2026-11-02T00:00:00.000Z'], [10, 20], { refId: 'B' }),
        ])

        expect(labels).toEqual(['2026-11-01T00:00:00.000Z', '2026-11-02T00:00:00.000Z'])
        expect(series.map((one) => one.data)).toEqual([
            [1, 2],
            [10, 20],
        ])
    })

    it.each([
        { refIds: [undefined], name: 'one series' },
        { refIds: ['A', 'B'], name: 'every target left' },
    ])("keeps the unit's axis when only one unit is left: $name", ({ refIds }) => {
        const { axes } = timeSeriesFromFrames(
            refIds.map((refId) => frame('p95', ['2026-11-01'], [0.2], { refId, unit: 's' }))
        )

        expect(axes).toEqual([{ id: 'left', unit: 's' }])
    })

    it('draws frames from several targets as their own series, with values that have no unit on their own axis', () => {
        const { labels, series, axes } = timeSeriesFromFrames([
            frame('value', ['2026-11-01T01:00', '2026-11-01T02:00'], [0.2, 0.3], { refId: 'A', unit: 's' }),
            frame('value', ['2026-11-01T00:00', '2026-11-01T01:00'], [5, 7], { refId: 'B' }),
        ])

        expect(labels).toEqual(['2026-11-01T00:00', '2026-11-01T01:00', '2026-11-01T02:00'])
        expect(series.map(({ key, label, data, yAxisId }) => ({ key, label, data, yAxisId }))).toEqual([
            { key: 'A:value', label: 'value', data: [NaN, 0.2, 0.3], yAxisId: undefined },
            { key: 'B:value', label: 'value', data: [5, 7, NaN], yAxisId: 'unit-1' },
        ])
        expect(axes).toEqual([
            { id: 'left', unit: 's' },
            { id: 'unit-1', unit: '' },
        ])
    })

    it("keeps each series' colour when another target returns nothing", () => {
        const latency = frame('p95', ['2026-11-01'], [1], { refId: 'B' })
        const errors = frame('errors', ['2026-11-01'], [2], { refId: 'C' })
        const assigned = new Map<string, number>()
        const both = timeSeriesFromFrames(
            [frame('deploys', ['2026-11-01'], [3], { refId: 'A' }), latency, errors],
            PALETTE,
            assigned
        )
        const withoutA = timeSeriesFromFrames([latency, errors], PALETTE, assigned)

        expect(withoutA.series.map((one) => one.color)).toEqual(both.series.slice(1).map((one) => one.color))
        expect(new Set(both.series.map((one) => one.color)).size).toBe(3)
    })

    it('gives frames of one target that share a name their own keys', () => {
        const { series } = timeSeriesFromFrames([
            frame('api', ['2026-11-01'], [1], { refId: 'A' }),
            frame('api', ['2026-11-01'], [2], { refId: 'A' }),
        ])

        expect(series.map((one) => one.key)).toEqual(['A:api', 'A:api#2'])
    })

    it('keeps the colour a collision gave a series when the series it collided with goes away', () => {
        // `B:requests` and `C:value` hash to the same slot of a five-colour palette.
        const requests = frame('requests', ['2026-11-01'], [1], { refId: 'B' })
        const value = frame('value', ['2026-11-01'], [2], { refId: 'C' })
        const assigned = new Map<string, number>()
        const both = timeSeriesFromFrames([requests, value], PALETTE, assigned)
        const withoutB = timeSeriesFromFrames([value], PALETTE, assigned)

        expect(both.series[0].color).not.toEqual(both.series[1].color)
        expect(withoutB.series[0].color).toEqual(both.series[1].color)
    })

    it('leaves a lone series to the first palette colour and colours each series of a breakdown by key', () => {
        const lone = timeSeriesFromFrames([frame('a', ['2026-11-01'], [1])], PALETTE)
        const breakdown = timeSeriesFromFrames(
            [frame('Chrome', ['2026-11-01'], [1]), frame('Safari', ['2026-11-01'], [2])],
            PALETTE
        )

        expect(lone.series[0].color).toBeUndefined()
        expect(new Set(breakdown.series.map((one) => one.color)).size).toBe(2)
        expect(breakdown.series.every((one) => one.color && PALETTE.includes(one.color))).toBe(true)
    })
    it("draws a previous period on the current period's times, dashed in the colour of the series it repeats", () => {
        const previous = { ...frame('a (previous)', ['2026-10-25', '2026-10-26'], [1, 2]), meta: { previous: true } }
        const { labels, series } = timeSeriesFromFrames(
            [frame('a', ['2026-11-01', '2026-11-02'], [3, 4]), frame('b', ['2026-11-01'], [5]), previous],
            PALETTE
        )

        expect(labels).toEqual(['2026-11-01', '2026-11-02'])
        expect(series[2]).toMatchObject({ data: [1, 2], color: series[0].color, stroke: { pattern: [6, 4] } })
    })

    it('lines a monthly previous period up with the current months', () => {
        const previous = {
            ...frame('a (previous)', ['2026-12-01', '2027-01-01', '2027-02-01'], [1, 2, 3]),
            meta: { previous: true },
        }
        const { labels, series } = timeSeriesFromFrames([
            frame('a', ['2027-01-01', '2027-02-01', '2027-03-01'], [4, 5, 6]),
            previous,
        ])

        expect(labels).toEqual(['2027-01-01', '2027-02-01', '2027-03-01'])
        expect(series[1].data).toEqual([1, 2, 3])
    })
})

describe('stableSeriesColors', () => {
    it('gives series that come back together different colours after each was drawn alone', () => {
        // `B:requests` and `C:value` hash to the same slot of a five-colour palette.
        const assigned = new Map<string, number>()
        stableSeriesColors(['B:requests'], PALETTE, assigned)
        stableSeriesColors(['C:value'], PALETTE, assigned)
        const colors = stableSeriesColors(['B:requests', 'C:value'], PALETTE, assigned)

        expect(colors.get('B:requests')).not.toEqual(colors.get('C:value'))
    })

    it('cycles through the palette again when a chart draws more series than it has colours', () => {
        const keys = Array.from({ length: PALETTE.length * 2 }, (_, index) => `k${index}`)
        const colors = stableSeriesColors(keys, PALETTE)

        expect(keys.map((key) => colors.get(key))).toEqual([...PALETTE, ...PALETTE])
    })

    it('keeps each key on its slot when charts on one board draw with palettes of different lengths', () => {
        const long = ['c0', 'c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7']
        const keys = ['Chrome', 'Edge', 'Firefox', 'Safari']
        const assigned = new Map<string, number>()
        const first = stableSeriesColors(keys, long, assigned)
        const short = stableSeriesColors(keys, PALETTE, assigned)
        const again = stableSeriesColors(keys, long, assigned)

        expect(again).toEqual(first)
        expect([...short.values()].every((color) => PALETTE.includes(color))).toBe(true)
    })

    it('forgets the oldest colours of series no longer drawn once it remembers too many', () => {
        const assigned = new Map<string, number>()
        for (let refresh = 0; refresh < 3; refresh++) {
            stableSeriesColors(
                Array.from({ length: MAX_REMEMBERED_COLORS }, (_, index) => `${refresh}:${index}`),
                PALETTE,
                assigned
            )
        }

        expect(assigned.size).toBe(MAX_REMEMBERED_COLORS)
        expect(assigned.has('2:0')).toBe(true)
        expect(assigned.has('0:0')).toBe(false)
    })
})

describe('yAxisFor', () => {
    it("formats each axis using only its own series' values", () => {
        const { axes, series } = timeSeriesFromFrames([
            frame('memory', ['2026-11-01'], [2048], { refId: 'A', unit: 'By' }),
            frame('cache hits', ['2026-11-01'], [0.5], { refId: 'B', unit: '1' }),
        ])
        const config = yAxisFor(axes, series)
        const [bytes, ratio] = Array.isArray(config) ? config : [config]

        expect(bytes.tickFormatter?.(2048)).toBe('2 KiB')
        expect(ratio.tickFormatter?.(0.5)).toBe('50%')
    })
})

describe('runningTotals', () => {
    it('adds up in time order when the rows come newest first', () => {
        const frame: DataFrame = {
            fields: [
                { name: 'time', type: 'time', values: ['2026-11-02', '2026-11-01'] },
                { name: 'value', type: 'number', values: [20, 10] },
            ],
        }

        expect(runningTotals([frame])[0].fields[1].values).toEqual([30, 10])
    })
})
