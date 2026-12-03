import { partialFromIndex, partialSparklineSeries, partialStroke } from './partialBucket'

describe('partialFromIndex', () => {
    it.each([
        { length: 7, partial: true, expected: 6 },
        { length: 7, partial: false, expected: undefined },
        { length: 2, partial: true, expected: 1 },
        { length: 1, partial: true, expected: undefined },
        { length: 0, partial: true, expected: undefined },
    ])('is $expected for $length buckets when partial is $partial', ({ length, partial, expected }) => {
        expect(partialFromIndex(length, partial)).toBe(expected)
    })
})

describe('partialStroke', () => {
    it.each([
        { length: 7, partial: true, expected: { fromIndex: 6 } },
        { length: 7, partial: false, expected: undefined },
        { length: 1, partial: true, expected: undefined },
    ])('is $expected for $length buckets when partial is $partial', ({ length, partial, expected }) => {
        expect(partialStroke(length, partial)).toEqual(expected)
    })
})

describe('partialSparklineSeries', () => {
    it('dashes only the last segment, with a dash short enough to show in a few pixels', () => {
        const [series] = partialSparklineSeries([1, 2, 3], '#000', true)
        expect(series.stroke?.partial?.fromIndex).toBe(2)
        const [dash, gap] = series.stroke?.partial?.pattern ?? [Infinity, Infinity]
        expect(dash + gap).toBeLessThan(10)
    })

    it('draws a solid line when the last bucket is complete', () => {
        const [series] = partialSparklineSeries([1, 2, 3], '#000', false)
        expect(series.stroke).toBeUndefined()
    })
})
