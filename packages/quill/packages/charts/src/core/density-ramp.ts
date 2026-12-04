import { dimColor } from './color-utils'

/** How values map to color intensity: `log` (log1p) for long-tailed data such as latency or traffic by
 *  country, `linear` for evenly spread data such as activity by day and hour, and `auto` (default) to
 *  pick one from the data. */
export type DensityColorScale = 'auto' | 'log' | 'linear'
export type ResolvedDensityColorScale = Exclude<DensityColorScale, 'auto'>

// `auto` picks log when the median non-empty value is under this share of the largest, because a linear ramp would then put most values in its bottom tenth.
const LONG_TAIL_MEDIAN_RATIO = 0.1

export function resolveDensityScale(values: readonly number[], scale: DensityColorScale): ResolvedDensityColorScale {
    if (scale !== 'auto') {
        return scale
    }
    const positive = values.filter((value) => Number.isFinite(value) && value > 0).sort((a, b) => a - b)
    if (positive.length === 0) {
        return 'log'
    }
    const median = positive[Math.floor(positive.length / 2)]
    return median < positive[positive.length - 1] * LONG_TAIL_MEDIAN_RATIO ? 'log' : 'linear'
}

/** Normalize a value to [0, 1] against the maximum. Zero or absent values and a zero maximum map to 0. */
export function normalizeDensity(value: number, max: number, scale: ResolvedDensityColorScale): number {
    if (!(max > 0) || !(value > 0)) {
        return 0
    }
    const t = scale === 'linear' ? value / max : Math.log1p(value) / Math.log1p(max)
    return Math.max(0, Math.min(1, t))
}

// Alpha floor so the smallest value is still visible against the background.
const MIN_DENSITY_ALPHA = 0.15

/** Opacity a fill of normalized intensity `t` is drawn at. Label code recreates the composited
 *  color from this to choose a readable text color. */
export function densityAlpha(t: number): number {
    return MIN_DENSITY_ALPHA + (1 - MIN_DENSITY_ALPHA) * Math.max(0, Math.min(1, t))
}

/** A fill ramp bound to one accent: maps a normalized intensity [0, 1] to a translucent fill (an
 *  alpha ramp over the accent), so density reads on light and dark without extra theme tokens.
 *  Memoizes by 8-bit alpha, because canvas can't resolve finer and a draw hits the same intensities
 *  across hundreds of shapes, so the accent is parsed at most 256 times per draw. */
export function createDensityRamp(accent: string): (t: number) => string {
    const cache = new Map<number, string>()
    return (t: number): string => {
        const key = Math.round(densityAlpha(t) * 255)
        let color = cache.get(key)
        if (color === undefined) {
            color = dimColor(accent, key / 255)
            cache.set(key, color)
        }
        return color
    }
}
