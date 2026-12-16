import type { DataTableRow } from '~/queries/nodes/DataTable/dataTableLogic'
import { EventsQuery, NodeKind } from '~/queries/schema/schema-general'
import { PropertyFilterType, PropertyOperator } from '~/types'

import { eventTrendsForTable } from './eventTrends'

const source: EventsQuery = { kind: NodeKind.EventsQuery, select: ['event', '*'], after: '-1h' }

function row(event: string, timestamp: string): DataTableRow {
    return {
        result: [event, { event, timestamp, properties: { $current_url: 'https://example.com/cart?item=book' } }],
    }
}

const first = row('order_paid', '2026-11-03T12:01:01Z')
const second = row('order_paid', '2026-11-03T12:02:00Z')

describe('eventTrendsForTable', () => {
    it('offers each event once when the table shows it in multiple chart intervals', () => {
        const rows = [
            { label: 'Today' },
            first,
            row('cart_opened', '2026-11-03T12:01:01Z'),
            row('cart_opened', '2026-11-03T12:01:59Z'),
            second,
            row('order_paid', '2026-11-03T12:05:00Z'),
        ]
        const trends = eventTrendsForTable(source, rows, source.select, { timezone: 'UTC' })

        expect(trends.map(({ name }) => name)).toEqual(['order_paid'])
        expect(trends[0].query.source.interval).toBe('minute')
    })

    it('keeps events in table order when rows are sorted by a different column', () => {
        const rows = [
            second,
            row('cart_opened', '2026-11-03T12:02:20Z'),
            row('cart_opened', '2026-11-03T12:04:10Z'),
            first,
            row('order_paid', '2026-11-03T12:02:10Z'),
        ]
        const trends = eventTrendsForTable(source, rows, source.select, { timezone: 'UTC' })

        expect(trends.map(({ name }) => name)).toEqual(['order_paid', 'cart_opened'])
    })

    it('keeps the date range, property filters and test account setting without copying row details', () => {
        const filtered: EventsQuery = {
            ...source,
            after: '-1dStart',
            before: '-1dEnd',
            properties: [
                { type: PropertyFilterType.Event, key: 'plan', operator: PropertyOperator.Exact, value: ['starter'] },
            ],
            filterTestAccounts: true,
        }
        const rows = [row('$pageview', '2026-11-03T09:10:00Z'), row('$pageview', '2026-11-03T10:10:00Z')]
        const [{ query }] = eventTrendsForTable(filtered, rows, source.select, { timezone: 'UTC' })

        expect(query).toMatchObject({
            kind: NodeKind.InsightVizNode,
            source: {
                kind: NodeKind.TrendsQuery,
                dateRange: { date_from: '-1dStart', date_to: '-1dEnd' },
                interval: 'hour',
                filterTestAccounts: true,
                properties: filtered.properties,
                series: [{ kind: NodeKind.EventsNode, event: '$pageview' }],
            },
        })
        expect(JSON.stringify(query)).not.toContain('example.com')
    })

    it('uses the project timezone for day boundaries', () => {
        const daily = { ...source, after: '-7d' }
        const rows = [row('order_paid', '2026-11-03T07:59:00Z'), row('order_paid', '2026-11-03T08:00:00Z')]

        expect(eventTrendsForTable(daily, rows, source.select, { timezone: 'America/Los_Angeles' })).toHaveLength(1)
        expect(eventTrendsForTable(daily, rows, source.select, { timezone: 'UTC' })).toEqual([])
    })

    it('uses the project week start when deciding whether a weekly chart has two points', () => {
        const weekly = { ...source, after: '2026-10-20', before: '2026-11-10' }
        const rows = [row('order_paid', '2026-11-01T12:01:00Z'), row('order_paid', '2026-11-02T12:01:00Z')]

        expect(eventTrendsForTable(weekly, rows, source.select, { timezone: 'UTC' })).toEqual([])
        expect(eventTrendsForTable(weekly, rows, source.select, { timezone: 'UTC', week_start_day: 1 })).toHaveLength(1)
    })

    it('ignores an invalid timestamp when checking for a second time bucket', () => {
        const rows = [first, row('order_paid', 'unknown')]

        expect(eventTrendsForTable(source, rows, source.select, { timezone: 'UTC' })).toEqual([])
    })

    it.each(['$autocapture', '$identify', '$feature_flag_called', ''])('skips %s even when it repeats', (name) => {
        const rows = [row(name, '2026-11-03T12:01:01Z'), row(name, '2026-11-03T12:02:00Z')]
        expect(eventTrendsForTable(source, rows, source.select, { timezone: 'UTC' })).toEqual([])
    })

    it.each([{ personId: 'person' }, { actionId: 42 }, { where: ['1 = 1'] }])(
        'does not broaden a scoped query with %j',
        (scope) => {
            expect(
                eventTrendsForTable({ ...source, ...scope }, [first, second], source.select, { timezone: 'UTC' })
            ).toEqual([])
        }
    )
})
