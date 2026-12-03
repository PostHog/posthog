import type { Series } from '@posthog/quill-charts'

import type { DataFrame } from '../../../query/queryTypes'
import { fieldValues } from './timeSeriesFrames'

function isPrevious(frame: DataFrame): boolean {
    return frame.meta?.previous === true
}

function sameSeries(a: DataFrame, b: DataFrame): boolean {
    const labels = (frame: DataFrame): string => JSON.stringify(Object.entries(frame.labels ?? {}).sort())
    return a.refId === b.refId && labels(a) === labels(b)
}

export function currentPeriod(frames: DataFrame[]): DataFrame[] {
    return frames.some(isPrevious) ? frames.filter((frame) => !isPrevious(frame)) : frames
}

export function previousPeriodOf(frames: DataFrame[], frame: DataFrame): DataFrame | undefined {
    return frames.find((candidate) => isPrevious(candidate) && sameSeries(candidate, frame))
}

export function percentChange(current: number | null, previous: number | null): number | null {
    if (current === null || previous === null || previous === 0) {
        return null
    }
    return ((current - previous) / Math.abs(previous)) * 100
}

export function formatPercentChange(percent: number): string {
    const text = `${percent.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`
    return percent > 0 ? `+${text}` : text
}

export const PREVIOUS_PERIOD_DASH = [6, 4]

// A previous frame's values go by position, so its first bucket lines up with the first bucket of the chart's range.
// Each current series gets a palette color, so its previous series can share it.
export function withPreviousPeriodSeries(
    frames: DataFrame[],
    current: DataFrame[],
    series: Series[],
    labelCount: number,
    palette: string[]
): Series[] {
    const colored = series.map((one, index) =>
        one.color || palette.length === 0 ? one : { ...one, color: palette[index % palette.length] }
    )
    const previous = current.flatMap((frame, index): Series[] => {
        const match = previousPeriodOf(frames, frame)
        const base = colored[index]
        if (!match || !base) {
            return []
        }
        const values = fieldValues(match, 'number')
        return [
            {
                key: `${base.key} (previous)`,
                label: match.name ?? `${base.label} (previous)`,
                data: Array.from({ length: labelCount }, (_, position) => {
                    const value = values[position]
                    return typeof value === 'number' ? value : NaN
                }),
                ...(base.color ? { color: base.color } : {}),
                ...(base.yAxisId ? { yAxisId: base.yAxisId } : {}),
                stroke: { pattern: PREVIOUS_PERIOD_DASH },
            },
        ]
    })
    return previous.length > 0 ? [...colored, ...previous] : series
}
