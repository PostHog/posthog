import type { DataFrame } from '../../../query/queryTypes'
import { MAX_PREVIEW_POINTS, previewFrames } from './previewFrames'

const HOUR = 60 * 60 * 1000
const START = Date.UTC(2026, 10, 1)
const timeAt = (hour: number): string => new Date(START + hour * HOUR).toISOString()

function hourly(name: string, hours: number[]): DataFrame {
    return {
        name,
        fields: [
            { name: 'time', type: 'time', values: hours.map(timeAt) },
            { name: 'value', type: 'number', values: hours },
        ],
    }
}

const timesOf = (frame: DataFrame): unknown[] => frame.fields[0].values

describe('previewFrames', () => {
    it('thins every series to the same times, so a series with gaps still meets the others', () => {
        const hours = Array.from({ length: 500 }, (_, hour) => hour)
        const [full, gappy] = previewFrames([
            hourly('full', hours),
            hourly(
                'gappy',
                hours.filter((hour) => hour % 7 !== 0)
            ),
        ])

        expect(timesOf(full).length).toBeLessThanOrEqual(MAX_PREVIEW_POINTS)
        expect([timesOf(full)[0], timesOf(full).at(-1)]).toEqual([timeAt(0), timeAt(499)])
        expect(full.fields[1].values.at(-1)).toBe(499)
        expect(timesOf(gappy).length).toBeGreaterThan(0)
        expect(timesOf(full)).toEqual(expect.arrayContaining(timesOf(gappy)))
    })

    it('returns frames within the limits as they are', () => {
        const frames = [hourly('short', [0, 1, 2])]

        expect(previewFrames(frames)).toBe(frames)
    })
})
