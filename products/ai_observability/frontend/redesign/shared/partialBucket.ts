import type { Series } from '@posthog/quill-charts'

// A sparkline segment is a few pixels long, shorter than one period of the default dash, which then draws it solid. On the 2px round-capped line this shows 4px dashes with 3px gaps.
const SPARKLINE_PARTIAL_PATTERN = [2, 5]
// Sparkline's own single-series fill, kept because passing a pattern needs the multi-series form.
const SPARKLINE_FILL_OPACITY = 0.35

/** The index a chart dashes from when its last bucket is still filling: the point of that bucket, so only the segment into it is dashed. */
export function partialFromIndex(length: number, lastBucketPartial: boolean): number | undefined {
    return lastBucketPartial && length >= 2 ? length - 1 : undefined
}

export function partialStroke(length: number, lastBucketPartial: boolean): { fromIndex: number } | undefined {
    const fromIndex = partialFromIndex(length, lastBucketPartial)
    return fromIndex === undefined ? undefined : { fromIndex }
}

export function partialSparklineSeries(data: number[], color: string, lastBucketPartial: boolean): Series[] {
    const partial = partialStroke(data.length, lastBucketPartial)
    return [
        {
            key: 'sparkline',
            label: 'sparkline',
            data,
            color,
            fill: { gradient: true, opacity: SPARKLINE_FILL_OPACITY },
            stroke: partial ? { partial: { ...partial, pattern: SPARKLINE_PARTIAL_PATTERN } } : undefined,
        },
    ]
}
