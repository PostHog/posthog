import { CountPerActorMathType, PropertyMathType } from '~/types'

import { getOrdinalSuffix } from './strings'

const CUSTOM_PERCENTILE_MATH_TYPES = new Set<string>([
    PropertyMathType.CustomPercentile,
    CountPerActorMathType.CustomPercentile,
])

export function isCustomPercentileMath(math: string | null | undefined): boolean {
    return !!math && CUSTOM_PERCENTILE_MATH_TYPES.has(math)
}

/** Names a custom percentile by its value, e.g. "80th percentile", so labels read like the fixed percentiles. */
export function customPercentileName(percentile: number | null | undefined): string {
    if (percentile == null) {
        return 'custom percentile'
    }
    return `${percentile}${getOrdinalSuffix(percentile)} percentile`
}

/** Settings that some math types need beyond the math type itself. */
export interface MathSettingsValues {
    math_percentile?: number
}

/** Whether the math type needs settings beyond the math type itself, and so an input for them. */
export function hasMathSettings(math: string | null | undefined): boolean {
    return isCustomPercentileMath(math)
}
