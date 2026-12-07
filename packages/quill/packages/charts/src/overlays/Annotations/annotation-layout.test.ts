import type { TimeInterval } from '../../utils/dates'
import { dayjs } from '../../utils/dayjs'
import {
    annotationAddTargets,
    clusterAnnotationGroups,
    dataIndexAtTime,
    groupAnnotationsByDate,
    sharedEmoji,
} from './annotation-layout'
import type { ChartAnnotation } from './annotation-layout'

const ANNOTATIONS: ChartAnnotation[] = [
    { id: 1, date: '2022-08-10T04:00:00.000Z' },
    { id: 2, date: '2022-08-10T04:00:01.000Z' },
    { id: 3, date: '2022-08-10T04:01:00.000Z' },
    { id: 4, date: '2022-08-10T05:00:00.000Z' },
    { id: 5, date: '2022-08-11T04:00:00.000Z' },
]

const utc = (date: string): number => Date.parse(`${date}Z`)

describe('annotation layout', () => {
    it.each<{ timezone: string; interval: TimeInterval; expected: Record<string, ChartAnnotation['id'][]> }>([
        {
            timezone: 'UTC',
            interval: 'second',
            expected: {
                '2022-08-10 04:00:00+0000': [1],
                '2022-08-10 04:00:01+0000': [2],
                '2022-08-10 04:01:00+0000': [3],
                '2022-08-10 05:00:00+0000': [4],
                '2022-08-11 04:00:00+0000': [5],
            },
        },
        {
            timezone: 'UTC',
            interval: 'minute',
            expected: {
                '2022-08-10 04:00:00+0000': [1, 2],
                '2022-08-10 04:01:00+0000': [3],
                '2022-08-10 05:00:00+0000': [4],
                '2022-08-11 04:00:00+0000': [5],
            },
        },
        {
            timezone: 'UTC',
            interval: 'hour',
            expected: {
                '2022-08-10 04:00:00+0000': [1, 2, 3],
                '2022-08-10 05:00:00+0000': [4],
                '2022-08-11 04:00:00+0000': [5],
            },
        },
        {
            timezone: 'UTC',
            interval: 'day',
            expected: { '2022-08-10 00:00:00+0000': [1, 2, 3, 4], '2022-08-11 00:00:00+0000': [5] },
        },
        // Week and coarser charts bucket per day, so an annotation on Dec 1 and one on Dec 15 don't
        // collapse into one badge.
        {
            timezone: 'UTC',
            interval: 'week',
            expected: { '2022-08-10 00:00:00+0000': [1, 2, 3, 4], '2022-08-11 00:00:00+0000': [5] },
        },
        {
            timezone: 'UTC',
            interval: 'year',
            expected: { '2022-08-10 00:00:00+0000': [1, 2, 3, 4], '2022-08-11 00:00:00+0000': [5] },
        },
        // Phoenix and Moscow do not observe DST. 04:00 UTC is still the previous day in Phoenix.
        {
            timezone: 'America/Phoenix',
            interval: 'day',
            expected: { '2022-08-09 00:00:00-0700': [1, 2, 3, 4], '2022-08-10 00:00:00-0700': [5] },
        },
        {
            timezone: 'Europe/Moscow',
            interval: 'month',
            expected: { '2022-08-10 00:00:00+0300': [1, 2, 3, 4], '2022-08-11 00:00:00+0300': [5] },
        },
    ])('groups annotations by $interval in $timezone', ({ timezone, interval, expected }) => {
        const grouped = Object.fromEntries(
            groupAnnotationsByDate(ANNOTATIONS, timezone, interval).map((group) => [
                dayjs(group.time).tz(timezone).format('YYYY-MM-DD HH:mm:ssZZ'),
                group.annotations.map((annotation) => annotation.id),
            ])
        )
        expect(grouped).toEqual(expected)
    })

    it.each<{ name: string; dates: string[]; time: number; expected: number | null }>([
        {
            name: 'a monthly chart',
            dates: ['2022-08-01', '2022-09-01', '2022-10-01'],
            time: utc('2022-09-10'),
            expected: 1 + 9 / 30,
        },
        {
            // Regression: dayjs week starts Sunday, would drift Monday-aligned dates back 1 day.
            name: 'a weekly chart',
            dates: ['2022-08-08', '2022-08-15', '2022-08-22'],
            time: utc('2022-08-10'),
            expected: 2 / 7,
        },
        {
            // Regression: SQL charts default to a day interval but can have sparser points.
            name: 'a chart with sparser points than its interval',
            dates: ['2022-08-01', '2022-08-08', '2022-08-15'],
            time: utc('2022-08-11'),
            expected: 1 + 3 / 7,
        },
        {
            name: 'a date past the last point, which snaps onto it',
            dates: ['2022-08-01', '2022-08-08'],
            time: utc('2022-08-20'),
            expected: 1,
        },
        { name: 'a date before the first point', dates: ['2022-08-08'], time: utc('2022-08-01'), expected: null },
    ])('finds the fractional data index on $name', ({ dates, time, expected }) => {
        const dataIndex = dataIndexAtTime(time, dates, 'UTC')
        if (expected === null) {
            expect(dataIndex).toBeNull()
        } else {
            expect(dataIndex).toBeCloseTo(expected, 5)
        }
    })

    it('merges badges within reach of the first badge of a cluster, so a chain does not collapse into one', () => {
        const dates = ['2022-08-10', '2022-08-11', '2022-08-12']
        const groups = groupAnnotationsByDate(
            [
                { id: 1, date: '2022-08-10T04:00:00Z' },
                { id: 2, date: '2022-08-11T04:00:00Z' },
                { id: 3, date: '2022-08-12T04:00:00Z' },
            ],
            'UTC',
            'day'
        )
        const layout = { dates, pointsX: [100, 110, 120], timezone: 'UTC' }
        const clusters = clusterAnnotationGroups(groups, layout)
        expect(clusters).toEqual([
            {
                time: utc('2022-08-10'),
                endTime: utc('2022-08-11'),
                x: 100,
                endX: 110,
                annotations: [expect.objectContaining({ id: 1 }), expect.objectContaining({ id: 2 })],
            },
            {
                time: utc('2022-08-12'),
                endTime: utc('2022-08-12'),
                x: 120,
                endX: 120,
                annotations: [expect.objectContaining({ id: 3 })],
            },
        ])
        // The overlay keeps the groups between layouts, so a merge must not grow them.
        expect(clusterAnnotationGroups(groups, layout)).toEqual(clusters)
    })

    it('places a badge between the two data points around its date', () => {
        const groups = groupAnnotationsByDate([{ id: 1, date: '2022-08-10T04:00:00Z' }], 'UTC', 'day')
        const [cluster] = clusterAnnotationGroups(groups, {
            dates: ['2022-08-01', '2022-08-08', '2022-08-15'],
            pointsX: [0, 70, 140],
            timezone: 'UTC',
        })
        expect(cluster.x).toBeCloseTo(90, 5)
    })

    it('puts an add target on each visible tick, and leaves out the ones a cluster badge covers', () => {
        // The ticks are unevenly spaced, so each target has to sit on its own data point.
        const targets = annotationAddTargets(
            [0, 1, 4],
            [
                { x: 60, endX: 60 },
                { x: 224, endX: 224 },
            ],
            {
                dates: ['2022-08-10', '2022-08-11', '2022-08-12', '2022-08-13', '2022-08-14'],
                pointsX: [0, 50, 100, 150, 200],
                timezone: 'UTC',
            }
        )
        expect(targets).toEqual([
            { time: utc('2022-08-10'), x: 0 },
            { time: utc('2022-08-14'), x: 200 },
        ])
    })

    it.each<{ name: string; emojis: (string | null)[]; expected: string | null }>([
        { name: 'the one emoji some of them carry', emojis: ['🚀', null, '🚀'], expected: '🚀' },
        { name: 'nothing when they carry different emojis', emojis: ['🚀', '🐛'], expected: null },
        { name: 'nothing when none carries an emoji', emojis: [null, null], expected: null },
    ])('shares $name', ({ emojis, expected }) => {
        const annotations = emojis.map((emoji, id) => ({ id, date: '2022-08-10T04:00:00Z', emoji }))
        expect(sharedEmoji(annotations)).toBe(expected)
    })
})
