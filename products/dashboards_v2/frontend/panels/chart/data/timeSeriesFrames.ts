import type { Series, YAxisConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../query/queryTypes'
import { unitValuesFormatter } from './units'

// The first unit's axis. A series on it carries no `yAxisId`.
const LEFT_AXIS = 'left'

export type TimeSeriesData = {
    labels: string[]
    series: Series[]
    axes: { id: string; unit: string }[]
    /** True when the series come from more than one target, which may sample on different time steps. */
    multiTarget: boolean
}

export function fieldValues(frame: DataFrame, type: DataFrame['fields'][number]['type']): unknown[] {
    return frame.fields.find((field) => field.type === type)?.values ?? []
}

function unitOf(frame: DataFrame): string {
    return frame.fields.find((field) => field.type === 'number')?.unit ?? ''
}

function hash(text: string): number {
    return [...text].reduce((value, char) => (value * 31 + char.charCodeAt(0)) >>> 0, 7)
}

// Series names can change on every refresh, so only this many slots are kept across the dashboard. Past it, keys this
// chart does not draw are forgotten first.
export const MAX_REMEMBERED_COLORS = 5000

/**
 * Picks a palette colour from each series' key rather than its position, so a series keeps its colour when another
 * series comes or goes. `assigned` holds the palette slots given out before, by key, and is added to: share one map
 * between charts and a key gets the same slot in each, whichever palette a chart draws with. A key keeps its
 * remembered slot unless an earlier key drawn alongside it holds that slot. Keys without one take their hashed slot,
 * or the next free one, in key order.
 */
export function stableSeriesColors(
    keys: string[],
    palette: string[],
    assigned: Map<string, number> = new Map()
): Map<string, string> {
    const colors = new Map<string, string>()
    if (palette.length === 0) {
        return colors
    }
    const sorted = [...new Set(keys)].sort()
    const taken = new Set<number>()
    for (const key of sorted) {
        const remembered = assigned.get(key)
        // A shorter palette wraps the slot, so a tile with a smaller theme still agrees with the rest of the board.
        const slot = remembered === undefined ? undefined : remembered % palette.length
        if (slot !== undefined && !taken.has(slot)) {
            taken.add(slot)
            colors.set(key, palette[slot])
        }
    }
    for (const key of sorted) {
        if (colors.has(key)) {
            continue
        }
        let slot = hash(key) % palette.length
        for (let tries = 0; taken.has(slot) && tries < palette.length; tries++) {
            slot = (slot + 1) % palette.length
        }
        taken.add(slot)
        // A key that only collided here keeps its slot for the other charts that draw it.
        if (!assigned.has(key)) {
            assigned.set(key, slot)
        }
        colors.set(key, palette[slot])
    }
    for (const key of assigned.keys()) {
        if (assigned.size <= MAX_REMEMBERED_COLORS) {
            break
        }
        if (!colors.has(key)) {
            assigned.delete(key)
        }
    }
    return colors
}

export function timeOf(label: string): number {
    return label.trim() !== '' && Number.isFinite(Number(label)) ? Number(label) : Date.parse(label)
}

// Frames can hold different timestamps, so the merged labels are put back in time order. A label that is not a time
// keeps its place.
function inTimeOrder(a: string, b: string): number {
    const difference = timeOf(a) - timeOf(b)
    return Number.isNaN(difference) ? 0 : difference
}

/** Joins times by the instant they name, so a date-only `2026-11-01` meets a full `2026-11-01T00:00:00.000Z`. */
export function timeKey(value: unknown): string {
    const text = String(value)
    const ms = timeOf(text)
    return Number.isFinite(ms) ? String(ms) : text
}

/** Each frame's series key and label. Frames from several targets are told apart by their target. */
export function seriesNames(frames: DataFrame[]): { key: string; label: string }[] {
    const multiTarget = frames.some((frame) => frame.refId !== undefined)
    // A legend such as `{{job}}` can give several frames of one target the same name, and the chart needs unique keys.
    const keyCounts = new Map<string, number>()
    return frames.map((frame, index) => {
        const baseKey = multiTarget ? `${frame.refId}:${frame.name ?? index}` : (frame.name ?? `series-${index}`)
        const repeats = keyCounts.get(baseKey) ?? 0
        keyCounts.set(baseKey, repeats + 1)
        return {
            key: repeats === 0 ? baseKey : `${baseKey}#${repeats + 1}`,
            label: frame.name ?? (multiTarget ? `${frame.refId}` : `Series ${index + 1}`),
        }
    })
}

/**
 * Turns frames that each hold a `time` field and a number field into one set of x-axis labels and one series per
 * frame, the shape the time-series charts take. Frames are joined on their timestamps, so a frame with no value at a
 * timestamp gets a gap there. Frames from several targets are drawn together: each keeps its own series, a second
 * unit gets its own axis. Given a `palette`, each series gets a colour from its key that does not move between
 * refreshes. Pass the same `assignedSlots` map on every refresh, or to every chart, to keep those colours.
 */
export function timeSeriesFromFrames(
    frames: DataFrame[],
    palette?: string[],
    assignedSlots?: Map<string, number>
): TimeSeriesData {
    const keyByTime = new Map<string, string>()
    const keyOf = (time: unknown): string => {
        const text = String(time)
        let key = keyByTime.get(text)
        if (key === undefined) {
            key = timeKey(text)
            keyByTime.set(text, key)
        }
        return key
    }
    const labelByKey = new Map<string, string>()
    // Epoch milliseconds become ISO strings, the form the chart's date formatting reads.
    const labelOf = new Map<string, string>()
    const asLabel = (time: string): string => {
        let label = labelOf.get(time)
        if (label === undefined) {
            label = /^\d+$/.test(time) ? new Date(Number(time)).toISOString() : time
            labelOf.set(time, label)
        }
        return label
    }
    for (const time of frames.flatMap((frame) => fieldValues(frame, 'time').map((value) => asLabel(String(value))))) {
        const key = keyOf(time)
        const existing = labelByKey.get(key)
        if (existing === undefined || time.length > existing.length) {
            labelByKey.set(key, time)
        }
    }
    const labels = [...labelByKey.values()].sort(inTimeOrder)
    const labelKeys = labels.map(keyOf)
    const multiTarget = frames.some((frame) => frame.refId !== undefined)
    // A frame without a unit, such as an event count, gets its own axis next to one that has a unit, such as latency.
    const units = [...new Set(frames.map(unitOf))]
    const axes =
        units.length > 1 || units[0]
            ? units.map((unit, index) => ({ id: index === 0 ? LEFT_AXIS : `unit-${index}`, unit }))
            : []
    const names = seriesNames(frames)
    const series = frames.map((frame, index): Series => {
        const values = fieldValues(frame, 'number')
        const axis = axes.find((candidate) => candidate.unit === unitOf(frame))
        const byTime = new Map(fieldValues(frame, 'time').map((time, position) => [keyOf(time), values[position]]))
        return {
            ...names[index],
            data: labelKeys.map((labelKey) => {
                const value = byTime.get(labelKey)
                return typeof value === 'number' ? value : NaN
            }),
            ...(axis && axis.id !== LEFT_AXIS ? { yAxisId: axis.id } : {}),
        }
    })
    // A lone series keeps the palette's first color, so a plain chart reads as the theme's main color.
    if (palette && (multiTarget || series.length > 1)) {
        const colors = stableSeriesColors(
            series.map((one) => one.key),
            palette,
            assignedSlots
        )
        series.forEach((one) => (one.color = colors.get(one.key)))
    }
    return { labels, series, axes, multiTarget }
}

/**
 * One axis per unit, its ticks and tooltips formatted as OpenTelemetry units: `s`, `ms`, `By`,
 * `1`, `{request}/s` and so on. A ratio axis reads as a percent only when every value on it fits one.
 */
export function yAxisFor(axes: TimeSeriesData['axes'], series: Series[]): YAxisConfig | YAxisConfig[] {
    if (axes.length === 0) {
        return { showGrid: true }
    }
    return axes.map(({ id, unit }, index) => {
        const values = series
            .filter((one) => (one.yAxisId ?? LEFT_AXIS) === id)
            .flatMap((one) => one.data.filter(Number.isFinite))
        return {
            id,
            position: index === 0 ? 'left' : 'right',
            ...(unit ? { tickFormatter: unitValuesFormatter(unit, values) } : {}),
            showGrid: index === 0,
        }
    })
}
