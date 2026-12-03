import { shortTimeFormat } from './shortTimeFormat'

describe('shortTimeFormat', () => {
    test.each([
        {
            name: 'shows the day for midnights in the timezone',
            times: ['2026-06-27T07:00:00.000Z', '2026-11-30T08:00:00.000Z'],
            expected: ['Jun 27', 'Nov 30'],
        },
        {
            name: 'keeps bare dates on their own day',
            times: ['2026-06-21', '2026-07-14'],
            expected: ['Jun 21', 'Jul 14'],
        },
        {
            name: 'shows the month and year across more than a year',
            times: ['2024-12-01', '2026-01-05'],
            expected: ['Dec 2024', 'Jan 2026'],
        },
        {
            name: 'shows only the time within one day',
            times: ['2026-06-27T09:00:00.000Z', '2026-06-27T17:00:00.000Z'],
            expected: ['02:00', '10:00'],
        },
        {
            name: 'shows the day and time for hours across days',
            times: ['2026-06-27T09:00:00.000Z', '2026-06-28T17:00:00.000Z'],
            expected: ['Jun 27, 02:00', 'Jun 28, 10:00'],
        },
        {
            name: 'drops the time across weeks',
            times: ['2026-06-01T09:30:00.000Z', '2026-07-14T17:45:00.000Z'],
            expected: ['Jun 1', 'Jul 14'],
        },
    ])('$name', ({ times, expected }) => {
        const format = shortTimeFormat(times, 'America/Los_Angeles')
        expect(times.map((time) => format?.(time))).toEqual(expected)
    })

    test('leaves labels that are not times to the caller', () => {
        expect(shortTimeFormat(['Before', 'After'], 'America/Los_Angeles')).toBeUndefined()
    })
})
