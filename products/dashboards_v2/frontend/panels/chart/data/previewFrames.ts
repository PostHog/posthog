import type { DataFrame } from '../../../query/queryTypes'
import { MAX_CATEGORIES } from './frameShapes'
import { timeKey } from './timeSeriesFrames'

// A preview is a few hundred pixels wide, so more points than this draw the same picture.
export const MAX_PREVIEW_POINTS = 120

function timesOf(frame: DataFrame): unknown[] {
    return frame.fields.find((field) => field.type === 'time')?.values ?? []
}

function evenlySpaced(times: Set<string>): Set<string> {
    // The keys are epoch milliseconds. One that is not a time keeps its place.
    const ordered = [...times].sort((a, b) => Number(a) - Number(b) || 0)
    const step = Math.ceil(ordered.length / (MAX_PREVIEW_POINTS - 1))
    return new Set(ordered.filter((_, index) => index % step === 0 || index === ordered.length - 1))
}

function thinned(frames: DataFrame[]): DataFrame[] {
    const keys = new Map<unknown, string>()
    const keyOf = (time: unknown): string => {
        let key = keys.get(time)
        if (key === undefined) {
            key = timeKey(time)
            keys.set(time, key)
        }
        return key
    }
    const times = new Set<string>()
    for (const frame of frames) {
        for (const time of timesOf(frame)) {
            times.add(keyOf(time))
        }
    }
    if (times.size <= MAX_PREVIEW_POINTS) {
        return frames
    }
    const kept = evenlySpaced(times)
    return frames.map((frame) => {
        const rows = timesOf(frame).flatMap((time, row) => (kept.has(keyOf(time)) ? [row] : []))
        if (rows.length === timesOf(frame).length) {
            return frame
        }
        return {
            ...frame,
            hash: undefined,
            fields: frame.fields.map((field) => ({ ...field, values: rows.map((row) => field.values[row]) })),
        }
    })
}

const previews = new WeakMap<DataFrame[], DataFrame[]>()

/**
 * The frames a small picture of a chart draws: the first `MAX_CATEGORIES` series, at no more than
 * `MAX_PREVIEW_POINTS` times. Every series keeps the same evenly spaced times, with the first and the last, so series
 * that shared a time still meet on it. Frames within both limits come back as they are, and so does one without times.
 */
export function previewFrames(frames: DataFrame[]): DataFrame[] {
    let preview = previews.get(frames)
    if (!preview) {
        preview = thinned(frames.length > MAX_CATEGORIES ? frames.slice(0, MAX_CATEGORIES) : frames)
        previews.set(frames, preview)
    }
    return preview
}
