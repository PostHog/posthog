import { computeViolinShape, computeViolinShapes, densityProfile, summarizeViolin } from './computeViolinLayout'
import type { ViolinPlotDatum, ViolinShape } from './types'

const CLUSTER: ViolinPlotDatum = { values: [8, 9, 10, 10, 11, 11, 11, 12, 12, 13] }

describe('computeViolinLayout', () => {
    describe('summarizeViolin', () => {
        it('leaves values that are not positive out of the summary on a log axis', () => {
            const summary = summarizeViolin({ values: [-1, 0, 10, 100, 1000] }, true)

            expect(summary).toMatchObject({ count: 3, min: 10, median: 100, max: 1000 })
            expect(summary?.mean).toBeCloseTo(370)
        })

        it('keeps values that are not positive in the summary on a linear axis', () => {
            expect(summarizeViolin({ values: [-1, 0, 10, 100, 1000] })).toMatchObject({ count: 5, min: -1, median: 10 })
        })

        it('summarizes the observations', () => {
            expect(summarizeViolin({ values: [1, 2, 3, 4, 5] })).toEqual({
                count: 5,
                min: 1,
                p25: 2,
                median: 3,
                mean: 3,
                p75: 4,
                max: 5,
            })
        })

        it('interpolates between observations for the quartiles', () => {
            const summary = summarizeViolin({ values: [4, 1, 3, 2] })

            expect(summary).toMatchObject({ p25: 1.75, median: 2.5, p75: 3.25 })
        })

        it('ignores values that are not finite', () => {
            const summary = summarizeViolin({ values: [1, Number.NaN, 3, Number.POSITIVE_INFINITY] })

            expect(summary).toMatchObject({ count: 2, min: 1, max: 3, mean: 2 })
        })

        it.each([
            ['no observations', { values: [] }],
            ['only non-finite observations', { values: [Number.NaN, Number.NEGATIVE_INFINITY] }],
        ])('returns null for %s', (_name, datum) => {
            expect(summarizeViolin(datum)).toBeNull()
        })
    })

    describe('densityProfile', () => {
        const SORTED = [8, 9, 10, 10, 11, 11, 11, 12, 12, 13]

        it('samples evenly from the low to the high end', () => {
            const profile = densityProfile(SORTED, 0, 20, 1, 5)

            expect(profile.map((point) => point.value)).toEqual([0, 5, 10, 15, 20])
        })

        it('peaks where the observations cluster', () => {
            const profile = densityProfile(SORTED, 5, 16, 1, 45)
            const peak = profile.reduce((widest, point) => (point.density > widest.density ? point : widest))

            expect(peak.value).toBeGreaterThan(10)
            expect(peak.value).toBeLessThan(12)
        })

        it('is zero beyond the reach of every observation', () => {
            const profile = densityProfile(SORTED, 0, 30, 1, 31)

            expect(profile[0].density).toBe(0)
            expect(profile[30].density).toBe(0)
        })

        it('matches the unwindowed sum where the kernel is not truncated', () => {
            const [point] = densityProfile([1, 2], 1.5, 1.5, 1, 1)
            const expected = 2 * Math.exp(-0.5 * 0.5 ** 2)

            expect(point.density).toBeCloseTo(expected, 12)
        })
    })

    describe('computeViolinShape', () => {
        function shapeFor(datum: ViolinPlotDatum, showPoints = true): ViolinShape {
            return computeViolinShape(datum, { showPoints })!
        }

        it('peaks at full width, tapers to the tips, and runs from the lowest value to the highest', () => {
            const { outline } = shapeFor(CLUSTER)
            const values = outline.map((point) => point.value)

            expect(Math.max(...outline.map((point) => point.width))).toBe(1)
            expect(outline[0].width).toBeLessThan(0.5)
            expect(outline[outline.length - 1].width).toBeLessThan(0.5)
            expect(values).toEqual([...values].sort((a, b) => a - b))
        })

        it('draws one marker per observation', () => {
            expect(shapeFor(CLUSTER).markers).toHaveLength(CLUSTER.values.length)
        })

        it('draws no markers when points are off', () => {
            expect(shapeFor(CLUSTER, false).markers).toEqual([])
        })

        it('caps the markers for a very large group', () => {
            const values = Array.from({ length: 5000 }, (_, i) => (i * 7919) % 1000)

            expect(shapeFor({ values }).markers).toHaveLength(500)
        })

        it.each([
            ['no observations', { values: [] }],
            ['only non-finite observations', { values: [Number.NaN] }],
        ])('returns null for %s', (_name, datum) => {
            expect(computeViolinShape(datum, { showPoints: true })).toBeNull()
        })

        it('estimates the density on a log axis and drops values that cannot be placed on it', () => {
            const shape = computeViolinShape({ values: [-1, 0, 10, 100, 1000] }, { logScale: true, showPoints: true })!

            expect(shape.markers.map(Math.round)).toEqual([10, 100, 1000])
            expect(shape.outline.every((point) => point.value > 0 && Number.isFinite(point.value))).toBe(true)
        })
    })

    describe('computeViolinShapes', () => {
        it('keeps each shape at its data index and leaves null entries empty', () => {
            const shapes = computeViolinShapes([{ key: 'a', label: 'A', data: [null, CLUSTER] }], false, false)

            expect(shapes.get('a')).toEqual([null, expect.objectContaining({ median: 11 })])
        })

        it('gives a group of identical values a visible height', () => {
            const shapes = computeViolinShapes(
                [{ key: 'a', label: 'A', data: [{ values: [5, 5, 5, 5] }] }],
                false,
                false
            )
            const { outline } = shapes.get('a')![0]!

            expect(outline[outline.length - 1].value - outline[0].value).toBeGreaterThan(0.1)
        })
    })
})
