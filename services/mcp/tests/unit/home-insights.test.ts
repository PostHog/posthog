import { describe, expect, it, vi } from 'vitest'

import { loadHomeInsights } from '@/hono/home-insights'
import { summarizeInsightResult } from '@/hono/home-insights-summary'
import type { Context } from '@/tools/types'

const trendsQuery = (trendsFilter: Record<string, unknown> = {}): Record<string, unknown> => ({
    kind: 'InsightVizNode',
    source: { kind: 'TrendsQuery', series: [{ kind: 'EventsNode', event: 'signed_up' }], trendsFilter },
})

const funnelsQuery = (funnelsFilter: Record<string, unknown> = {}): Record<string, unknown> => ({
    kind: 'InsightVizNode',
    source: {
        kind: 'FunnelsQuery',
        series: [
            { kind: 'EventsNode', event: 'viewed_pricing' },
            { kind: 'EventsNode', event: 'signed_up' },
        ],
        funnelsFilter,
    },
})

const dailyBuckets = Array.from({ length: 32 }, (_, index) =>
    new Date(Date.UTC(2026, 9, 1 + index)).toISOString().slice(0, 10)
)

const trendRow = (row: Record<string, unknown>): Record<string, unknown> => ({
    label: 'signed_up',
    custom_name: null,
    order: 0,
    ...row,
})

const funnelStep = (
    name: string | null,
    count: number,
    step: Record<string, unknown> = {}
): Record<string, unknown> => ({
    name,
    custom_name: null,
    order: 0,
    count,
    ...step,
})

describe('home insights', () => {
    describe('summarizeInsightResult', () => {
        it.each([
            {
                name: 'the first trends series drops points without a number and keeps the last 30',
                query: trendsQuery(),
                result: [
                    trendRow({
                        data: dailyBuckets.map((_, index) => (index === 10 ? null : index + 1)),
                        days: dailyBuckets,
                        count: 527,
                    }),
                    trendRow({ label: 'logged_in', order: 1, data: [7, 7], days: dailyBuckets.slice(0, 2), count: 14 }),
                ],
                expected: {
                    kind: 'trend',
                    label: 'signed_up',
                    values: [2, 3, 4, 5, 6, 7, 8, 9, 10, ...Array.from({ length: 21 }, (_, index) => index + 12)],
                    labels: [...dailyBuckets.slice(1, 10), ...dailyBuckets.slice(11)],
                    total: 527,
                },
            },
            {
                name: 'hourly buckets become ISO local date-times',
                query: trendsQuery(),
                result: [trendRow({ data: [3, 4], days: ['2026-11-30 22:00:00', '2026-11-30 23:00:00'], count: 7 })],
                expected: {
                    kind: 'trend',
                    label: 'signed_up',
                    values: [3, 4],
                    labels: ['2026-11-30T22:00:00', '2026-11-30T23:00:00'],
                    total: 7,
                },
            },
            {
                name: 'a renamed series shows its custom name',
                query: trendsQuery(),
                result: [trendRow({ custom_name: 'Signups', data: [1], days: ['2026-11-30'], count: 1 })],
                expected: { kind: 'trend', label: 'Signups', values: [1], labels: ['2026-11-30'], total: 1 },
            },
            {
                name: 'a breakdown series keeps the breakdown value in its label',
                query: trendsQuery(),
                result: [
                    trendRow({
                        label: 'Chrome',
                        custom_name: 'Signups',
                        breakdown_value: 'Chrome',
                        data: [1],
                        days: ['2026-11-30'],
                        count: 1,
                    }),
                ],
                expected: { kind: 'trend', label: 'Chrome', values: [1], labels: ['2026-11-30'], total: 1 },
            },
            {
                name: 'a comparison skips the previous period',
                query: trendsQuery(),
                result: [
                    trendRow({
                        compare: true,
                        compare_label: 'previous',
                        data: [9, 9],
                        days: ['2026-10-30', '2026-10-31'],
                        count: 18,
                    }),
                    trendRow({
                        compare: true,
                        compare_label: 'current',
                        data: [1, 2],
                        days: ['2026-11-29', '2026-11-30'],
                        count: 3,
                    }),
                ],
                expected: {
                    kind: 'trend',
                    label: 'signed_up',
                    values: [1, 2],
                    labels: ['2026-11-29', '2026-11-30'],
                    total: 3,
                },
            },
            {
                name: 'a single number',
                query: trendsQuery({ display: 'BoldNumber' }),
                result: [trendRow({ data: [], days: [], count: 0, aggregated_value: 1234 })],
                expected: { kind: 'number', label: 'signed_up', value: 1234 },
            },
            {
                name: 'funnel steps and the conversion from the first step to the last',
                query: funnelsQuery(),
                result: [
                    funnelStep(null, 500),
                    funnelStep('viewed_pricing', 200, { custom_name: 'Viewed pricing', order: 1 }),
                    funnelStep('signed_up', 50, { order: 2 }),
                ],
                expected: {
                    kind: 'funnel',
                    steps: [
                        { name: 'All events', count: 500 },
                        { name: 'Viewed pricing', count: 200 },
                        { name: 'signed_up', count: 50 },
                    ],
                    conversion_rate: 0.1,
                },
            },
            {
                name: 'a funnel breakdown adds each step across breakdown values',
                query: funnelsQuery(),
                result: [
                    [
                        funnelStep('viewed_pricing', 300, { breakdown_value: ['Chrome'] }),
                        funnelStep('signed_up', 60, { order: 1, breakdown_value: ['Chrome'] }),
                    ],
                    [
                        funnelStep('viewed_pricing', 100, { breakdown_value: ['Safari'] }),
                        funnelStep('signed_up', 40, { order: 1, breakdown_value: ['Safari'] }),
                    ],
                ],
                expected: {
                    kind: 'funnel',
                    steps: [
                        { name: 'viewed_pricing', count: 400 },
                        { name: 'signed_up', count: 100 },
                    ],
                    conversion_rate: 0.25,
                },
            },
            {
                name: 'a funnel comparison skips the previous period',
                query: funnelsQuery(),
                result: [
                    funnelStep('viewed_pricing', 400, { compare_label: 'current' }),
                    funnelStep('signed_up', 100, { order: 1, compare_label: 'current' }),
                    funnelStep('viewed_pricing', 900, { compare_label: 'previous' }),
                    funnelStep('signed_up', 90, { order: 1, compare_label: 'previous' }),
                ],
                expected: {
                    kind: 'funnel',
                    steps: [
                        { name: 'viewed_pricing', count: 400 },
                        { name: 'signed_up', count: 100 },
                    ],
                    conversion_rate: 0.25,
                },
            },
            {
                name: 'a funnel nobody entered converts at 0',
                query: funnelsQuery(),
                result: [funnelStep('viewed_pricing', 0), funnelStep('signed_up', 0, { order: 1 })],
                expected: {
                    kind: 'funnel',
                    steps: [
                        { name: 'viewed_pricing', count: 0 },
                        { name: 'signed_up', count: 0 },
                    ],
                    conversion_rate: 0,
                },
            },
            {
                name: 'a flow funnel summarizes the same steps',
                query: funnelsQuery({ funnelVizType: 'flow' }),
                result: [funnelStep('viewed_pricing', 80), funnelStep('signed_up', 20, { order: 1 })],
                expected: {
                    kind: 'funnel',
                    steps: [
                        { name: 'viewed_pricing', count: 80 },
                        { name: 'signed_up', count: 20 },
                    ],
                    conversion_rate: 0.25,
                },
            },
            {
                name: 'no summary for conversion over time',
                query: funnelsQuery({ funnelVizType: 'trends' }),
                result: [{ count: 3, data: [10, 20, 30], days: ['2026-11-28', '2026-11-29', '2026-11-30'] }],
                expected: null,
            },
            {
                name: 'no summary without a cached result',
                query: trendsQuery(),
                result: null,
                expected: null,
            },
            {
                name: 'no summary for stickiness',
                query: { kind: 'InsightVizNode', source: { kind: 'StickinessQuery', series: [] } },
                result: [trendRow({ data: [5, 2], days: [1, 2], labels: ['1 day', '2 days'], count: 7 })],
                expected: null,
            },
            {
                name: 'no summary when a formula total has no value',
                query: trendsQuery({ formulaNodes: [{ formula: 'A/B' }] }),
                result: [
                    trendRow({
                        label: 'Formula (A/B)',
                        data: [0.5, null],
                        days: dailyBuckets.slice(0, 2),
                        count: null,
                    }),
                ],
                expected: null,
            },
        ])('$name', ({ query, result, expected }) => {
            expect(summarizeInsightResult(query, result)).toEqual(expected)
        })
    })

    describe('loadHomeInsights', () => {
        const savedInsight = (short_id: string, insight: Record<string, unknown> = {}): Record<string, unknown> => ({
            short_id,
            name: `Saved ${short_id}`,
            derived_name: null,
            last_refresh: null,
            query: trendsQuery(),
            result: null,
            ...insight,
        })

        const recentlyUpdated = [
            savedInsight('shared01', {
                name: null,
                derived_name: 'Pageview count',
                last_refresh: '2026-12-01T09:30:00Z',
                result: [trendRow({ label: '$pageview', data: [3, 5], days: ['2026-11-29', '2026-11-30'], count: 8 })],
            }),
            savedInsight('saved001', { name: '' }),
            savedInsight('saved002'),
            savedInsight('saved003'),
            savedInsight('saved004'),
            savedInsight('saved005'),
        ]

        function contextReturning(list: () => Promise<unknown>): {
            context: Context
            request: ReturnType<typeof vi.fn>
        } {
            const request = vi.fn(list)
            const context = {
                api: {
                    request,
                    getProjectBaseUrl: (projectId: string) => `https://app.example.com/project/${projectId}`,
                },
            } as unknown as Context
            return { context, request }
        }

        it('shows the recently updated saved insights with their cached results', async () => {
            const { context } = contextReturning(async () => ({
                count: 6,
                next: null,
                previous: null,
                results: recentlyUpdated,
            }))

            expect((await loadHomeInsights(context, '42')).insights).toEqual([
                {
                    short_id: 'shared01',
                    name: 'Pageview count',
                    url: 'https://app.example.com/project/42/insights/shared01',
                    last_refresh: '2026-12-01T09:30:00Z',
                    summary: {
                        kind: 'trend',
                        label: '$pageview',
                        values: [3, 5],
                        labels: ['2026-11-29', '2026-11-30'],
                        total: 8,
                    },
                },
                {
                    short_id: 'saved001',
                    name: 'Untitled insight',
                    url: 'https://app.example.com/project/42/insights/saved001',
                    last_refresh: null,
                    summary: null,
                },
                ...['saved002', 'saved003', 'saved004', 'saved005'].map((shortId) => ({
                    short_id: shortId,
                    name: `Saved ${shortId}`,
                    url: `https://app.example.com/project/42/insights/${shortId}`,
                    last_refresh: null,
                    summary: null,
                })),
            ])
        })

        it('reads cached results only, within the time budget', async () => {
            const { context, request } = contextReturning(async () => ({
                count: 0,
                next: null,
                previous: null,
                results: [],
            }))

            await loadHomeInsights(context, '42')

            expect(request).toHaveBeenCalledTimes(1)
            expect(request).toHaveBeenCalledWith({
                method: 'GET',
                path: '/api/projects/42/insights/',
                query: { saved: true, order: '-last_modified_at', refresh: 'force_cache', limit: 6 },
                timeoutMs: 3000,
                signal: expect.any(AbortSignal),
            })
        })

        it.each([
            {
                reads: 'the project has no insights',
                list: async (): Promise<unknown> => ({ count: 0, next: null, previous: null, results: [] }),
                failed: false,
            },
            {
                reads: 'the list fails',
                list: (): Promise<never> => Promise.reject(new Error('No response within 3 seconds')),
                failed: true,
            },
        ])('shows no insights and reports failed=$failed when $reads', async ({ list, failed }) => {
            const { context } = contextReturning(list)

            expect(await loadHomeInsights(context, '42')).toEqual({ insights: [], failed })
        })
    })
})
