import type { DataFrame } from '../../../query/queryTypes'
import {
    PREVIOUS_PERIOD_DASH,
    currentPeriod,
    percentChange,
    previousPeriodOf,
    withPreviousPeriodSeries,
} from './comparedFrames'

function total(name: string, value: number, labels: Record<string, string>, previous = false): DataFrame {
    return {
        name,
        labels,
        ...(previous ? { meta: { previous: true } } : {}),
        fields: [{ name: 'value', type: 'number', values: [value] }],
    }
}

describe('comparedFrames', () => {
    // Trends returns every current series before every previous one, and a breakdown repeats the series index.
    const chrome = total('Chrome', 120, { series_index: '0', breakdown_value: 'Chrome' })
    const safari = total('Safari', 40, { series_index: '0', breakdown_value: 'Safari' })
    const chromeBefore = total('Chrome (previous)', 100, { series_index: '0', breakdown_value: 'Chrome' }, true)
    const safariBefore = total('Safari (previous)', 50, { series_index: '0', breakdown_value: 'Safari' }, true)
    const frames = [chrome, safari, chromeBefore, safariBefore]

    it('pairs each current frame with the previous frame of the same series', () => {
        expect(currentPeriod(frames)).toEqual([chrome, safari])
        expect(previousPeriodOf(frames, safari)).toBe(safariBefore)
        expect(previousPeriodOf([chrome, safari], chrome)).toBeUndefined()
    })

    it.each<[number | null, number | null, number | null]>([
        [120, 100, 20],
        [40, 50, -20],
        [5, -10, 150],
        [5, 0, null],
        [null, 10, null],
        [10, null, null],
    ])('the change from %s to %s is %s percent', (current, previous, expected) => {
        expect(percentChange(current, previous)).toBe(expected)
    })

    it('draws each previous series dashed in its current series color, its values placed by position', () => {
        const day = (values: number[], labels: Record<string, string>, previous = false): DataFrame => ({
            name: previous ? 'Pageviews (previous)' : 'Pageviews',
            labels,
            ...(previous ? { meta: { previous: true } } : {}),
            fields: [
                { name: 'time', type: 'time', values: values.map((_, index) => `2026-11-0${index + 1}`) },
                { name: 'value', type: 'number', values },
            ],
        })
        const now = day([3, 4, 5], { series_index: '0' })
        const before = day([1, 2], { series_index: '0' }, true)
        const series = [{ key: 'Pageviews', label: 'Pageviews', data: [3, 4, 5] }]

        expect(withPreviousPeriodSeries([now, before], [now], series, 3, ['red', 'blue'])).toEqual([
            { key: 'Pageviews', label: 'Pageviews', data: [3, 4, 5], color: 'red' },
            {
                key: 'Pageviews (previous)',
                label: 'Pageviews (previous)',
                data: [1, 2, NaN],
                color: 'red',
                stroke: { pattern: PREVIOUS_PERIOD_DASH },
            },
        ])
        expect(withPreviousPeriodSeries([now], [now], series, 3, ['red'])).toBe(series)
    })
})
