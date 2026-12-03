import { makeSeries } from '../testing'
import { seriesKeysAtCursor } from './band-slot'
import { createBarScales } from './scales'
import type { ChartDimensions } from './types'

const DIMS: ChartDimensions = {
    width: 400,
    height: 200,
    plotLeft: 0,
    plotTop: 0,
    plotWidth: 400,
    plotHeight: 200,
}

const LABELS = ['Mon', 'Tue']
const SHAPE = { present: true }

describe('seriesKeysAtCursor', () => {
    it('finds the series under the cursor in a grouped layout', () => {
        const series = [
            { key: 'a', data: [SHAPE, SHAPE] },
            { key: 'b', data: [SHAPE, SHAPE] },
        ]
        const scales = createBarScales(
            series.map((s) => makeSeries({ key: s.key, data: [1, 2] })),
            LABELS,
            DIMS,
            { barLayout: 'grouped' }
        )
        const centerOf = (key: string): number =>
            scales.band('Mon')! + scales.group!(key)! + scales.group!.bandwidth() / 2
        const hitsAt = (x: number): string[] =>
            Array.from(
                seriesKeysAtCursor({
                    series,
                    label: 'Mon',
                    dataIndex: 0,
                    cursor: { x, y: 100 },
                    scales,
                    grouped: true,
                })
            )

        expect(hitsAt(centerOf('a'))).toEqual(['a'])
        expect(hitsAt(centerOf('b'))).toEqual(['b'])
    })

    it('returns empty when the cursor is in the gap before a band', () => {
        const series = [{ key: 'a', data: [SHAPE, SHAPE] }]
        const scales = createBarScales([makeSeries({ key: 'a', data: [1, 2] })], LABELS, DIMS, {
            barLayout: 'stacked',
        })

        const hits = seriesKeysAtCursor({
            series,
            label: 'Mon',
            dataIndex: 0,
            cursor: { x: scales.band('Mon')! - 5, y: 100 },
            scales,
            grouped: false,
        })

        expect(hits.size).toBe(0)
    })

    it('reads the band along y when horizontal', () => {
        const series = [{ key: 'a', data: [SHAPE, SHAPE] }]
        const scales = createBarScales([makeSeries({ key: 'a', data: [1, 2] })], LABELS, DIMS, {
            barLayout: 'stacked',
            axisOrientation: 'horizontal',
        })

        const hits = seriesKeysAtCursor({
            series,
            label: 'Tue',
            dataIndex: 1,
            cursor: { x: -50, y: scales.band('Tue')! + scales.band.bandwidth() / 2 },
            scales,
            grouped: false,
            horizontal: true,
        })

        expect(Array.from(hits)).toEqual(['a'])
    })

    it('skips an index where the series has no shape', () => {
        const series = [{ key: 'a', data: [SHAPE, null] }]
        const scales = createBarScales([makeSeries({ key: 'a', data: [1, 2] })], LABELS, DIMS, {
            barLayout: 'stacked',
        })

        const hits = seriesKeysAtCursor({
            series,
            label: 'Tue',
            dataIndex: 1,
            cursor: { x: scales.band('Tue')! + scales.band.bandwidth() / 2, y: 100 },
            scales,
            grouped: false,
        })

        expect(hits.size).toBe(0)
    })
})
