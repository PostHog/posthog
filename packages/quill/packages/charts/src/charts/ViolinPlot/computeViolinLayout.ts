import type { ViolinPlotDatum, ViolinPlotSeries, ViolinShape, ViolinSummary } from './types'

const DENSITY_SAMPLES = 96
/** Larger groups are thinned evenly to this many values, so the cost of one violin stays bounded. */
const MAX_DENSITY_VALUES = 1000
const MAX_DRAWN_POINTS = 500
/** Kernel window, in bandwidths. The Gaussian weight beyond it is negligible. */
const KERNEL_REACH = 4
/** How far the outline extends past the extreme values, in bandwidths, so that the tips taper. */
const TAIL_BANDWIDTHS = 2
/** The smallest bandwidth, as a share of the data range across every violin, so that a group of
 *  identical values still draws a visible bump. */
const MIN_BANDWIDTH_RATIO = 0.02

interface PreparedViolin {
    /** Finite observations, ascending, in the space the density is estimated in (log10 on a log axis). */
    sorted: number[]
    summary: ViolinSummary
}

const linearCache = new WeakMap<ViolinPlotDatum, PreparedViolin | null>()
const logCache = new WeakMap<ViolinPlotDatum, PreparedViolin | null>()

function quantileOfSorted(sorted: readonly number[], q: number): number {
    const position = (sorted.length - 1) * q
    const lower = Math.floor(position)
    const upper = Math.ceil(position)
    return sorted[lower] + (sorted[upper] - sorted[lower]) * (position - lower)
}

function summarizeSorted(sorted: readonly number[]): ViolinSummary {
    let sum = 0
    for (const value of sorted) {
        sum += value
    }
    return {
        count: sorted.length,
        min: sorted[0],
        p25: quantileOfSorted(sorted, 0.25),
        median: quantileOfSorted(sorted, 0.5),
        mean: sum / sorted.length,
        p75: quantileOfSorted(sorted, 0.75),
        max: sorted[sorted.length - 1],
    }
}

function prepare(datum: ViolinPlotDatum, logScale: boolean): PreparedViolin | null {
    const cache = logScale ? logCache : linearCache
    if (cache.has(datum)) {
        return cache.get(datum) ?? null
    }
    const usable = datum.values.filter((value) => Number.isFinite(value) && (!logScale || value > 0))
    let prepared: PreparedViolin | null = null
    if (usable.length > 0) {
        const summary = summarizeSorted(usable.slice().sort((a, b) => a - b))
        const sorted = usable.map((value) => (logScale ? Math.log10(value) : value)).sort((a, b) => a - b)
        prepared = { sorted, summary }
    }
    cache.set(datum, prepared)
    return prepared
}

/** On a log axis (`logScale`), values that are not positive are left out, as the chart leaves them
 *  out of the drawing, so the numbers match the median tick and mean marker. */
export function summarizeViolin(datum: ViolinPlotDatum, logScale = false): ViolinSummary | null {
    return prepare(datum, logScale)?.summary ?? null
}

function thinEvenly<T>(values: readonly T[], limit: number): T[] {
    if (values.length <= limit) {
        return values.slice()
    }
    const out: T[] = []
    for (let i = 0; i < limit; i++) {
        out.push(values[Math.floor((i * (values.length - 1)) / (limit - 1))])
    }
    return out
}

/** Silverman's rule of thumb on the smaller of the standard deviation and the scaled
 *  interquartile range, so that a few outliers do not widen the whole violin. */
function ruleOfThumbBandwidth(sorted: readonly number[]): number {
    const n = sorted.length
    const mean = sorted.reduce((total, value) => total + value, 0) / n
    const variance = n > 1 ? sorted.reduce((total, value) => total + (value - mean) ** 2, 0) / (n - 1) : 0
    const deviation = Math.sqrt(variance)
    const spread = quantileOfSorted(sorted, 0.75) - quantileOfSorted(sorted, 0.25)
    const scale = spread > 0 ? Math.min(deviation, spread / 1.34) : deviation
    return 0.9 * scale * n ** -0.2
}

export interface DensityPoint {
    value: number
    density: number
}

/** Gaussian kernel density of ascending `sorted` values, sampled evenly across `[lo, hi]`. Only the
 *  values within the kernel window of a sample contribute to it. */
export function densityProfile(
    sorted: readonly number[],
    lo: number,
    hi: number,
    bandwidth: number,
    samples: number = DENSITY_SAMPLES
): DensityPoint[] {
    const reach = KERNEL_REACH * bandwidth
    const out: DensityPoint[] = []
    let windowStart = 0
    for (let i = 0; i < samples; i++) {
        const value = samples === 1 ? lo : lo + ((hi - lo) * i) / (samples - 1)
        while (windowStart < sorted.length && sorted[windowStart] < value - reach) {
            windowStart++
        }
        let density = 0
        for (let j = windowStart; j < sorted.length && sorted[j] <= value + reach; j++) {
            density += Math.exp(-0.5 * ((value - sorted[j]) / bandwidth) ** 2)
        }
        out.push({ value, density })
    }
    return out
}

export interface ComputeViolinShapeOptions {
    logScale?: boolean
    showPoints: boolean
    /** Lower bound on the kernel bandwidth, in the space the density is estimated in. */
    minBandwidth?: number
}

/** The violin's shape in data values. It depends only on the data, so the chart computes it once
 *  per data change and converts it to pixels while drawing. */
export function computeViolinShape(
    datum: ViolinPlotDatum,
    { logScale = false, showPoints, minBandwidth = 0 }: ComputeViolinShapeOptions
): ViolinShape | null {
    const prepared = prepare(datum, logScale)
    if (!prepared) {
        return null
    }
    const { sorted, summary } = prepared
    const fromSpace = (value: number): number => (logScale ? 10 ** value : value)

    const densitySource = thinEvenly(sorted, MAX_DENSITY_VALUES)
    const bandwidth = Math.max(ruleOfThumbBandwidth(densitySource), minBandwidth, Number.EPSILON)
    const outlineLo = densitySource[0] - TAIL_BANDWIDTHS * bandwidth
    const outlineHi = densitySource[densitySource.length - 1] + TAIL_BANDWIDTHS * bandwidth
    const profile = densityProfile(densitySource, outlineLo, outlineHi, bandwidth)
    const peak = profile.reduce((widest, point) => Math.max(widest, point.density), 0)
    if (!(peak > 0)) {
        return null
    }

    return {
        outline: profile.map((point) => ({ value: fromSpace(point.value), width: point.density / peak })),
        median: summary.median,
        mean: summary.mean,
        markers: showPoints ? thinEvenly(sorted, MAX_DRAWN_POINTS).map(fromSpace) : [],
    }
}

/** One shape per datum, keyed by series and indexed like `series.data`. The minimum bandwidth comes
 *  from the data range across every series, not from the axis, so that the shapes do not change
 *  when the chart resizes or a legend toggle moves the axis. */
export function computeViolinShapes(
    series: readonly ViolinPlotSeries[],
    logScale: boolean,
    showPoints: boolean
): Map<string, (ViolinShape | null)[]> {
    let lo = Number.POSITIVE_INFINITY
    let hi = Number.NEGATIVE_INFINITY
    for (const s of series) {
        for (const datum of s.data) {
            const sorted = datum ? prepare(datum, logScale)?.sorted : undefined
            if (sorted) {
                lo = Math.min(lo, sorted[0])
                hi = Math.max(hi, sorted[sorted.length - 1])
            }
        }
    }
    const span = hi - lo
    const minBandwidth = (span > 0 ? span : Math.max(Math.abs(hi), 1)) * MIN_BANDWIDTH_RATIO

    const shapes = new Map<string, (ViolinShape | null)[]>()
    for (const s of series) {
        shapes.set(
            s.key,
            s.data.map((datum) => (datum ? computeViolinShape(datum, { logScale, showPoints, minBandwidth }) : null))
        )
    }
    return shapes
}
