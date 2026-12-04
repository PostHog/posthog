import { type BarScaleSet, groupedBandSlot } from './scales'
import type { BandSlot } from './types'

/** Reads only the band axis, so that hit-testing skips the value-axis lookups. */
export function computeBandSlot(
    seriesKey: string,
    label: string,
    scales: BarScaleSet,
    grouped: boolean
): BandSlot | null {
    if (grouped) {
        return groupedBandSlot(scales, label, seriesKey) ?? null
    }
    const bandStart = scales.band(label)
    if (bandStart == null) {
        return null
    }
    return { x: bandStart, width: scales.band.bandwidth() }
}

/** Ignores the value axis, so that hovering above or below a shape still selects it. */
export function cursorInsideBandSlot(slot: BandSlot, cursor: { x: number; y: number }, horizontal = false): boolean {
    const bandCoord = horizontal ? cursor.y : cursor.x
    return bandCoord >= slot.x && bandCoord <= slot.x + slot.width
}

interface BandHitSeries {
    key: string
    data: readonly unknown[]
    visibility?: { excluded?: boolean }
}

export interface SeriesKeysAtCursorArgs {
    series: readonly BandHitSeries[]
    label: string
    dataIndex: number
    cursor: { x: number; y: number }
    scales: BarScaleSet
    grouped: boolean
    /** Bands run along y instead of x. */
    horizontal?: boolean
}

/** An empty set means the cursor is in a gap between groups, so that the tooltip hides. */
export function seriesKeysAtCursor(args: SeriesKeysAtCursorArgs): Set<string> {
    const { series, label, dataIndex, cursor, scales, grouped, horizontal = false } = args
    const hits = new Set<string>()
    for (const s of series) {
        if (s.visibility?.excluded || !s.data[dataIndex]) {
            continue
        }
        const slot = computeBandSlot(s.key, label, scales, grouped)
        if (slot && cursorInsideBandSlot(slot, cursor, horizontal)) {
            hits.add(s.key)
        }
    }
    return hits
}
