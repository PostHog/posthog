import { NodeKind, type TrendsQuery } from '~/queries/schema/schema-general'
import { BaseMathType } from '~/types'

import { reportMetricsFixture } from '../__mocks__/reportMetricMocks'
import {
    monitoringChartBucketPositioner,
    monitoringChartMarkers,
    monitoringChartPoints,
    monitoringChartQuery,
    formatMonitoringOutcome,
    monitoringChartTargetLines,
    monitoringOutcome,
    monitoringOutcomeQuery,
} from './reportMonitoringChart'

const now = Date.parse('2026-08-29T12:00:00Z')
const query: TrendsQuery = {
    kind: NodeKind.TrendsQuery,
    dateRange: { date_from: '-7d' },
    series: [{ kind: NodeKind.EventsNode, event: 'checkout_failed', properties: [] }],
}

describe('Monitoring chart context', () => {
    it.each([
        [undefined, '2026-08-22T12:00:00.000Z', '2026-09-05T12:00:00.000Z'],
        ['2026-08-27T12:00:00Z', '2026-08-20T12:00:00.000Z', '2026-09-03T12:00:00.000Z'],
        ['2026-08-01T12:00:00Z', '2026-07-25T12:00:00.000Z', '2026-08-29T12:00:00.000Z'],
    ])('shows surrounding activity from %s through now or the future window', (startedAt, from, to) => {
        const result = monitoringChartQuery(query, { referencePeriodMinutes: 10080, startedAt }, now)
        expect(result.dateRange).toEqual({
            date_from: from,
            date_to: to,
            explicitDate: true,
            excludeIncompletePeriods: false,
        })
        expect(result.series).toEqual(query.series)
        expect(query.dateRange).toEqual({ date_from: '-7d' })
    })

    const days = ['2026-08-27', '2026-08-28', '2026-08-29']
    it.each([
        ['before the first bucket', days, '2026-08-26T00:00:00Z', { index: 0, fraction: 0 }],
        ['part way through a bucket', days, '2026-08-28T18:00:00Z', { index: 1, fraction: 0.75 }],
        ['after the last bucket ends', days, '2026-09-01T00:00:00Z', { index: 2, fraction: 1 }],
        [
            'in a weekday bucket followed by a filtered weekend',
            ['2026-08-28', '2026-08-31'],
            '2026-08-28T12:00:00Z',
            { index: 0, fraction: 0.5 },
        ],
    ])('places a time %s on the chart buckets', (_, labels, time, expected) => {
        expect(monitoringChartBucketPositioner(labels, 'UTC', 'day')(Date.parse(time))).toEqual(expected)
    })

    it('limits the range to the observation window when the window end is known', () => {
        const queryWithPartialPeriodsExcluded: TrendsQuery = {
            ...query,
            dateRange: { ...query.dateRange, excludeIncompletePeriods: true },
        }
        const result = monitoringChartQuery(
            queryWithPartialPeriodsExcluded,
            { referencePeriodMinutes: 10080, startedAt: '2026-08-27T12:30:00Z', endsAt: '2026-09-03T12:30:00Z' },
            now
        )
        expect(result.dateRange).toEqual({
            date_from: '2026-08-27T12:30:00.000Z',
            date_to: '2026-09-03T12:30:00.000Z',
            explicitDate: true,
            excludeIncompletePeriods: false,
        })
    })

    it.each([
        [30, 'minute'],
        [1440, 'hour'],
        [10080, 'day'],
    ] as const)('uses visible buckets for a %s minute reference period', (minutes, interval) => {
        expect(monitoringChartQuery(query, { referencePeriodMinutes: minutes }, now).interval).toBe(interval)
    })

    it('preserves weekday filtering when replacing the query boundaries', () => {
        const filtered: TrendsQuery = { ...query, dateRange: { ...query.dateRange, daysOfWeek: [1, 2, 3, 4, 5] } }
        const result = monitoringChartQuery(filtered, { referencePeriodMinutes: 10080 }, now)
        expect(result.dateRange).toEqual({
            date_from: '2026-08-22T12:00:00.000Z',
            date_to: '2026-09-05T12:00:00.000Z',
            daysOfWeek: [1, 2, 3, 4, 5],
            explicitDate: true,
            excludeIncompletePeriods: false,
        })
        expect(filtered.dateRange?.date_from).toBe('-7d')
    })

    it.each([undefined, '2026-08-01T12:00:00.123Z'])(
        'reuses query boundaries within a refresh minute for a start of %s',
        (startedAt) => {
            const monitoring = { referencePeriodMinutes: 30, startedAt }
            const first = monitoringChartQuery(query, monitoring, now + 100)
            expect(monitoringChartQuery(query, monitoring, now + 59000)).toEqual(first)
            expect(monitoringChartQuery(query, monitoring, now + 60000).dateRange).not.toEqual(first.dateRange)
            if (startedAt) {
                expect(first.dateRange?.date_from).toBe('2026-08-01T11:30:00.123Z')
            }
        }
    )

    it.each([
        [30, '2026-07-30T12:00:00Z', 'day', 1440],
        [1440, '2026-08-20T12:00:00Z', 'day', 1440],
        [527040, undefined, 'day', 1440],
        [30, '2020-01-01T12:00:00Z', 'week', 10080],
        [30, '2000-01-01T12:00:00Z', 'month', 40320],
    ] as const)(
        'bounds the full displayed range for a %s minute reference starting %s',
        (minutes, startedAt, interval, bucketMinutes) => {
            const result = monitoringChartQuery(query, { referencePeriodMinutes: minutes, startedAt }, now)
            expect(result.interval).toBe(interval)
            const from = Date.parse(result.dateRange!.date_from!)
            const to = Date.parse(result.dateRange!.date_to!)
            expect(Math.ceil((to - from) / (bucketMinutes * 60000)) + 2).toBeLessThanOrEqual(1000)
        }
    )

    it('keeps observed zeros and masks future buckets instead of implying success', () => {
        const points = { labels: ['2026-08-28', '2026-08-29', '2026-08-30'], values: [0, 3, 0] }
        expect(monitoringChartPoints(points, now, 'UTC')).toEqual({ labels: points.labels, values: [0, 3, NaN] })
        expect(points.values).toEqual([0, 3, 0])
    })

    it.each([
        ['America/Los_Angeles', ['2026-08-28', '2026-08-29'], '2026-08-29T06:30:00Z'],
        ['America/Los_Angeles', ['2026-08-28 23:00:00', '2026-08-29 00:00:00'], '2026-08-29T06:30:00Z'],
        ['Asia/Tokyo', ['2026-08-29', '2026-08-30'], '2026-08-29T14:30:00Z'],
        ['America/Los_Angeles', ['2026-08-29T06:00:00Z', '2026-08-29T07:00:00Z'], '2026-08-29T06:30:00Z'],
    ])('interprets buckets in %s when hiding future activity and marking now', (timezone, labels, observedAt) => {
        const at = Date.parse(observedAt)
        expect(monitoringChartPoints({ labels, values: [0, 0] }, at, timezone).values).toEqual([0, NaN])
        expect(monitoringChartMarkers(labels, { referencePeriodMinutes: 1440 }, at, timezone)[0].value).toBe(labels[0])
    })

    it.each([
        [undefined, ['Now']],
        ['2026-08-27T12:00:00Z', ['Monitoring start', 'Now']],
        ['2026-08-29T10:00:00Z', ['Monitoring start / now']],
    ])('marks the observation boundaries for %s', (startedAt, labels) => {
        const buckets = ['2026-08-27', '2026-08-28', '2026-08-29', '2026-08-30']
        const markers = monitoringChartMarkers(buckets, { referencePeriodMinutes: 10080, startedAt }, now, 'UTC')
        expect(markers.map((marker) => marker.label)).toEqual(labels)
        expect(markers.at(-1)?.value).toBe('2026-08-29')
        if (markers.length === 2) {
            expect(markers[0].value).toBe('2026-08-27')
        }
    })
    const targetMetric = {
        ...reportMetricsFixture[1],
        goal_value: 70,
        goal_direction: 'at_most' as const,
        query: {
            kind: NodeKind.InsightVizNode,
            source: { ...query, series: [{ kind: NodeKind.EventsNode, event: 'checkout_failed', math: 'total' }] },
        },
    }
    const targetOptions = {
        metric: targetMetric,
        monitoring: { referencePeriodMinutes: 10080, thresholdScaling: 'linear' as const },
        interval: 'day' as const,
        labels: ['2026-08-27', '2026-08-28', '2026-08-29'],
        timezone: 'UTC',
    }

    it.each([
        [10080, 'day', 70, 10, 'Goal: ≤10/day'],
        [1440, 'hour', 24, 1, 'Goal: ≤1/hour'],
        [60, 'minute', 30, 0.5, 'Goal: ≤0.5/minute'],
    ] as const)('normalizes a %s minute additive target to full %s buckets', (period, interval, goal, value, label) => {
        expect(
            monitoringChartTargetLines({
                ...targetOptions,
                metric: { ...targetMetric, goal_value: goal },
                monitoring: { ...targetOptions.monitoring, referencePeriodMinutes: period },
                interval,
            })
        ).toEqual([expect.objectContaining({ value, label })])
    })

    it('draws both inclusive bounds in the chart bucket units', () => {
        expect(monitoringChartTargetLines({ ...targetOptions, bounds: { lower: 70, upper: 140 } })).toEqual([
            expect.objectContaining({ value: 10, label: 'Goal: ≥10/day' }),
            expect.objectContaining({ value: 20, label: 'Goal: ≤20/day' }),
        ])
    })

    it.each([
        ['avg', 'fixed', true, 'amount', undefined],
        ['p95', 'fixed', true, 'amount', undefined],
        ['total', 'fixed', false, undefined, undefined],
        ['sum', 'fixed', false, 'amount', undefined],
        ['dau', 'fixed', false, undefined, undefined],
        ['hogql', 'fixed', false, undefined, undefined],
        ['avg', 'linear', false, 'amount', undefined],
        [null, 'linear', true, undefined, undefined],
        ['sum', 'linear', true, 'amount', undefined],
        ['sum', 'linear', false, '$session_duration', undefined],
        ['sum', 'linear', false, '$pageview_count', 'session_properties'],
    ] as const)(
        'matches %s aggregation to a %s reference (visible=%s, property=%s, type=%s)',
        (math, thresholdScaling, visible, mathProperty, mathPropertyType) => {
            const result = monitoringChartTargetLines({
                ...targetOptions,
                monitoring: { ...targetOptions.monitoring, thresholdScaling },
                metric: {
                    ...targetMetric,
                    kind: 'custom',
                    value_format: 'number',
                    query: {
                        kind: NodeKind.InsightVizNode,
                        source: {
                            ...query,
                            series: [
                                {
                                    kind: NodeKind.EventsNode,
                                    event: 'checkout_failed',
                                    math,
                                    math_property: mathProperty,
                                    math_property_type: mathPropertyType,
                                },
                            ],
                        },
                    },
                },
            })
            expect(result).toHaveLength(visible ? 1 : 0)
            if (visible) {
                expect(result[0].value).toBe(thresholdScaling === 'linear' ? 10 : 70)
            }
        }
    )

    it('keeps a fixed percentage target on the rate scale without inferring it from formatting', () => {
        const metric = { ...reportMetricsFixture[2], goal_value: 0.4, goal_direction: 'at_least' as const }
        const options = {
            ...targetOptions,
            metric,
            monitoring: { ...targetOptions.monitoring, thresholdScaling: 'fixed' as const },
        }
        expect(monitoringChartTargetLines(options)).toEqual([
            expect.objectContaining({ value: 0.4, label: 'Target: ≥40%' }),
        ])
        expect(monitoringChartTargetLines({ ...options, metric: { ...metric, kind: 'custom' } })).toEqual([])
    })

    it('omits a horizontal count reference when daylight-saving days have unequal durations', () => {
        const options = { ...targetOptions, labels: ['2026-11-01', '2026-11-02'] }
        expect(monitoringChartTargetLines({ ...options, timezone: 'America/Los_Angeles' })).toEqual([])
        expect(monitoringChartTargetLines(options)[0].value).toBe(10)
    })

    it('does not present a formula count or a missing definition as a bucket target', () => {
        expect(monitoringChartTargetLines({ ...targetOptions, monitoring: { referencePeriodMinutes: 10080 } })).toEqual(
            []
        )
        expect(
            monitoringChartTargetLines({
                ...targetOptions,
                metric: {
                    ...targetMetric,
                    query: {
                        kind: NodeKind.InsightVizNode,
                        source: { ...query, trendsFilter: { formula: 'A * 2' } },
                    },
                },
            })
        ).toEqual([])
    })

    const outcomeMetric = (series: TrendsQuery['series'][number], formula?: string): { query: unknown } => ({
        query: {
            kind: NodeKind.InsightVizNode,
            source: { ...query, series: [series], trendsFilter: formula ? { formula } : undefined },
        },
    })
    // The fix merged on Aug 26; `now` is midday on Aug 29, so the Aug 29 bucket is still in progress.
    const outcomePoints = {
        labels: ['2026-08-26', '2026-08-27', '2026-08-28', '2026-08-29'],
        values: [50, 10, 20, 3],
    }

    it.each([
        ['an event count', outcomeMetric({ kind: NodeKind.EventsNode, event: 'checkout_failed' }), 'total', 33],
        [
            'a daily active user count',
            outcomeMetric({ kind: NodeKind.EventsNode, event: 'checkout_failed', math: BaseMathType.UniqueUsers }),
            'average',
            15,
        ],
        [
            'a formula rate',
            outcomeMetric({ kind: NodeKind.EventsNode, event: 'checkout_failed' }, 'A / B'),
            'average',
            15,
        ],
    ] as const)('reads %s since the fix as a %s', (_name, metric, aggregation, value) => {
        expect(
            monitoringOutcome({
                metric,
                points: outcomePoints,
                startedAt: '2026-08-26T15:00:00Z',
                interval: 'day',
                now,
                timezone: 'UTC',
            })
        ).toEqual({ value, from: '2026-08-27', aggregation })
    })

    it.each([
        ['a stored range that starts after the fix merged', '2026-08-20', '2026-08-03T00:00:00.000Z'],
        ['a stored range that already covers the release', '2026-08-01', '2026-08-01T00:00:00.000Z'],
    ])('reads the outcome from %s without smoothing', (_name, dateFrom, expectedFrom) => {
        const result = monitoringOutcomeQuery(
            { ...query, dateRange: { date_from: dateFrom }, trendsFilter: { smoothingIntervals: 7 } },
            '2026-08-12T12:00:00Z',
            now,
            'UTC'
        )
        expect(result.dateRange?.date_from).toEqual(expectedFrom)
        expect(result.dateRange?.date_to).toBeUndefined()
        expect(result.trendsFilter?.smoothingIntervals).toEqual(1)
    })

    it.each([
        ['an average of a count', 'count', 'average', 1 / 3, '0.33 users'],
        ['a total of a count', 'count', 'total', 4, '4 users'],
    ] as const)('formats %s', (_name, valueFormat, aggregation, value, expected) => {
        expect(
            formatMonitoringOutcome(
                { unit: 'users', value_format: valueFormat },
                { value, from: '2026-08-27', aggregation }
            )
        ).toEqual(expected)
    })
})
