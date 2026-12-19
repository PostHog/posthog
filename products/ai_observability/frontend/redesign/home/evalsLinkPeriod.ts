import { dayjs } from 'lib/dayjs'

import type { EvaluationsOverviewApi } from '../../generated/api.schemas'

function toInstant(value: string): string {
    return dayjs(value).utc().format('YYYY-MM-DDTHH:mm:ss[Z]')
}

// The bounds carry the project's offset, so their wall clock part is the project's time.
function wallClock(value: string): dayjs.Dayjs {
    return dayjs.utc(value.slice(0, 19))
}

/**
 * The period an evals page link carries for an overview: exact instants for an hourly period, and otherwise every day
 * it touches, from the start's day to the day of its last instant, which the evals pages count inclusively. A custom
 * range ends just before midnight and a rolling one at midnight, and both end on the same day.
 */
export function evalsLinkPeriod(
    overview: Pick<EvaluationsOverviewApi, 'start' | 'end' | 'interval'>
): Record<string, string> {
    if (overview.interval === 'hour') {
        return { date_from: toInstant(overview.start), date_to: toInstant(overview.end) }
    }
    // The end is exclusive, so its last instant is a moment before it.
    return {
        date_from: wallClock(overview.start).format('YYYY-MM-DD'),
        date_to: wallClock(overview.end).subtract(1, 'millisecond').format('YYYY-MM-DD'),
    }
}
