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

const TRIMMED_MEAN_MATH_TYPES = new Set<string>([PropertyMathType.TrimmedMean, CountPerActorMathType.TrimmedMean])

export function isTrimmedMeanMath(math: string | null | undefined): boolean {
    return !!math && TRIMMED_MEAN_MATH_TYPES.has(math)
}

/** Names a trimmed mean by the range it keeps, e.g. "trimmed mean (5th to 95th percentile)". */
export function trimmedMeanName(lower: number | null | undefined, upper: number | null | undefined): string {
    if (lower == null || upper == null) {
        return 'trimmed mean'
    }
    return `trimmed mean (${lower}${getOrdinalSuffix(lower)} to ${upper}${getOrdinalSuffix(upper)} percentile)`
}

export interface MathSettings {
    math?: string | null
    math_percentile?: number | null
    math_trim_lower_percentile?: number | null
    math_trim_upper_percentile?: number | null
}

/** Names math whose label depends on settings beyond the math type itself, or returns null for any other math. */
export function mathNameFromSettings({
    math,
    math_percentile,
    math_trim_lower_percentile,
    math_trim_upper_percentile,
}: MathSettings): string | null {
    if (isCustomPercentileMath(math)) {
        return customPercentileName(math_percentile)
    }
    if (isTrimmedMeanMath(math)) {
        return trimmedMeanName(math_trim_lower_percentile, math_trim_upper_percentile)
    }
    return null
}

export interface MathSettingsValues {
    math_percentile?: number
    math_trim_lower_percentile?: number
    math_trim_upper_percentile?: number
}

export function hasMathSettings(math: string | null | undefined): boolean {
    return isCustomPercentileMath(math) || isTrimmedMeanMath(math)
}
