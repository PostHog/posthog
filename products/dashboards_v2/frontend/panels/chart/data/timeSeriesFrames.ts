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

// Series names can change on every refresh, so only this many slots are kept across the dashboard. Past it, keys this
// chart does not draw are forgotten first.
export const MAX_REMEMBERED_COLORS = 500

/**
 * Gives each series key a palette colour that sticks to the key, so a series keeps its colour when another series
 * comes or goes. `assigned` holds the palette slots given out before, by key, and is added to: share one map between
 * charts and a key gets the same slot in each, whichever palette a chart draws with. A key keeps its remembered slot
 * unless an earlier key drawn alongside it holds that slot. Other keys take the first free slot, in series order, so a
 * chart whose keys are all new reads like the palette in order.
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
    const unique = [...new Set(keys)]
    const taken = new Set<number>()
    for (const key of unique) {
        const remembered = assigned.get(key)
        // A shorter palette wraps the slot, so a tile with a smaller theme still agrees with the rest of the board.
        const slot = remembered === undefined ? undefined : remembered % palette.length
        if (slot !== undefined && !taken.has(slot)) {
            taken.add(slot)
            colors.set(key, palette[slot])
        }
    }
    // Past the palette's length, extra series cycle through it again.
    let overflow = 0
    for (const key of unique) {
        if (colors.has(key)) {
            continue
        }
        let slot = 0
        if (taken.size < palette.length) {
            while (taken.has(slot)) {
                slot++
            }
        } else {
            slot = overflow++ % palette.length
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

/** Each number field as a running total, added up in time order whatever order the rows came in. */
export function runningTotals(frames: DataFrame[]): DataFrame[] {
    return frames.map((frame) => {
        const times = frame.fields.find((field) => field.type === 'time')?.values
        const order = Array.from(
            { length: Math.max(0, ...frame.fields.map((field) => field.values.length)) },
            (_, row) => row
        )
        if (times) {
            order.sort((a, b) => timeOf(String(times[a])) - timeOf(String(times[b])) || 0)
        }
        return {
            ...frame,
            fields: frame.fields.map((field) => {
                if (field.type !== 'number') {
                    return field
                }
                const values = [...field.values]
                let total = 0
                for (const row of order) {
                    const value = values[row]
                    if (typeof value === 'number' && Number.isFinite(value)) {
                        total += value
                        values[row] = total
                    }
                }
                return { ...field, values }
            }),
        }
    })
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

const PREVIOUS_SUFFIX = ' (previous)'
const PREVIOUS_DASH = [6, 4]

function shiftTime(value: unknown, by: number): unknown {
    const text = String(value)
    const ms = timeOf(text)
    if (!Number.isFinite(ms)) {
        return value
    }
    const shifted = new Date(ms + by).toISOString()
    return /^\d{4}-\d{2}-\d{2}$/.test(text) ? shifted.slice(0, 10) : shifted
}

/**
 * Moves each frame marked `previous` onto its current period's times, so both draw on one x axis, and pairs it with
 * the current frame it repeats: the same target and name without " (previous)", else the same position. Each point takes
 * the time of the current point at its position, since months differ in length; points past the end shift by the gap
 * between the pair's first points.
 */
export function alignPrevious(frames: DataFrame[]): { frames: DataFrame[]; pairs: Map<number, number> } {
    const pairs = new Map<number, number>()
    if (!frames.some((frame) => frame.meta?.previous)) {
        return { frames, pairs }
    }
    const current = frames.map((frame, index) => ({ frame, index })).filter(({ frame }) => !frame.meta?.previous)
    const positions = new Map<string | undefined, number>()
    const taken = new Set<number>()
    const aligned = frames.map((frame, index) => {
        if (!frame.meta?.previous) {
            return frame
        }
        const sameTarget = current.filter((one) => one.frame.refId === frame.refId)
        const name = frame.name?.endsWith(PREVIOUS_SUFFIX) ? frame.name.slice(0, -PREVIOUS_SUFFIX.length) : frame.name
        const position = positions.get(frame.refId) ?? 0
        positions.set(frame.refId, position + 1)
        const match = sameTarget.find((one) => one.frame.name === name && !taken.has(one.index)) ?? sameTarget[position]
        if (!match) {
            return frame
        }
        const currentTimes = fieldValues(match.frame, 'time')
        const by = timeOf(String(currentTimes[0])) - timeOf(String(fieldValues(frame, 'time')[0]))
        if (!Number.isFinite(by)) {
            return frame
        }
        pairs.set(index, match.index)
        taken.add(match.index)
        return {
            ...frame,
            fields: frame.fields.map((field) =>
                field.type === 'time'
                    ? {
                          ...field,
                          values: field.values.map((value, i) =>
                              i < currentTimes.length ? currentTimes[i] : shiftTime(value, by)
                          ),
                      }
                    : field
            ),
        }
    })
    return { frames: aligned, pairs }
}

/**
 * Turns frames that each hold a `time` field and a number field into one set of x-axis labels and one series per
 * frame, the shape the time-series charts take. Frames are joined on their timestamps, so a frame with no value at a
 * timestamp gets a gap there. Frames from several targets are drawn together: each keeps its own series, a second
 * unit gets its own axis. Given a `palette`, each series gets a colour from its key that does not move between
 * refreshes. Pass the same `assignedSlots` map on every refresh, or to every chart, to keep those colours.
 */
export function timeSeriesFromFrames(
    rawFrames: DataFrame[],
    palette?: string[],
    assignedSlots?: Map<string, number>
): TimeSeriesData {
    const { frames, pairs } = alignPrevious(rawFrames)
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
    const currentSeries = series.filter((_, index) => !frames[index].meta?.previous)
    // A lone series keeps the palette's first color, so a plain chart reads as the theme's main color.
    if (palette && (multiTarget || currentSeries.length > 1)) {
        const colors = stableSeriesColors(
            currentSeries.map((one) => one.key),
            palette,
            assignedSlots
        )
        currentSeries.forEach((one) => (one.color = colors.get(one.key)))
    }
    // A previous period draws dashed in the colour of the series it repeats.
    series.forEach((one, index) => {
        if (!frames[index].meta?.previous) {
            return
        }
        const paired = pairs.get(index)
        one.stroke = { pattern: PREVIOUS_DASH }
        one.legendTag = 'Previous'
        one.color = paired === undefined ? one.color : (series[paired].color ?? palette?.[0])
    })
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
