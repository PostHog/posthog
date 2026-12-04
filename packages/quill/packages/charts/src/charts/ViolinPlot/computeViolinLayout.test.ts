import { computeViolinShape, computeViolinShapes, densityProfile, summarizeViolin } from './computeViolinLayout'
import type { ViolinPlotDatum } from './types'

const CLUSTER: ViolinPlotDatum = { values: [8, 9, 10, 10, 11, 11, 11, 12, 12, 13] }

describe('computeViolinLayout', () => {
    it('summarizes the finite observations, interpolating the quartiles', () => {
        const summary = summarizeViolin({ values: [4, 1, Number.NaN, 3, 2, Number.POSITIVE_INFINITY] })

        expect(summary).toEqual({ count: 4, min: 1, p25: 1.75, median: 2.5, mean: 2.5, p75: 3.25, max: 4 })
    })

    it('matches the full kernel sum although it only reads the values within reach of each sample', () => {
        const sorted = [0, 1, 1, 2, 5, 9, 10, 10, 14, 20]
        const profile = densityProfile(sorted, -5, 25, 1, 31)

        for (const { value, density } of profile) {
            const full = sorted.reduce((sum, v) => sum + Math.exp(-0.5 * (value - v) ** 2), 0)
            expect(density).toBeCloseTo(full, 2)
        }
    })

    it('peaks at full width, tapers to the tips, and runs from the lowest value to the highest', () => {
        const { outline } = computeViolinShape(CLUSTER, { showPoints: true })!
        const values = outline.map((point) => point.value)

        expect(Math.max(...outline.map((point) => point.width))).toBe(1)
        expect(outline[0].width).toBeLessThan(0.5)
        expect(outline[outline.length - 1].width).toBeLessThan(0.5)
        expect(values).toEqual([...values].sort((a, b) => a - b))
    })

    it('caps the markers for a very large group', () => {
        const values = Array.from({ length: 5000 }, (_, i) => (i * 7919) % 1000)

        expect(computeViolinShape({ values }, { showPoints: true })!.markers).toHaveLength(500)
    })

    it('drops values that cannot be placed on a log axis', () => {
        const shape = computeViolinShape({ values: [-1, 0, 10, 100, 1000] }, { logScale: true, showPoints: true })!

        expect(shape.markers.map(Math.round)).toEqual([10, 100, 1000])
        expect(shape.outline.every((point) => point.value > 0 && Number.isFinite(point.value))).toBe(true)
    })

    it('gives a group of identical values a visible height', () => {
        const shapes = computeViolinShapes([{ key: 'a', label: 'A', data: [{ values: [5, 5, 5, 5] }] }], false, false)
        const { outline } = shapes.get('a')![0]!

        expect(outline[outline.length - 1].value - outline[0].value).toBeGreaterThan(0.1)
    })
})
