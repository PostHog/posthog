import { RRule } from 'rrule'

import { dayjs, dayjsLocalToTimezone, dayjsNowInTimezone } from 'lib/dayjs'

import { SubscriptionType, WeekdayType } from '~/types'

const RRULE_WEEKDAY_MAP: Record<string, (typeof RRule)['MO']> = {
    monday: RRule.MO,
    tuesday: RRule.TU,
    wednesday: RRule.WE,
    thursday: RRule.TH,
    friday: RRule.FR,
    saturday: RRule.SA,
    sunday: RRule.SU,
}

const RRULE_FREQ_MAP: Record<string, number> = {
    daily: RRule.DAILY,
    weekly: RRule.WEEKLY,
    monthly: RRule.MONTHLY,
    yearly: RRule.YEARLY,
}

const WALL_CLOCK_FORMAT = 'YYYY-MM-DDTHH:mm:ss'

function toWallClock(date: dayjs.ConfigType, timezone: string): Date {
    return dayjs.utc(dayjs(date).tz(timezone).format(WALL_CLOCK_FORMAT)).toDate()
}

function fromWallClock(date: Date, timezone: string): Date {
    return dayjsLocalToTimezone(dayjs.utc(date).format(WALL_CLOCK_FORMAT), timezone).toDate()
}

export function deliveryWeekday(startDate: string, timezone: string): WeekdayType {
    return dayjs(startDate).tz(timezone).format('dddd').toLowerCase() as WeekdayType
}

export function deliveryTimeToday(time: string, timezone: string): string {
    return dayjsLocalToTimezone(
        `${dayjsNowInTimezone(timezone).format('YYYY-MM-DD')}T${time}:00`,
        timezone
    ).toISOString()
}

// Client-side preview only — the authoritative next delivery date is computed
// server-side in posthog/models/subscription.py (Subscription.set_next_delivery_date)
export function getNextDeliveryDate(subscription: Partial<SubscriptionType>, timezone: string): Date | null {
    if (!subscription.frequency || !subscription.start_date) {
        return null
    }
    try {
        const rule = new RRule({
            freq: RRULE_FREQ_MAP[subscription.frequency],
            interval: subscription.interval ?? 1,
            dtstart: toWallClock(subscription.start_date, timezone),
            byweekday: subscription.byweekday?.map((d) => RRULE_WEEKDAY_MAP[d]) ?? null,
            bysetpos: subscription.frequency === 'monthly' ? (subscription.bysetpos ?? null) : null,
        })
        const next = rule.after(toWallClock(new Date(), timezone))
        return next ? fromWallClock(next, timezone) : null
    } catch {
        return null
    }
}
