import { dayjs } from 'lib/dayjs'

import { timeOf } from './timeSeriesFrames'

const BARE_DATE = /^\d{4}-\d{2}-\d{2}$/

/** Formats times drawn as text, such as axis ticks, as short as still tells the given times apart. Undefined when any of them is not a time. */
export function shortTimeFormat(
    times: unknown[],
    timezone: string | undefined
): ((time: unknown) => string) | undefined {
    const labels = times.map(String)
    if (labels.length === 0 || !labels.every((label) => Number.isFinite(timeOf(label)))) {
        return undefined
    }
    // A bare date names a day, not an instant, so reading it in a timezone behind UTC would land on the evening before.
    const zone = labels.every((label) => BARE_DATE.test(label)) ? 'UTC' : timezone
    const at = (label: string): dayjs.Dayjs => {
        const time = dayjs.utc(timeOf(label))
        return zone ? time.tz(zone) : time.local()
    }
    const dates = labels.map(at).sort((a, b) => a.valueOf() - b.valueOf())
    const first = dates[0]
    const last = dates[dates.length - 1]
    const spanDays = last.diff(first, 'day', true)
    // Across a few days or more, the time of day is noise next to the date, as on the line chart's axis.
    const withTime = spanDays < 3 && dates.some((date) => date.hour() !== 0 || date.minute() !== 0)
    const format = withTime
        ? last.isSame(first, 'day')
            ? 'HH:mm'
            : 'MMM D, HH:mm'
        : spanDays > 365
          ? 'MMM YYYY'
          : 'MMM D'
    return (time) => {
        const label = String(time)
        return Number.isFinite(timeOf(label)) ? at(label).format(format) : label
    }
}
