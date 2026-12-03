import { dayjs } from 'lib/dayjs'
import { dateStringToComponents, dateStringToDayJs, startOfWeek } from 'lib/utils/dateFilters'

/** The longest period people can pick. The backend accepts one day more, for the extra day the runs table counts. */
export const OVERVIEW_MAX_DAYS = 90

/** A rolling relative start such as "-24h", "-14d" or "-3w", without a Start or End clip. */
const ROLLING_RANGE = /^-(\d+)([hdwmqy])$/
const ROLLING_UNITS = { h: 'hour', d: 'day', w: 'week', m: 'month', q: 'quarter', y: 'year' } as const
/** An exact UTC instant, the format the overview sends an hourly period in. */
const INSTANT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/

export interface OverviewPeriod {
    dateFrom: string
    dateTo: string
    /** Length of the period, to check it against the backend's maximum: calendar days for whole days, real time
     * for instants, as the backend counts them. */
    days: number
}

function toInstant(value: dayjs.Dayjs): string {
    return value.utc().format('YYYY-MM-DDTHH:mm:ss[Z]')
}

/** Like `dateStringToDayJs`, but a week clip such as "-1wStart" follows the project's first day of the week. */
function resolveDate(value: string, timezone: string, weekStartDay: number): dayjs.Dayjs | null {
    const components = dateStringToComponents(value)
    if (components?.unit !== 'week' || !components.clip) {
        return dateStringToDayJs(value, timezone)
    }
    const day = dateStringToDayJs(value.replace(/(Start|End)$/, ''), timezone)
    const weekStart = day && startOfWeek(day, weekStartDay)
    return weekStart && (components.clip === 'Start' ? weekStart : weekStart.add(6, 'day'))
}

/**
 * The period to request for the date control's values. A rolling range in hours, like "-24h", is sent as exact
 * instants up to now. Everything else is sent as whole days in the project's timezone, which the backend counts
 * inclusively, so "Last 7 days" is the 7 days ending today. Null when the control has no start.
 */
export function overviewPeriod(
    dateFilter: { dateFrom: string | null; dateTo: string | null },
    timezone: string,
    now: dayjs.Dayjs,
    weekStartDay: number = 0
): OverviewPeriod | null {
    if (!dateFilter.dateFrom || dateFilter.dateFrom === 'all') {
        return null
    }
    // An hourly period comes back as exact instants from an evaluation page, and whole days would widen it.
    if (INSTANT.test(dateFilter.dateFrom) && dateFilter.dateTo && INSTANT.test(dateFilter.dateTo)) {
        const [start, end] = [dayjs.utc(dateFilter.dateFrom), dayjs.utc(dateFilter.dateTo)]
        return { dateFrom: dateFilter.dateFrom, dateTo: dateFilter.dateTo, days: end.diff(start, 'day', true) }
    }
    const rolling = ROLLING_RANGE.exec(dateFilter.dateFrom)
    if (rolling && !dateFilter.dateTo) {
        const unit = ROLLING_UNITS[rolling[2] as keyof typeof ROLLING_UNITS]
        if (unit === 'hour') {
            // Whole minutes keep the request, and so the backend's cache key, stable within a minute.
            const end = now.startOf('minute')
            const start = end.subtract(Number(rolling[1]), unit)
            return { dateFrom: toInstant(start), dateTo: toInstant(end), days: end.diff(start, 'day', true) }
        }
        // The backend counts today as one of the days, so the range starts one day after the same day N units ago.
        const today = now.tz(timezone).startOf('day')
        const start = today.subtract(Number(rolling[1]), unit).add(1, 'day')
        return wholeDays(start, today)
    }
    const start = resolveDate(dateFilter.dateFrom, timezone, weekStartDay)
    const end = (dateFilter.dateTo ? resolveDate(dateFilter.dateTo, timezone, weekStartDay) : null) ?? now.tz(timezone)
    if (!start) {
        return null
    }
    return wholeDays(start, end)
}

function wholeDays(start: dayjs.Dayjs, end: dayjs.Dayjs): OverviewPeriod {
    const dateFrom = start.format('YYYY-MM-DD')
    const dateTo = end.format('YYYY-MM-DD')
    // Counted on UTC dates, because a local day across a daylight saving change is 23 or 25 hours long.
    return { dateFrom, dateTo, days: dayjs.utc(dateTo).diff(dayjs.utc(dateFrom), 'day') + 1 }
}
