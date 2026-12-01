const DURATION_BODY = '(?:[0-9]+(?:\\.[0-9]+)?|\\.[0-9]+)'

export const DURATION_UNITS = ['d', 'h', 'm', 's'] as const
export type DurationUnit = (typeof DURATION_UNITS)[number]

const DURATION_REGEX = new RegExp(`^${DURATION_BODY}[dhms]$`)
const SIGNED_DURATION_REGEX = new RegExp(`^(-?)(${DURATION_BODY})([dhms])$`)

const PARTIAL_DURATION_REGEX = /^([0-9]*\.?[0-9]*)([dhms])$/

export interface ParsedDuration {
    amount: number
    amountText: string
    unit: DurationUnit
    negative: boolean
}

export function isDuration(value: string): boolean {
    return DURATION_REGEX.test(value)
}

export function isSignedDuration(value: string): boolean {
    return SIGNED_DURATION_REGEX.test(value)
}

export function parseDuration(value: string): ParsedDuration | null {
    const parts = SIGNED_DURATION_REGEX.exec(value)
    if (!parts) {
        return null
    }
    return {
        amount: parseFloat(parts[2]),
        amountText: parts[2],
        unit: parts[3] as DurationUnit,
        negative: parts[1] === '-',
    }
}

export function splitPartialDuration(value: string): { amountText: string; unit: DurationUnit } {
    const parts = PARTIAL_DURATION_REGEX.exec(value)
    return { amountText: parts?.[1] ?? '', unit: (parts?.[2] as DurationUnit) ?? 'm' }
}
