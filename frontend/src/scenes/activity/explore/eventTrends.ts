import { dayjs } from 'lib/dayjs'
import { getDefaultInterval, startOfWeek } from 'lib/utils/dateFilters'

import type { DataTableRow } from '~/queries/nodes/DataTable/dataTableLogic'
import { EventsQuery, InsightVizNode, NodeKind, TrendsQuery } from '~/queries/schema/schema-general'
import type { EventType, IntervalType, TeamType } from '~/types'

function hasUnsupportedFilters(source: EventsQuery): boolean {
    return !!(
        source.source ||
        source.personId ||
        source.actionId ||
        source.actionSteps?.length ||
        source.where?.length ||
        source.fixedProperties?.length
    )
}

type TrendEvent = Pick<EventType, 'event' | 'timestamp'>
type ProjectCalendar = Pick<TeamType, 'timezone' | 'week_start_day'>

function canTrendEvent(event: TrendEvent | undefined): event is TrendEvent {
    const name = event?.event
    return !!(
        event?.timestamp &&
        typeof name === 'string' &&
        name.trim() &&
        (!name.startsWith('$') || name === '$pageview' || name === '$screen')
    )
}

function bucketStart(timestamp: number, interval: IntervalType, calendar: ProjectCalendar): number {
    const date = dayjs(timestamp).tz(calendar.timezone)
    return (interval === 'week' ? startOfWeek(date, calendar.week_start_day) : date.startOf(interval)).valueOf()
}

function eventTimeRanges(rows: DataTableRow[], eventIndex: number): Map<string, { first: number; last: number }> {
    const ranges = new Map<string, { first: number; last: number }>()
    for (const { result } of rows) {
        const event = Array.isArray(result) ? result[eventIndex] : undefined
        if (!canTrendEvent(event)) {
            continue
        }

        const timestamp = Date.parse(event.timestamp)
        if (!Number.isFinite(timestamp)) {
            continue
        }
        const range = ranges.get(event.event)
        if (range) {
            range.first = Math.min(range.first, timestamp)
            range.last = Math.max(range.last, timestamp)
        } else {
            ranges.set(event.event, { first: timestamp, last: timestamp })
        }
    }

    return ranges
}

export function eventTrendsForTable(
    source: EventsQuery,
    rows: DataTableRow[] | null,
    columns: string[] | null,
    calendar: ProjectCalendar
): { name: string; query: InsightVizNode<TrendsQuery> }[] {
    const eventIndex = columns?.indexOf('*') ?? -1
    if (!rows?.length || eventIndex < 0 || hasUnsupportedFilters(source)) {
        return []
    }

    const dateRange = { date_from: source.after ?? '-24h', date_to: source.before }
    const interval = getDefaultInterval(dateRange.date_from, dateRange.date_to ?? null)
    const names = Array.from(eventTimeRanges(rows, eventIndex))
        .filter(
            ([, { first, last }]) =>
                first !== last && bucketStart(first, interval, calendar) !== bucketStart(last, interval, calendar)
        )
        .map(([name]) => name)

    return names.map((name) => ({
        name,
        query: {
            kind: NodeKind.InsightVizNode,
            source: {
                kind: NodeKind.TrendsQuery,
                series: [{ kind: NodeKind.EventsNode, event: name }],
                interval,
                dateRange,
                properties: source.properties,
                filterTestAccounts: source.filterTestAccounts,
            },
        },
    }))
}
