const DURATION_REGEX = /^(-?)([0-9]+(?:\.[0-9]+)?|\.[0-9]+)([dhms])$/

export type DurationUnit = 'd' | 'h' | 'm' | 's'

export type ParsedDuration = { amount: number; unit: DurationUnit; negative: boolean }

export const SECONDS_PER_DURATION_UNIT: Record<DurationUnit, number> = { d: 86400, h: 3600, m: 60, s: 1 }

export function parseDuration(value: string): ParsedDuration | null {
    const match = DURATION_REGEX.exec(value)
    if (!match) {
        return null
    }
    const [, sign, amountString, unit] = match
    return { amount: parseFloat(amountString), unit: unit as DurationUnit, negative: sign === '-' }
}

export function durationSeconds(value: string): number | null {
    const parsed = parseDuration(value)
    if (!parsed || parsed.negative) {
        return null
    }
    return parsed.amount * SECONDS_PER_DURATION_UNIT[parsed.unit]
}
