import type {
    CalendarUnitEnumApi,
    SignalScoutConfigApi as SignalScoutConfig,
} from 'products/signals/frontend/generated/api.schemas'

/** The largest amount the config API stores: ten digits, two of them after the point. */
export const SCOUT_SPEND_LIMIT_MAX_USD = 99_999_999.99

export const DEFAULT_SCOUT_SPEND_LIMIT_WINDOW: CalendarUnitEnumApi = 'week'

export const SCOUT_SPEND_LIMIT_WINDOW_OPTIONS: { value: CalendarUnitEnumApi; label: string }[] = [
    { value: 'day', label: 'per day' },
    { value: 'week', label: 'per week' },
    { value: 'month', label: 'per month' },
]

export const SCOUT_SPEND_LIMIT_RUN_NOW_DISABLED_REASON =
    'This scout reached its spend limit. Raise or remove the limit to run it now.'

const WINDOW_TEXT: Record<CalendarUnitEnumApi, string> = {
    day: 'the last 24 hours',
    week: 'the last 7 days',
    month: 'the last 30 days',
}

const WINDOW_RATE_TEXT: Record<CalendarUnitEnumApi, string> = {
    day: 'a day',
    week: 'a week',
    month: 'a month',
}

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

export interface ScoutSpendLimit {
    limitUsd: number
    window: CalendarUnitEnumApi
    spentUsd: number
    reached: boolean
    /** An estimate: a run in progress can still add cost. */
    resumesAt: string | null
}

/** The scout's limit and what it spent against it, or null when it has no limit. */
export function scoutSpendLimit(config: SignalScoutConfig): ScoutSpendLimit | null {
    if (config.spend_limit_usd === null || config.spend_limit_window === null) {
        return null
    }
    return {
        limitUsd: config.spend_limit_usd,
        window: config.spend_limit_window,
        spentUsd: config.spend_in_window_usd ?? 0,
        reached: config.spend_limit_reached,
        resumesAt: config.spend_limit_resumes_at,
    }
}

export function formatScoutSpendUsd(amount: number): string {
    return usd.format(amount)
}

export function scoutSpendLimitPercent(limit: ScoutSpendLimit): number {
    return limit.reached ? 100 : (100 * limit.spentUsd) / limit.limitUsd
}

/** For example "$2.14 of $5.00 spent in the last 7 days". */
export function scoutSpendLimitUsageText(limit: ScoutSpendLimit): string {
    return `${formatScoutSpendUsd(limit.spentUsd)} of ${formatScoutSpendUsd(limit.limitUsd)} spent in ${WINDOW_TEXT[limit.window]}`
}

/** For example "$12.40 of $20.00 a month", short enough for a list row. */
export function scoutSpendLimitRateText(limit: ScoutSpendLimit): string {
    return `${formatScoutSpendUsd(limit.spentUsd)} of ${formatScoutSpendUsd(limit.limitUsd)} ${WINDOW_RATE_TEXT[limit.window]}`
}

/** The amount the API would store for what was typed, rounded to cents. */
export function scoutSpendLimitAmountToSave(amount: number): number {
    return Math.round(amount * 100) / 100
}

/** Null for a valid amount, and for an empty one, which means no limit. */
export function scoutSpendLimitAmountError(amount: number | null): string | null {
    if (amount === null) {
        return null
    }
    const rounded = scoutSpendLimitAmountToSave(amount)
    if (!Number.isFinite(rounded) || rounded <= 0) {
        return 'Enter an amount above $0, or leave it empty for no limit.'
    }
    if (rounded > SCOUT_SPEND_LIMIT_MAX_USD) {
        return `Enter an amount up to ${formatScoutSpendUsd(SCOUT_SPEND_LIMIT_MAX_USD)}, or leave it empty for no limit.`
    }
    return null
}
