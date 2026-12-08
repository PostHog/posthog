import type {
    BoxPlotDatum,
    BoxPlotSeries,
    FlameNode,
    ScatterSeries,
    SankeyLinkInput,
    SankeyNodeInput,
    Series,
} from '@posthog/quill-charts'

import { dayjs } from 'lib/dayjs'

import type { DataFrame } from '../../../query/queryTypes'
import { fieldValues, seriesNames, timeKey, timeOf, timeSeriesFromFrames } from './timeSeriesFrames'

type FieldType = DataFrame['fields'][number]['type']

function fieldsOf(frame: DataFrame | undefined, type: FieldType): DataFrame['fields'] {
    return frame?.fields.filter((field) => field.type === type) ?? []
}

function finite(values: unknown[]): number[] {
    return values.filter((value): value is number => typeof value === 'number' && Number.isFinite(value))
}

function sum(values: unknown[]): number {
    return finite(values).reduce((total, value) => total + value, 0)
}

// Past this, a chart lays out and draws more slices, rows or steps than any tile can show.
export const MAX_CATEGORIES = 50

/** The series from the largest first value to the smallest, in a new array. */
export function largestFirst(series: Series[]): Series[] {
    return [...series].sort((a, b) => b.data[0] - a.data[0])
}

/** The largest `max` of `series`, kept in their order, since a funnel's order is its steps. */
function largest(series: Series[], max: number): Series[] {
    if (series.length <= max) {
        return series
    }
    const kept = new Set(largestFirst(series).slice(0, max))
    return series.filter((one) => kept.has(one))
}

/**
 * One series per category, the shape the part-of-a-whole charts take. Frames with a string field give one category
 * per row. Frames without one, such as time series or totals, give one category per frame, valued by the sum of its
 * numbers. Only the largest `MAX_CATEGORIES` are kept.
 */
export function categoriesFromFrames(frames: DataFrame[], max = MAX_CATEGORIES): Series[] {
    if (fieldsOf(frames[0], 'string').length > 0) {
        return largest(
            frames.flatMap((frame, index) => {
                const [labels] = fieldsOf(frame, 'string')
                const [values] = fieldsOf(frame, 'number')
                return labels && values
                    ? labels.values.map((label, row) => ({
                          key: `${index}:${String(label)}#${row}`,
                          label: String(label),
                          data: [Number(values.values[row]) || 0],
                      }))
                    : []
            }),
            max
        )
    }
    // Summed from the frame, not the time series, because a total has no time to line its numbers up against.
    return largest(
        seriesNames(frames).map((names, index) => ({
            ...names,
            data: [sum(fieldValues(frames[index], 'number'))],
            ...(frames[index].labels ? { meta: frames[index].labels } : {}),
        })),
        max
    )
}

export function latestValue(frames: DataFrame[]): number | null {
    return finite(frames[0] ? fieldValues(frames[0], 'number') : []).at(-1) ?? null
}

/** The first frame's value over the whole range: the total the query sent, or else the sum of its points. */
export function totalValue(frames: DataFrame[]): number | null {
    const frame = frames[0]
    if (!frame) {
        return null
    }
    const total = frame.meta?.total
    return typeof total === 'number' && Number.isFinite(total) ? total : sumOrNull(fieldValues(frame, 'number'))
}

function sumOrNull(values: unknown[]): number | null {
    return finite(values).length > 0 ? sum(values) : null
}

/** The mean of the first frame's points, where a point with no value counts as 0, like a day with no activity. */
export function averageValue(frames: DataFrame[]): number | null {
    const values = frames[0] ? fieldValues(frames[0], 'number') : []
    return values.length > 0 ? sum(values) / values.length : null
}

/**
 * The frames of the current period, and the percent change of the first one's total over the range from its previous
 * period's, when the query compares. The first frame because that is the one the number cards show. Totals rather than
 * latest points, so an unfinished last bucket doesn't read as a drop. A total the query sent wins over the sum of the
 * points, which overcounts unique users. With `average`, the two periods' averages, so
 * periods with different bucket counts compare fairly. `change` is null when it can't be computed, such as from a
 * previous total of 0.
 */
export function splitPrevious(
    frames: DataFrame[],
    summary: 'total' | 'average' = 'total'
): { current: DataFrame[]; compared: boolean; change: number | null } {
    const current = frames.filter((frame) => !frame.meta?.previous)
    const previous = frames.filter((frame) => frame.meta?.previous)
    if (previous.length === 0) {
        return { current, compared: false, change: null }
    }
    const total = (frame: DataFrame | undefined): number => {
        if (!frame) {
            return 0
        }
        if (summary === 'average') {
            return averageValue([frame]) ?? 0
        }
        return totalValue([frame]) ?? 0
    }
    const first = current[0]
    const repeat =
        previous.find((frame) => frame.refId === first?.refId && frame.name === `${first?.name} (previous)`) ??
        previous.find((frame) => frame.refId === first?.refId)
    const before = total(repeat)
    return {
        current,
        compared: true,
        change: repeat && before ? ((total(first) - before) / Math.abs(before)) * 100 : null,
    }
}

export function heatmapFromFrames(frames: DataFrame[]): { xLabels: string[]; yLabels: string[]; cells: number[][] } {
    const { labels, series } = timeSeriesFromFrames(frames.slice(0, MAX_CATEGORIES))
    return {
        xLabels: labels,
        yLabels: series.map((one) => one.label),
        cells: series.map((one) => one.data.map((value) => (Number.isFinite(value) ? value : 0))),
    }
}

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

/**
 * Values summed by day of the week and hour, from times read in `timezone` or from `day` and `hour` number fields. A `day` is ClickHouse's
 * `toDayOfWeek`, 1 (Monday) to 7 (Sunday). Rows run from the last day of the week up, since the heatmap draws row 0 at
 * the bottom. Null when the frames have neither shape.
 */
export function calendarFromFrames(
    frames: DataFrame[],
    weekStart: 'sunday' | 'monday',
    timezone = 'UTC'
): { xLabels: string[]; yLabels: string[]; cells: number[][] } | null {
    const byDay = WEEKDAYS.map(() => Array.from({ length: 24 }, () => 0))
    let found = false
    const add = (day: number, hour: number, value: unknown): void => {
        if (Number.isInteger(day) && Number.isInteger(hour) && hour >= 0 && hour < 24) {
            byDay[((day % 7) + 7) % 7][hour] += Number(value) || 0
            found = true
        }
    }
    for (const frame of frames) {
        const days = frame.fields.find((field) => field.type === 'number' && field.name === 'day')
        const hours = frame.fields.find((field) => field.type === 'number' && field.name === 'hour')
        const values = frame.fields.find((field) => field.type === 'number' && field !== days && field !== hours)
        const [times] = fieldsOf(frame, 'time')
        if (days && hours && values) {
            days.values.forEach((day, row) => add(Number(day), Number(hours.values[row]), values.values[row]))
        } else if (times && values) {
            times.values.forEach((time, row) => {
                const ms = timeOf(String(time))
                if (Number.isFinite(ms)) {
                    const local = dayjs(ms).tz(timezone)
                    add(local.day(), local.hour(), values.values[row])
                }
            })
        }
    }
    if (!found) {
        return null
    }
    const order = weekStart === 'monday' ? [1, 2, 3, 4, 5, 6, 0] : [0, 1, 2, 3, 4, 5, 6]
    const bottomUp = [...order].reverse()
    return {
        xLabels: byDay[0].map((_, hour) => `${hour}:00`),
        yLabels: bottomUp.map((day) => WEEKDAYS[day]),
        cells: bottomUp.map((day) => byDay[day]),
    }
}

function plotsOverTime(frames: DataFrame[]): boolean {
    return frames.some((frame) => fieldsOf(frame, 'number').length < 2)
}

/** Whether `scatterFromFrames` has nothing to plot the numbers against: no times and no second number. */
export function hasNoScatterAxis(frames: DataFrame[]): boolean {
    const overTime = plotsOverTime(frames)
    return frames.every(
        (frame) => (overTime ? fieldValues(frame, 'time') : fieldsOf(frame, 'number')[1].values).length === 0
    )
}

/**
 * One series per frame. When every frame has two number fields, each plots the first against the second. Otherwise
 * each plots its number against time, in milliseconds.
 */
export function scatterFromFrames(frames: DataFrame[]): { series: ScatterSeries[]; overTime: boolean } {
    const overTime = plotsOverTime(frames)
    const series = frames.map((frame, index) => {
        const [first, second] = fieldsOf(frame, 'number')
        const xs = overTime ? fieldValues(frame, 'time').map((time) => timeOf(String(time))) : first.values
        const ys = (overTime ? first : second)?.values ?? []
        return {
            key: frame.name ?? `series-${index}`,
            label: frame.name ?? `Series ${index + 1}`,
            points: ys.flatMap((y, row) => {
                const x = Number(xs[row])
                return typeof y === 'number' && Number.isFinite(x) ? [{ x, y }] : []
            }),
        }
    })
    return { series, overTime }
}

function quantile(sorted: number[], q: number): number {
    const position = (sorted.length - 1) * q
    const below = Math.floor(position)
    const above = Math.ceil(position)
    return sorted[below] + (sorted[above] - sorted[below]) * (position - below)
}

function summary(values: unknown[]): BoxPlotDatum | null {
    const sorted = finite(values).sort((a, b) => a - b)
    if (sorted.length === 0) {
        return null
    }
    return {
        min: sorted[0],
        p25: quantile(sorted, 0.25),
        median: quantile(sorted, 0.5),
        mean: sum(sorted) / sorted.length,
        p75: quantile(sorted, 0.75),
        max: sorted[sorted.length - 1],
    }
}

export function boxPlotFromFrames(frames: DataFrame[]): { labels: string[]; series: BoxPlotSeries[] } {
    // The chart places each box by its label, so two frames with one name would draw over each other.
    const seen = new Map<string, number>()
    const labels = seriesNames(frames).map(({ label }) => {
        const repeats = seen.get(label) ?? 0
        seen.set(label, repeats + 1)
        return repeats === 0 ? label : `${label} (${repeats + 1})`
    })
    return {
        labels,
        series: [
            {
                key: 'distribution',
                label: 'Distribution',
                data: frames.map((frame) => summary(fieldValues(frame, 'number'))),
            },
        ],
    }
}

/** Whether `slopeFromFrames` finds two ends, without building the aligned series. */
export function hasSlopeEnds(frames: DataFrame[]): boolean {
    const measured = new Set<string>()
    for (const frame of frames) {
        const values = fieldValues(frame, 'number')
        for (const [index, time] of fieldValues(frame, 'time').entries()) {
            if (Number.isFinite(values[index]) && measured.add(timeKey(time)).size >= 2) {
                return true
            }
        }
    }
    return false
}

export function slopeFromFrames(frames: DataFrame[]): { labels: string[]; series: Series[] } {
    const { labels, series } = timeSeriesFromFrames(frames)
    // The ends are the first and last dates any series was measured at, so a range that starts before the data
    // still draws. A series without a value at an end keeps the gap there, so no value is shown at a date it was not
    // measured.
    const measured = labels.flatMap((_, index) =>
        series.some((one) => Number.isFinite(one.data[index])) ? [index] : []
    )
    if (measured.length < 2) {
        return { labels: [], series: [] }
    }
    const [start, end] = [measured[0], measured[measured.length - 1]]
    return {
        labels: [labels[start], labels[end]],
        series: series.map((one) => ({ ...one, data: [one.data[start] ?? NaN, one.data[end] ?? NaN] })),
    }
}

const ROOT = 'All'
// Kept apart from category names, so a category called `All` does not flow into itself.
const ROOT_ID = '\u0000root'

// The chart lays its links out on every resize, and past this many that blocks the page.
const MAX_FLOW_LINKS = 500

/**
 * Flows from frames with a source and a target string field and a number field, one link per row, keeping the largest
 * `MAX_FLOW_LINKS`. Without them, each frame flows from one root, valued by the sum of its numbers.
 */
export function flowsFromFrames(frames: DataFrame[]): { nodes: SankeyNodeInput[]; links: SankeyLinkInput[] } {
    const rows = frames.flatMap((frame) => {
        const [sources, targets] = fieldsOf(frame, 'string')
        const [values] = fieldsOf(frame, 'number')
        return sources && targets && values
            ? sources.values.map((source, row) => ({
                  source: String(source),
                  target: String(targets.values[row]),
                  value: Number(values.values[row]) || 0,
              }))
            : []
    })
    if (rows.length > 0) {
        const links = rows
            .filter((link) => link.value > 0)
            .sort((a, b) => b.value - a.value)
            .slice(0, MAX_FLOW_LINKS)
        const ids = [...new Set(links.flatMap((link) => [link.source, link.target]))]
        return { nodes: ids.map((id) => ({ id })), links }
    }
    const categories = categoriesFromFrames(frames).filter((one) => one.data[0] > 0)
    return {
        nodes: [{ id: ROOT_ID, label: ROOT }, ...categories.map((one) => ({ id: one.key, label: one.label }))],
        links: categories.map((one) => ({ source: ROOT_ID, target: one.key, value: one.data[0] })),
    }
}

// A stack is one query cell, so without these one long string would build a node per segment.
const MAX_STACK_DEPTH = 256
const MAX_FLAME_NODES = 10_000

/**
 * A tree from folded stacks: a frame with a string field such as `main;render;paint` and a number field, one stack per
 * row. Without a string field, each frame is one child of a single root, valued by the sum of its numbers. Past
 * `MAX_STACK_DEPTH` frames or `MAX_FLAME_NODES` nodes, a stack's value stays on the deepest node already in the tree.
 */
export function flameFromFrames(frames: DataFrame[]): FlameNode {
    const root: FlameNode = { id: ROOT, name: ROOT, value: 0, children: [] }
    const stackRows = frames.flatMap((frame): [string[], number][] => {
        const [stacks] = fieldsOf(frame, 'string')
        const [values] = fieldsOf(frame, 'number')
        return stacks && values
            ? stacks.values.map((stack, row) => [
                  String(stack).split(';', MAX_STACK_DEPTH),
                  Number(values.values[row]) || 0,
              ])
            : []
    })
    const rows: [string[], number][] =
        stackRows.length > 0 ? stackRows : categoriesFromFrames(frames).map((one) => [[one.label], one.data[0]])
    const childrenOf = new Map<FlameNode, Map<string, FlameNode>>()
    let nodes = 1
    for (const [path, value] of rows) {
        root.value += value
        let node = root
        for (const name of path) {
            let byName = childrenOf.get(node)
            if (!byName) {
                byName = new Map()
                childrenOf.set(node, byName)
            }
            let child = byName.get(name)
            if (!child) {
                if (nodes >= MAX_FLAME_NODES) {
                    break
                }
                // A counter, not the ancestor path, so an id stays short however deep its node is.
                child = { id: `node-${nodes++}`, name, value: 0, children: [] }
                byName.set(name, child)
                node.children?.push(child)
            }
            child.value += value
            node = child
        }
    }
    return root
}

const COUNTRY_CODE = /^[A-Z]{2}$/
// Room for a code in its JSON array with padding. Event properties can be huge, and parsing them blocks the main thread.
const MAX_COUNTRY_LABEL_LENGTH = 64

// A trends query with a list of breakdowns sends each value as a JSON array, such as `["US"]`.
function countryCodeOf(label: string): string | null {
    if (label.length > MAX_COUNTRY_LABEL_LENGTH) {
        return null
    }
    let text = label.trim()
    if (text.startsWith('[')) {
        try {
            const parsed: unknown = JSON.parse(text)
            text = Array.isArray(parsed) && parsed.length === 1 && typeof parsed[0] === 'string' ? parsed[0] : ''
        } catch {
            return null
        }
    }
    const code = text.trim().toUpperCase()
    return COUNTRY_CODE.test(code) ? code : null
}

export type CountryValue = { value: number; labels?: Record<string, string> }

/**
 * The value of each ISO 3166-1 alpha-2 country, from a trends frame's `breakdown_value` label or else a category label,
 * such as a SQL row. Previous-period frames are left out, so a comparison does not count a country twice.
 */
export function countryValuesFromFrames(frames: DataFrame[]): Map<string, CountryValue> {
    const countries = new Map<string, CountryValue>()
    const current = frames.filter((frame) => !frame.meta?.previous)
    for (const category of categoriesFromFrames(current, Infinity)) {
        const meta = category.meta as Record<string, string> | undefined
        const code = countryCodeOf(meta?.breakdown_value ?? category.label)
        if (!code) {
            continue
        }
        const seen = countries.get(code)
        const labels = seen ? seen.labels : meta
        countries.set(code, { value: (seen?.value ?? 0) + category.data[0], ...(labels ? { labels } : {}) })
    }
    return countries
}
