import type { DataFrame } from '../../../query/queryTypes'
import {
    MAX_CATEGORIES,
    averageValue,
    boxPlotFromFrames,
    calendarFromFrames,
    categoriesFromFrames,
    countryValuesFromFrames,
    flameFromFrames,
    flowsFromFrames,
    hasNoScatterAxis,
    latestValue,
    scatterFromFrames,
    slopeFromFrames,
    splitPrevious,
    totalValue,
} from './frameShapes'

const rows = (labels: string[], values: unknown[]): DataFrame => ({
    fields: [
        { name: 'label', type: 'string', values: labels },
        { name: 'value', type: 'number', values },
    ],
})
const series = (name: string, values: (number | null)[]): DataFrame => ({
    name,
    fields: [
        { name: 'time', type: 'time', values: values.map((_, day) => `2026-11-0${day + 1}`) },
        { name: 'value', type: 'number', values },
    ],
})

const total: DataFrame = { name: 't', fields: [{ name: 'v', type: 'number', values: [7] }] }

describe('frameShapes', () => {
    it.each([
        { shape: 'a row per category', frames: [rows(['a', 'b'], [3, undefined])], expected: [3, 0] },
        { shape: 'a frame per series', frames: [series('a', [1, null, 2]), series('b', [4])], expected: [3, 4] },
        {
            shape: 'a total without times',
            frames: [total],
            expected: [7],
        },
        { shape: 'rows from every target', frames: [rows(['a'], [1]), rows(['a'], [2])], expected: [1, 2] },
    ])('values each category from $shape without a NaN', ({ frames, expected }) => {
        expect(categoriesFromFrames(frames).map((one) => one.data[0])).toEqual(expected)
    })

    it('sums a calendar by day and hour from day and hour fields or from times, first day of the week on top', () => {
        const cells: DataFrame = {
            fields: [
                { name: 'day', type: 'number', values: [7, 1] },
                { name: 'hour', type: 'number', values: [9, 23] },
                { name: 'value', type: 'number', values: [4, 2] },
            ],
        }
        // 2026-11-01 is a Sunday.
        const times: DataFrame = {
            fields: [
                { name: 'time', type: 'time', values: ['2026-11-01T09:00:00Z', '2026-11-08T09:30:00Z'] },
                { name: 'value', type: 'number', values: [1, 5] },
            ],
        }

        const calendar = calendarFromFrames([cells, times], 'monday')

        expect(calendar?.yLabels).toEqual(['Sun', 'Sat', 'Fri', 'Thu', 'Wed', 'Tue', 'Mon'])
        expect(calendar?.cells[0][9]).toBe(10)
        expect(calendar?.cells[6][23]).toBe(2)
        expect(calendarFromFrames([times], 'sunday', 'America/Los_Angeles')?.cells[6][1]).toBe(6)
        expect(calendarFromFrames([total], 'sunday')).toBeNull()
    })

    it('plots a series over times given as epoch numbers', () => {
        const frame: DataFrame = {
            fields: [
                { name: 'time', type: 'time', values: [1000, 2000] },
                { name: 'value', type: 'number', values: [3, 4] },
            ],
        }

        expect(scatterFromFrames([frame]).series[0].points).toEqual([
            { x: 1000, y: 3 },
            { x: 2000, y: 4 },
        ])
    })

    it('finds nothing to plot a total against in a scatter chart', () => {
        const pairs: DataFrame = {
            fields: [
                { name: 'x', type: 'number', values: [1] },
                { name: 'y', type: 'number', values: [2] },
            ],
        }

        expect(hasNoScatterAxis([total])).toBe(true)
        expect(hasNoScatterAxis([series('a', [1])])).toBe(false)
        expect(hasNoScatterAxis([pairs])).toBe(false)
    })

    it('summarizes each frame into interpolated quartiles, and an empty frame into no box', () => {
        const { series: boxes } = boxPlotFromFrames([series('a', [10, 1, 3, 2]), series('b', [])])

        expect(boxes[0].data).toEqual([{ min: 1, p25: 1.75, median: 2.5, mean: 4, p75: 4.75, max: 10 }, null])
    })

    it('gives boxes of frames that share a name their own labels', () => {
        const { labels } = boxPlotFromFrames([series('p50', [1]), series('p50', [2]), series('p99', [3])])

        expect(labels).toEqual(['p50', 'p50 (2)', 'p99'])
    })

    it('reads flows and stacks from every frame, and keeps the largest flows', () => {
        const flow = (source: string, target: string, value: number): DataFrame => ({
            fields: [
                { name: 'source', type: 'string', values: [source] },
                { name: 'target', type: 'string', values: [target] },
                { name: 'value', type: 'number', values: [value] },
            ],
        })
        const many = Array.from({ length: 600 }, (_, row) => flow('a', `t${row}`, row + 1))

        expect(flowsFromFrames([flow('a', 'b', 1), flow('b', 'c', 2)]).links).toHaveLength(2)
        expect(flowsFromFrames(many).links).toHaveLength(500)
        expect(flowsFromFrames(many).links[0].target).toBe('t599')
        expect(flameFromFrames([rows(['main'], [3]), rows(['idle'], [1])]).value).toBe(4)
    })

    it('merges folded stacks that share a prefix and sums their widths up the tree', () => {
        const root = flameFromFrames([rows(['main;render', 'main;fetch', 'idle'], [3, 2, 1])])

        expect(root.value).toBe(6)
        expect(root.children?.map((child) => [child.name, child.value])).toEqual([
            ['main', 5],
            ['idle', 1],
        ])
        expect(root.children?.[0].children?.map((child) => child.name)).toEqual(['render', 'fetch'])
    })

    it('starts a slope at the first date any series was measured, keeping a gap for a series missing there', () => {
        const { labels, series: slopes } = slopeFromFrames([series('a', [null, 10, 20]), series('b', [null, null, 5])])

        expect(labels).toEqual(['2026-11-02', '2026-11-03'])
        expect(slopes.map((one) => one.data)).toEqual([
            [10, 20],
            [NaN, 5],
        ])
    })

    it('keeps the root of a fallback flow apart from a category named like it', () => {
        const { links } = flowsFromFrames([series('All', [1, 2])])

        expect(links).toHaveLength(1)
        expect(links[0].source).not.toBe(links[0].target)
    })

    it('keeps only the largest categories, in their order', () => {
        const count = MAX_CATEGORIES + 10
        const labels = Array.from({ length: count }, (_, row) => `c${row}`)
        const values = labels.map((_, row) => (row === 0 ? 1_000 : row))

        const kept = categoriesFromFrames([rows(labels, values)]).map((one) => one.label)

        expect(kept).toHaveLength(MAX_CATEGORIES)
        expect(kept[0]).toBe('c0')
        expect(kept).not.toContain('c1')
    })

    it.each([
        { reduce: 'latest', read: latestValue, values: [4, 6, null], expected: 6 },
        { reduce: 'average', read: averageValue, values: [4, 6, null], expected: 10 / 3 },
        { reduce: 'average', read: averageValue, values: [], expected: null },
        { reduce: 'total', read: totalValue, values: [4, 6, null], expected: 10 },
        { reduce: 'total', read: totalValue, values: [4, 6, null], total: 7, expected: 7 },
    ])(
        'reads the $reduce value of the first frame, counting a missing point as 0 in an average',
        ({ read, values, total, expected }) => {
            const first = total === undefined ? series('a', values) : { ...series('a', values), meta: { total } }
            expect(read([first, series('b', [100])])).toBe(expected)
        }
    )

    it('bounds the tree a single long stack builds', () => {
        const root = flameFromFrames([rows(['a;'.repeat(100_000)], [1])])

        const ids: string[] = []
        for (let node = root.children?.[0]; node; node = node.children?.[0]) {
            ids.push(node.id ?? '')
        }
        expect(ids.length).toBeLessThanOrEqual(256)
        expect(Math.max(...ids.map((id) => id.length))).toBeLessThan(20)
    })

    const country = (code: string, value: number, previous = false): DataFrame => ({
        name: 'Pageview',
        labels: { series_index: '0', breakdown: '$geoip_country_code', breakdown_value: code },
        fields: [{ name: 'value', type: 'number', values: [value] }],
        ...(previous ? { meta: { previous } } : {}),
    })

    it.each([
        {
            shape: 'a trends breakdown, skipping the previous period and the other bucket',
            frames: [
                country('US', 5),
                country('de', 3),
                country('US', 9, true),
                country('$$_posthog_breakdown_other_$$', 4),
            ],
            expected: { US: 5, DE: 3 },
        },
        {
            shape: 'SQL rows, adding up a country named twice',
            frames: [rows(['GB', 'FR', 'GB'], [1, 2, 3])],
            expected: { GB: 4, FR: 2 },
        },
        {
            shape: 'a list of breakdowns, which sends each value as a JSON array',
            frames: [country('["US"]', 5), country('["US", "Chrome"]', 2), country('[not json', 1)],
            expected: { US: 5 },
        },
        { shape: 'frames without a country', frames: [total], expected: {} },
    ])('values each country from $shape', ({ frames, expected }) => {
        const countries = countryValuesFromFrames(frames)
        expect(Object.fromEntries(Array.from(countries, ([code, { value }]) => [code, value]))).toEqual(expected)
    })

    it('keeps the breakdown labels of a country, so a click filters on it', () => {
        expect(countryValuesFromFrames([country('US', 5)]).get('US')?.labels).toMatchObject({
            breakdown: '$geoip_country_code',
            breakdown_value: 'US',
        })
    })

    it.each([
        { case: 'growth', previous: [2, 2], change: 50 },
        { case: 'a drop', previous: [4, 4], change: -25 },
        { case: 'a previous total of 0', previous: [0, 0], change: null },
        { case: 'averages over a longer previous period', previous: [3, 3, 3], summary: 'average' as const, change: 0 },
        { case: 'range totals that the points overcount', previous: [3, 3], totals: [4, 5], change: -20 },
    ])('measures the first series against its previous period: $case', ({ previous, summary, totals, change }) => {
        const result = splitPrevious(
            [
                { ...series('a', [3, 3]), meta: { total: totals?.[0] } },
                series('b', [100, 100]),
                { ...series('b (previous)', [1, 1]), meta: { previous: true } },
                { ...series('a (previous)', previous), meta: { previous: true, total: totals?.[1] } },
            ],
            summary
        )

        expect(result.current.map((frame) => frame.name)).toEqual(['a', 'b'])
        expect(result.change).toBe(change)
    })
})
