import { dayjs } from 'lib/dayjs'

import type { CalendarSend, SendAudience } from './sendCalendarUtils'

export interface SendingRule {
    maxMessages: number
    windowDays: number
    fromCap: boolean
}

const DEFAULT_RULE: SendingRule = { maxMessages: 1, windowDays: 2, fromCap: false }
export const SUGGESTION_HORIZON_DAYS = 60
const SUGGESTION_LEAD_MINUTES = 15

export function sendingRule(
    config:
        | {
              marketing_frequency_cap_max_messages?: number | null
              marketing_frequency_cap_window_days?: number | null
          }
        | null
        | undefined
): SendingRule {
    const maxMessages = config?.marketing_frequency_cap_max_messages
    const windowDays = config?.marketing_frequency_cap_window_days
    return maxMessages && windowDays ? { maxMessages, windowDays, fromCap: true } : DEFAULT_RULE
}

export function describeRule(rule: SendingRule): string {
    const emails = `${rule.maxMessages} marketing ${rule.maxMessages === 1 ? 'email' : 'emails'}`
    return `${emails} per person every ${rule.windowDays} ${rule.windowDays === 1 ? 'day' : 'days'}`
}

export function mayShareRecipients(a: SendAudience, b: SendAudience): boolean {
    const cohortsOnly = (audience: SendAudience): boolean =>
        audience.cohortIds.length > 0 && audience.filters.length === 0
    if (!cohortsOnly(a) || !cohortsOnly(b)) {
        return true
    }
    return a.cohortIds.some((id) => b.cohortIds.includes(id))
}

export function countsTowardRule(send: Pick<CalendarSend, 'audience'>, audience: SendAudience): boolean {
    return !send.audience.address && mayShareRecipients(audience, send.audience)
}

export function crowdingSends<T extends { at: dayjs.Dayjs }>(at: dayjs.Dayjs, others: T[], rule: SendingRule): T[] {
    const windowMs = rule.windowDays * 24 * 60 * 60 * 1000
    const near = others
        .filter((send) => Math.abs(send.at.valueOf() - at.valueOf()) < windowMs)
        .sort((a, b) => a.at.valueOf() - b.at.valueOf())
    const starts = [at.valueOf(), ...near.filter((send) => send.at.isBefore(at)).map((send) => send.at.valueOf())]
    for (const start of starts) {
        const inWindow = near.filter((send) => send.at.valueOf() >= start && send.at.valueOf() < start + windowMs)
        if (inWindow.length + 1 > rule.maxMessages) {
            return inWindow
        }
    }
    return []
}

export function timeOnDay(day: string, timeOfDay: string, timezone: string): dayjs.Dayjs {
    return dayjs.tz(`${day} ${timeOfDay}`, timezone)
}

export function suggestSendTime<T extends { at: dayjs.Dayjs }>({
    timeOfDay,
    timezone,
    now,
    others,
    rule,
}: {
    timeOfDay: string
    timezone: string
    now: dayjs.Dayjs
    others: T[]
    rule: SendingRule
}): dayjs.Dayjs | null {
    const earliest = now.add(SUGGESTION_LEAD_MINUTES, 'minute')
    const firstDay = dayjs.utc(now.tz(timezone).format('YYYY-MM-DD'))
    for (let offset = 0; offset <= SUGGESTION_HORIZON_DAYS; offset++) {
        const at = timeOnDay(firstDay.add(offset, 'day').format('YYYY-MM-DD'), timeOfDay, timezone)
        if (at.isAfter(earliest) && crowdingSends(at, others, rule).length === 0) {
            return at
        }
    }
    return null
}
